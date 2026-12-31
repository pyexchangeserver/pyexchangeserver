"""A relayed meeting goes through the send-identity gate.

``tests/security/xews`` (the finding, ``test_xews_meeting_draft_spoofed_from.py``) holds the
forged meeting DRAFT. This file holds what the fix has to keep working and what it covers besides:

* ``send_stored_item`` runs on any message-class item in any folder, so a meeting
  message RECEIVED in the Inbox (a request, a cancellation, a reply) was re-sendable verbatim under
  its original sender's From. It is refused now, by SendItem and by UpdateItem alike.
* The legitimate meeting sends stay: an attendee's reply or counter-proposal (From the caller,
  ORGANIZER another's -- the fix is not tied to the ORGANIZER line), a delegate holding a
  send-on-behalf grant (From the owner, ``Sender:`` the delegate, the copy in the OWNER's Sent
  Items, as for a note), a delegate without one (refused), and an impersonating account.
* Parity: for every From a caller can put on a draft, a meeting draft gets the answer a note draft
  gets -- the code, the From and Sender that go out, and whose Sent Items hold the copy.
* ``sent_copy_mailbox`` takes the Sent copy's mailbox from the gate's answer
  (``AccessContext.send_identity``), never from the From header alone.
* ``outgoing.prepare_send`` puts a relayed meeting's bytes through the gate (and not through the
  front-end's ``finalize``); a front-end that relays no meetings never reaches the gate with one.
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from email import message_from_bytes
from email.policy import default as default_policy
from email.utils import parseaddr
from xml.etree.ElementTree import Element
from xml.sax.saxutils import quoteattr

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mime_fixtures import sent_now
from pyexchangeserver import outgoing
from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.access import build_access_context
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import decode_item_id, encode_item_id
from pyexchangeserver.ews.operations.base import EwsContext
from pyexchangeserver.ews.operations.sending import sent_copy_mailbox
from pyexchangeserver.ews.soap import NS_M, NS_T, RequestHeader
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.security import hash_password
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    User,
    UserAddress,
    create_user,
    session_scope,
    set_delegate,
)
from pyexchangeserver.store.service import folder_by_role

MALLORY = "mallory@example.com"  # the signed-in caller of most tests
ALIAS = "m@alias.example"  # an address of Mallory's own
VICTIM = "victim@corp.example"  # another local account
COLLEAGUE = "colleague@example.com"  # a third local account (a local recipient)
OUTSIDER = "outsider@remote.test"  # an address off this server
BOSS = "boss@example.com"  # a mailbox with three delegates:
ASST = "asst@example.com"  # ... one who may send on the boss's behalf,
CAROL = "carol@example.com"  # ... one who holds the grant but may not,
PROXY = "proxy@example.com"  # ... and one who may impersonate the boss
EVERYONE = (MALLORY, VICTIM, COLLEAGUE, BOSS, ASST, CAROL, PROXY)

#: The four ways EWS sends a stored item (the id doubles as the label in failure messages).
SEND_PATHS = ["SendItem", "SendItem+copy", "UpdateItem SendOnly", "UpdateItem SendAndSaveCopy"]
#: One of each entry point, with a Sent copy and without, for the cases that only repeat one path.
TWO_PATHS = ["SendItem+copy", "UpdateItem SendOnly"]


@dataclass(slots=True)
class World:
    factory: sessionmaker[Session]
    http: TestClient

    def client(self, address: str) -> EwsClient:
        return EwsClient(self.http, username=address, password="pw")


#: Argon2 is slow on purpose and every test seeds seven accounts: they share this one hash of "pw".
_PW_HASH = hash_password("pw")


@pytest.fixture
def seeded(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> sessionmaker[Session]:
    """The database: every account, Mallory's alias and the boss's three delegates."""
    monkeypatch.setattr(
        "pyexchangeserver.store.provisioning.hash_password", lambda _password: _PW_HASH
    )
    with session_scope(factory) as session:
        users = {
            address: create_user(session, address, "pw", display_name=address.split("@")[0])
            for address in EVERYONE
        }
        session.flush()
        session.add(UserAddress(user_id=users[MALLORY].id, address=ALIAS))
        boss = users[BOSS].mailbox
        assert boss is not None
        set_delegate(session, boss, users[ASST])  # send-on-behalf is granted by default
        set_delegate(session, boss, users[CAROL], can_send_on_behalf=False)
        set_delegate(session, boss, users[PROXY], can_send_on_behalf=False, can_impersonate=True)
    return factory


@pytest_asyncio.fixture
async def world(seeded: sessionmaker[Session]) -> AsyncIterator[World]:
    http = TestClient(TestServer(build_ews_app(seeded)))
    await http.start_server()
    try:
        yield World(seeded, http)
    finally:
        await http.close()


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #


def _imip(
    method: str,
    *,
    from_header: str | None,
    organizer: str | None,
    to: str = OUTSIDER,
    cc: str | None = None,
    attendee: str = OUTSIDER,
    partstat: str | None = None,
    extra_headers: str = "",
) -> bytes:
    """An iMIP message of ``method``. ``organizer`` None leaves the ORGANIZER line out (an invite
    that names none is let through as a meeting whoever sends it); the Date and Message-ID a real
    client sends are there, so ``submit`` has nothing to add and the bytes compare exactly."""
    event = [
        "BEGIN:VEVENT",
        "UID:xews-1-follow",
        "DTSTAMP:20300101T000000Z",
        "DTSTART:20300601T100000Z",
        "DTEND:20300601T110000Z",
        "SUMMARY:Lunch",
    ]
    if method == "CANCEL":
        event += ["SEQUENCE:1", "STATUS:CANCELLED"]
    if organizer is not None:
        event.append(f"ORGANIZER;CN=Organizer:mailto:{organizer}")
    event.append(
        f"ATTENDEE;{f'PARTSTAT={partstat}' if partstat else 'RSVP=TRUE'}:mailto:{attendee}"
    )
    calendar = ["BEGIN:VCALENDAR", "VERSION:2.0", f"METHOD:{method}", *event, "END:VEVENT"]
    calendar.append("END:VCALENDAR")
    head = [f"From: {from_header}"] if from_header is not None else []
    head += [f"To: {to}"]
    head += [f"Cc: {cc}"] if cc is not None else []
    head += [
        "Subject: Lunch",
        "Date: Mon, 01 Jun 2026 09:00:00 +0000",
        "Message-ID: <xews-1-follow@example.com>",
        "MIME-Version: 1.0",
        f"Content-Type: text/calendar; method={method}; charset=utf-8",
    ]
    return (
        "\r\n".join(head) + extra_headers + "\r\n\r\n" + "\r\n".join(calendar) + "\r\n"
    ).encode()


def _note(from_header: str | None, to: str = OUTSIDER) -> bytes:
    head = [f"From: {from_header}"] if from_header is not None else []
    head += [f"To: {to}", "Subject: Hi", "MIME-Version: 1.0", "Content-Type: text/plain"]
    return ("\r\n".join(head) + "\r\n\r\nhello\r\n").encode()


# --------------------------------------------------------------------------- #
# Requests and observations
# --------------------------------------------------------------------------- #


def _impersonating(address: str | None) -> str:
    if address is None:
        return ""
    return (
        "<t:ExchangeImpersonation><t:ConnectingSID>"
        f"<t:PrimarySmtpAddress>{address}</t:PrimarySmtpAddress>"
        "</t:ConnectingSID></t:ExchangeImpersonation>"
    )


def _code(message: Element) -> str:
    node = message.find(f"{{{NS_M}}}ResponseCode")
    assert node is not None and node.text is not None
    return node.text


async def _save_draft(
    client: EwsClient, mime: bytes, *, impersonate: str | None = None
) -> tuple[str, str | None]:
    """CreateItem SaveOnly of ``mime``; returns (response code, ItemId when saved)."""
    response = await client.call(
        '<m:CreateItem MessageDisposition="SaveOnly"><m:Items><t:Message>'
        f"<t:MimeContent>{base64.b64encode(mime).decode('ascii')}</t:MimeContent>"
        "</t:Message></m:Items></m:CreateItem>",
        header_xml=_impersonating(impersonate),
    )
    (created,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")
    code = _code(created)
    if code != "NoError":
        return code, None
    items = created.find(f"{{{NS_M}}}Items")
    assert items is not None
    item = next(iter(items), None)
    assert item is not None
    node = item.find(f"{{{NS_T}}}ItemId")
    assert node is not None
    return code, node.get("Id")


async def _send(
    client: EwsClient, path: str, item_id: str, *, impersonate: str | None = None
) -> str:
    """Send the stored item along ``path``; returns the response code."""
    header = _impersonating(impersonate)
    if path.startswith("SendItem"):
        save = "true" if path.endswith("+copy") else "false"
        response = await client.call(
            f'<m:SendItem SaveItemToFolder="{save}"><m:ItemIds>'
            f"<t:ItemId Id={quoteattr(item_id)}/></m:ItemIds></m:SendItem>",
            header_xml=header,
        )
        (message,) = response.findall(
            f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}SendItemResponseMessage"
        )
        return _code(message)
    disposition = "SendAndSaveCopy" if path.endswith("SendAndSaveCopy") else "SendOnly"
    response = await client.call(
        '<m:UpdateItem ConflictResolution="AlwaysOverwrite" '
        f"MessageDisposition={quoteattr(disposition)}>"
        f"<m:ItemChanges><t:ItemChange><t:ItemId Id={quoteattr(item_id)}/>"
        '<t:Updates><t:SetItemField><t:FieldURI FieldURI="message:IsRead"/>'
        "<t:Message><t:IsRead>true</t:IsRead></t:Message></t:SetItemField></t:Updates>"
        "</t:ItemChange></m:ItemChanges></m:UpdateItem>",
        header_xml=header,
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")
    return _code(message)


@dataclass(frozen=True, slots=True)
class Queued:
    """One OutboundMessage row: its envelope, the From and Sender it carries, its bytes."""

    envelope_from: str
    envelope_to: list[str]
    sent_from: str | None
    sender: str | None
    blob: bytes


def _queued(factory: sessionmaker[Session]) -> list[Queued]:
    with session_scope(factory) as session:
        rows = []
        for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)):
            wire = message_from_bytes(row.mime_blob, policy=default_policy)
            rows.append(
                Queued(
                    envelope_from=row.envelope_from,
                    envelope_to=json.loads(row.envelope_to),
                    sent_from=parseaddr(str(wire["From"]))[1] if wire["From"] else None,
                    sender=parseaddr(str(wire["Sender"]))[1] if wire["Sender"] else None,
                    blob=bytes(row.mime_blob),
                )
            )
        return rows


def _items_in(
    factory: sessionmaker[Session], address: str, role: SpecialFolder | None = None
) -> list[str]:
    """``folder: class 'subject'`` for every item in ``address``'s mailbox (``role``'s folder only,
    when given)."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=address)))
        assert mailbox is not None
        return [
            f"{item.folder.special_role}: {item.message_class} {item.subject!r}"
            for item in session.scalars(select(Item).where(Item.mailbox_id == mailbox.id))
            if role is None or item.folder.special_role == role.value
        ]


