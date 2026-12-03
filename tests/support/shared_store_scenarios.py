"""The worlds the shared-store gates are judged on.

The shared store keeps every message's bytes once, counted. Before any product code changed, the
paths that write a message and the paths that serve one were run on the shapes that store can get
wrong, and boiled down to digests (``test_gates.py``, ``GOLDEN2B``), so that each later
change is judged against the code before it. This module holds the worlds:

* **the shapes** (``SHAPES``): a message with no blank line, a header-only one, an empty one; a
  header block of 256 KiB less one byte, of exactly 256 KiB and of one byte more (the size a header
  is cut at, ``headerguard.DEFAULT_MAX_HEADER_BYTES``, the blank line counted in) and the two
  blocks either side of what the send paths take (the limit is on the block less the four bytes
  that end it); a body, and a file, of 256 KiB less one,
  exactly 256 KiB and one more (the size from which a blob is written with blob I/O); NUL bytes and
  lone CRs in a body; 8-bit text; a signed message; a message our own ``Authentication-Results``
  vouches for; the corpus of ``one_reading_scenarios`` the old tables used (a winmail.dat, HTML with
  inline images, nine photos) and photos of 480 KB, large to the store;
* **the paths** (``PATHS``), each one a way a message is written or read or moved: stored as it is
  (``deliver``), inbound SMTP to one and to two local mailboxes, EAS SendMail, EWS CreateItem and
  SendItem, the Mac's pair of requests, a rule's redirect (with an ARC seal, too), EWS CopyItem,
  a draft created, edited and sent (EWS; the web, with the uploads and the removal of a file),
  the delete of one of two copies, and the move and the flag of a large message over EWS and EAS;
* **the dump** (``run_case_2b``): what ``one_reading_scenarios.run_case`` makes (the answer, the
  refusals logged, the rows of every item, recipient, attachment and property, and the queue) and,
  of what a client or a recipient is served, ``served_bytes.dump_served`` (EWS, EAS and the web)
  and ``served_bytes.relay_wire`` (the relay's message at a local SMTP peer, DKIM and ARC
  verified), and the queue after the relay.

Nothing here imports a name the shared store adds: it runs on the code before it, and on the code
after, and the digests must not move. ``played`` leaves the world open after a path has run, for a
test that needs the database the old code wrote (the backfill is judged on it).
"""

from __future__ import annotations

import asyncio
import json
import random
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

import one_reading_scenarios as sc
import served_bytes
from pyexchangeserver import pendingsend
from pyexchangeserver.config import Config
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient, EwsClientError
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.smtp.inbound import stamp_inbound
from pyexchangeserver.store import (
    Folder,
    Item,
    OutboundMessage,
    SpecialFolder,
    session_scope,
)
from pyexchangeserver.web.apps.mail import drafts
from pyexchangeserver.web.apps.mail.drafts import DraftData, Person

KIB = 1024
CRLF = b"\r\n"
#: A file, a body, and a header block of the size from which the store treats them otherwise.
LARGE = 256 * KIB
HEADER_CUT = 256 * KIB
#: The header limit of the send paths (``HeaderLimits.check``) is on the block less the four bytes
#: that end it (the last line's break and the blank line): a block of ``HEADER_CUT + SEND_LIMIT``
#: bytes, its blank line included, is the longest one they take.
SEND_LIMIT = 4
#: The moment the stamps of the vouched shapes carry.
STAMPED_AT = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- #
# The shapes
# --------------------------------------------------------------------------- #


def _head(subject: str, slug: str, *, content_type: str = "text/plain; charset=utf-8") -> bytes:
    """The fields of a stamped message from Alice to Bob and Carol (CRLF), the last one's line
    break included: nothing follows it yet."""
    return (
        f"From: Alice <{sc.ALICE}>\r\nTo: {sc.BOB}, {sc.CAROL}\r\nSubject: {subject}\r\n"
        f"Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <2b-{slug}@example.com>\r\n"
        f"MIME-Version: 1.0\r\nContent-Type: {content_type}\r\n"
    ).encode()


#: How long the value of a padding field is: a line of about 900 characters, under the 998 of
#: RFC 5322.
PAD = 900


