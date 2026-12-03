"""EWS UpdateItem with SendOnlyToChanged / SendToChangedAndSaveCopy mails only the
attendees the update ADDED or REMOVED -- when the guest list is all that changed.

[MS-OXWSMTGS] §2.2.5.3 CalendarItemUpdateOperationType:

* SendOnlyToAll: "the meeting update is sent to all attendees";
* SendToAllAndSaveCopy: "... and a copy of the updated meeting request is saved in the Sent Items
  folder";
* SendOnlyToChanged: "the meeting update is sent only to attendees that were added and/or deleted
  because of the update";
* SendToChangedAndSaveCopy: "the meeting update is sent to all attendees that were added and/or
  deleted as a result of the update, and a copy of the updated meeting request is saved in the
  Sent Items folder".

The rule these tests pin. A "changed" value limits the send to the attendees added (REQUEST) or
removed (CANCEL) only for an update of the GUEST LIST: the attendees who stay get nothing and keep
their answers. When the MEETING itself changes (time, title, place, notes, recurrence, one
occurrence) the update is for everyone and is sent exactly as send-to-all -- everyone the REQUEST,
the removed a CANCEL, answers restarted if it moved. Reason: which value macOS sends for a
reschedule is unproven, and leaving the attendees who stay on the old time is silent data loss
where mailing them is only noise. An update that changes neither mails nobody and leaves SEQUENCE
alone. The Sent Items copy follows the value (SendToAllAndSaveCopy and SendToChangedAndSaveCopy
file one; the two "Only" values do not).

Local mailboxes (bob, carol, dave) take the mail in their Inbox; ``remote.example`` addresses take
it through the outbound relay queue.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from email import message_from_bytes
from email.policy import default as default_policy
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import decode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.meetings import apply_attendee_response, calendar_prop
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@example.com"
DAVE = "dave@example.com"
SAM = "sam@remote.example"
PAT = "pat@remote.example"
START, END = "2026-07-20T16:00:00Z", "2026-07-20T17:00:00Z"
MOVED_START, MOVED_END = "2026-07-21T16:00:00Z", "2026-07-21T17:00:00Z"
REQUEST_CLASS = "IPM.Schedule.Meeting.Request"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'changed.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        for address, name in (
            (ALICE, "Alice Example"),
            (BOB, "Bob Example"),
            (CAROL, "Carol Example"),
            (DAVE, "Dave Example"),
        ):
            create_user(session, address, "pw", display_name=name)
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _calendar_part(blob: bytes) -> tuple[str, str]:
    """The ``(method, iCalendar text)`` of a MIME blob's text/calendar part."""
    message = message_from_bytes(blob, policy=default_policy)
    part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
    method = part.get_param("method")
    assert isinstance(method, str)
    return method, part.get_content()


def _db_item(session: Session, item_id: str) -> Item:
    decoded = decode_item_id(item_id)
    assert decoded is not None
    item = session.scalar(select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1]))
    assert item is not None
    return item


def _caller(client: TestClient, address: str = ALICE) -> EwsClient:
    return EwsClient(client, username=address, password="pw")


def _attendees_xml(tag: str, *addresses: str) -> str:
    boxes = "".join(
        f"<t:Attendee><t:Mailbox><t:EmailAddress>{a}</t:EmailAddress></t:Mailbox></t:Attendee>"
        for a in addresses
    )
    return f"<t:{tag}>{boxes}</t:{tag}>"


def _item_id(message: Element) -> str:
    node = message.find(f"{{{NS_M}}}Items/{{{NS_T}}}CalendarItem/{{{NS_T}}}ItemId")
    assert node is not None
    opaque = node.get("Id")
    assert opaque
    return opaque


async def _meeting(client: TestClient, *required: str, send: str = "SendOnlyToAll") -> str:
    """Alice organizes a meeting with ``required``; return its ItemId. The initial invitations go
    out without a Sent Items copy (SendOnlyToAll), so the Sent folder starts empty."""
    (created,) = await _caller(client).create_calendar_meeting(
        "Planning", START, END, required=list(required), send_meeting_invitations=send
    )
    assert created.get("ResponseClass") == "Success"
    return _item_id(created)


async def _update(
    client: TestClient,
    item_id: str,
    send: str | None,
    *required: str,
    scalars: dict[str, str] | None = None,
) -> Element:
    """UpdateItem the meeting: set the required attendees (when given) and any scalar fields."""
    (message,) = await _caller(client).update_item(
        item_id,
        scalars or {},
        send_meeting_invitations_or_cancellations=send,
        set_xml={"calendar:RequiredAttendees": _attendees_xml("RequiredAttendees", *required)}
        if required
        else None,
    )
    assert message.get("ResponseClass") == "Success"
    return message