def _sent_items(factory: sessionmaker[Session]) -> dict[str, list[str]]:
    """Whose Sent Items hold what (the mailboxes with nothing there left out)."""
    held = {address: _items_in(factory, address, SpecialFolder.SENT) for address in EVERYONE}
    return {address: items for address, items in held.items() if items}


def _class_of(factory: sessionmaker[Session], item_id: str) -> str:
    """The message class the store filed the item of ``item_id`` as."""
    decoded = decode_item_id(item_id)
    assert decoded is not None
    with session_scope(factory) as session:
        item = session.scalar(
            select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1])
        )
        assert item is not None
        return item.message_class


def _receive(world: World, address: str, raw: bytes, expected_class: str) -> str:
    """Deliver ``raw`` to ``address``'s Inbox as inbound mail; returns its ItemId."""
    with session_scope(world.factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=address)))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        assert item.message_class == expected_class, "the fixture is not the kind of message meant"
        return encode_item_id(mailbox.id, item.mid)


# --------------------------------------------------------------------------- #
# A received meeting message is not re-sendable under its sender's From
# --------------------------------------------------------------------------- #

#: A meeting message by kind: (method, PARTSTAT, the class the Inbox files it as).
RECEIVED = {
    "request": ("REQUEST", None, "IPM.Schedule.Meeting.Request"),
    "cancellation": ("CANCEL", None, "IPM.Schedule.Meeting.Canceled"),
    "reply": ("REPLY", "ACCEPTED", "IPM.Schedule.Meeting.Resp.Pos"),
}


