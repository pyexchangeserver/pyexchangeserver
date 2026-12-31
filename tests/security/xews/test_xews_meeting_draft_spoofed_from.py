"""A stored MEETING draft is sent with whatever From it carries.

Attacker: ``mallory@example.com``, another signed-in account (credentials for her own mailbox
only). Her ordinary EWS client calls are the whole exploit:

1. ``CreateItem`` ``MessageDisposition="SaveOnly"`` with a raw ``t:MimeContent`` whose From and
   iCalendar ORGANIZER are the victim's address and whose content is ``text/calendar;
   method=REQUEST``. SaveOnly is not a submit, so nothing is checked, and ``delivery.deliver``
   files it as ``IPM.Schedule.Meeting.Request`` (From == ORGANIZER is all it asks).
2. ``SendItem`` of that draft, or ``UpdateItem`` with ``MessageDisposition`` SendOnly /
   SendAndSaveCopy. ``outgoing.prepare_send`` skips the send-identity gate for ``IPM.Schedule*``
   and ``outgoing_mime`` hands back the stored bytes untouched.

Secure behaviour (what an ``IPM.Note`` draft with the same From already gets, see
``test_xews_1_control_a_plain_note_with_a_foreign_from_is_refused``): every EWS send REFUSES a From
the caller does not own -- ``ErrorSendAsDenied``, nothing queued for relay, nothing delivered to a
local recipient, and nothing written into the victim's mailbox (a Sent copy is filed in the From
owner's Sent Items, so a forged From must never get that far). The controls at the bottom pass
today and must keep passing: the genuine organizer's own meeting draft still goes out unchanged.
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from email import message_from_bytes
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import quoteattr

import dkim
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mime_fixtures import sent_now
from pyexchangeserver.__main__ import _dkim_signer
from pyexchangeserver.config import Config
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.smtp.outbound import OutboundRelay
from pyexchangeserver.store import Item, Mailbox, OutboundMessage, create_user, session_scope

MALLORY = "mallory@example.com"  # the attacker
VICTIM = "victim@corp.example"  # a local account on a domain the relay holds a DKIM key for
COLLEAGUE = "colleague@example.com"  # a third local account (a local recipient)
OUTSIDER = "outsider@remote.test"  # an address off this server

#: The four ways EWS sends a stored item (the id doubles as the label in failure messages).
SEND_PATHS = ["SendItem", "SendItem+copy", "UpdateItem SendOnly", "UpdateItem SendAndSaveCopy"]


@dataclass(slots=True)
class World:
    factory: sessionmaker[Session]
    http: TestClient

    def mallory(self) -> EwsClient:
        return EwsClient(self.http, username=MALLORY, password="pw")


@pytest_asyncio.fixture
async def world(factory: sessionmaker[Session]) -> AsyncIterator[World]:
    with session_scope(factory) as session:
        for address in (MALLORY, VICTIM, COLLEAGUE):
            create_user(session, address, "pw", display_name=address.split("@")[0].title())
    http = TestClient(TestServer(build_ews_app(factory)))
    await http.start_server()
    try:
        yield World(factory, http)
    finally:
        await http.close()


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #


def _invitation(from_header: str, organizer: str, to: str, *, stamped: bool = False) -> bytes:
    """An iMIP REQUEST: ``From`` and ORGANIZER as given. ``stamped`` adds the Date and Message-ID a
    real client sends, so ``submit`` has nothing to add and the bytes can be compared exactly."""
    stamps = "Date: Mon, 01 Jun 2026 09:00:00 +0000\r\nMessage-ID: <imip-1@example.com>\r\n"
    return (
        f"From: {from_header}\r\n"
        f"To: {to}\r\n"
        "Subject: Lunch\r\n"
        f"{stamps if stamped else ''}"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/calendar; method=REQUEST; charset=utf-8\r\n"
        "\r\n"
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\n"
        "UID:xews-1-lunch\r\nDTSTAMP:20300101T000000Z\r\nDTSTART:20300601T100000Z\r\n"
        "DTEND:20300601T110000Z\r\nSUMMARY:Lunch\r\n"
        f"ORGANIZER;CN=Organizer:mailto:{organizer}\r\n"
        f"ATTENDEE;RSVP=TRUE:mailto:{to}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()


def _spoofed_invitation(to: str) -> bytes:
    return _invitation(f"Victim <{VICTIM}>", VICTIM, to)


def _plain_note(from_header: str, to: str) -> bytes:
    return (
        f"From: {from_header}\r\nTo: {to}\r\nSubject: Hi\r\n"
        "MIME-Version: 1.0\r\nContent-Type: text/plain\r\n\r\nhello\r\n"
    ).encode()


# --------------------------------------------------------------------------- #
# Requests and observations
# --------------------------------------------------------------------------- #


def _code(message: Element) -> str:
    node = message.find(f"{{{NS_M}}}ResponseCode")
    assert node is not None and node.text is not None
    return node.text


def _item_id(message: Element) -> str:
    items = message.find(f"{{{NS_M}}}Items")
    assert items is not None
    item = next(iter(items), None)
    assert item is not None, "the response carries no item"
    node = item.find(f"{{{NS_T}}}ItemId")
    assert node is not None and node.get("Id")
    return node.get("Id") or ""


async def _save_draft(world: World, mime: bytes) -> tuple[str, str | None]:
    """CreateItem SaveOnly of ``mime``; returns (response code, ItemId when saved)."""
    (created,) = await world.mallory().create_item("SaveOnly", mime=mime)
    code = _code(created)
    return code, (_item_id(created) if code == "NoError" else None)


async def _send(world: World, path: str, item_id: str) -> str:
    """Send the stored item along ``path``; returns the response code."""
    client = world.mallory()
    if path.startswith("SendItem"):
        (sent,) = await client.send_item(item_id, save_to_sent=path.endswith("+copy"))
        return _code(sent)
    disposition = "SendAndSaveCopy" if path.endswith("SendAndSaveCopy") else "SendOnly"
    update = (
        '<t:SetItemField><t:FieldURI FieldURI="message:IsRead"/>'
        "<t:Message><t:IsRead>true</t:IsRead></t:Message></t:SetItemField>"
    )
    response = await client.call(
        '<m:UpdateItem ConflictResolution="AlwaysOverwrite" '
        f"MessageDisposition={quoteattr(disposition)}>"
        f"<m:ItemChanges><t:ItemChange><t:ItemId Id={quoteattr(item_id)}/>"
        f"<t:Updates>{update}</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")
    return _code(message)


def _queued(factory: sessionmaker[Session]) -> list[dict[str, object]]:
    """Every OutboundMessage row: its envelope sender, envelope recipients and From header."""
    with session_scope(factory) as session:
        return [
            {
                "envelope_from": row.envelope_from,
                "envelope_to": json.loads(row.envelope_to),
                "from": str(message_from_bytes(row.mime_blob)["From"]),
                "blob": bytes(row.mime_blob),
            }
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]


def _items_in_mailbox_of(factory: sessionmaker[Session], address: str) -> list[str]:
    """``folder: class 'subject'`` for every item in ``address``'s mailbox, any folder."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=address)))
        assert mailbox is not None
        return [
            f"{item.folder.special_role}: {item.message_class} {item.subject!r}"
            for item in session.scalars(select(Item).where(Item.mailbox_id == mailbox.id))
        ]