@dataclass(frozen=True)
class _Filed:
    """One message filed in a folder: its message class and its stored MIME."""

    message_class: str
    blob: bytes


def _mail_in(factory: sessionmaker[Session], address: str, *roles: SpecialFolder) -> list[_Filed]:
    """What is filed in ``address``'s folders ``roles``, oldest first."""
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        folders = [folder_by_role(session, mailbox.id, role) for role in roles]
        assert all(folder is not None for folder in folders)
        rows = session.scalars(
            select(Item)
            .where(Item.folder_id.in_([f.id for f in folders if f is not None]))
            .order_by(Item.id)
        )
        return [_Filed(row.message_class, bytes(row.mime_blob or b"")) for row in rows]


def _inbox(factory: sessionmaker[Session], address: str) -> list[tuple[str, str]]:
    """The ``(method, iCalendar)`` of every iMIP message delivered to a local mailbox, oldest
    first: those in its Inbox and the requests the server retired to Deleted Items when a newer
    version of the meeting arrived."""
    return [
        _calendar_part(row.blob)
        for row in _mail_in(factory, address, SpecialFolder.INBOX, SpecialFolder.DELETED)
        if row.blob and row.message_class.startswith("IPM.Schedule.Meeting")
    ]


def _methods(factory: sessionmaker[Session], address: str) -> list[str]:
    return [method for method, _ical in _inbox(factory, address)]


def _relayed(factory: sessionmaker[Session]) -> list[tuple[str, list[str], str]]:
    """Every message queued for the outside world: ``(method, envelope recipients, iCalendar)``."""
    with session_scope(factory) as session:
        rows = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)).all()
        out: list[tuple[str, list[str], str]] = []
        for r in rows:
            method, ical = _calendar_part(bytes(r.mime_blob))
            out.append((method, json.loads(r.envelope_to), ical))
        return out


def _sent_requests(factory: sessionmaker[Session]) -> int:
    return sum(
        1
        for row in _mail_in(factory, ALICE, SpecialFolder.SENT)
        if row.message_class == REQUEST_CLASS
    )


def _attendee_lines(ical: str) -> list[str]:
    unfolded = ical.replace("\r\n ", "").replace("\n ", "")
    return sorted(
        line.rsplit("mailto:", 1)[1].strip()
        for line in unfolded.splitlines()
        if line.startswith("ATTENDEE")
    )


def _sequence(ical: str) -> int:
    return int(next(ln for ln in ical.splitlines() if ln.startswith("SEQUENCE:")).split(":")[1])


def _stored_sequence(factory: sessionmaker[Session], item_id: str) -> str | None:
    with session_scope(factory) as session:
        return calendar_prop(_db_item(session, item_id), "Sequence") or "0"  # absent until bumped


def _answers(factory: sessionmaker[Session], item_id: str) -> dict[str | None, int | None]:
    """Attendee address -> the answer the organizer's copy holds (3 accepted, 5 asked again)."""
    with session_scope(factory) as session:
        return {r.email_address: r.attendee_status for r in _db_item(session, item_id).recipients}


def _accept(factory: sessionmaker[Session], item_id: str, attendee: str) -> None:
    """``attendee`` accepts the meeting (an iMIP REPLY reaches the organizer)."""
    with session_scope(factory) as session:
        meeting = _db_item(session, item_id)
        mailbox = session.scalar(select(Mailbox).where(Mailbox.id == meeting.mailbox_id))
        assert mailbox is not None
        apply_attendee_response(
            session,
            mailbox,
            uid=calendar_prop(meeting, "UID") or "",
            attendee=attendee,
            partstat="ACCEPTED",
            sender=attendee,
        )


# --------------------------------------------------------------------------- #
# Attendees ADDED
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("send", ["SendOnlyToChanged", "SendToChangedAndSaveCopy"])
async def test_adding_one_invitee_sends_the_request_to_only_that_invitee(
    ews: Fixture, send: str
) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB, SAM)
    assert _methods(factory, BOB) == ["REQUEST"] and len(_relayed(factory)) == 1

    await _update(client, item_id, send, BOB, SAM, CAROL)

    # The added invitee (local) gets the REQUEST and it names the whole guest list ...
    carol = _inbox(factory, CAROL)
    assert [method for method, _ in carol] == ["REQUEST"]
    assert _attendee_lines(carol[0][1]) == sorted([BOB, SAM, CAROL])
    assert _sequence(carol[0][1]) == 1
    # ... and nobody else is mailed: not the local attendee, not the remote one.
    assert _methods(factory, BOB) == ["REQUEST"]
    assert len(_relayed(factory)) == 1