@pytest.mark.parametrize("path", TWO_PATHS)
@pytest.mark.parametrize("kind", RECEIVED)
async def test_xews_3_a_received_meeting_message_is_not_sent_again_as_its_sender(
    world: World, kind: str, path: str
) -> None:
    """The victim's meeting message sits in Mallory's Inbox, with a local and a remote recipient on
    it. SendItem / UpdateItem of it relayed the stored bytes verbatim -- From the victim -- because
    the gate was skipped for the class; now it is ErrorSendAsDenied, as for a received note."""
    method, partstat, expected_class = RECEIVED[kind]
    raw = _imip(
        method,
        from_header=f"Victim <{VICTIM}>",
        organizer=VICTIM,
        to=OUTSIDER,
        cc=COLLEAGUE,
        attendee=MALLORY,
        partstat=partstat,
    )
    item_id = _receive(world, MALLORY, raw, expected_class)

    assert await _send(world.client(MALLORY), path, item_id) == "ErrorSendAsDenied"

    assert _queued(world.factory) == []  # nothing to relay
    assert _items_in(world.factory, VICTIM) == []  # nothing in the victim's mailbox
    assert _items_in(world.factory, COLLEAGUE) == []  # nothing delivered locally
    assert _sent_items(world.factory) == {}  # and no Sent copy anywhere


