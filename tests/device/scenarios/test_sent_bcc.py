"""An iPhone send with Bcc keeps the Bcc people on its Sent copy.

``smtp.submission.submit(save_to_sent=True)`` filed the Sent copy from the wire bytes, whose Bcc
header is stripped, so the copy lost its blind recipients: neither the iPhone ([MS-ASEMAIL]
email2:Bcc) nor the Mac ([MS-OXWSCDATA] t:BccRecipients) could show them. The Mac's own sends and
the web's already kept them as recipient rows. The copy now carries one BCC row per Bcc address of
the submitted message; the bytes relayed and filed are what they always were.
"""

from __future__ import annotations

import json

from sqlalchemy import select

from pyexchangeserver.ews.soap import NS_T
from pyexchangeserver.smtp.submission import _prepare_for_transmission
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    RecipientType,
    SpecialFolder,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from scenarios.devices import DEFAULT_ADDRESS, SECOND_ADDRESS, World

REMOTE = "carol@remote.example"
HIDDEN = "dora@remote.example"

_MIME = (
    f"From: {DEFAULT_ADDRESS}\r\n"
    f"To: {REMOTE}, {SECOND_ADDRESS}\r\n"
    f"Bcc: Dora Hidden <{HIDDEN}>\r\n"
    "Subject: with blind\r\n"
    "Date: Mon, 05 Oct 2026 10:00:00 +0000\r\n"
    "Message-ID: <fixed-blind@example.org>\r\n"
    "\r\nbody\r\n"
).encode()


def _rows(
    world: World, address: str, role: SpecialFolder
) -> list[tuple[bytes, list[tuple[int, str, str]]]]:
    with session_scope(world.server.factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        items = session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id))
        return [
            (
                bytes(item.mime_blob or b""),
                [(r.recipient_type, r.email_address, r.display_name) for r in item.recipients],
            )
            for item in items
        ]


def _blind(rows: list[tuple[int, str, str]]) -> list[tuple[str, str]]:
    return [(a, n) for kind, a, n in rows if kind == RecipientType.BCC]


async def test_eas_send_with_bcc_keeps_the_bcc_row_on_the_sent_copy(world_ab: World) -> None:
    await world_ab.iphone.eas.send_mail(_MIME, client_id="blind-1")

    ((_, rows),) = _rows(world_ab, DEFAULT_ADDRESS, SpecialFolder.SENT)
    assert _blind(rows) == [(HIDDEN, "Dora Hidden")]


async def test_eas_sync_of_sent_serves_email2_bcc(world_ab: World) -> None:
    await world_ab.iphone.eas.send_mail(_MIME, client_id="blind-2")
    await world_ab.iphone.refresh_folders()

    (sent,) = await world_ab.iphone.sync("Sent Items")

    assert sent.get("Bcc") == f"Dora Hidden <{HIDDEN}>"


async def test_ews_get_item_of_the_copy_serves_bcc_recipients(world_ab: World) -> None:
    await world_ab.iphone.eas.send_mail(_MIME, client_id="blind-3")

    (item,) = await world_ab.mac.items("sentitems")
    (message,) = await world_ab.mac.ews.get_item(item.item_id)

    emails = [
        node.text
        for node in message.findall(
            f".//{{{NS_T}}}BccRecipients/{{{NS_T}}}Mailbox/{{{NS_T}}}EmailAddress"
        )
    ]
    assert emails == [HIDDEN]


async def test_the_relayed_and_filed_bytes_are_unchanged(world_ab: World) -> None:
    await world_ab.iphone.eas.send_mail(_MIME, client_id="blind-4")

    expected, _ = _prepare_for_transmission(_MIME, "example.org")
    with session_scope(world_ab.server.factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        wire = bytes(queued.mime_blob)
        envelope_to = queued.envelope_to
    ((sent, _),) = _rows(world_ab, DEFAULT_ADDRESS, SpecialFolder.SENT)
    assert wire == expected
    assert b"Bcc" not in wire
    assert sent == expected
    assert json.loads(envelope_to) == [REMOTE, HIDDEN]


async def test_a_local_bcc_recipients_own_copy_has_no_bcc_row(world_ab: World) -> None:
    raw = _MIME.replace(HIDDEN.encode(), SECOND_ADDRESS.encode()).replace(
        f"To: {REMOTE}, {SECOND_ADDRESS}".encode(), f"To: {REMOTE}".encode()
    )
    await world_ab.iphone.eas.send_mail(raw, client_id="blind-5")

    ((_, inbox_rows),) = _rows(world_ab, SECOND_ADDRESS, SpecialFolder.INBOX)
    ((_, sent_rows),) = _rows(world_ab, DEFAULT_ADDRESS, SpecialFolder.SENT)
    assert _blind(inbox_rows) == []
    assert [a for a, _ in _blind(sent_rows)] == [SECOND_ADDRESS]


async def test_a_hostile_bcc_leaves_no_row_holding_a_line_break(world_ab: World) -> None:
    raw = _MIME.replace(
        f"Bcc: Dora Hidden <{HIDDEN}>".encode(),
        (
            f"Bcc: bad@remote.example\x00, Dora Hidden <{HIDDEN}>, Dora Again <{HIDDEN.upper()}>"
        ).encode(),
    )
    await world_ab.iphone.eas.send_mail(raw, client_id="blind-6")

    ((_, rows),) = _rows(world_ab, DEFAULT_ADDRESS, SpecialFolder.SENT)
    blind = _blind(rows)
    assert [a for a, _ in blind] == [HIDDEN]
    assert not any(ch in a for a, _ in blind for ch in "\r\n\x00")