@pytest.mark.parametrize("send", ["SendOnlyToChanged", "SendToChangedAndSaveCopy"])
async def test_a_remote_invitee_added_is_the_only_one_relayed_to(ews: Fixture, send: str) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB, SAM)

    await _update(client, item_id, send, BOB, SAM, PAT)

    *_, (method, to, ical) = _relayed(factory)
    assert (method, to) == ("REQUEST", [PAT])
    assert _attendee_lines(ical) == sorted([BOB, SAM, PAT])
    assert len(_relayed(factory)) == 2 and _methods(factory, BOB) == ["REQUEST"]


async def test_the_request_to_the_added_invitee_is_addressed_to_them_alone(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB)

    await _update(client, item_id, "SendOnlyToChanged", BOB, CAROL)

    carol_request = next(
        r for r in _mail_in(factory, CAROL, SpecialFolder.INBOX) if r.message_class == REQUEST_CLASS
    )
    assert message_from_bytes(carol_request.blob)["To"] == CAROL


async def test_the_added_invitee_starts_unanswered_and_the_ones_who_stay_keep_their_answer(
    ews: Fixture,
) -> None:
    # Only the guest list changed: Bob is not asked again, so his answer stands.
    factory, client = ews
    item_id = await _meeting(client, BOB, SAM)
    _accept(factory, item_id, BOB)

    await _update(client, item_id, "SendOnlyToChanged", BOB, SAM, CAROL)

    assert _answers(factory, item_id) == {BOB: 3, SAM: None, CAROL: None}  # Accepted, -, -


async def test_a_reschedule_that_also_adds_an_invitee_asks_everyone_again(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB, SAM)
    _accept(factory, item_id, BOB)

    await _update(
        client,
        item_id,
        "SendOnlyToChanged",
        BOB,
        SAM,
        CAROL,
        scalars={"calendar:Start": MOVED_START, "calendar:End": MOVED_END},
    )

    # Their answers were to the old time: 5 is NoResponseReceived, the new invitee has none yet.
    assert _answers(factory, item_id) == {BOB: 5, SAM: 5, CAROL: None}


# --------------------------------------------------------------------------- #
# Attendees REMOVED
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("send", ["SendOnlyToChanged", "SendToChangedAndSaveCopy"])
async def test_removing_one_invitee_cancels_only_theirs(ews: Fixture, send: str) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB, CAROL, SAM)

    await _update(client, item_id, send, BOB, SAM)

    assert _inbox(factory, CAROL)[-1][0] == "CANCEL"
    assert _attendee_lines(_inbox(factory, CAROL)[-1][1]) == [CAROL]  # the rest not leaked
    assert _methods(factory, BOB) == ["REQUEST"]  # the attendees who stay are left alone
    assert len(_relayed(factory)) == 1  # Sam: only the original


async def test_removing_a_remote_invitee_relays_the_cancel_to_them_alone(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB, SAM, PAT)

    await _update(client, item_id, "SendToChangedAndSaveCopy", BOB, SAM)

    *_, (method, to, ical) = _relayed(factory)
    assert (method, to) == ("CANCEL", [PAT])
    assert "STATUS:CANCELLED" in ical and _attendee_lines(ical) == [PAT]
    assert len(_relayed(factory)) == 2 and _methods(factory, BOB) == ["REQUEST"]


async def test_adding_and_removing_in_one_update_tells_each_their_own_news(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB, CAROL, SAM)

    await _update(client, item_id, "SendOnlyToChanged", BOB, SAM, DAVE)

    assert [m for m, _ in _inbox(factory, DAVE)] == ["REQUEST"]  # added
    assert _inbox(factory, CAROL)[-1][0] == "CANCEL"  # removed
    assert _methods(factory, BOB) == ["REQUEST"]  # stays
    assert len(_relayed(factory)) == 1  # stays


async def test_the_organizer_listed_or_unlisted_is_not_a_change(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB)

    # Adding the organizer's own address to the guest list adds nobody the others must hear about.
    await _update(client, item_id, "SendOnlyToChanged", BOB, ALICE)

    assert _methods(factory, BOB) == ["REQUEST"]
    assert _methods(factory, ALICE) == []
    assert _stored_sequence(factory, item_id) == "0"


# --------------------------------------------------------------------------- #
# The meeting itself changed: a "changed" value is then a send to everyone
# --------------------------------------------------------------------------- #