# --------------------------------------------------------------------------- #
# What stays: replies, counter-proposals, delegates, impersonation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("path", TWO_PATHS)
@pytest.mark.parametrize(
    ("method", "partstat", "expected_class"),
    [
        ("REPLY", "ACCEPTED", "IPM.Schedule.Meeting.Resp.Pos"),
        ("COUNTER", "TENTATIVE", "IPM.Schedule.Meeting.Resp.Tent"),
    ],
)
async def test_an_attendees_reply_or_counter_proposal_is_relayed_unchanged(
    world: World, path: str, method: str, partstat: str, expected_class: str
) -> None:
    """The attendee's answer names ANOTHER person as ORGANIZER; its From is the caller's. The gate
    looks at the From, so the stored bytes go out untouched, but for the time they are sent, and the
    copy is the caller's own."""
    mime = _imip(
        method,
        from_header=f"Mallory <{MALLORY}>",
        organizer=OUTSIDER,
        attendee=MALLORY,
        partstat=partstat,
    )
    client = world.client(MALLORY)
    saved, item_id = await _save_draft(client, mime)
    assert saved == "NoError" and item_id is not None
    assert _class_of(world.factory, item_id) == expected_class

    assert await _send(client, path, item_id) == "NoError"

    (row,) = _queued(world.factory)
    assert row.blob == sent_now(mime, row.blob)
    assert row.envelope_from == MALLORY
    assert row.envelope_to == [OUTSIDER]
    wanted_copy = path.endswith(("+copy", "SendAndSaveCopy"))
    assert list(_sent_items(world.factory)) == ([MALLORY] if wanted_copy else [])


def _owners_meeting(*, extra_headers: str = "") -> bytes:
    return _imip(
        "REQUEST",
        from_header=f"Boss <{BOSS}>",
        organizer=BOSS,
        extra_headers=extra_headers,
    )


@pytest.mark.parametrize("path", SEND_PATHS)
async def test_a_delegate_with_a_send_on_behalf_grant_sends_the_owners_meeting(
    world: World, path: str
) -> None:
    """The assistant holds the boss's meeting REQUEST as a draft. It goes out From the boss with
    ``Sender:`` the assistant added (the shape a note gets, [MS-OXWSDLGM]); the calendar part is
    as stored; bounces return to the assistant; a copy, when asked for, is the OWNER's."""
    mime = _owners_meeting()
    client = world.client(ASST)
    saved, item_id = await _save_draft(client, mime)
    assert saved == "NoError" and item_id is not None
    assert _class_of(world.factory, item_id) == "IPM.Schedule.Meeting.Request"

    assert await _send(client, path, item_id) == "NoError"

    (row,) = _queued(world.factory)
    assert (row.sent_from, row.sender) == (BOSS, ASST)
    assert row.envelope_from == ASST
    assert row.envelope_to == [OUTSIDER]
    sent = message_from_bytes(row.blob, policy=default_policy)
    stored = message_from_bytes(mime, policy=default_policy)
    assert sent.get_content_type() == "text/calendar" and sent.get_param("method") == "REQUEST"
    assert sent.get_content() == stored.get_content()
    assert sent["Message-ID"] == stored["Message-ID"] and sent["To"] == stored["To"]
    wanted_copy = path.endswith(("+copy", "SendAndSaveCopy"))
    if wanted_copy:
        assert list(_sent_items(world.factory)) == [BOSS]  # the owner's, not the assistant's
        assert _items_in(world.factory, ASST) == []
    else:
        assert _sent_items(world.factory) == {}