def header_block(length: int, slug: str) -> bytes:
    """A header block of exactly ``length`` bytes, its blank line included: the fields of
    :func:`_head`, padding fields of :data:`PAD` characters, and the blank line."""
    start = _head("A header block", slug)
    fill = length - len(start) - len(CRLF)
    assert fill >= 0, length
    values: list[int] = []
    overhead = len("X-Pad-000: ") + len(CRLF)
    while fill >= overhead + PAD:
        values.append(PAD)
        fill -= overhead + PAD
    if fill >= overhead:
        values.append(fill - overhead)
    elif fill:
        assert values, "a block too short to pad"
        values[-1] += fill  # (less than one field's own bytes left over: the last field takes them)
    fields = b"".join(
        f"X-Pad-{n:03d}: ".encode() + b"f" * value + CRLF for n, value in enumerate(values)
    )
    block = start + fields + CRLF
    assert len(block) == length, (len(block), length)
    return block


def text_of(length: int) -> bytes:
    """``length`` bytes of text lines (70 characters and a CRLF), the last one cut short."""
    lines, rest = divmod(length, 72)
    return (b"a" * 70 + CRLF) * lines + b"b" * rest


def with_header_block(length: int, slug: str) -> bytes:
    return header_block(length, slug) + text_of(2_000)


def with_body(length: int, slug: str) -> bytes:
    return _head("A body", slug) + CRLF + text_of(length)


def with_file(length: int, slug: str) -> bytes:
    """A note and one file of exactly ``length`` bytes (decoded), stamped and from Alice."""
    raw = sc.photos(count=1, each=length, seed=length % 89 + 1)
    return raw.replace(b"shape-", f"2b-{slug}-".encode(), 1)


def no_blank_line(*, final_break: bool, eol: bytes = CRLF) -> bytes:
    """Header fields and nothing after them: no blank line to end the block. ``final_break``: the
    last field ends with its line break, or the bytes end with the field."""
    block = _head("No blank line", "noblank").replace(CRLF, eol)
    return block if final_break else block[: -len(eol)]


def header_only(eol: bytes = CRLF) -> bytes:
    """The header block, its blank line, and no body."""
    return (_head("Header only", "headeronly") + CRLF).replace(CRLF, eol)


def nul_body() -> bytes:
    return (
        _head("NUL bytes", "nul").replace(
            b"Content-Type: text/plain; charset=utf-8\r\n",
            b"Content-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: 8bit\r\n",
        )
        + CRLF
        + b"before\x00after\r\n"
        + b"\x00" * 300
        + b"\r\n\x00\x00 the last line\r\n"
    )


def lone_cr_body() -> bytes:
    return _head("Lone CRs", "lonecr") + CRLF + b"one\rtwo\rthree\r\rfour\rand a CRLF\r\nfive\r"


def latin1_body() -> bytes:
    return (
        _head("Latin-1", "latin1", content_type="text/plain; charset=iso-8859-1").replace(
            b"MIME-Version: 1.0\r\n", b"MIME-Version: 1.0\r\nContent-Transfer-Encoding: 8bit\r\n"
        )
        + CRLF
        + b"caf\xe9 cr\xe8me br\xfbl\xe9e \xff\r\n"
    )


def signed_message() -> bytes:
    """A multipart/signed message, as S/MIME mail is: the first 4 KiB say so."""
    head = _head(
        "A signed message",
        "signed",
        content_type=(
            'multipart/signed; protocol="application/pkcs7-signature"; micalg=sha-256; '
            'boundary="sig"'
        ),
    )
    return head + (
        b"\r\n--sig\r\nContent-Type: text/plain\r\n\r\nThe signed text\r\n--sig\r\n"
        b'Content-Type: application/pkcs7-signature; name="smime.p7s"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\nAAAAAAAA\r\n--sig--\r\n"
    )


def vouched_message() -> bytes:
    """A message from outside that our own ``Authentication-Results`` vouches for (the web reads
    the head of a stored message to see that)."""
    raw = (
        b"From: Olivia <olivia@remote.example>\r\nTo: bob@example.com\r\nSubject: Vouched for\r\n"
        b"Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <2b-vouched@remote.example>\r\n"
        b"MIME-Version: 1.0\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        b'<p>Hello <img src="https://remote.example/logo.png"></p>\r\n'
    )
    return stamp_inbound(
        raw,
        authserv_id=served_bytes.AUTHSERV_ID,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=[
            "spf=pass smtp.mailfrom=olivia@remote.example",
            "dkim=pass header.d=remote.example",
            "dmarc=pass header.from=remote.example",
        ],
        now=STAMPED_AT,
    )


def references_note() -> bytes:
    """A note with the fields EWS reads off the stored message: the thread, the importance and
    sensitivity, a read receipt request."""
    return (
        _head("Threaded", "threaded")
        + b"References: <a@x.example> <b@x.example>\r\nIn-Reply-To: <b@x.example>\r\n"
        b"Importance: high\r\nSensitivity: Private\r\n"
        b"Disposition-Notification-To: alice@example.com\r\n\r\nSee below.\r\n"
    )