#: What a client edits on the meeting itself, and what the invitation then says of it.
MEETING_EDITS = {
    "reschedule": ({"calendar:Start": MOVED_START, "calendar:End": MOVED_END}, "DTSTART:20260721"),
    "rename": ({"item:Subject": "Planning (renamed)"}, "SUMMARY:Planning (renamed)"),
    "relocate": ({"calendar:Location": "Cafe"}, "LOCATION:Cafe"),
    "notes": ({"item:Body": "New agenda"}, "DESCRIPTION:New agenda"),
}


@pytest.mark.parametrize("edit", MEETING_EDITS)
@pytest.mark.parametrize("send", ["SendOnlyToChanged", "SendToChangedAndSaveCopy"])
async def test_a_change_to_the_meeting_itself_is_sent_to_everyone(
    ews: Fixture, send: str, edit: str
) -> None:
    # Nobody was added or removed, yet every attendee is affected by the new time, title, place
    # or notes: the update is sent exactly as a send-to-all.
    factory, client = ews
    item_id = await _meeting(client, BOB, SAM)
    scalars, shown = MEETING_EDITS[edit]

    await _update(client, item_id, send, scalars=scalars)

    assert _methods(factory, BOB) == ["REQUEST", "REQUEST"]
    bob_update = _inbox(factory, BOB)[-1][1]
    assert shown in bob_update and _sequence(bob_update) == 1
    ((_, sam_to, sam_ical),) = _relayed(factory)[1:]
    assert sam_to == [SAM] and shown in sam_ical
    assert _attendee_lines(bob_update) == sorted([BOB, SAM])
    assert _sent_requests(factory) == (1 if send == "SendToChangedAndSaveCopy" else 0)
    assert _stored_sequence(factory, item_id) == "1"


async def test_a_reschedule_under_a_changed_value_asks_everyone_again(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB, SAM)
    _accept(factory, item_id, BOB)

    await _update(
        client,
        item_id,
        "SendToChangedAndSaveCopy",
        scalars={"calendar:Start": MOVED_START, "calendar:End": MOVED_END},
    )

    assert _answers(factory, item_id) == {BOB: 5, SAM: 5}  # as after a send-to-all reschedule


@pytest.mark.parametrize("send", ["SendOnlyToChanged", "SendToChangedAndSaveCopy"])
async def test_an_edit_the_attendees_cannot_see_mails_nobody(ews: Fixture, send: str) -> None:
    # Neither the guest list nor anything an attendee sees (a free/busy flag here) changed:
    # nothing is sent, SEQUENCE stays, and the update itself still applies.
    factory, client = ews
    item_id = await _meeting(client, BOB, SAM)

    await _update(client, item_id, send, scalars={"calendar:LegacyFreeBusyStatus": "Free"})

    assert _methods(factory, BOB) == ["REQUEST"] and len(_relayed(factory)) == 1
    assert _sent_requests(factory) == 0
    assert _stored_sequence(factory, item_id) == "0"
    shown = (await _caller(client).get_item(item_id))[0]
    assert shown.findtext(f".//{{{NS_T}}}LegacyFreeBusyStatus") == "Free"


async def test_a_reschedule_that_adds_and_removes_tells_everyone_and_cancels_the_removed(
    ews: Fixture,
) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB, CAROL, SAM)

    await _update(
        client,
        item_id,
        "SendOnlyToChanged",
        BOB,
        SAM,
        DAVE,
        scalars={"calendar:Start": MOVED_START, "calendar:End": MOVED_END},
    )

    for stays in (BOB, DAVE):  # the stayer and the added invitee both get the new time
        assert _inbox(factory, stays)[-1][0] == "REQUEST"
        assert "DTSTART:20260721T160000Z" in _inbox(factory, stays)[-1][1]
    assert _methods(factory, BOB) == ["REQUEST", "REQUEST"]
    assert _methods(factory, DAVE) == ["REQUEST"]
    assert [(m, to) for m, to, _i in _relayed(factory)] == [("REQUEST", [SAM]), ("REQUEST", [SAM])]
    cancel = _inbox(factory, CAROL)[-1]
    assert cancel[0] == "CANCEL" and _attendee_lines(cancel[1]) == [CAROL]  # just theirs


async def test_moving_an_attendee_between_the_lists_adds_and_removes_nobody(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB, SAM)

    (message,) = await _caller(client).update_item(
        item_id,
        {},
        send_meeting_invitations_or_cancellations="SendOnlyToChanged",
        set_xml={
            "calendar:RequiredAttendees": _attendees_xml("RequiredAttendees", SAM),
            "calendar:OptionalAttendees": _attendees_xml("OptionalAttendees", BOB),
        },
    )

    assert message.get("ResponseClass") == "Success"
    assert _methods(factory, BOB) == ["REQUEST"] and len(_relayed(factory)) == 1