async def test_a_delegates_meeting_that_already_names_the_delegate_is_relayed_unchanged(
    world: World,
) -> None:
    """From the boss with ``Sender:`` the assistant is what the gate would write: nothing to change,
    so not one byte is (the Date is the time it is sent, as for every draft)."""
    mime = _owners_meeting(extra_headers=f"\r\nSender: {ASST}")
    client = world.client(ASST)
    saved, item_id = await _save_draft(client, mime)
    assert saved == "NoError" and item_id is not None

    assert await _send(client, "SendItem", item_id) == "NoError"

    (row,) = _queued(world.factory)
    assert row.blob == sent_now(mime, row.blob)
    assert (row.sent_from, row.sender) == (BOSS, ASST)


@pytest.mark.parametrize("path", TWO_PATHS)
async def test_a_delegate_without_the_send_on_behalf_grant_cannot_send_the_owners_meeting(
    world: World, path: str
) -> None:
    client = world.client(CAROL)
    saved, item_id = await _save_draft(client, _owners_meeting())
    assert saved == "NoError" and item_id is not None

    assert await _send(client, path, item_id) == "ErrorSendAsDenied"

    assert _queued(world.factory) == []
    assert _items_in(world.factory, BOSS) == []
    assert _sent_items(world.factory) == {}


@pytest.mark.parametrize("path", TWO_PATHS)
async def test_an_impersonating_account_sends_the_owners_meeting_as_the_owner(
    world: World, path: str
) -> None:
    """Under ExchangeImpersonation the request is the boss's own: the draft lives in the boss's
    mailbox, goes out as stored, and its copy is the boss's."""
    mime = _owners_meeting()
    client = world.client(PROXY)
    saved, item_id = await _save_draft(client, mime, impersonate=BOSS)
    assert saved == "NoError" and item_id is not None

    assert await _send(client, path, item_id, impersonate=BOSS) == "NoError"

    (row,) = _queued(world.factory)
    assert row.blob == sent_now(mime, row.blob)
    assert row.envelope_from == BOSS
    wanted_copy = path.endswith(("+copy", "SendAndSaveCopy"))
    assert list(_sent_items(world.factory)) == ([BOSS] if wanted_copy else [])
    assert _items_in(world.factory, PROXY) == []


# --------------------------------------------------------------------------- #
# Parity: a meeting draft gets the answer a note draft gets
# --------------------------------------------------------------------------- #


#: A From the gate cannot vouch for (junk after the ``>`` of a long header, which the linear reader
#: flags) and so replaces with the caller's own -- while ``content.mime`` reads the victim's address
#: from it, which is what files the draft as the victim's meeting and what a lookup by that reading
#: would take for the Sent copy's owner.
UNREADABLE_FROM = f'"{"a" * 520}" <{VICTIM}>junk'


@dataclass(frozen=True, slots=True)
class FromCase:
    """A caller puts ``from_header`` on a draft; ``organizer`` is the meeting's ORGANIZER (the
    From's own address, so the draft is filed as a meeting at all). ``code`` is the answer;
    ``sent_as`` is the (From, Sender) that go out and ``copy_in`` whose Sent Items hold the copy."""

    caller: str
    from_header: str | None
    organizer: str | None
    code: str
    sent_as: tuple[str, str | None] | None = None
    copy_in: str | None = None
    impersonate: str | None = None