def _from_corpus(name: str) -> Callable[[], bytes]:
    return sc.SHAPES[name]


#: shape -> its bytes. The names are the keys of the digests.
SHAPES: dict[str, Callable[[], bytes]] = {
    "no blank line, no final CRLF": lambda: no_blank_line(final_break=False),
    "no blank line, a final CRLF": lambda: no_blank_line(final_break=True),
    "no blank line, bare LF": lambda: no_blank_line(final_break=True, eol=b"\n"),
    "header only": lambda: header_only(),
    "header only, bare LF": lambda: header_only(b"\n"),
    "empty": lambda: b"",
    "a blank line, then a body": lambda: CRLF + b"no headers at all\r\n",
    "a header block of 256 KiB less one": lambda: with_header_block(HEADER_CUT - 1, "h-1"),
    "a header block of 256 KiB": lambda: with_header_block(HEADER_CUT, "h0"),
    "a header block of 256 KiB and one": lambda: with_header_block(HEADER_CUT + 1, "h1"),
    "a header block at the send limit": lambda: with_header_block(HEADER_CUT + SEND_LIMIT, "hl0"),
    "a header block over the send limit": lambda: with_header_block(
        HEADER_CUT + SEND_LIMIT + 1, "hl1"
    ),
    "a body of 256 KiB less one": lambda: with_body(LARGE - 1, "b-1"),
    "a body of 256 KiB": lambda: with_body(LARGE, "b0"),
    "a body of 256 KiB and one": lambda: with_body(LARGE + 1, "b1"),
    "a file of 256 KiB less one": lambda: with_file(LARGE - 1, "f-1"),
    "a file of 256 KiB": lambda: with_file(LARGE, "f0"),
    "a file of 256 KiB and one": lambda: with_file(LARGE + 1, "f1"),
    "NUL bytes in the body": nul_body,
    "lone CRs in the body": lone_cr_body,
    "8-bit text": latin1_body,
    "a signed message": signed_message,
    "a message our Authentication-Results vouches for": vouched_message,
    "a threaded note": references_note,
    "a plain note": _from_corpus("a plain note"),
    "a note with a Bcc": _from_corpus("a note with a Bcc"),
    "nine photos": _from_corpus("nine photos"),
    "html with inline images": _from_corpus("html with inline images"),
    "a winmail.dat": _from_corpus("a winmail.dat"),
    "one TNEF entity": _from_corpus("one TNEF entity"),
    "large photos": lambda: sc.large_photos(),
    "large photos, a Bcc header": lambda: sc.large_photos(bcc=sc.DAN, seed=2),
}

#: The shapes of the boundaries, in the order of the digest table.
BYTE_SHAPES = tuple(SHAPES)[: tuple(SHAPES).index("a threaded note")]


# --------------------------------------------------------------------------- #
# The paths
# --------------------------------------------------------------------------- #


@dataclass
class Outcome:
    """What a path leaves: its answer; the served dump it took before it changed the world (the
    delete of one of two copies compares what the other still serves); the configuration its
    messages were composed with (the relay composes a rule's send with the same)."""

    answer: Any
    before: dict[str, Any] | None = None
    config: Config | None = None


PathFn = Callable[[sc.Env, Path, str], Awaitable[Outcome]]


def failure(exc: BaseException) -> str:
    """What went wrong, in words that do not change from run to run (no address, no number)."""
    text = re.sub(r"0x[0-9a-f]+", "0x?", f"{type(exc).__name__}: {exc}")
    return text.replace("\n", " ")[:200]


async def guarded(work: Awaitable[Any]) -> Any:
    """``work``, or the words of what it raised: a shape the code before cannot take is an
    answer."""
    try:
        return await work
    except (EasClientError, EwsClientError) as exc:
        return f"HTTP {exc.status}"
    except Exception as exc:  # noqa: BLE001 - the digest says what the code before did
        return f"raised {failure(exc)}"


def ews_as(env: sc.Env, address: str) -> EwsClient:
    assert env.client is not None
    return EwsClient(env.client, username=address, password=sc.PASSWORD)


def eas_as(env: sc.Env, address: str, device: str = "phone-1") -> EasClient:
    assert env.client is not None
    return EasClient(env.client, username=address, password=sc.PASSWORD, device_id=device)