# --------------------------------------------------------------------------- #
# SaveCopy versus Only
# --------------------------------------------------------------------------- #


async def test_only_to_changed_files_no_copy_in_sent_items(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB)

    await _update(client, item_id, "SendOnlyToChanged", BOB, CAROL)

    assert _methods(factory, CAROL) == ["REQUEST"]
    assert _sent_requests(factory) == 0


async def test_to_changed_and_save_copy_files_the_request_in_sent_items(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB)

    await _update(client, item_id, "SendToChangedAndSaveCopy", BOB, CAROL)

    assert _methods(factory, CAROL) == ["REQUEST"]
    assert _sent_requests(factory) == 1
    (copy,) = (
        r for r in _mail_in(factory, ALICE, SpecialFolder.SENT) if r.message_class == REQUEST_CLASS
    )
    # The copy is the request the added invitee got: the whole guest list, and a read item.
    assert _attendee_lines(_calendar_part(copy.blob)[1]) == sorted([BOB, CAROL])


async def test_save_copy_without_anybody_added_files_nothing(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB, SAM)

    await _update(client, item_id, "SendToChangedAndSaveCopy", BOB)  # only Sam REMOVED: a CANCEL

    assert _relayed(factory)[-1][0] == "CANCEL"
    assert _sent_requests(factory) == 0  # a copy is of the updated REQUEST, and none was sent


async def test_a_personal_appointment_gaining_invitees_invites_all_of_them(ews: Fixture) -> None:
    # Every invitee of a personal event that becomes a meeting is "added".
    factory, client = ews
    (created,) = await _caller(client).create_calendar_meeting(
        "Lunch", START, END, send_meeting_invitations="SendToNone"
    )
    item_id = _item_id(created)

    await _update(client, item_id, "SendToChangedAndSaveCopy", BOB, SAM)

    assert _methods(factory, BOB) == ["REQUEST"]
    assert [to for _m, to, _i in _relayed(factory)] == [[SAM]]
    assert _sent_requests(factory) == 1


# --------------------------------------------------------------------------- #
# SendToAll
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("send", ["SendOnlyToAll", "SendToAllAndSaveCopy"])
async def test_send_to_all_mails_every_attendee_when_one_is_added(ews: Fixture, send: str) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB, SAM)

    await _update(client, item_id, send, BOB, SAM, CAROL)

    assert _methods(factory, BOB) == ["REQUEST", "REQUEST"]
    assert _methods(factory, CAROL) == ["REQUEST"]
    assert [(m, to) for m, to, _i in _relayed(factory)] == [("REQUEST", [SAM]), ("REQUEST", [SAM])]
    assert _sent_requests(factory) == (1 if send == "SendToAllAndSaveCopy" else 0)


async def test_send_to_all_cancels_the_removed_and_resends_to_the_rest(
    ews: Fixture,
) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB, CAROL)

    await _update(client, item_id, "SendToAllAndSaveCopy", BOB)

    assert _methods(factory, BOB) == ["REQUEST", "REQUEST"]
    assert _inbox(factory, CAROL)[-1][0] == "CANCEL"


async def test_send_to_all_and_save_copy_files_the_request_in_sent_items(ews: Fixture) -> None:
    # R6401: "a copy of the updated meeting request is saved in the Sent Items folder" -- as
    # CreateItem's SendToAllAndSaveCopy does -- and SendOnlyToAll files none.
    factory, client = ews
    item_id = await _meeting(client, BOB)

    await _update(client, item_id, "SendOnlyToAll", scalars={"item:Subject": "One"})
    assert _sent_requests(factory) == 0
    await _update(client, item_id, "SendToAllAndSaveCopy", scalars={"item:Subject": "Two"})

    assert _sent_requests(factory) == 1
    (copy,) = (
        r for r in _mail_in(factory, ALICE, SpecialFolder.SENT) if r.message_class == REQUEST_CLASS
    )
    assert "SUMMARY:Two" in _calendar_part(copy.blob)[1]


async def test_send_to_all_mails_everyone_for_a_time_change_alone(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _meeting(client, BOB, SAM)

    await _update(
        client,
        item_id,
        "SendOnlyToAll",
        scalars={"calendar:Start": MOVED_START, "calendar:End": MOVED_END},
    )

    assert _methods(factory, BOB) == ["REQUEST", "REQUEST"] and len(_relayed(factory)) == 2
    assert _stored_sequence(factory, item_id) == "1"