FROM_CASES = {
    "own address": FromCase(
        MALLORY, f"Mallory <{MALLORY}>", MALLORY, "NoError", (MALLORY, None), MALLORY
    ),
    "own alias": FromCase(MALLORY, ALIAS, ALIAS, "NoError", (ALIAS, None), MALLORY),
    "no From": FromCase(MALLORY, None, None, "NoError", (MALLORY, None), MALLORY),
    "on behalf of an owner who granted it": FromCase(
        ASST, BOSS, BOSS, "NoError", (BOSS, ASST), BOSS
    ),
    "an owner whose grant does not allow it": FromCase(CAROL, BOSS, BOSS, "ErrorSendAsDenied"),
    "another account's address": FromCase(MALLORY, VICTIM, VICTIM, "ErrorSendAsDenied"),
    "several mailboxes": FromCase(MALLORY, f"{MALLORY}, {VICTIM}", MALLORY, "ErrorSendAsDenied"),
    "a From the gate cannot read": FromCase(
        MALLORY, UNREADABLE_FROM, VICTIM, "NoError", (MALLORY, None), MALLORY
    ),
    "impersonating the owner, whatever it says": FromCase(
        PROXY, VICTIM, VICTIM, "NoError", (BOSS, None), BOSS, impersonate=BOSS
    ),
}


@pytest.mark.parametrize("kind", ["note", "meeting"])
@pytest.mark.parametrize("case", FROM_CASES)
async def test_the_gate_treats_a_meeting_draft_as_it_treats_a_note(
    world: World, case: str, kind: str
) -> None:
    """The same From on a note and on a meeting REQUEST: the same answer, the same From and Sender
    on the wire, the copy in the same mailbox. (SendItem with a copy; the other paths share it.)"""
    want = FROM_CASES[case]
    mime = (
        _note(want.from_header)
        if kind == "note"
        else _imip("REQUEST", from_header=want.from_header, organizer=want.organizer)
    )
    client = world.client(want.caller)
    saved, item_id = await _save_draft(client, mime, impersonate=want.impersonate)
    assert saved == "NoError" and item_id is not None
    assert _class_of(world.factory, item_id) == (
        "IPM.Note" if kind == "note" else "IPM.Schedule.Meeting.Request"
    )

    answer = await _send(client, "SendItem+copy", item_id, impersonate=want.impersonate)

    assert answer == want.code
    queued = _queued(world.factory)
    if want.sent_as is None:
        assert queued == []
        assert _sent_items(world.factory) == {}
        assert _items_in(world.factory, VICTIM) == []
        return
    (row,) = queued
    assert (row.sent_from, row.sender) == want.sent_as
    assert list(_sent_items(world.factory)) == [want.copy_in]


# --------------------------------------------------------------------------- #
# The Sent copy's mailbox comes from the gate's answer
# --------------------------------------------------------------------------- #


def _context(session: Session, caller: str, *, impersonate: str | None = None) -> EwsContext:
    user = session.scalar(select(User).where(User.primary_address == caller))
    assert user is not None and user.mailbox is not None
    header = RequestHeader(impersonated_address=impersonate)
    access = build_access_context(session, user, user.mailbox, header)
    return EwsContext(
        session=session,
        user=user,
        mailbox=access.effective_mailbox,
        access=access,
        request=Element("request"),
        header=RequestHeader(),
    )


#: (caller, impersonated mailbox, the From on the message) -> whose Sent Items hold the copy.
COPY_CASES = {
    "own address": (MALLORY, None, f"Mallory <{MALLORY}>", MALLORY),
    "own alias": (MALLORY, None, ALIAS, MALLORY),
    "no From": (MALLORY, None, None, MALLORY),
    "an owner who granted send-on-behalf": (ASST, None, BOSS, BOSS),
    "the owner under another spelling": (ASST, None, BOSS.upper(), BOSS),
    "another account without a grant": (MALLORY, None, VICTIM, MALLORY),
    "an owner whose grant does not allow it": (CAROL, None, BOSS, CAROL),
    "several, the other account first": (MALLORY, None, f"{VICTIM}, {MALLORY}", MALLORY),
    "one the gate cannot read, which content.mime reads as another account's": (
        MALLORY,
        None,
        UNREADABLE_FROM,
        MALLORY,
    ),
    "a mailbox the caller impersonates": (PROXY, BOSS, VICTIM, BOSS),
}


@pytest.mark.parametrize("case", COPY_CASES)
def test_xews_2_the_sent_copy_goes_where_the_gate_says_the_message_is_sent_from(
    seeded: sessionmaker[Session], case: str
) -> None:
    """``sent_copy_mailbox`` used to file the copy in whatever local mailbox the From header
    named. Now a From the gate refuses (a stranger's, an owner who did not grant send-on-behalf,
    several) files in the acting mailbox, and one it allows files in the mailbox it allows."""
    caller, impersonate, from_header, expected = COPY_CASES[case]
    raw = _note(from_header)
    with session_scope(seeded) as session:
        ctx = _context(session, caller, impersonate=impersonate)
        assert sent_copy_mailbox(ctx, raw).owner.primary_address == expected