def codes_of(response: Any) -> str:
    """The response codes of an EWS answer, in order."""
    return ",".join(
        node.text or "" for node in response.iter() if node.tag.endswith("}ResponseCode")
    )


def fid_of(env: sc.Env, role: SpecialFolder, address: str = sc.ALICE) -> str:
    with session_scope(env.factory) as session:
        mailbox = sc.mailbox_of(session, address)
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == role.value
            )
        )
        assert fid is not None
        return str(fid)


def items_of(env: sc.Env, address: str, role: SpecialFolder) -> list[Item]:
    with session_scope(env.factory) as session:
        mailbox = sc.mailbox_of(session, address)
        folder = session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.special_role == role.value)
        )
        assert folder is not None
        found = list(
            session.scalars(
                select(Item)
                .where(Item.folder_id == folder.id, Item.is_associated.is_(False))
                .order_by(Item.id)
            )
        )
        session.expunge_all()
        return found


async def store_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    """The message stored as it is, in Alice's Inbox (``deliver`` with no rules): the bytes the
    store is handed are the bytes it holds."""

    async def work() -> str:
        sc.store(env, SHAPES[shape](), SpecialFolder.INBOX)
        return "stored"

    return Outcome(await guarded(work()))


async def inbound_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    result = await guarded(sc.inbound(env, SHAPES[shape]()))
    return Outcome(result["answer"] if isinstance(result, dict) else result)


async def inbound_two_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    result = await guarded(sc.inbound(env, SHAPES[shape](), rcpts=(sc.BOB, sc.DORA)))
    return Outcome(result["answer"] if isinstance(result, dict) else result)


async def eas_sendmail_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    result = await guarded(sc.eas_sendmail(env, SHAPES[shape]()))
    return Outcome(result["answer"] if isinstance(result, dict) else result)


async def ews_sendonly_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    result = await guarded(sc.ews_createitem(env, SHAPES[shape]()))
    return Outcome(result["answer"] if isinstance(result, dict) else result)


async def ews_saveonly_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    result = await guarded(sc.ews_createitem(env, SHAPES[shape](), disposition="SaveOnly"))
    return Outcome(result["answer"] if isinstance(result, dict) else result)


async def ews_senditem_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    result = await guarded(sc.ews_senditem(env, SHAPES[shape]()))
    return Outcome(result["answer"] if isinstance(result, dict) else result)


async def ews_pair_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    """The Mac's pair: CreateItem SendOnly, then a SaveOnly copy of the same MIME (it keeps its
    Bcc header) into Sent Items."""
    result = await guarded(sc.ews_pair(env, SHAPES[shape]()))
    return Outcome(result["answer"] if isinstance(result, dict) else result)


async def rule_redirect_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    result = await guarded(sc.inbound(env, SHAPES[shape](), rule=(sc.BOB, "redirect", sc.DAN)))
    return Outcome(result["answer"] if isinstance(result, dict) else result)


async def rule_redirect_arc_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    """A rule's redirect of a message our own ``Authentication-Results`` stamps, with a DKIM key
    configured: the redirect is ARC-sealed (``smtp/arcseal.py``), as the live one is."""
    keys = served_bytes.dkim_keys()
    key_file = tmp_path / "dkim.pem"
    key_file.write_bytes(keys.pem)
    config = Config(
        srs_secret=sc.SRS_SECRET,
        srs_domain=sc.SRS_DOMAIN,
        dkim_domain="example.com",
        dkim_selector="sel",
        dkim_key_path=key_file,
        authserv_id=served_bytes.AUTHSERV_ID,
    )
    stamped = stamp_inbound(
        SHAPES[shape](),
        authserv_id=served_bytes.AUTHSERV_ID,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=[
            f"spf=pass smtp.mailfrom={sc.SENDER}",
            "dkim=pass header.d=remote.example",
            "dmarc=pass",
        ],
        now=STAMPED_AT,
    )
    sc.add_rule(env, sc.BOB, "redirect", sc.DAN)

    async def work() -> str:
        with session_scope(env.factory) as session:
            deliver(session, sc.mailbox_of(session, sc.BOB), stamped, config=config)
        pendingsend.compose_pending_sends(env.factory, session, config=config)
        return "delivered"

    return Outcome(await guarded(work()), config=config)