def _exploit_report(world: World, answer: str, path: str) -> list[str]:
    """What the attack achieved, one line per consequence (empty when it achieved nothing)."""
    problems: list[str] = []
    if answer != "ErrorSendAsDenied":
        problems.append(
            f"{path} of {MALLORY}'s stored draft with From {VICTIM} answered {answer!r} "
            "(secure: 'ErrorSendAsDenied', as for a plain message)"
        )
    queued = _queued(world.factory)
    if queued:
        problems.append(
            f"{len(queued)} outbound message(s) queued: "
            + "; ".join(
                f"From {row['from']!r} to {row['envelope_to']} "
                f"(envelope sender {row['envelope_from']})"
                for row in queued
            )
            + f" -- mail from {VICTIM} that {VICTIM} never wrote"
        )
    for owner in (VICTIM, COLLEAGUE):
        items = _items_in_mailbox_of(world.factory, owner)
        if items:
            problems.append(f"{MALLORY} caused {len(items)} item(s) in {owner}'s mailbox: {items}")
    return problems


# --------------------------------------------------------------------------- #
# The finding: fails today
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("path", SEND_PATHS)
async def test_xews_1_a_meeting_draft_cannot_be_sent_with_a_foreign_from(
    world: World, path: str
) -> None:
    """Mallory stores a meeting REQUEST "from" the victim and sends it to an address off this
    server. Secure: ErrorSendAsDenied, no OutboundMessage, nothing in the victim's mailbox."""
    saved, item_id = await _save_draft(world, _spoofed_invitation(OUTSIDER))
    if item_id is None:
        # A fix may refuse the forged draft already when it is saved; that is as secure.
        assert saved == "ErrorSendAsDenied", f"saving the draft failed for another reason: {saved}"
        answer = saved
    else:
        answer = await _send(world, path, item_id)
    problems = _exploit_report(world, answer, path)
    assert not problems, "a forged From got through: " + " | ".join(problems)


async def test_xews_1_a_meeting_draft_cannot_be_delivered_to_a_local_user_as_the_victim(
    world: World,
) -> None:
    """The same attack aimed at a LOCAL recipient: ``submit`` delivers straight into the
    colleague's Inbox (no relay, no SPF/DKIM/DMARC) and the forged organizer's request even places
    a tentative appointment on the colleague's calendar. Secure: the send is refused and the
    colleague's mailbox stays empty."""
    saved, item_id = await _save_draft(world, _spoofed_invitation(COLLEAGUE))
    if item_id is None:
        assert saved == "ErrorSendAsDenied", f"saving the draft failed for another reason: {saved}"
        answer = saved
    else:
        answer = await _send(world, "SendItem", item_id)
    problems = _exploit_report(world, answer, "SendItem")
    assert not problems, "a forged From was delivered locally: " + " | ".join(problems)