# --------------------------------------------------------------------------- #
# outgoing.prepare_send: the gate on a relayed meeting, finalize not
# --------------------------------------------------------------------------- #


class _Hooks:
    """An identity gate and a ``finalize`` that record their calls and stamp what they return."""

    def __init__(self) -> None:
        self.gated: list[bytes] = []
        self.finalized: list[bytes] = []

    def gate(self, raw: bytes) -> bytes:
        self.gated.append(raw)
        return raw + b"X-Gated: 1\r\n"

    def finalize(self, raw: bytes) -> bytes:
        self.finalized.append(raw)
        return raw + b"X-Finalized: 1\r\n"


def _prepare(
    factory: sessionmaker[Session],
    raw: bytes,
    gate: Callable[[bytes], bytes],
    *,
    relay_meetings: bool,
    finalize: Callable[[bytes], bytes] | None = None,
) -> outgoing.PreparedSend:
    """Store ``raw`` as Mallory's draft (filed as its content says: a note or a meeting) and run
    ``outgoing.prepare_send`` on it, as the EWS (``relay_meetings``) or the web front-end would."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=MALLORY)))
        assert mailbox is not None
        drafts = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
        assert drafts is not None
        item = deliver(session, mailbox, raw, folder=drafts)
        return outgoing.prepare_send(
            mailbox,
            item,
            header_limits=DEFAULT_LIMITS,
            identity_gate=gate,
            relay_meetings=relay_meetings,
            header_only=not relay_meetings,
            finalize=finalize,
        )


def test_prepare_send_puts_a_relayed_meetings_bytes_through_the_gate(
    seeded: sessionmaker[Session],
) -> None:
    mime = _imip("REQUEST", from_header=f"Mallory <{MALLORY}>", organizer=MALLORY)
    hooks = _Hooks()

    prepared = _prepare(seeded, mime, hooks.gate, relay_meetings=True, finalize=hooks.finalize)

    assert hooks.gated == [mime]  # the gate saw the stored bytes ...
    assert hooks.finalized == []  # ... and finalize, a note's step, never a meeting's
    assert prepared.meeting is True
    assert prepared.take_raw() == mime + b"X-Gated: 1\r\n"  # what the gate returned is what goes


def test_prepare_send_puts_a_note_through_the_gate_and_then_finalize(
    seeded: sessionmaker[Session],
) -> None:
    note = _note(f"Mallory <{MALLORY}>")
    hooks = _Hooks()

    prepared = _prepare(seeded, note, hooks.gate, relay_meetings=False, finalize=hooks.finalize)

    assert hooks.gated == [note]
    assert hooks.finalized == [note + b"X-Gated: 1\r\n"]  # finalize gets the gate's output
    assert prepared.meeting is False
    assert prepared.take_raw() == note + b"X-Gated: 1\r\n" + b"X-Finalized: 1\r\n"


def test_prepare_send_refuses_a_meeting_the_gate_refuses(seeded: sessionmaker[Session]) -> None:
    def refuse(raw: bytes) -> bytes:
        raise outgoing.SendRefused("send_as_denied")

    mime = _imip("REQUEST", from_header=f"Victim <{VICTIM}>", organizer=VICTIM)
    with pytest.raises(outgoing.SendRefused) as refused:
        _prepare(seeded, mime, refuse, relay_meetings=True)
    assert refused.value.reason == "send_as_denied"


def test_a_front_end_that_relays_no_meetings_never_gives_the_gate_one(
    seeded: sessionmaker[Session],
) -> None:
    """The web's Send (``relay_meetings=False``) finds a stored meeting not sendable before any
    gate runs, so the web's rewriting gate never has a meeting's bytes to touch."""
    mime = _imip("REQUEST", from_header=f"Mallory <{MALLORY}>", organizer=MALLORY)
    hooks = _Hooks()

    with pytest.raises(outgoing.SendRefused) as refused:
        _prepare(seeded, mime, hooks.gate, relay_meetings=False, finalize=hooks.finalize)

    assert refused.value.reason == "not_sendable"
    assert hooks.gated == [] and hooks.finalized == []