async def ews_copyitem_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    """EWS CopyItem of a message in Alice's Inbox into Sent Items."""
    item = sc.store(env, SHAPES[shape](), SpecialFolder.INBOX)
    await sc.with_servers(env)
    ews = ews_as(env, sc.ALICE)
    response = await guarded(
        ews.call(
            '<m:CopyItem><m:ToFolderId><t:DistinguishedFolderId Id="sentitems"/></m:ToFolderId>'
            f'<m:ItemIds><t:ItemId Id="{encode_item_id(item.mailbox_id, item.mid)}"/></m:ItemIds>'
            "</m:CopyItem>"
        )
    )
    return Outcome(response if isinstance(response, str) else codes_of(response))


async def ews_move_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    """EWS MoveItem of a message in Alice's Inbox into Sent Items."""
    item = sc.store(env, SHAPES[shape](), SpecialFolder.INBOX)
    await sc.with_servers(env)
    response = await guarded(
        ews_as(env, sc.ALICE).call(
            '<m:MoveItem><m:ToFolderId><t:DistinguishedFolderId Id="sentitems"/></m:ToFolderId>'
            f'<m:ItemIds><t:ItemId Id="{encode_item_id(item.mailbox_id, item.mid)}"/></m:ItemIds>'
            "</m:MoveItem>"
        )
    )
    return Outcome(response if isinstance(response, str) else codes_of(response))