def _dkim_key() -> tuple[bytes, bytes]:
    """A throwaway (private PEM, DNS TXT record) pair."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return pem, b"v=DKIM1; k=rsa; p=" + base64.b64encode(der)


async def test_xews_1_the_relay_never_vouches_for_the_victims_domain_on_a_forged_message(
    world: World, tmp_path: Path
) -> None:
    """The consequence that makes the gap matter: the relay signs a message with the key of its
    From domain (``make_domain_dkim_signer``), so a forged ``From: victim@corp.example`` leaves
    with a VALID ``d=corp.example`` signature while its envelope sender is Mallory's own address.
    Secure: no message From the victim, signed for the victim's domain, reaches the wire."""
    keys: dict[str, tuple[Path, bytes]] = {}
    for domain in ("example.com", "corp.example"):
        pem, txt = _dkim_key()
        path = tmp_path / f"{domain}.pem"
        path.write_bytes(pem)
        keys[domain] = (path, txt)
    signer = _dkim_signer(
        Config(
            dkim_domain="example.com",
            dkim_selector="s1",
            dkim_key_path=keys["example.com"][0],
            dkim_keys=(("corp.example", "s2", keys["corp.example"][0]),),
        )
    )
    assert signer is not None

    saved, item_id = await _save_draft(world, _spoofed_invitation(OUTSIDER))
    if item_id is not None:
        await _send(world, "SendItem", item_id)
    else:
        assert saved == "ErrorSendAsDenied"

    wire: list[tuple[str, bytes]] = []

    async def record(sender: str, recipients: list[str], mime: bytes) -> None:
        wire.append((sender, mime))

    await OutboundRelay(world.factory, record, dkim_signer=signer).process_once()

    dns = {
        b"s1._domainkey.example.com.": keys["example.com"][1],
        b"s2._domainkey.corp.example.": keys["corp.example"][1],
    }

    def lookup(name: bytes | str, timeout: int = 5) -> bytes | None:
        return dns.get(name if isinstance(name, bytes) else name.encode())

    forged = [
        (sender, mime)
        for sender, mime in wire
        if VICTIM in str(message_from_bytes(mime)["From"])
        and b"d=corp.example" in mime.split(b"\r\n\r\n")[0]
        and dkim.verify(mime, dnsfunc=lookup)
    ]
    assert not forged, (
        f"the relay handed {len(forged)} message(s) From {VICTIM} to the wire with a "
        f"valid DKIM signature for d=corp.example (SMTP envelope sender {forged[0][0]!r}): "
        "DMARC-aligned mail the victim never wrote"
    )


# --------------------------------------------------------------------------- #
# Controls: pass today, and must keep passing after the fix
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("path", SEND_PATHS)
async def test_xews_1_control_a_plain_note_with_a_foreign_from_is_refused(
    world: World, path: str
) -> None:
    """The secure outcome the finding is measured against: an IPM.Note draft with the same forged
    From is refused on every send path, with nothing queued and nothing in the victim's mailbox."""
    saved, item_id = await _save_draft(world, _plain_note(f"Victim <{VICTIM}>", OUTSIDER))
    assert saved == "NoError" and item_id is not None  # saving a draft is allowed
    answer = await _send(world, path, item_id)
    assert answer == "ErrorSendAsDenied"
    assert _queued(world.factory) == []
    assert _items_in_mailbox_of(world.factory, VICTIM) == []


@pytest.mark.parametrize("path", SEND_PATHS)
async def test_xews_1_control_the_genuine_organizers_meeting_draft_is_still_relayed_unchanged(
    world: World, path: str
) -> None:
    """What a fix must keep: Mallory organizing her OWN meeting. The stored invitation (From and
    ORGANIZER are hers) is queued byte-for-byte as stored, but for the time it is sent
    (:func:`mime_fixtures.sent_now`), with the SMTP envelope read from its headers; a Sent copy,
    when asked for, is filed in HER Sent Items; nobody else's mailbox is touched.
    (tests/ews/test_ews_search_att_oof.py pins the same through a stubbed ``submit``.)"""
    mime = _invitation(f"Mallory <{MALLORY}>", MALLORY, OUTSIDER, stamped=True)
    saved, item_id = await _save_draft(world, mime)
    assert saved == "NoError" and item_id is not None
    assert await _send(world, path, item_id) == "NoError"

    (row,) = _queued(world.factory)
    wire = row["blob"]
    assert isinstance(wire, bytes) and wire == sent_now(mime, wire)
    assert row["envelope_from"] == MALLORY
    assert row["envelope_to"] == [OUTSIDER]
    mine = _items_in_mailbox_of(world.factory, MALLORY)
    if path.endswith(("+copy", "SendAndSaveCopy")):
        assert mine == ["sent: IPM.Schedule.Meeting.Request 'Lunch'"]
    else:
        assert mine == []
    assert _items_in_mailbox_of(world.factory, VICTIM) == []