def update_item_xml(item: Item, *directives: str) -> str:
    """An UpdateItem of ``item`` (saved, whatever its conflicts) that makes these changes."""
    return (
        '<m:UpdateItem ConflictResolution="AlwaysOverwrite" MessageDisposition="SaveOnly">'
        f'<m:ItemChanges><t:ItemChange><t:ItemId Id="{encode_item_id(item.mailbox_id, item.mid)}"/>'
        f"<t:Updates>{''.join(directives)}</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )


#: The changes of an UpdateItem that flag a message for follow-up, and that mark it read.
FLAGGED = (
    '<t:SetItemField><t:FieldURI FieldURI="item:Flag"/><t:Message>'
    "<t:Flag><t:FlagStatus>Flagged</t:FlagStatus></t:Flag></t:Message></t:SetItemField>"
)
MARKED_READ = (
    '<t:SetItemField><t:FieldURI FieldURI="message:IsRead"/><t:Message><t:IsRead>true</t:IsRead>'
    "</t:Message></t:SetItemField>"
)


async def ews_flag_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    """EWS UpdateItem of a message in Alice's Inbox: a follow-up flag, then a read mark."""
    item = sc.store(env, SHAPES[shape](), SpecialFolder.INBOX)
    await sc.with_servers(env)
    answers = []
    for directive in (FLAGGED, MARKED_READ):
        response = await guarded(ews_as(env, sc.ALICE).call(update_item_xml(item, directive)))
        answers.append(response if isinstance(response, str) else codes_of(response))
    return Outcome(answers)


def _status_of(node: Element | None) -> str:
    status = None if node is None else node.find("Status")
    return "?" if status is None else status.text or ""


def _collection_status(collection: Element | None) -> list[str]:
    """The status of a Sync's collection, and of each command it answers."""
    if collection is None:
        return ["no collection"]
    found = [_status_of(collection)]
    responses = collection.find("Responses")
    found += [f"{r.tag} {_status_of(r)}" for r in (responses.children if responses else [])]
    return found


async def eas_move_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    """EAS MoveItems of a message in Alice's Inbox into Sent Items."""
    item = sc.store(env, SHAPES[shape](), SpecialFolder.INBOX)
    await sc.with_servers(env)
    phone = eas_as(env, sc.ALICE)

    async def work() -> list[str]:
        await phone.folder_sync("0")
        request = Element("Move", "MoveItems")
        move = request.add(Element("Move", "Move"))
        move.add(Element("Move", "SrcMsgId", text=str(item.mid)))
        move.add(Element("Move", "SrcFldId", text=fid_of(env, SpecialFolder.INBOX)))
        move.add(Element("Move", "DstFldId", text=fid_of(env, SpecialFolder.SENT)))
        response = await phone.send("MoveItems", request)
        assert response is not None
        return [_status_of(r) for r in response.children if r.tag == "Response"]

    return Outcome(await guarded(work()))


async def eas_flag_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    """EAS Sync Change of a message in Alice's Inbox: it is read, and flagged for follow-up."""
    item = sc.store(env, SHAPES[shape](), SpecialFolder.INBOX)
    await sc.with_servers(env)
    phone = eas_as(env, sc.ALICE)

    async def work() -> list[str]:
        fid = fid_of(env, SpecialFolder.INBOX)
        await phone.folder_sync("0")
        first = await phone.sync(fid, "0")
        key = first.find("SyncKey")
        assert key is not None and key.text
        synced = await phone.sync(fid, key.text, body_type=1)
        key = synced.find("SyncKey")
        assert key is not None and key.text
        commands = Element("AirSync", "Commands")
        change = commands.add(Element("AirSync", "Change"))
        change.add(Element("AirSync", "ServerId", text=str(item.mid)))
        app = change.add(Element("AirSync", "ApplicationData"))
        app.add(Element("Email", "Read", text="1"))
        flag = app.add(Element("Email", "Flag"))
        flag.add(Element("Email", "Status", text="2"))
        flag.add(Element("Email", "FlagType", text="Follow up"))
        return _collection_status(await phone.sync(fid, key.text, commands=commands, body_type=1))

    return Outcome(await guarded(work()))


async def delete_one_of_two_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    """One message delivered to Bob and to Dora (two copies, one body), then Bob deletes his for
    good (EWS DeleteItem HardDelete): Dora's copy is served as it was. The dump of what is served
    before the delete is kept."""
    delivered = await guarded(sc.inbound(env, SHAPES[shape](), rcpts=(sc.BOB, sc.DORA)))
    answers: list[Any] = [delivered["answer"] if isinstance(delivered, dict) else delivered]
    before = await served_bytes.dump_served(env.factory, env.read_factory)
    await sc.with_servers(env)
    bobs = items_of(env, sc.BOB, SpecialFolder.INBOX)
    for item in bobs:
        response = await guarded(
            ews_as(env, sc.BOB).delete_item(
                encode_item_id(item.mailbox_id, item.mid), delete_type="HardDelete"
            )
        )
        answers.append(
            response if isinstance(response, str) else [m.get("ResponseClass") for m in response]
        )
    return Outcome(answers, before=before)


async def draft_edit_send_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    """The Mac's draft: CreateItem SaveOnly of a MIME into Drafts, two UpdateItems that change its
    subject and its body (the server composes its MIME again from its rows), and a SendItem."""
    client = await sc.with_servers(env)
    ews = ews_as(env, sc.ALICE)
    answers: list[Any] = []

    async def work() -> None:
        created = await ews.call(sc._create_item(SHAPES[shape](), "SaveOnly", folder="drafts"))  # noqa: SLF001
        answers.append(codes_of(created))
        item_id = next((n.get("Id") for n in created.iter() if n.tag.endswith("}ItemId")), None)
        assert item_id is not None, "the draft was not saved"
        for kind in ("subject", "body"):
            answers.append(await sc._ews(client, sc.update_xml(item_id, "SaveOnly", kind)))  # noqa: SLF001
        send = (
            '<m:SendItem SaveItemToFolder="true"><m:ItemIds>'
            f'<t:ItemId Id="{item_id}"/></m:ItemIds></m:SendItem>'
        )
        answers.append(await sc._ews(client, send))  # noqa: SLF001

    failed = await guarded(work())
    return Outcome([*answers, failed] if failed is not None else answers)


async def _web_send(env: sc.Env, mailbox_id: int, user_id: int, data: DraftData, mid: int) -> str:
    """The web's Send of a saved draft, with the steps of the route (``sc.web_send``'s)."""
    from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
    from pyexchangeserver.smtp.submission import LargeMessageSlot

    def send() -> str:
        with session_scope(env.read_factory) as session:
            facts = drafts.read_send(session, mailbox_id, user_id, data, mid, snapshot=False)
        slot = LargeMessageSlot()
        try:
            facts = drafts.load_send(
                env.factory, env.read_factory, mailbox_id, facts, slot, *sc.limits_argument()
            )
            if facts.outcome is not None:
                return facts.outcome.status
            prepared = drafts.prepare_web_send(facts, DEFAULT_LIMITS)
            if prepared.refusal is not None:
                return f"refused: {prepared.refusal}"
            with session_scope(env.factory) as session:
                outcome = drafts.commit_web_send(
                    session, mailbox_id, user_id, data, prepared, slot=slot
                )
            return outcome.status
        finally:
            slot.release()

    return await asyncio.to_thread(send)


#: The files of a web upload sequence: two are added and the first is removed, then Send.
WEB_UPLOADS = {"small files": (14_000, 9_000), "large files": (300_000, 270_000)}


async def web_upload_send_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    """The compose page: the draft is saved, two files are uploaded, the first is removed, and the
    message is sent. The draft's MIME is composed again after every one of them."""
    sizes = WEB_UPLOADS[shape]
    mailbox_id, user_id, data, mid = sc.web_draft(env, 0)
    rng = random.Random(7)
    answers: list[str] = []
    for n, size in enumerate(sizes):
        with session_scope(env.factory) as session:
            added = drafts.add_file(
                session,
                mailbox_id,
                mid,
                name=f"IMG_{n:04d}.jpg",
                content_type="image/jpeg",
                content=rng.randbytes(size),
                change_number=None,
                cap=drafts.MAX_ATTACHMENTS_BYTES,
            )
        answers.append(f"added {added.status}")
    with session_scope(env.factory) as session:
        removed = drafts.remove_file(session, mailbox_id, mid, 0, None)
    answers.append(f"removed {removed.status}")
    answers.append(await guarded(_web_send(env, mailbox_id, user_id, data, mid)))
    return Outcome(answers)


async def web_edit_send_path(env: sc.Env, tmp_path: Path, shape: str) -> Outcome:
    """The compose page: the draft is saved, edited (its subject and its body) and saved again
    twice, and sent."""
    mailbox_id, user_id, data, mid = sc.web_draft(env, 2)
    answers: list[str] = []
    body = {"a short body": "<p>Edited</p>", "an html body": "<p>one</p>\r\n<p>caf\xe9 ☃</p>\n"}
    change_number: int | None = None
    for round_ in range(2):
        edited = DraftData(
            compose_id=data.compose_id,
            sender="",
            to=(Person("", sc.BOB), Person("", sc.CAROL)),
            cc=(),
            bcc=(Person("", sc.DAN),),
            subject=f"Photos (edited {round_ + 1})",
            body=drafts.clean_body(body[shape]),
        )
        with session_scope(env.factory) as session:
            saved = drafts.save_draft(
                session, mailbox_id, user_id, edited, mid=mid, change_number=change_number
            )
        answers.append(f"saved {saved.status}")
        change_number = saved.change_number
        data = edited
    answers.append(await guarded(_web_send(env, mailbox_id, user_id, data, mid)))
    return Outcome(answers)


PATHS: dict[str, PathFn] = {
    "store": store_path,
    "inbound": inbound_path,
    "inbound_two": inbound_two_path,
    "eas_sendmail": eas_sendmail_path,
    "ews_sendonly": ews_sendonly_path,
    "ews_saveonly": ews_saveonly_path,
    "ews_senditem": ews_senditem_path,
    "ews_pair": ews_pair_path,
    "rule_redirect": rule_redirect_path,
    "rule_redirect_arc": rule_redirect_arc_path,
    "ews_copyitem": ews_copyitem_path,
    "ews_move": ews_move_path,
    "ews_flag": ews_flag_path,
    "eas_move": eas_move_path,
    "eas_flag": eas_flag_path,
    "delete_one_of_two": delete_one_of_two_path,
    "draft_edit_send": draft_edit_send_path,
    "web_upload_send": web_upload_send_path,
    "web_edit_send": web_edit_send_path,
}

#: The boundaries that matter to a send path (a send is handed a message by a client, who writes
#: any bytes), and the ones every path is run on.
_SEND_BOUNDARIES = (
    "no blank line, no final CRLF",
    "header only",
    "empty",
    "a header block of 256 KiB",
    "a header block of 256 KiB and one",
    "a header block at the send limit",
    "a header block over the send limit",
    "a body of 256 KiB",
    "a file of 256 KiB",
    "NUL bytes in the body",
    "lone CRs in the body",
)

#: path -> the shapes it is run on.
MATRIX_2B: dict[str, tuple[str, ...]] = {
    "store": (
        *BYTE_SHAPES,
        "a threaded note",
        "a plain note",
        "nine photos",
        "html with inline images",
        "a winmail.dat",
        "large photos",
    ),
    "inbound": (*BYTE_SHAPES, "a winmail.dat", "one TNEF entity", "large photos"),
    "inbound_two": ("a plain note", "nine photos", "large photos", "a winmail.dat"),
    "ews_senditem": (*BYTE_SHAPES, "large photos"),
    "eas_sendmail": (*_SEND_BOUNDARIES, "large photos, a Bcc header"),
    "ews_sendonly": (*_SEND_BOUNDARIES, "large photos, a Bcc header"),
    "ews_saveonly": (*_SEND_BOUNDARIES, "a signed message", "large photos"),
    "ews_pair": ("a note with a Bcc", "nine photos", "large photos, a Bcc header"),
    "rule_redirect": ("a plain note", "large photos"),
    "rule_redirect_arc": ("a plain note", "nine photos", "large photos"),
    "ews_copyitem": (
        "a plain note",
        "nine photos",
        "large photos",
        "html with inline images",
        "a winmail.dat",
        "a header block of 256 KiB",
        "a body of 256 KiB",
        "a file of 256 KiB",
        "a threaded note",
    ),
    "ews_move": ("a plain note", "large photos", "a winmail.dat"),
    "ews_flag": ("a plain note", "large photos", "a signed message"),
    "eas_move": ("a plain note", "large photos"),
    "eas_flag": ("a plain note", "large photos", "a signed message"),
    "delete_one_of_two": ("a plain note", "large photos", "a winmail.dat"),
    "draft_edit_send": ("a plain note", "nine photos", "large photos"),
    "web_upload_send": tuple(WEB_UPLOADS),
    "web_edit_send": ("a short body", "an html body"),
}

CASES_2B = [(path, shape) for path, shapes in MATRIX_2B.items() for shape in shapes]


# --------------------------------------------------------------------------- #
# A path run in a world, and what is made of the world
# --------------------------------------------------------------------------- #


@dataclass
class Played:
    """A path that has run, in its world (open until the block ends)."""

    env: sc.Env
    logs: list[str]
    outcome: Outcome


@asynccontextmanager
async def played(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Played]:
    """``path`` run on ``shape`` in a fresh world (``sc.scenario_world``: the stamps pinned, three
    accounts); the world stays open for the block."""
    with sc.scenario_world(tmp_path, monkeypatch) as (env, logs):
        try:
            outcome = await PATHS[path](env, tmp_path, shape)
            await asyncio.sleep(0)
            yield Played(env, logs, outcome)
        finally:
            if env.client is not None:
                await env.client.close()


def stable_queue(world: dict[str, Any], env: sc.Env) -> dict[str, Any]:
    """``world`` (``sc.dump_world``) with the digest of each queued message taken with its
    signatures' values blanked: an ARC set and a DKIM signature differ from run to run (the key is
    made for the process, the moment is now), and the message is the same."""
    with session_scope(env.factory) as session:
        rows = list(session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)))
        assert len(rows) == len(world["queue"])
        for entry, row in zip(world["queue"], rows, strict=True):
            mime = row.mime_blob or b""
            entry["mime"] = served_bytes.blob(served_bytes.without_signature_values(mime))
    return world


def queue_after_the_relay(env: sc.Env) -> list[dict[str, Any]]:
    """The queue once the relay has been through it: each row's state, attempts, the status of each
    recipient, the last error, and what is left of the message."""
    with session_scope(env.factory) as session:
        return [
            {
                "state": str(row.state),
                "attempts": row.attempts,
                "recipients": json.loads(row.recipient_status) if row.recipient_status else None,
                "last_error": row.last_error,
                "mime": served_bytes.blob(row.mime_blob or b""),
            }
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]


async def run_case_2b(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """One path on one shape, in a fresh world: the answer, the refusals logged, the rows, what
    every mail item serves over EWS, EAS and the web, what the relay sends and the queue after it.
    The relay comes last: it settles the queue."""
    async with played(path, shape, tmp_path, monkeypatch) as run:
        env = run.env
        world = stable_queue(sc.dump_world(env.factory), env)
        result: dict[str, Any] = {"answer": run.outcome.answer, **world}
        served = await served_bytes.dump_served(env.factory, env.read_factory)
        result["served"] = served
        if run.outcome.before is not None:
            result["served_before"] = run.outcome.before
            result["served_unchanged"] = {
                channel: {
                    address: run.outcome.before[channel].get(address)
                    == served[channel].get(address)
                    for address in sorted(run.outcome.before[channel])
                }
                for channel in sorted(served)
            }
        result["wire"] = await served_bytes.relay_wire(
            env.factory, env.read_factory, config=run.outcome.config
        )
        result["queue_after"] = queue_after_the_relay(env)
        result["logs"] = sorted(run.logs)
        return result


#: The parts of a dump a digest is taken of, each its own: what was stored (the answer, the refusals
#: logged, the rows and the queue), what is served, and what the relay sent and left in the queue.
PARTS = {
    "rows": ("answer", "logs", "items", "queue"),
    "served": ("served", "served_before", "served_unchanged"),
    "wire": ("wire", "queue_after"),
}


def fingerprint(result: dict[str, Any]) -> str:
    """The digest of a dump in three parts, ``rows.served.wire`` (eight hex digits each): a test
    that fails says which of what was stored, what is served and what is sent has changed, and the
    item that broke it knows which of its changes to look at."""
    return ".".join(
        served_bytes.digest({k: result[k] for k in keys if k in result})[:8]
        for keys in PARTS.values()
    )
