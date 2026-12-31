"""Forwards and drafts are composed without holding the encoded files in a tree, and the
redirect's ARC seal hashes the body in pieces.

``append_attachments`` put each file into an ``EmailMessage`` tree as base64 text, and
``as_bytes()`` serialized the tree: the generator writes every part into a buffer of its own, joins
them all to choose a boundary, and writes them out, so the encoded files were held three or four
times beside the rows' own bytes (the copy map, P7 and FLAG 9). Six paths composed this way: a
draft's MIME from its rows (``compose_from_store``), SmartForward's merge of the source's
attachments (``_merge_forward_attachments``), the rule forward's inline form
(``_build_forward_inline``), the forward a ForwardItem asks for (``ews.responses``), a CreateItem
from a t:Message's fields (``ews.operations.createitem._compose_mime``) and a draft added over Sync
(``EmailClass.create``).
Now the tree holds a small placeholder in each file's part, the skeleton is serialized as before,
and each placeholder's line is replaced by the file's own base64, written in pieces into one
buffer (``compose.AttachedFiles``). ``_arc_seal`` handed dkimpy the whole message, which splits it
into every line and joins the body again (3.64 x the message): the ARC set is now made from the
header block and a body hash taken in pieces (``smtp/arcseal.py``). These tests pin:

* the bytes, as the code before this change made them (digests, ``GOLDEN``, recorded from
  verbatim copies of that code, since retired), with the boundary fixed, over a corpus: 0, 1
  and 9 files, an empty file, files of 1, 56, 57 and 58 bytes, of the pieces' edges and of 3 MiB,
  inline parts with a Content-ID and a Content-Location, non-ASCII and long names, unknown
  types and the types the generator writes differently (``message/*``,
  ``multipart/*``), an HTML and a plain body, a client MIME with no Content-* header, a
  multipart/alternative one, one with a part of its own, a forwarded appointment, a draft with a
  Bcc row, a draft whose stored MIME carries headers over; for the EWS composers also a forward
  with its ordinals against the order of its rows, a reply (which carries none), the threading
  and flag fields of a t:Message and a send on behalf of someone; for the Sync Add a Bcc, an
  importance and a whole message in the body (which is not composed here);
* the boundary: one chosen against the skeleton is as safe as one chosen against the whole text
  (no line of base64 starts with two hyphens), also when it must be drawn again;
* a placeholder found zero or two times: the long way, with a WARNING that names no file or
  address, and the bytes of the code before the item;
* the rows are read one at a time with blob I/O, and left unloaded (a ForwardItem hands the
  composer the original's own rows: nothing else reads the copies it used to make);
* the memory, with ``tracemalloc`` and the rows or the request built before the count starts:
  ``compose_from_store`` of 8 MiB of photos (5.6 x the files above the rows before the item, now at
  most 1.6 x), a whole SmartForward of a source with 8 MiB of photos (4.9 x the message, now at
  most 3 x), a ForwardItem of a message with 8 MiB of photos (6.6 x, now 1.57 x), a CreateItem from
  fields (6.6 x, now 2.4 x: the decoded rows are in it), a draft added over Sync (5.6 x, now
  1.44 x), ``_arc_seal`` of an 8 MiB message (3.64 x above it, now its own result and 0.3 x);
* one whole parse fewer: an inline rule forward no longer parses the original to compose;
* what the caller of an inbound delivery still holds while a rule's send is composed, and that an
  inline forward made from its reading carries no byte of the original (only its length, which the
  large-message slot is sized by);
* the ARC set: the three headers, byte for byte, as ``dkim.arc_sign`` makes them, over relaxed and
  simple originals, chains of 0 to 2 sets, ``arc=`` pass, fail, none and temperror, CRLF, bare-LF,
  lone-CR and empty bodies; the redirect's bytes verbatim and its original DKIM signature valid;
* the pins: dkimpy 1.1.8 and the source of the dkimpy code this relies on (the syntax-tree check of
  the retired verbatim copies of the earlier code went with them).

Names the item adds are used where they are needed (never at import), so that each test fails by
itself on the code before it. The equivalence tests compare the code as it is with the code before
the item (they pass on both) and guard what it must not change.
"""

from __future__ import annotations

import base64
import dataclasses
import email.contentmanager
import email.generator
import gc
import hashlib
import inspect
import json
import logging
import random
import re
import secrets
import time
import tracemalloc
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import dkim
import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import compose
from pyexchangeserver import pendingsend as pendingsend_module
from pyexchangeserver.config import Config
from pyexchangeserver.content.headerguard import DEFAULT_POLICY, SMTP_POLICY, parse_bytes
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.delivery import PreparedDelivery, deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands import sendmail
from pyexchangeserver.eas.dataclasses import email as eas_email
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews import responses as ews_responses
from pyexchangeserver.ews.access import EwsSendIdentity
from pyexchangeserver.ews.operations import createitem
from pyexchangeserver.ews.operations.base import EwsContext
from pyexchangeserver.rules import engine as engine_module
from pyexchangeserver.security import hash_password
from pyexchangeserver.slotsteps import Steps
from pyexchangeserver.smtp.inbound import InboundHandler, stamp_inbound
from pyexchangeserver.smtp.outstream import signing_view
from pyexchangeserver.smtp.srs import srs_forward
from pyexchangeserver.smtp.submission import _arc_seal, _sanitize_arc_verdict
from pyexchangeserver.store import (
    Attachment,
    Folder,
    InboxRule,
    Item,
    Mailbox,
    OutboundMessage,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.accessor import MessageBytes
from pyexchangeserver.store.service import folder_by_role
from write_lock_probe import lock_probe

MIB = 1 << 20

#: Private to the standard library, so not in its stubs: ``_encode_base64`` (what a part's base64
#: is made by), and the generator's ``_make_boundary`` and ``_handle_text``.
stdlib_encode_base64: Callable[[bytes, int], str] = email.contentmanager.__dict__["_encode_base64"]
GENERATOR: Any = email.generator.Generator
BYTES_GENERATOR: Any = email.generator.BytesGenerator

OWNER = "alice@example.com"
LOCAL = "bob@example.com"
SENDER = "olivia@remote.example"
REMOTE = "dana@remote.example"
PASSWORD = "pw"  # noqa: S105 - test fixture value, not a real credential
AUTHSERV_ID = "mx.example.com"

#: What the generator is made to draw for a multipart message that has no boundary of its own.
FIXED_BOUNDARY = "===============4242424242424242424=="

#: Argon2 is slow on purpose: every world seeds accounts, and they share one hash of "pw".
_PW_HASH = hash_password(PASSWORD)


@pytest.fixture(autouse=True)
def _cheap_passwords(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pyexchangeserver.store.provisioning.hash_password", lambda _password: _PW_HASH
    )


@pytest.fixture
def fixed_boundary(monkeypatch: pytest.MonkeyPatch) -> str:
    """The boundary the standard library draws at random, made the same for the code before the item
    and the code as it is (it is the one thing two runs of one composition do not share)."""
    monkeypatch.setattr(
        email.generator.Generator,
        "_make_boundary",
        classmethod(lambda cls, text=None: FIXED_BOUNDARY),
    )
    return FIXED_BOUNDARY


@pytest.fixture
def lean(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many times the lean composer serialized a message: a path is the new one when it did."""
    calls: list[int] = []
    original = compose.AttachedFiles.as_bytes

    def counted(self: Any) -> bytes:
        calls.append(1)
        return original(self)

    monkeypatch.setattr(compose.AttachedFiles, "as_bytes", counted)
    return calls


# --------------------------------------------------------------------------- #
# The corpus: files, drafts, client MIME, originals
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class F:
    """One file a message carries."""

    name: str = "photo.jpg"
    type: str = "image/jpeg"
    data: bytes = b""
    inline: bool = False
    cid: str | None = None
    location: str | None = None


def blobs(sizes: list[int], seed: int = 1, kind: str = "image/jpeg") -> list[F]:
    return [
        F(f"photo{i}.jpg", kind, random.Random(seed * 1000 + i).randbytes(n))
        for i, n in enumerate(sizes)
    ]


def rows_of(files: list[F]) -> list[Attachment]:
    """The rows a store keeps for ``files``: not in any session, as a read step copies them."""
    return [
        Attachment(
            attach_number=number,
            name=f.name,
            content_type=f.type,
            content_id=f.cid,
            content_location=f.location,
            is_inline=f.inline,
            content=f.data,
            size=len(f.data),
        )
        for number, f in enumerate(files)
    ]


PIECE = 57 * 1024  # about how much of a file the composer encodes at a time (a whole of lines)

FILE_CASES: dict[str, Callable[[], list[F]]] = {
    "no files": lambda: [],
    "one file": lambda: blobs([1500]),
    "nine files": lambda: blobs([10_000, 0, 1, 56, 57, 58, 3000, 120_000, 70_000]),
    "an empty file": lambda: [F("empty.bin", "application/octet-stream", b"")],
    "the edges of a line": lambda: blobs([1, 2, 3, 56, 57, 58, 113, 114, 115]),
    "the edges of a piece": lambda: blobs(
        [PIECE - 1, PIECE, PIECE + 1, 2 * PIECE - 1, 2 * PIECE, 2 * PIECE + 1, 1023 * 57, 1024 * 57]
    ),
    "3 MiB": lambda: blobs([3 * MIB]),
    "inline parts": lambda: [
        F(
            "logo.png",
            "image/png",
            random.Random(5).randbytes(900),
            inline=True,
            cid="logo@remote.example",
            location="https://remote.example/logo.png",
        ),
        F("bg.png", "image/png", random.Random(6).randbytes(333), inline=True, cid="bg@x"),
        F("doc.pdf", "application/pdf", random.Random(7).randbytes(5000)),
    ],
    "names": lambda: [
        F("café ☃ résumé.pdf", "application/pdf", random.Random(8).randbytes(700)),
        F(
            "a long name " + "ünïcode and spaces " * 12 + ".docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            random.Random(9).randbytes(701),
        ),
        F('a "quoted"; name\\with.txt', "text/plain", b"plain words\r\nsecond line\n"),
        F("", "application/octet-stream", random.Random(10).randbytes(40)),
    ],
    "types": lambda: [
        F("a.bin", "application/x-unknown-thing", random.Random(11).randbytes(300)),
        F("b.bin", "weird", random.Random(12).randbytes(301)),
        F("c.bin", "", random.Random(13).randbytes(302)),
        F("d.jpg", "IMAGE/JPEG", random.Random(14).randbytes(303)),
        F("e.html", "text/html", b"<p>caf\xc3\xa9</p>\n"),
        F("f.ics", "text/calendar", b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"),
    ],
    # the generator writes these two kinds of part as they stand, with the line ends the encoder
    # made (a bare LF), not the policy's: a message/rfc822 attachment is one of the commonest
    "types the generator writes as they stand": lambda: [
        F("forwarded.eml", "message/rfc822", b"From: a@x\r\nSubject: s\r\n\r\nbody\r\n" * 40),
        F("m.bin", "multipart/mixed", random.Random(15).randbytes(500)),
        F("s.bin", "multipart/signed", random.Random(16).randbytes(120)),
        F("empty.eml", "message/rfc822", b""),
    ],
}


def mailbox_view(address: str = OWNER) -> Mailbox:
    """What ``compose`` reads of a mailbox: its owner's address."""
    return cast("Mailbox", SimpleNamespace(owner=SimpleNamespace(primary_address=address)))


def people(*, bcc: bool = False) -> list[Recipient]:
    def row(kind: RecipientType, address: str, name: str = "") -> Recipient:
        return Recipient(recipient_type=kind, email_address=address, display_name=name)

    found = [
        row(RecipientType.ORIG, OWNER, "Alice A."),
        row(RecipientType.TO, LOCAL, "Bob"),
        row(RecipientType.TO, REMOTE),
        row(RecipientType.CC, "erin@remote.example", "Erin, E."),
        row(RecipientType.REPLY_TO, "reply@remote.example"),
    ]
    if bcc:
        found.append(row(RecipientType.BCC, "secret@remote.example", "Sam"))
    return found


def draft(files: list[F], *, html: bool = False, bcc: bool = False) -> Item:
    """A draft as the store holds it: fields and rows, not in any session."""
    return Item(
        subject="Photos ☃",
        body="<p>Here are the <b>photos</b>, café.</p>\n" if html else "Here are the photos.\n",
        native_body_type=2 if html else 1,
        recipients=people(bcc=bcc),
        attachments=rows_of(files),
    )


PREVIOUS = (
    b"Message-ID: <draft-1@example.com>\r\n"
    b"Date: Mon, 26 Oct 2026 08:00:00 +0000\r\n"
    b"X-Uniform-Type-Identifier: com.apple.mail-draft\r\n"
    b"References: <a@x> <b@x>\r\n"
    b"Thread-Topic: old topic\r\n"
    b"Importance: high\r\n"
    b"Received: from somewhere\r\n"
    b"Content-Type: text/plain\r\n"
    b"MIME-Version: 1.0\r\n\r\nold body\r\n"
)

COMPOSE_CASES: dict[str, tuple[Callable[[], list[F]], dict[str, Any]]] = {
    name: (files, {}) for name, files in FILE_CASES.items()
}
COMPOSE_CASES |= {
    "an HTML body, nine files": (FILE_CASES["nine files"], {"html": True}),
    "an HTML body, inline parts": (FILE_CASES["inline parts"], {"html": True}),
    "a Bcc row": (FILE_CASES["one file"], {"bcc": True}),
    "a Bcc row, no Bcc header": (FILE_CASES["one file"], {"bcc": True, "bcc_header": False}),
    "headers carried over": (FILE_CASES["nine files"], {"previous": PREVIOUS}),
    "headers carried over, no files": (FILE_CASES["no files"], {"previous": PREVIOUS}),
}


def client_mime(kind: str) -> bytes:
    """What a phone sends for a SmartForward: its own header block and the quoted text."""
    head = (
        b"From: Alice <alice@example.com>\r\nTo: bob@example.com\r\n"
        b"Subject: FW: Look at these\r\nMIME-Version: 1.0\r\n"
    )
    if kind == "plain":
        return (
            head
            + b'Content-Type: text/plain; charset="utf-8"\r\nContent-Transfer-Encoding: 8bit\r\n'
            + "\r\nSee below, café.\r\n\r\n> original line\r\n".encode()
        )
    if kind == "as a phone sends it":
        # with the Date and the Message-ID a phone writes: the server then changes no byte of it
        return (
            head
            + b"Date: Mon, 26 Oct 2026 10:00:00 +0000\r\nMessage-ID: <phone-1@example.com>\r\n"
            + b'Content-Type: text/plain; charset="utf-8"\r\nContent-Transfer-Encoding: 8bit\r\n'
            + "\r\nSee below, café.\r\n\r\n> original line\r\n".encode()
        )
    if kind == "no content header":
        return head + b"\r\nforwarded words\r\n"
    if kind == "alternative":
        return (
            head
            + b'Content-Type: multipart/alternative; boundary="alt-1"\r\n\r\n'
            + b"--alt-1\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nplain words\r\n"
            + b"--alt-1\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>html words</p>\r\n"
            + b"--alt-1--\r\n"
        )
    if kind == "a part of its own":
        photo = base64.encodebytes(random.Random(77).randbytes(20_000)).replace(b"\n", b"\r\n")
        return (
            head
            + b'Content-Type: multipart/mixed; boundary="own-1"\r\n\r\n'
            + b"--own-1\r\nContent-Type: text/plain\r\n\r\nthe client's own words\r\n"
            + b"--own-1\r\nContent-Type: image/jpeg; name=own.jpg\r\n"
            + b"Content-Transfer-Encoding: base64\r\n\r\n"
            + photo
            + b"--own-1--\r\n"
        )
    if kind == "a calendar part":
        return (
            head
            + b'Content-Type: multipart/mixed; boundary="cal-1"\r\n\r\n'
            + b"--cal-1\r\nContent-Type: text/plain\r\n\r\nthe invite is below\r\n"
            + b"--cal-1\r\nContent-Type: text/calendar; method=REQUEST\r\n\r\n"
            + b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n--cal-1--\r\n"
        )
    raise AssertionError(kind)


VCALENDAR = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:u-1\r\nSUMMARY:Planning\r\n"
    "DTSTART:20261029T090000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
)

#: (the client's MIME, the source's files, the appointment's METHOD or None)
MERGE_CASES: dict[str, tuple[str, str, str | None]] = {
    "plain client, one file": ("plain", "one file", None),
    "plain client, nine files": ("plain", "nine files", None),
    "plain client, an empty file": ("plain", "an empty file", None),
    "plain client, the edges of a line": ("plain", "the edges of a line", None),
    "plain client, the edges of a piece": ("plain", "the edges of a piece", None),
    "plain client, 3 MiB": ("plain", "3 MiB", None),
    "plain client, inline parts": ("plain", "inline parts", None),
    "plain client, names": ("plain", "names", None),
    "plain client, types": ("plain", "types", None),
    "plain client, types written as they stand": (
        "plain",
        "types the generator writes as they stand",
        None,
    ),
    "no content header": ("no content header", "nine files", None),
    "alternative": ("alternative", "nine files", None),
    "a part of its own": ("a part of its own", "nine files", None),
    "an appointment and files": ("plain", "nine files", "REQUEST"),
    "an appointment alone": ("plain", "no files", "REQUEST"),
    "an appointment, the client has one": ("a calendar part", "one file", "REQUEST"),
    "an appointment, no content header": ("no content header", "no files", "PUBLISH"),
}


def source_view(files: list[F]) -> Any:
    """What the merge reads of the source item: its ``mid`` and its attachment rows."""
    return SimpleNamespace(mid=41, attachments=tuple(rows_of(files)))


def original_message(kind: str) -> tuple[bytes, list[F]]:
    """A message from outside, and the files its attachment rows hold (what delivery stored)."""
    message = EmailMessage()
    message["From"] = f"Olivia ☃ <{SENDER}>"
    message["To"] = f"Alice <{OWNER}>, Bob <{LOCAL}>, " + ", ".join(
        f"user{i}@remote.example" for i in range(6)
    )
    message["Subject"] = "Look at these — café"
    message["Date"] = "Tue, 27 Oct 2026 09:30:00 +0100"
    message["Message-ID"] = f"<orig-{kind.replace(' ', '-')}@remote.example>"
    if kind == "plain, photos":
        message.set_content("The photos are attached.\nSecond line, café.\n")
        for f in blobs([40_000, 70_001, 5, 0, 58]):
            maintype, _, subtype = f.type.partition("/")
            message.add_attachment(f.data, maintype=maintype, subtype=subtype, filename=f.name)
    elif kind == "html with an inline image":
        message.set_content("The menu is in HTML.\n")
        message.add_alternative(
            '<html><body><p>Café <b>menu</b></p><img src="cid:logo@remote.example"></body></html>',
            subtype="html",
        )
        html_part = cast("list[EmailMessage]", message.get_payload())[1]
        html_part.add_related(
            random.Random(31).randbytes(800),
            maintype="image",
            subtype="png",
            cid="<logo@remote.example>",
            filename="logo.png",
        )
        message.add_attachment(
            random.Random(32).randbytes(9000),
            maintype="application",
            subtype="pdf",
            filename="menu.pdf",
        )
    elif kind == "no attachments":
        message.set_content("Just words.\n")
    elif kind == "3 MiB":
        message.set_content("A large one.\n")
        for f in blobs([3 * MIB]):
            message.add_attachment(f.data, maintype="image", subtype="jpeg", filename=f.name)
    else:
        raise AssertionError(kind)
    raw = message.as_bytes()
    # the rows are what delivery stored: the attachments of the reading, in its order
    reading = parse_message(raw)
    return raw, [
        F(a.name, a.content_type, a.content, a.is_inline, a.content_id, None)
        for a in reading.attachments
    ]


#: key -> the digest of the bytes (or the bytes and envelope) a composer makes for a case, recorded
#: 2026-11-07 from the output of the code before the lean composers, which they were
#: proven byte-equal to (the verbatim copies of that code are retired). The ``response:`` lines and
#: ``forward blob io`` were recorded again on 2026-12-30, when the lines above the quoted text
#: began to name people as people read them: ``From: Alice A. <...>`` and ``Cc: Erin, E. <...>``,
#: which had the quotes a header needs. Nothing else in those messages changed.
GOLDEN: dict[str, str] = {
    "compose: no files": "321b1454b9fe9119620c00ad",
    "compose: one file": "efa11381a4979b2751da4d9a",
    "compose: nine files": "3c42663e373f8ba78776bd90",
    "compose: an empty file": "8cab4fd659da2042c27c4e38",
    "compose: the edges of a line": "f5169f59edf97eb010304849",
    "compose: the edges of a piece": "7164a8b3c36f96f1f91f3a82",
    "compose: 3 MiB": "aa2b8020b401f7736abef276",
    "compose: inline parts": "fce3080d785f6675f88c8534",
    "compose: names": "d63279014eec77af1edb1906",
    "compose: types": "1cb4acd5bc3a16c8af791d56",
    "compose: types the generator writes as they stand": "d6d97cee1a874ba1d98dbff5",
    "compose: an HTML body, nine files": "63600560b002da06e60168a1",
    "compose: an HTML body, inline parts": "f50192e2dc658861bccb5944",
    "compose: a Bcc row": "f776f3686dff36df03e632f9",
    "compose: a Bcc row, no Bcc header": "efa11381a4979b2751da4d9a",
    "compose: headers carried over": "b83856ed72a67b9a9cc7dfd7",
    "compose: headers carried over, no files": "f9dbc924a79def8b2f546ddc",
    "merge: plain client, one file": "5cfe372eab0ad8160c3c4ebb",
    "merge: plain client, nine files": "2418578aa4d085ff43b7b6f3",
    "merge: plain client, an empty file": "ca8510361e8ad840dcbae5b8",
    "merge: plain client, the edges of a line": "8a070f3f612288c9be6f7607",
    "merge: plain client, the edges of a piece": "bf03decc19cb678580accfde",
    "merge: plain client, 3 MiB": "f75ce777c11f3f85e283032f",
    "merge: plain client, inline parts": "ad62f250692c8afb85cb0377",
    "merge: plain client, names": "3fc8afc989e928e2f43cd291",
    "merge: plain client, types": "f4ddf85a59261573b2d8aaef",
    "merge: plain client, types written as they stand": "52b1c4a4fb1a6d01a8125b15",
    "merge: no content header": "d890b9478dfca1bd80d035d2",
    "merge: alternative": "ea7b395639f3077abd5ec636",
    "merge: a part of its own": "df7dc43eb139cf492a42e95e",
    "merge: an appointment and files": "c880f1fec132616996c43af4",
    "merge: an appointment alone": "0f9a313d878d03df403b1c43",
    "merge: an appointment, the client has one": "f6538ac63eb992840b1e6f88",
    "merge: an appointment, no content header": "5f3febea9773ab85d0576eb5",
    "inline: plain, photos": "ec2821b2a1ef49e3cbb508e1",
    "inline: html with an inline image": "cd18b357d5e4b0e4219260c1",
    "inline: no attachments": "0be8125ad61aa461c91e4c7e",
    "inline: 3 MiB": "f3dfd509b42858f0393cd8bb",
    "drawn again": "c0e0ebfd86d65f09eccee424",
    "seeded draw": "5a5cb2a0c52a739f60371568",
    "placeholder twice": "bacbc939b602e3332c076336",
    "placeholder nowhere": "a3084a723837b6b62fb10f0b",
    "blob io": "cfd492d4a9463425fd867f54",
    "inline S: plain, photos": "981e92711987a072d013b244",
    "inline S: html with an inline image": "85531dd4ec51027ca002df5f",
    "inline S: no attachments": "9e872b16b6c93a456b1a4bd2",
    "inline S: 3 MiB": "fa5008cff004287eb6f8e4bc",
    "from reading alone": "85531dd4ec51027ca002df5f",
    "response: forward, no files": "0e2df19fc238c7545fb52c19",
    "response: forward, one file": "a6b5658e33e6dfa256b20b64",
    "response: forward, nine files": "768409746dfa9930de5009f4",
    "response: forward, an empty file": "9e7b392960fb5c823c5908b7",
    "response: forward, the edges of a line": "62722d8c82f29814142dd393",
    "response: forward, the edges of a piece": "22e6a0d52d16b0086e264a05",
    "response: forward, 3 MiB": "87c70e3fc37221a239715b39",
    "response: forward, inline parts": "72a4c663b4396a2ad89ac366",
    "response: forward, names": "6a17f65ad26c258687224ae7",
    "response: forward, types": "b56adc36ce3a13c675fa73b0",
    "response: forward, types the generator writes as they stand": "a7ed54064d62b4c5192d1b2e",
    "response: forward, nine files, an HTML original": "dea06bba73b12d4b6097d422",
    "response: forward, inline parts, an HTML original and HTML new text": "6b80d78c902993847dd8dd17",  # noqa: E501
    "response: forward, nine files, plain new text, Cc, Bcc and a receipt": "ab39ccf4cf0bd63bb03eae61",  # noqa: E501
    "response: forward, one file, a whole body and a subject": "d9172b38cc4b752f7020d782",
    "response: forward, nine files, ordinals against the order of the rows": "ee9fa5b7ec601616e04a14fc",  # noqa: E501
    "response: reply, nine files (a reply carries none)": "96a34ab73f88d5a6f3b91478",
    "response: reply all, inline parts (a reply carries none)": "f1fbf3ab0a397cfdb2db2137",
    "forward blob io": "561a865bd5d29d1e84ef4a27",
    "createitem: no files": "8b6340b2c66d19e8cecccab2",
    "createitem: one file": "c5679efe2f327d503a587c81",
    "createitem: nine files": "0887819879b5fa3b3cf0c31b",
    "createitem: an empty file": "04a1a096868194435143a6f2",
    "createitem: the edges of a line": "dc9f880bda4f1274e086864e",
    "createitem: the edges of a piece": "4c26d95d278765c9c6e449b9",
    "createitem: 3 MiB": "31956d68692ad2bb9f762606",
    "createitem: inline parts": "7b9f9ea6e440f4d6ea082f0c",
    "createitem: names": "b298844c06778130e54ba255",
    "createitem: types": "9e12f38832b511a72f3923f0",
    "createitem: types the generator writes as they stand": "159c9fcfe4daa0bc06f18f57",
    "createitem: an HTML body, nine files": "38bbf606218d63cdefe917ea",
    "createitem: a thread, flags, nine files": "896e03f4d23c772519438037",
    "createitem: on behalf of someone": "402a5c80f2e262059c76b51c",
    "createitem: no t:Attachments at all": "1d7f4c5bf83bd545ddf9e514",
    "draftadd: no files": "16efcf63269cc848bbe0bde2",
    "draftadd: one file": "fafc985eecaa7a7112d58a63",
    "draftadd: nine files": "7cacf4eb8bd146b929051ccb",
    "draftadd: an empty file": "36c1652857660a622fe24513",
    "draftadd: the edges of a line": "6ea63b8e6cd9817a3b06d695",
    "draftadd: the edges of a piece": "134eb3e2bbe69b689dc5fd7c",
    "draftadd: 3 MiB": "83441b7ac58685529a0f1b04",
    "draftadd: inline parts": "c4f83b7914444f804d8e4c19",
    "draftadd: names": "3739f25d48772bd957595d7c",
    "draftadd: types": "034baed49225d577e4fa05bd",
    "draftadd: types the generator writes as they stand": "08b4f43ec72ada06af6b8e75",
    "draftadd: an HTML body, nine files": "44d1e2828a63930d1584da36",
    "draftadd: a Bcc and an importance, one file": "b12ee88511df62df45ca4d3f",
    "draftadd: a whole message in the body (nothing composed here)": "3c1a3db705eb593b1e5a5b7f",
}


def _pinned(key: str, value: object) -> None:
    """value is what the code before the lean composers made for key (its digest, recorded)."""
    got = hashlib.sha256(repr(value).encode("utf-8", "surrogatepass")).hexdigest()[:24]
    assert GOLDEN[key] == got, (key, got)


INLINE_CASES = ["plain, photos", "html with an inline image", "no attachments", "3 MiB"]


# --------------------------------------------------------------------------- #
# 1. The bytes, against the code before the item
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("case", list(COMPOSE_CASES))
def test_a_draft_composed_from_its_rows_is_the_bytes_of_the_code_before(
    case: str, fixed_boundary: str, lean: list[int]
) -> None:
    files_of, options = COMPOSE_CASES[case]
    files = files_of()
    item = draft(files, html=options.get("html", False), bcc=options.get("bcc", False))
    keywords: dict[str, Any] = {k: v for k, v in options.items() if k in ("previous", "bcc_header")}

    now = compose.compose_from_store(mailbox_view(), item, **keywords)

    _pinned(f"compose: {case}", now)
    assert lean == [1], "composed through the lean composer"
    assert now.count(b"Content-Transfer-Encoding: base64") >= len(files)
    if files:
        assert FIXED_BOUNDARY.encode() in now


@pytest.mark.parametrize("case", list(MERGE_CASES))
def test_a_smartforward_merge_is_the_bytes_of_the_code_before(
    case: str, fixed_boundary: str, lean: list[int]
) -> None:
    kind, files_case, method = MERGE_CASES[case]
    files = FILE_CASES[files_case]()
    raw = client_mime(kind)
    calendar = None if method is None else (VCALENDAR, method)
    source = source_view(files)

    now = sendmail._merge_forward_attachments(raw, source, calendar)

    _pinned(f"merge: {case}", now)
    assert (now != raw) == bool(files or calendar)
    assert lean == ([1] if files or calendar else [])
    assert now.count(b"Content-Transfer-Encoding: base64") >= len(files)


@pytest.mark.parametrize("case", INLINE_CASES)
def test_a_rule_forward_inline_is_the_bytes_of_the_code_before(
    case: str, fixed_boundary: str, lean: list[int]
) -> None:
    raw, files = original_message(case)
    item = cast("Item", SimpleNamespace(subject="Look at these — café", attachments=rows_of(files)))
    recipients = [REMOTE, "erin@remote.example"]

    now = engine_module._build_forward_inline(mailbox_view(), item, raw, recipients)

    _pinned(f"inline: {case}", now)
    assert lean == [1]
    assert b"Auto-Submitted: auto-forwarded" in now
    if files:
        assert FIXED_BOUNDARY.encode() in now


def _attached(message: EmailMessage) -> list[bytes]:
    """The decoded content of each part of ``message`` that carries a file, in order."""
    return [
        cast("bytes", part.get_payload(decode=True))
        for part in message.walk()
        if not part.is_multipart() and part.get_filename() is not None
    ]


def test_the_files_decode_back_to_what_was_attached_on_each_path(fixed_boundary: str) -> None:
    """An independent check of what the pieces wrote: the parts of each composed message decode to
    the files, in the order of the rows, whatever the policy's line ending (LF for a draft and a
    rule forward, CRLF for a SmartForward)."""
    files = blobs([1, 56, 57, 58, PIECE + 1, 70_000, 0, 3 * MIB], seed=3)
    drafted = parse_bytes(compose.compose_from_store(mailbox_view(), draft(files)), DEFAULT_POLICY)
    merged = parse_bytes(
        sendmail._merge_forward_attachments(client_mime("plain"), source_view(files), None),
        SMTP_POLICY,
    )
    raw, held = original_message("plain, photos")
    forwarded = parse_bytes(
        engine_module._build_forward_inline(
            mailbox_view(),
            cast("Item", SimpleNamespace(subject="S", attachments=rows_of(held))),
            raw,
            [REMOTE],
        ),
        DEFAULT_POLICY,
    )
    assert isinstance(drafted, EmailMessage) and isinstance(merged, EmailMessage)
    assert isinstance(forwarded, EmailMessage)
    assert _attached(drafted) == [f.data for f in files]
    assert _attached(merged) == [f.data for f in files]
    assert _attached(forwarded) == [f.data for f in held]


def test_files_appended_past_the_embedded_ones_are_those_append_attachments_appends(
    fixed_boundary: str,
) -> None:
    """``embedded`` rows are already in the message; the rest go after them, by ordinal (a row
    with no ordinal yet keeps the place it was given): the same rows, in the same order, under the
    same header rules, as ``append_attachments``."""
    rows = rows_of(blobs([300, 301, 302, 303]))
    rows[1].attach_number = 9  # out of order, as a CreateAttachment appends
    rows[3].attach_number = 0
    head = b"From: a@x\r\nTo: b@y\r\nSubject: s\r\nMIME-Version: 1.0\r\n\r\nhello\r\n"
    for embedded in (0, 1, 2, 4):
        eager = parse_bytes(head, SMTP_POLICY)
        lazy = parse_bytes(head, SMTP_POLICY)
        assert isinstance(eager, EmailMessage) and isinstance(lazy, EmailMessage)
        appended = compose.append_attachments(eager, rows, embedded)
        files = compose.AttachedFiles(lazy)
        assert files.append(rows, embedded) is appended
        assert files.as_bytes() == eager.as_bytes(), embedded


def test_append_attachments_and_compose_from_store_keep_their_signatures() -> None:
    """The web's upload steps call them: the eager one is still the eager one."""
    assert list(inspect.signature(compose.append_attachments).parameters) == [
        "message",
        "attachments",
        "embedded",
    ]
    assert list(inspect.signature(compose.compose_from_store).parameters) == [
        "mailbox",
        "item",
        "previous",
        "bcc_header",
    ]
    message = EmailMessage(policy=DEFAULT_POLICY)
    message["From"] = "a@x"
    message.set_content("hi\n")
    assert compose.append_attachments(message, rows_of(blobs([10])), 0) is True
    assert b"Content-Transfer-Encoding: base64" in message.as_bytes()
    assert compose.append_attachments(message, [], 0) is False


# --------------------------------------------------------------------------- #
# 2. The encoder, and the boundary
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("width", [20, 76, 78, 998])
def test_the_pieces_encoder_writes_the_lines_the_standard_library_writes(width: int) -> None:
    """``_encode_base64``: ``width // 4 * 3`` bytes to a line (57 for 76 and 78), every line
    ended; the pieces are cut on whole lines, so any size is the stdlib's text."""
    rng = random.Random(width)
    per_line = width // 4 * 3
    sizes = [0, 1, 2, 3, per_line - 1, per_line, per_line + 1, 2 * per_line, 5 * per_line + 7]
    sizes += [rng.randrange(0, 4000) for _ in range(20)]
    for size in sizes:
        data = rng.randbytes(size)
        expected = stdlib_encode_base64(data, width).encode("ascii")
        assert compose._base64_lines(memoryview(data), per_line, b"\n") == expected, size
        crlf = compose._base64_lines(memoryview(data), per_line, b"\r\n")
        assert crlf == expected.replace(b"\n", b"\r\n"), size
        assert compose._base64_text(data, width) == expected.decode("ascii"), size


def test_no_line_of_base64_starts_with_two_hyphens_so_none_is_a_boundary() -> None:
    """The boundary is chosen against the skeleton, not against the whole text. The generator's
    check is a line of ``--<boundary>`` or ``--<boundary>--``, and a boundary of
    ``_make_boundary``'s shape begins with equals signs and digits: a line of a file's base64 would
    have to start with two hyphens, which the alphabet (``A-Za-z0-9+/=``) cannot. Every other part,
    the client's body for one, is in the skeleton, which is what is checked."""
    rng = random.Random(3)
    shape = re.compile(rb"(?m)^--={15}\d+==(\.\d+)?(--)?\r?$")
    alphabet = set(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=\r\n")
    for _ in range(60):
        text = compose._base64_lines(memoryview(rng.randbytes(rng.randrange(0, 3000))), 57, b"\r\n")
        assert set(text) <= alphabet
        assert not any(line.startswith(b"-") for line in text.split(b"\r\n"))
        assert shape.search(text) is None
    # a boundary the real generator draws is a line of two hyphens and its own shape
    boundary = GENERATOR._make_boundary()
    assert shape.search(f"--{boundary}\r\n".encode()) is not None


def test_a_boundary_that_has_to_be_drawn_again_is_drawn_again_by_the_skeleton(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The body of a part the client wrote holds a line that IS the first boundary the generator
    draws: it draws again (``.0``), whether it reads the skeleton or the whole text, and files
    change nothing about it. The token is fixed so that the first draw is known, on both sides."""
    monkeypatch.setattr(random, "randrange", lambda _n: 123456789)
    first = GENERATOR._make_boundary()
    assert first == "=" * 15 + f"{123456789:019d}" + "=="
    item = draft(FILE_CASES["nine files"]())
    item.body = f"Look:\r\n--{first}\r\nand more\r\n"

    now = compose.compose_from_store(mailbox_view(), item)

    _pinned("drawn again", now)
    assert f'boundary="{first}.0"'.encode() in now


def test_the_random_draws_are_those_of_the_code_before() -> None:
    """Other tests (the rule sends') seed ``random`` to make two runs draw the same boundary: the
    placeholders must not take a draw from it, or the bytes would differ from the code before
    under the same seed."""
    item = draft(FILE_CASES["nine files"]())
    random.seed(20261029)
    now = compose.compose_from_store(mailbox_view(), item)
    _pinned("seeded draw", now)


# --------------------------------------------------------------------------- #
# 3. A placeholder found zero or two times: the long way
# --------------------------------------------------------------------------- #


def _placeholder_line(index: int) -> bytes:
    """The line a file's placeholder is in the skeleton: base64 of ``pyx-file-`` and its number."""
    return base64.b64encode(f"pyx-file-{index:06d}".encode())


def test_a_placeholder_found_twice_falls_back_to_the_code_before_and_warns(
    fixed_boundary: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The client's own part holds the line that stands for the first file. Its place is then
    ambiguous: the message is composed the way it was before the item (the files encoded into the
    tree), and a WARNING says so without naming a file or an address."""
    client = (
        b"From: alice@example.com\r\nTo: secret-recipient@example.com\r\nSubject: FW: x\r\n"
        b"MIME-Version: 1.0\r\nContent-Type: text/plain\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n" + _placeholder_line(0) + b"\r\n"
    )
    files = [F("private-name.pdf", "application/pdf", random.Random(3).randbytes(2000))]
    source = source_view(files)

    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.compose"):
        now = sendmail._merge_forward_attachments(client, source, None)

    _pinned("placeholder twice", now)
    (record,) = [r for r in caplog.records if r.name == "pyexchangeserver.compose"]
    assert record.levelno == logging.WARNING
    text = record.getMessage()
    assert "private-name" not in text and "secret-recipient" not in text and "@" not in text


def test_a_placeholder_found_nowhere_falls_back_to_the_code_before_and_warns(
    monkeypatch: pytest.MonkeyPatch, fixed_boundary: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A generator that does not write the placeholder's line (a change in the standard library,
    here made by hand) is met by the long way as well."""
    original = BYTES_GENERATOR._handle_text
    stand_in = base64.b64encode(b"pyx-file-")[:8].decode()

    def forgetful(self: Any, msg: Any) -> None:
        if isinstance(msg._payload, str) and msg._payload.startswith(stand_in):
            return
        original(self, msg)

    # (the generator writes a part of an unknown type through ``_writeBody``, which is the same
    # function under another name)
    monkeypatch.setattr(email.generator.BytesGenerator, "_handle_text", forgetful)
    monkeypatch.setattr(email.generator.BytesGenerator, "_writeBody", forgetful)
    item = draft(blobs([3000, 4000], seed=9))

    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.compose"):
        now = compose.compose_from_store(mailbox_view(), item)

    _pinned("placeholder nowhere", now)
    (record,) = [r for r in caplog.records if r.name == "pyexchangeserver.compose"]
    assert record.levelno == logging.WARNING
    assert "photo0" not in record.getMessage() and "@" not in record.getMessage()


# --------------------------------------------------------------------------- #
# 4. The files are read one at a time, with blob I/O, and left unloaded
# --------------------------------------------------------------------------- #


@dataclass
class World:
    engine: Engine
    factory: sessionmaker[Session]
    read_engine: Engine
    read_factory: sessionmaker[Session]

    def dispose(self) -> None:
        self.read_engine.dispose()
        self.engine.dispose()


def make_world(path: Path) -> World:
    path.mkdir(parents=True, exist_ok=True)
    url = f"sqlite+pysqlite:///{path / 'world.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        for address in (OWNER, LOCAL):
            create_user(session, address, PASSWORD, display_name=address.split("@")[0].title())
    read_engine = create_read_only_engine(url)
    return World(engine, factory, read_engine, create_read_session_factory(read_engine))


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    made = make_world(tmp_path / "one")
    try:
        yield made
    finally:
        made.dispose()


def _mailbox(session: Session, address: str = OWNER) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def store_draft(world: World, files: list[F]) -> int:
    """File a draft with ``files`` in Alice's Drafts, as the store keeps it (the large files
    written with blob I/O, and let go of by their rows); returns its row id."""
    with session_scope(world.factory) as session:
        drafts = folder_by_role(session, _mailbox(session).id, SpecialFolder.DRAFTS)
        assert drafts is not None
        item = create_item(
            session,
            folder=drafts,
            subject="Photos ☃",
            body="Here are the photos.\n",
            native_body_type=1,
            recipients=people(),
            attachments=rows_of(files),
        )
        session.flush()
        return item.id


def watch_file_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """Every read of a stored file by its row's id (what the composer does for a row that does not
    hold its bytes), as ``(row id, length)``, in order."""
    reads: list[tuple[int, int]] = []
    real = MessageBytes.read_row

    def watching(self: MessageBytes, session: Session, row_id: int) -> bytes | None:
        data = real(self, session, row_id)
        if self is Attachment.content:
            reads.append((row_id, len(data or b"")))
        return data

    monkeypatch.setattr(MessageBytes, "read_row", watching)
    return reads


def test_rows_that_do_not_hold_their_bytes_are_read_one_at_a_time_and_stay_unloaded(
    world: World, monkeypatch: pytest.MonkeyPatch, fixed_boundary: str
) -> None:
    """A draft read from the store has its attachment rows, and a row's ``content`` is deferred:
    the composer reads each one with SQLite's blob I/O when it comes to encode it, lets go of it
    after, and leaves it unloaded on the row: not a list of every row's content at once."""
    files = blobs([300_000, 400_000, 1000, 500_000], seed=21)  # (from 256 KiB: blob I/O writes)
    draft_id = store_draft(world, files)
    reads = watch_file_reads(monkeypatch)
    with session_scope(world.factory) as session:
        item = session.get(Item, draft_id)
        assert item is not None
        rows = list(item.attachments)
        assert not any(Attachment.content.held(row) for row in rows)
        now = compose.compose_from_store(_mailbox(session), item)
        assert not any(Attachment.content.held(row) for row in rows), "left unloaded"

    _pinned("blob io", now)
    assert [length for _id, length in reads] == [len(f.data) for f in files]
    assert len({row_id for row_id, _ in reads}) == len(files), "one read for each row"


def test_rows_that_hold_their_bytes_are_not_read_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft_id = store_draft(world, blobs([10_000, 20_000], seed=22))
    reads = watch_file_reads(monkeypatch)
    with session_scope(world.factory) as session:
        item = session.get(Item, draft_id)
        assert item is not None
        for row in item.attachments:
            _ = row.content
        reads.clear()  # (the reads that loaded them onto their rows)
        compose.compose_from_store(_mailbox(session), item)
    assert reads == []


# --------------------------------------------------------------------------- #
# 5. The memory
# --------------------------------------------------------------------------- #


class Trace:
    """``tracemalloc`` started once the test's own copies exist: what it reads is what the code
    under test allocated above them."""

    def __enter__(self) -> Trace:
        gc.collect()
        tracemalloc.start(1)
        self.base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        return self

    def __exit__(self, *_exc: object) -> None:
        tracemalloc.stop()

    @property
    def peak(self) -> int:
        return tracemalloc.get_traced_memory()[1] - self.base

    @property
    def held(self) -> int:
        return tracemalloc.get_traced_memory()[0] - self.base


def _photos(count: int = 8, size: int = MIB, seed: int = 4) -> list[F]:
    return blobs([size] * count, seed=seed)


EIGHT_MIB = 8 * MIB


def test_composing_a_draft_of_8_mib_of_photos_peaks_at_the_text_and_little_more(
    world: World,
) -> None:
    """``compose_from_store`` with the rows' bytes loaded (the web's upload has just stored them):
    5.6 x the files above the rows before the item (the base64 text in the tree, the generator's
    pieces, the joined text, the buffers), now 1.45 x: the message itself (1.37 x the files) and a
    piece."""
    draft_id = store_draft(world, _photos())
    with session_scope(world.factory) as session:
        item = session.get(Item, draft_id)
        assert item is not None
        for row in item.attachments:
            _ = row.content
        mailbox = _mailbox(session)
        with Trace() as trace:
            out = compose.compose_from_store(mailbox, item)
            peak = trace.peak
    assert len(out) > EIGHT_MIB
    assert peak <= 1.6 * EIGHT_MIB, f"{peak / EIGHT_MIB:.2f} x the files (before the item: 5.6 x)"


def test_composing_a_draft_whose_rows_hold_nothing_reads_a_row_at_a_time(world: World) -> None:
    """The rows are as a fresh session finds them (no ``content`` loaded): each file is read with
    blob I/O, encoded and let go of, so the peak is the message and one file, not the files too.
    The code before the item loaded every row's bytes onto its row and peaked at 6.6 x the files;
    now it is 1.55 x: the message (1.37), the largest file (0.125) and a piece and the first
    compile of the read's statement (about 0.05). So the bound is 1.7 x, not the 1.6 x of rows
    that hold their bytes."""
    draft_id = store_draft(world, _photos())
    with session_scope(world.factory) as session:
        item = session.get(Item, draft_id)
        assert item is not None
        rows = list(item.attachments)
        mailbox = _mailbox(session)
        with Trace() as trace:
            out = compose.compose_from_store(mailbox, item)
            peak = trace.peak
            held = trace.held
        assert not any(Attachment.content.held(row) for row in rows)
    assert len(out) > EIGHT_MIB
    assert peak <= 1.7 * EIGHT_MIB, f"{peak / EIGHT_MIB:.2f} x the files (before the item: 6.6 x)"
    assert held <= len(out) + 0.05 * EIGHT_MIB, "nothing but the message is left"


async def test_a_smartforward_of_a_source_with_8_mib_of_photos_peaks_under_three_times_the_message(
    tmp_path: Path,
) -> None:
    """The whole request, through the EAS app: the read step copies the source's attachments (0.73
    x the message), the merge puts them in the client's MIME, the message is read once for the
    envelope and once for its copies, and stored. Before the item the merge alone peaked at 4.1 x
    the merged message, and the send at 4.9 x; now the send stays under 3 x (2.2 x measured: the
    merged message, the reading of it, and a part in flight). The request (a few KB of quoted
    text) is built before the count starts, and is a phone's: with a Date and a Message-ID, so the
    server stamps nothing. (A client MIME without them makes the send a second copy of the message
    for the stamp, beside the merged one: 3.1 x now, 4.9 x before; the stamp's copy and
    the reading that would drop the envelope's parse are other code's.)"""
    url = f"sqlite+pysqlite:///{tmp_path / 'eas.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, PASSWORD, display_name="Alice")
        create_user(session, LOCAL, PASSWORD, display_name="Bob")
    read_engine = create_read_only_engine(url)
    app = build_eas_app(factory, read_factory=create_read_session_factory(read_engine))
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        source = EmailMessage()
        source["From"] = f"Sam <{SENDER}>"
        source["To"] = OWNER
        source["Subject"] = "Look at these"
        source["Message-ID"] = "<source-1@remote.example>"
        source["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
        source.set_content("Pictures.\n")
        photos = _photos(seed=40)
        for f in photos:
            source.add_attachment(f.data, maintype="image", subtype="jpeg", filename=f.name)
        with session_scope(factory) as session:
            mid = deliver(session, _mailbox(session), source.as_bytes()).mid
        phone = EasClient(client, username=OWNER, password=PASSWORD, device_id="phone-1")

        def request(client_id: str) -> Element:
            forward = Element("ComposeMail", "SmartForward")
            forward.add(Element("ComposeMail", "ClientId", text=client_id))
            forward.add(Element("ComposeMail", "Source")).add(
                Element("ComposeMail", "ItemId", text=str(mid))
            )
            forward.add(Element("ComposeMail", "SaveInSentItems"))
            forward.add(Element("ComposeMail", "Mime", data=client_mime("as a phone sends it")))
            return forward

        await phone.send("SmartForward", request("warm-up"))  # (imports, caches, a first copy)
        asked = request("c-1")
        with Trace() as trace:
            response = await phone.send("SmartForward", asked)
            peak = trace.peak
        assert response is None, "the send was accepted"
        with session_scope(factory) as session:
            sent = folder_by_role(session, _mailbox(session).id, SpecialFolder.SENT)
            assert sent is not None
            copies = list(session.scalars(select(Item).where(Item.folder_id == sent.id)))
            message_size = max(item.size for item in copies)
            assert len(copies) == 2
    finally:
        await client.close()
        read_engine.dispose()
        engine.dispose()
    assert message_size > EIGHT_MIB
    assert peak <= 3.0 * message_size, f"{peak / message_size:.2f} x the message (before: 4.9 x)"


# --------------------------------------------------------------------------- #
# 6. One whole parse fewer
# --------------------------------------------------------------------------- #


def _rule(world: World, actions: list[dict[str, Any]]) -> None:
    with session_scope(world.factory) as session:
        session.add(
            InboxRule(
                mailbox_id=_mailbox(session).id,
                rule_id="rule-1",
                display_name="rule",
                priority=0,
                is_enabled=True,
                is_stop=False,
                conditions_json=json.dumps(
                    {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps(actions),
            )
        )


FROM_OUTSIDE: dict[str, Any] = {
    "peer_ip": "203.0.113.9",
    "helo": "relay.remote.example",
    "mail_from": SENDER,
}


def _mail_with_photos(count: int, size: int) -> bytes:
    message = EmailMessage()
    message["From"] = f"Olivia <{SENDER}>"
    message["To"] = OWNER
    message["Subject"] = "Photos"
    message["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    message["Message-ID"] = f"<{secrets.token_hex(6)}@remote.example>"
    message.set_content("The photos are attached.\n")
    for f in _photos(count, size, seed=50):
        message.add_attachment(f.data, maintype="image", subtype="jpeg", filename=f.name)
    return message.as_bytes()


def test_an_inline_rule_forward_does_not_parse_the_original_to_compose(world: World) -> None:
    """The delivery has read the message once; the forward's preamble (From, Date, Subject, To) and
    its body are in that reading. The builder parsed the original again, decoding every photo, for
    them. Now it takes the reading the delivery holds, and the message it makes is the same."""
    _rule(world, [{"forward": [REMOTE]}])
    handler = InboundHandler(world.factory)

    with lock_probe() as probe:
        handler._deliver([OWNER], _mail_with_photos(3, 400_000), **FROM_OUTSIDE)

    composing = [
        op for op in probe.whole_parses() if any("_build_forward_inline" in f for f in op.stack)
    ]
    assert composing == [], [op.describe() for op in composing]
    with session_scope(world.factory) as session:
        (row,) = session.scalars(select(OutboundMessage)).all()
        assert str(row.state) == "queued" and json.loads(row.envelope_to) == [REMOTE]
        assert b"---------- Forwarded message ----------" in (row.mime_blob or b"")


def light(reading: Any) -> Any:
    """What the delivery hands a pending forward of its reading: the message's own fields and
    bodies, without the attachments (the forward takes those from the rows)."""
    return dataclasses.replace(reading, attachments=[])


def test_the_forward_made_from_the_reading_is_the_one_made_from_the_bytes(
    fixed_boundary: str,
) -> None:
    """From the delivery's reading and from the stored message (the relay's way, which has no
    reading), the inline forward is the same bytes, for every kind of original."""
    for case in INLINE_CASES:
        raw, files = original_message(case)
        item = cast("Item", SimpleNamespace(subject="S", attachments=rows_of(files)))
        from_reading = engine_module._build_forward_inline(
            mailbox_view(), item, raw, [REMOTE], light(parse_message(raw))
        )
        from_bytes = engine_module._build_forward_inline(mailbox_view(), item, raw, [REMOTE])
        assert from_reading == from_bytes, case
        _pinned(f"inline S: {case}", from_reading)


def test_a_reading_that_is_not_of_these_bytes_is_not_used(fixed_boundary: str) -> None:
    """A reading made of other bytes (here, of a message of another size) is left alone: the
    original is read from its bytes, as the relay does."""
    raw, files = original_message("plain, photos")
    other, _ = original_message("no attachments")
    item = cast("Item", SimpleNamespace(subject="S", attachments=rows_of(files)))
    wrong = light(parse_message(other))
    got = engine_module._build_forward_inline(mailbox_view(), item, raw, [REMOTE], wrong)
    assert got == engine_module._build_forward_inline(mailbox_view(), item, raw, [REMOTE])


# --------------------------------------------------------------------------- #
# 7. What the caller of an inbound delivery holds while a rule's send is composed
# --------------------------------------------------------------------------- #


def _alive_at_composing(
    world: World,
    recipients: list[str],
    raw: bytes,
    config: Config | None = None,
    **peer: Any,
) -> dict[str, Any]:
    """Deliver ``raw`` and report what was alive when the delivery's caller started composing the
    sends it recorded: the traced memory above the start of the delivery, the readings alive, and
    the peak of the composing."""
    seen: dict[str, Any] = {}
    # (the composing is steps: the delivery runs `compose_pending_sends_steps` after
    # its commit, and this watches them from their first step to their end)
    real = pendingsend_module.compose_pending_sends_steps

    def watching(*args: Any, **kwargs: Any) -> Steps[None]:
        gc.collect()
        seen["held"] = tracemalloc.get_traced_memory()[0] - seen["base"]
        seen["readings"] = sum(1 for o in gc.get_objects() if type(o) is PreparedDelivery)
        tracemalloc.reset_peak()
        yield from real(*args, **kwargs)
        seen["peak"] = tracemalloc.get_traced_memory()[1] - seen["base"]

    handler = InboundHandler(world.factory, config=config)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pendingsend_module, "compose_pending_sends_steps", watching)
        gc.collect()
        tracemalloc.start(1)
        try:
            seen["base"] = tracemalloc.get_traced_memory()[0]
            handler._deliver(recipients, raw, **(peer or FROM_OUTSIDE))
        finally:
            tracemalloc.stop()
    return seen


def test_the_caller_lets_go_of_the_reading_before_a_forward_is_composed(world: World) -> None:
    """A rule that forwards the original as an attachment uses the message the delivery held (the
    pending send keeps it) and nothing of the reading: the decoded photos (0.73 x the message) and
    the reading itself are let go before the composing starts. Before the item they were alive
    through it."""
    _rule(world, [{"forwardAsAttachment": [REMOTE]}])
    raw = _mail_with_photos(8, MIB)
    seen = _alive_at_composing(world, [OWNER], raw)
    assert seen["readings"] == 0, "the delivery's reading is not alive"
    # what is alive is the stored message, which the pending send holds, and small things
    assert seen["held"] <= 1.25 * len(raw), f"{seen['held'] / len(raw):.2f} x the message"


def test_the_caller_lets_go_of_the_srs_copy_before_the_sends_are_composed(world: World) -> None:
    """A message for a local mailbox and for an SRS return path at once: the copy the relay will be
    queued is made before the transaction, and nothing of the composing uses it. What is alive when
    the composing starts is the stored message, which the pending send holds (the very bytes), and
    not the SRS copy or the reading."""
    _rule(world, [{"forwardAsAttachment": [REMOTE]}])
    config = Config(
        srs_secret="item-2-11-srs-secret", srs_domain="example.com", authserv_id=AUTHSERV_ID
    )
    bounce_to = srs_forward(SENDER, "example.com", "item-2-11-srs-secret")
    # an Authentication-Results of ours, which the delivery strips: the SRS copy is then a copy of
    # its own, not the message the SMTP session handed over
    raw = f"Authentication-Results: {AUTHSERV_ID}; spf=pass\r\n".encode() + _mail_with_photos(
        8, MIB
    )
    seen = _alive_at_composing(
        world,
        [OWNER, bounce_to],
        raw,
        config,
        peer_ip="203.0.113.9",
        helo="relay.remote.example",
        mail_from=None,
    )
    assert seen["readings"] == 0
    assert seen["held"] <= 1.25 * len(raw), f"{seen['held'] / len(raw):.2f} x the message"


# --------------------------------------------------------------------------- #
# 7b. An inline forward made from its reading does not hold the original's bytes
# --------------------------------------------------------------------------- #


def _recorded_sends(world: World, actions: list[dict[str, Any]], raw: bytes) -> list[Any]:
    """The pending sends the delivery's caller is handed to compose, for ``raw`` delivered under a
    rule with ``actions`` (they are composed as usual). Each is what the caller was handed, as it
    was then: its facts are taken by whoever composes it (nothing else holds
    them afterwards), so they are noted before it is composed."""
    _rule(world, actions)
    seen: list[Any] = []
    # (the composing is steps: the delivery runs `compose_sends_steps`)
    real = pendingsend_module.compose_sends_steps

    def watching(factory: Any, sends: Any, **kwargs: Any) -> Steps[None]:
        seen.extend(SimpleNamespace(row_id=s.row_id, spec=s.spec, held=s.held) for s in sends)
        yield from real(factory, sends, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pendingsend_module, "compose_sends_steps", watching)
        InboundHandler(world.factory)._deliver([OWNER], raw, **FROM_OUTSIDE)
    return seen


def _stored_size(world: World) -> int:
    with session_scope(world.factory) as session:
        folder = folder_by_role(session, _mailbox(session).id, SpecialFolder.INBOX)
        assert folder is not None
        item = session.scalar(select(Item).where(Item.folder_id == folder.id))
        assert item is not None
        return len(item.mime_blob or b"")


def test_an_inline_forward_with_its_reading_is_recorded_without_the_original_bytes(
    world: World,
) -> None:
    """The builder reads the preamble and the body from the reading and the files from the rows, and
    not one byte of the original itself: the pending send does not carry them (about 1 x the
    message was held through the composing), only their length, which the large-message slot is
    sized by."""
    raw = _mail_with_photos(3, 400_000)
    (send,) = _recorded_sends(world, [{"forward": [REMOTE]}], raw)
    held = send.held

    assert held.raw == b""
    assert held.original is not None and held.original.attachments == []
    assert held.size == held.original.size == _stored_size(world) > len(raw)
    assert held.source_size == held.size
    assert [len(a.content or b"") for a in held.attachments] == [400_000] * 3
    # and the forward that was composed from it is the one the original's bytes would give
    with session_scope(world.factory) as session:
        (row,) = session.scalars(select(OutboundMessage)).all()
        assert str(row.state) == "queued" and b"Forwarded message" in (row.mime_blob or b"")


def test_a_forward_as_an_attachment_still_carries_the_message(world: World) -> None:
    """Its builder reads the original's bytes (they are the nested message), so the pending send
    holds them as it did, and the size is the length of what it holds."""
    raw = _mail_with_photos(1, 300_000)
    (send,) = _recorded_sends(world, [{"forwardAsAttachment": [REMOTE]}], raw)
    assert len(send.held.raw) == _stored_size(world) and send.held.original is None
    assert send.held.size is None and send.held.source_size == len(send.held.raw)


def test_the_slot_of_an_inline_forward_is_sized_by_the_length_it_carries(world: World) -> None:
    """``_slot_size`` was asked for ``len(held.raw)``, which is nothing now: a forward of megabytes
    would take no slot. It is asked for the carried length (a third more, for the 8-bit parts that
    become base64), as before."""
    raw = _mail_with_photos(3, 400_000)
    asked: list[int] = []

    def watching(size: int) -> Steps[None]:
        # (the wait for the slot is `need_slot`; nothing is waited for here)
        asked.append(size)
        yield from ()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pendingsend_module, "need_slot", watching)
        (send,) = _recorded_sends(world, [{"forward": [REMOTE]}], raw)
    assert send.held.raw == b""
    assert asked == [send.held.size + send.held.size // 3]


def test_the_composing_of_an_inline_forward_starts_without_the_original_in_memory(
    world: World,
) -> None:
    """At the start of the composing what is alive is the decoded files, which the forward is made
    of and the pending send holds, and small things: not the original message (1.0 x) beside them.
    8 MiB of photos: 1.8 x the message was alive there before (the message and the files)."""
    _rule(world, [{"forward": [REMOTE]}])
    raw = _mail_with_photos(8, MIB)
    seen = _alive_at_composing(world, [OWNER], raw)
    assert seen["readings"] == 0
    assert seen["held"] <= 0.85 * len(raw), f"{seen['held'] / len(raw):.2f} x the message"


def test_the_builder_composes_from_a_reading_alone_and_never_parses_nothing(
    fixed_boundary: str,
) -> None:
    """With no bytes of the original (``b""``) the builder trusts the reading it is given, which
    the caller has matched to the length it carries, and makes the forward the bytes would make.
    With neither it refuses: a parse of nothing would be a forward with no sender, no subject and
    no text."""
    raw, files = original_message("html with an inline image")
    item = cast("Item", SimpleNamespace(subject="S", attachments=rows_of(files)))
    reading = light(parse_message(raw))

    from_reading_alone = engine_module._build_forward_inline(
        mailbox_view(), item, b"", [REMOTE], reading
    )

    _pinned("from reading alone", from_reading_alone)
    with pytest.raises(ValueError, match="original"):
        engine_module._build_forward_inline(mailbox_view(), item, b"", [REMOTE])


def test_a_reading_is_matched_to_the_original_by_the_length_the_pending_send_carries(
    fixed_boundary: str,
) -> None:
    """``compose_pending`` composes an inline forward from a send that carries no bytes only if the
    length it carries is the length the reading was made of; a reading of other bytes is a send it
    cannot compose (the row fails, the relay does not retry what is wrong with it)."""
    from pyexchangeserver.pendingsend import ComposeSpec, HeldAttachment, HeldFacts, PendingAction
    from pyexchangeserver.rules.engine import compose_pending

    raw, files = original_message("plain, photos")
    reading = light(parse_message(raw))
    held_files = tuple(
        HeldAttachment(i, f.name, f.type, f.cid, f.location, f.inline, f.data)
        for i, f in enumerate(files)
    )
    spec = ComposeSpec(PendingAction.FORWARD, (REMOTE,), 1, "token")

    def composed(held: HeldFacts) -> bytes:
        return compose_pending(spec, held)

    carried = HeldFacts(OWNER, b"", "S", held_files, original=reading, size=len(raw))
    with_bytes = HeldFacts(OWNER, raw, "S", held_files)
    assert composed(carried) == composed(with_bytes)
    assert carried.source_size == len(raw) and with_bytes.source_size == len(raw)
    with pytest.raises(ValueError, match="original"):
        composed(HeldFacts(OWNER, b"", "S", held_files, original=reading, size=len(raw) + 1))
    with pytest.raises(ValueError, match="original"):
        composed(HeldFacts(OWNER, b"", "S", held_files))


# --------------------------------------------------------------------------- #
# 7c. The other three composers: ForwardItem, CreateItem from fields, the EAS draft Add
# --------------------------------------------------------------------------- #
#
# Three more places put each file into an ``EmailMessage`` tree as base64 text and serialized the
# tree: the forward a ForwardItem asks for (``ews/responses.py``), a CreateItem from a t:Message's
# fields (``ews/operations/createitem.py``, ``_compose_mime``) and a draft added over Sync
# (``eas/dataclasses/email.py``, ``EmailClass.create``). Now they use ``compose.AttachedFiles``.


def response_context(mailbox: Any = None) -> EwsContext:
    """What ``compose_response`` reads of the request's context: who the caller may send as (the
    owner, as the access context answers an ordinary caller) and whose mailbox it is."""
    box = (
        SimpleNamespace(owner=SimpleNamespace(primary_address=OWNER, addresses=()))
        if mailbox is None
        else mailbox
    )
    access = SimpleNamespace(send_identity=lambda _requested: (OWNER, None))
    return cast("EwsContext", SimpleNamespace(access=access, mailbox=box))


def _recipients_element(parent: ET.Element, tag: str, addresses: tuple[str, ...]) -> None:
    if not addresses:
        return
    container = ET.SubElement(parent, tag)
    for address in addresses:
        box = ET.SubElement(container, "Mailbox")
        ET.SubElement(box, "Name").text = address.split("@")[0].title()
        ET.SubElement(box, "EmailAddress").text = address


def response_request(
    name: str = "ForwardItem",
    *,
    to: tuple[str, ...] = (REMOTE,),
    cc: tuple[str, ...] = (),
    bcc: tuple[str, ...] = (),
    subject: str | None = None,
    new_body: tuple[str, str] | None = None,
    body: tuple[str, str] | None = None,
    receipt: bool = False,
) -> ET.Element:
    """A t:ReplyToItem / t:ReplyAllToItem / t:ForwardItem as a client sends it (the tags are
    matched by their local names)."""
    request = ET.Element(name)
    _recipients_element(request, "ToRecipients", to)
    _recipients_element(request, "CcRecipients", cc)
    _recipients_element(request, "BccRecipients", bcc)
    if subject is not None:
        ET.SubElement(request, "Subject").text = subject
    for tag, content in (("NewBodyContent", new_body), ("Body", body)):
        if content is not None:
            node = ET.SubElement(request, tag)
            node.set("BodyType", content[0])
            node.text = content[1]
    if receipt:
        ET.SubElement(request, "IsReadReceiptRequested").text = "true"
    return request


def response_original(files: list[F], *, html: bool = False, reverse: bool = False) -> Item:
    """The message a response answers, as the store holds it: fields and rows, not in any session.
    With ``reverse`` the ordinals run against the order the rows are listed in."""
    item = draft(files, html=html)
    item.message_class = "IPM.Note"
    item.internet_message_id = "<original-1@remote.example>"
    item.date_sent = datetime(2026, 10, 27, 8, 30, tzinfo=UTC)
    if reverse:
        numbers = reversed(range(len(item.attachments)))
        for number, row in zip(numbers, item.attachments, strict=True):
            row.attach_number = number
    return item


#: (the element, the files the original holds, how the original is made, how the request is made)
RESPONSE_CASES: dict[str, tuple[str, Callable[[], list[F]], dict[str, Any], dict[str, Any]]] = {
    f"forward, {name}": ("ForwardItem", files, {}, {}) for name, files in FILE_CASES.items()
}
RESPONSE_CASES |= {
    "forward, nine files, an HTML original": (
        "ForwardItem",
        FILE_CASES["nine files"],
        {"html": True},
        {},
    ),
    "forward, inline parts, an HTML original and HTML new text": (
        "ForwardItem",
        FILE_CASES["inline parts"],
        {"html": True},
        {"new_body": ("HTML", "<p>Look, <b>café</b></p>")},
    ),
    "forward, nine files, plain new text, Cc, Bcc and a receipt": (
        "ForwardItem",
        FILE_CASES["nine files"],
        {},
        {
            "cc": ("erin@remote.example",),
            "bcc": ("sam@remote.example",),
            "new_body": ("Text", "FYI, café"),
            "receipt": True,
        },
    ),
    "forward, one file, a whole body and a subject": (
        "ForwardItem",
        FILE_CASES["one file"],
        {},
        {"subject": "Fwd: your photos", "body": ("Text", "Just this, café.\r\n")},
    ),
    "forward, nine files, ordinals against the order of the rows": (
        "ForwardItem",
        FILE_CASES["nine files"],
        {"reverse": True},
        {},
    ),
    "reply, nine files (a reply carries none)": ("ReplyToItem", FILE_CASES["nine files"], {}, {}),
    "reply all, inline parts (a reply carries none)": (
        "ReplyAllToItem",
        FILE_CASES["inline parts"],
        {"html": True},
        {"to": ()},
    ),
}


@pytest.mark.parametrize("case", list(RESPONSE_CASES))
def test_a_response_composed_for_ews_is_the_bytes_of_the_code_before(
    case: str, fixed_boundary: str, lean: list[int]
) -> None:
    name, files_of, original_options, request_options = RESPONSE_CASES[case]
    files = files_of()
    original = response_original(files, **original_options)
    request = response_request(name, **request_options)
    ctx = response_context()

    now = ews_responses.compose_response(ctx, request, name, original)

    _pinned(f"response: {case}", (now.raw, now.envelope))
    assert lean == [1], "composed through the lean composer"
    if name == "ForwardItem":
        assert now.raw.count(b"Content-Transfer-Encoding: base64") >= len(files)
        if files:
            assert FIXED_BOUNDARY.encode() in now.raw
    else:
        assert not any(f.name.encode() in now.raw for f in files if f.name), "a reply has no file"


def test_a_forward_carries_the_originals_files_in_the_order_of_their_ordinals(
    fixed_boundary: str,
) -> None:
    """An independent check of what the pieces wrote: the parts decode to the files, in the order
    of the rows' ordinals, which here run against the order the rows are listed in."""
    files = blobs([1, 56, 57, 58, PIECE + 1, 70_000, 0, 300], seed=5)
    original = response_original(files, reverse=True)
    composed = ews_responses.compose_response(
        response_context(), response_request(), "ForwardItem", original
    )
    parsed = parse_bytes(composed.raw, DEFAULT_POLICY)
    assert isinstance(parsed, EmailMessage)
    assert _attached(parsed) == [f.data for f in reversed(files)]


def test_a_forward_hands_the_composer_the_originals_own_rows_in_ordinal_order() -> None:
    """The copies the code before made (every row with its bytes, for the composer to encode) were
    read by nothing but the composer, and loading each row's bytes onto the original's row held
    them for the life of the session. The composer takes the rows themselves, as they are: it reads
    each one's bytes when it comes to encode it, and leaves the row as it was."""
    original = response_original(blobs([10, 20, 30, 40]), reverse=True)

    handed = ews_responses._forwarded_attachments(original)

    assert [row.attach_number for row in handed] == [0, 1, 2, 3]
    assert all(any(row is own for own in original.attachments) for row in handed)


def test_a_forward_reads_the_originals_files_one_at_a_time_and_leaves_the_rows_unloaded(
    world: World, monkeypatch: pytest.MonkeyPatch, fixed_boundary: str
) -> None:
    """The original is read from the store, so its rows do not hold their bytes. The forward reads
    each file with SQLite's blob I/O when it comes to encode it, and the row stays unloaded; the
    code before loaded every row's bytes onto the row first (and the copies carried them)."""
    files = blobs([300_000, 400_000, 1000, 500_000], seed=23)  # (from 256 KiB: blob I/O writes)
    original_id = store_draft(world, files)
    reads = watch_file_reads(monkeypatch)
    with session_scope(world.factory) as session:
        original = session.get(Item, original_id)
        assert original is not None
        rows = list(original.attachments)
        assert not any(Attachment.content.held(row) for row in rows)
        ctx = response_context(_mailbox(session))
        request = response_request()

        now = ews_responses.compose_response(ctx, request, "ForwardItem", original)

        assert not any(Attachment.content.held(row) for row in rows), "left unloaded"

    _pinned("forward blob io", (now.raw, now.envelope))
    assert [length for _id, length in reads] == [len(f.data) for f in files]
    assert len({row_id for row_id, _ in reads}) == len(files), "one read for each row"


def test_a_forward_of_a_message_with_8_mib_of_photos_peaks_at_the_message_and_little_more(
    world: World,
) -> None:
    """``compose_response`` for a ForwardItem, the original's rows as a fresh session finds them
    (the bytes not loaded): the code before loaded every row's bytes onto the original and put the
    base64 text in the tree, and peaked at 6.64 x the files (and left 2.4 x alive: the message and
    the original's rows, now loaded); now the message (1.37 x the files), the largest file and a
    piece: 1.57 x, and the bound is the 1.7 x of a draft composed from unloaded rows. With the rows
    loaded already it was 5.63 x and is 1.44 x. The request is built before the count starts."""
    original_id = store_draft(world, _photos(seed=24))
    with session_scope(world.factory) as session:
        original = session.get(Item, original_id)
        assert original is not None
        rows = list(original.attachments)
        ctx = response_context(_mailbox(session))
        request = response_request()
        with Trace() as trace:
            composed = ews_responses.compose_response(ctx, request, "ForwardItem", original)
            peak = trace.peak
            held = trace.held
        unloaded = not any(Attachment.content.held(row) for row in rows)
    assert len(composed.raw) > EIGHT_MIB
    assert peak <= 1.7 * EIGHT_MIB, f"{peak / EIGHT_MIB:.2f} x the files (before the item: 6.6 x)"
    assert held <= len(composed.raw) + 0.05 * EIGHT_MIB, "nothing but the message is left"
    assert unloaded


def send_identity(sender: str | None = None) -> EwsSendIdentity:
    """What ``_compose_mime`` reads of the caller's identity: the From, and the Sender when the
    caller sends on behalf of someone."""
    return cast(
        "EwsSendIdentity", SimpleNamespace(send_identity=lambda _requested: (OWNER, sender))
    )


def message_element(
    files: list[F],
    *,
    html: bool = False,
    attachments: bool = True,
    threaded: bool = False,
    flags: bool = False,
) -> ET.Element:
    """A t:Message as a client sends it to CreateItem: its fields, and its files as
    t:FileAttachment (the tags are matched by their local names)."""
    message = ET.Element("Message")
    ET.SubElement(message, "Subject").text = "Photos ☃"
    sender = ET.SubElement(ET.SubElement(message, "From"), "Mailbox")
    ET.SubElement(sender, "EmailAddress").text = OWNER
    _recipients_element(message, "ToRecipients", (LOCAL, REMOTE))
    _recipients_element(message, "CcRecipients", ("erin@remote.example",))
    _recipients_element(message, "ReplyTo", ("reply@remote.example",))
    body = ET.SubElement(message, "Body")
    body.set("BodyType", "HTML" if html else "Text")
    body.text = "<p>Here are the <b>photos</b>, café.</p>\n" if html else "Here are the photos.\n"
    if threaded:
        ET.SubElement(message, "References").text = "<a@x> <b@x>"
        ET.SubElement(message, "InReplyTo").text = "<b@x>"
    if flags:
        ET.SubElement(message, "Importance").text = "High"
        ET.SubElement(message, "Sensitivity").text = "Private"
        ET.SubElement(message, "IsReadReceiptRequested").text = "true"
    if attachments:
        container = ET.SubElement(message, "Attachments")
        for f in files:
            node = ET.SubElement(container, "FileAttachment")
            ET.SubElement(node, "Name").text = f.name
            ET.SubElement(node, "ContentType").text = f.type
            if f.cid:
                ET.SubElement(node, "ContentId").text = f.cid
            if f.location:
                ET.SubElement(node, "ContentLocation").text = f.location
            if f.inline:
                ET.SubElement(node, "IsInline").text = "true"
            ET.SubElement(node, "Content").text = base64.b64encode(f.data).decode("ascii")
    return message


def _row_fields(rows: list[Attachment] | None) -> list[tuple[Any, ...]] | None:
    """What a row holds, to compare the rows two compositions decoded."""
    if rows is None:
        return None
    return [
        (
            r.attach_number,
            r.name,
            r.content_type,
            r.content_id,
            r.content_location,
            r.is_inline,
            r.size,
            r.content,
        )
        for r in rows
    ]


MESSAGE_CASES: dict[str, tuple[Callable[[], list[F]], dict[str, Any]]] = {
    name: (files, {}) for name, files in FILE_CASES.items()
}
MESSAGE_CASES |= {
    "an HTML body, nine files": (FILE_CASES["nine files"], {"html": True}),
    "a thread, flags, nine files": (FILE_CASES["nine files"], {"threaded": True, "flags": True}),
    "on behalf of someone": (FILE_CASES["one file"], {"sender": "boss@example.com"}),
    "no t:Attachments at all": (FILE_CASES["no files"], {"attachments": False}),
}


@pytest.mark.parametrize("case", list(MESSAGE_CASES))
def test_a_createitem_from_fields_is_the_bytes_of_the_code_before(
    case: str, fixed_boundary: str, lean: list[int]
) -> None:
    files_of, options = MESSAGE_CASES[case]
    files = files_of()
    identity = send_identity(options.get("sender"))
    message = message_element(files, **{k: v for k, v in options.items() if k != "sender"})

    now_raw, now_rows = createitem._compose_mime(identity, message)

    _pinned(f"createitem: {case}", (now_raw, _row_fields(now_rows)))
    assert (now_rows is None) == (not options.get("attachments", True))
    assert lean == [1], "composed through the lean composer"
    assert now_raw.count(b"Content-Transfer-Encoding: base64") >= len(files)
    if files:
        assert FIXED_BOUNDARY.encode() in now_raw


def test_an_attachment_the_store_cannot_keep_is_refused_before_anything_is_composed(
    lean: list[int],
) -> None:
    message = message_element(blobs([10]))
    attachments = message.find("Attachments")
    assert attachments is not None
    ET.SubElement(attachments, "ItemAttachment")  # the store keeps files by value only

    with pytest.raises(createitem._RefusedError) as now:
        createitem._compose_mime(send_identity(), message)

    assert now.value.code == "ErrorInvalidArgument"
    assert lean == []


def test_a_createitem_from_fields_with_8_mib_of_photos_peaks_at_the_rows_and_the_message(
    lean: list[int],
) -> None:
    """The files are decoded from the request's t:Content (the rows the saved item is given, 1.0 x
    the files) and written into the message (1.37 x): the code before put their base64 text in
    the tree as well and peaked at 6.6 x the files (6.8 x the first time it ran in a process); now
    it is the rows, the message and a piece (2.43 x). The request is built before the count
    starts."""
    message = message_element(_photos(seed=26))
    with Trace() as trace:
        raw, rows = createitem._compose_mime(send_identity(), message)
        peak = trace.peak
    assert rows is not None and len(rows) == 8
    assert len(raw) > EIGHT_MIB
    assert peak <= 2.7 * EIGHT_MIB, f"{peak / EIGHT_MIB:.2f} x the files (before the item: 6.6 x)"
    assert lean == [1]


def sync_attachment(f: F, client_id: str) -> Element:
    """One ``airsyncbase:Attachments > Add`` as a device sends it: the bytes are WBXML OPAQUE."""
    add = Element("AirSyncBase", "Add")
    add.add(Element("AirSyncBase", "ClientId", text=client_id))
    add.add(Element("AirSyncBase", "Method", text="1"))
    if f.type:
        add.add(Element("AirSyncBase", "ContentType", text=f.type))
    if f.cid:
        add.add(Element("AirSyncBase", "ContentId", text=f.cid))
    if f.location:
        add.add(Element("AirSyncBase", "ContentLocation", text=f.location))
    add.add(Element("AirSyncBase", "Content", data=f.data))
    if f.name:
        add.add(Element("AirSyncBase", "DisplayName", text=f.name))
    if f.inline:
        add.add(Element("AirSyncBase", "IsInline", text="1"))
    return add


def sync_draft(
    files: list[F],
    *,
    html: bool = False,
    bcc: bool = False,
    importance: str | None = None,
    mime: bool = False,
) -> Element:
    """A draft as a device adds it over Sync: its fields (or a whole message in the body, Type 4)
    and its files."""
    app = Element("AirSync", "ApplicationData")
    if mime:
        whole = EmailMessage()
        whole["From"] = OWNER
        whole["To"] = f"Bob <{LOCAL}>"
        whole["Subject"] = "A whole message"
        whole.set_content("The device composed this one itself.\n")
        holder = app.add(Element("AirSyncBase", "Body"))
        holder.add(Element("AirSyncBase", "Type", text="4"))
        holder.add(Element("AirSyncBase", "Data", data=whole.as_bytes()))
    else:
        app.add(Element("Email", "To", text=f"Bob <{LOCAL}>, {REMOTE}"))
        app.add(Element("Email", "Cc", text="Erin <erin@remote.example>"))
        if bcc:
            app.add(Element("Email2", "Bcc", text="Sam <secret@remote.example>"))
        app.add(Element("Email", "ReplyTo", text="reply@remote.example"))
        app.add(Element("Email", "Subject", text="Photos ☃"))
        holder = app.add(Element("AirSyncBase", "Body"))
        holder.add(Element("AirSyncBase", "Type", text="2" if html else "1"))
        text = "<p>Here are the <b>photos</b>, café.</p>\n" if html else "Here are the photos.\n"
        holder.add(Element("AirSyncBase", "Data", text=text))
        if importance is not None:
            app.add(Element("Email", "Importance", text=importance))
    if files:
        container = app.add(Element("AirSyncBase", "Attachments"))
        for index, f in enumerate(files):
            container.add(sync_attachment(f, f"client-{index}"))
    return app


DRAFT_ADD_CASES: dict[str, tuple[Callable[[], list[F]], dict[str, Any]]] = {
    name: (files, {}) for name, files in FILE_CASES.items()
}
DRAFT_ADD_CASES |= {
    "an HTML body, nine files": (FILE_CASES["nine files"], {"html": True}),
    "a Bcc and an importance, one file": (FILE_CASES["one file"], {"bcc": True, "importance": "2"}),
    "a whole message in the body (nothing composed here)": (FILE_CASES["one file"], {"mime": True}),
}


def _drafts_folder(session: Session) -> Folder:
    drafts = folder_by_role(session, _mailbox(session).id, SpecialFolder.DRAFTS)
    assert drafts is not None
    return drafts


@pytest.mark.parametrize("case", list(DRAFT_ADD_CASES))
def test_a_draft_added_over_sync_is_the_bytes_of_the_code_before(
    case: str,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    fixed_boundary: str,
    lean: list[int],
) -> None:
    """What the Add hands to ``deliver`` to be stored is the message, byte for byte, and the
    answers for the attachments are the same."""
    files_of, options = DRAFT_ADD_CASES[case]
    files = files_of()
    handed: dict[str, list[bytes]] = {"now": []}
    real = eas_email.deliver

    def recording(key: str) -> Callable[..., Item]:
        def deliver_through(session: Session, mailbox: Mailbox, raw: bytes, **kwargs: Any) -> Item:
            handed[key].append(raw)
            return real(session, mailbox, raw, **kwargs)

        return deliver_through

    monkeypatch.setattr(eas_email, "deliver", recording("now"))
    answered_now: list[eas_email.AddedAttachment] = []
    app = sync_draft(files, **options)
    with session_scope(world.factory) as session:
        drafts = _drafts_folder(session)
        now = eas_email.EmailClass().create(session, drafts, app, answered_now)
        assert now is not None

    assert len(handed["now"]) == 1
    _pinned(f"draftadd: {case}", handed["now"])
    ids = [(a.client_id, a.attach_number) for a in answered_now]
    assert [client_id for client_id, _number in ids] == [f"client-{i}" for i in range(len(files))]
    composed_here = not options.get("mime", False)
    assert lean == ([1] if composed_here else [])
    if composed_here:
        assert handed["now"][0].count(b"Content-Transfer-Encoding: base64") >= len(files)
        if files:
            assert FIXED_BOUNDARY.encode() in handed["now"][0]


def test_a_draft_added_over_sync_with_8_mib_of_photos_peaks_at_the_message_and_little_more(
    world: World, monkeypatch: pytest.MonkeyPatch, lean: list[int]
) -> None:
    """The device's files are the request's own bytes (the rows parsed from it share them); what
    the Add allocates is the message. The code before put the base64 text in the tree as well and
    peaked at 5.63 x the files; now the message (1.37 x) and a piece: 1.44 x. Measured to the call
    of ``deliver``, which is where the composing ends (what storing a message costs is its own)."""

    class StoppedHereError(Exception):
        pass

    handed: list[bytes] = []

    def stop(_session: Session, _mailbox: Mailbox, raw: bytes, **_kwargs: Any) -> Item:
        handed.append(raw)
        raise StoppedHereError

    monkeypatch.setattr(eas_email, "deliver", stop)
    app = sync_draft(_photos(seed=27))
    with session_scope(world.factory) as session:
        drafts = _drafts_folder(session)
        with Trace() as trace:
            with pytest.raises(StoppedHereError):
                eas_email.EmailClass().create(session, drafts, app)
            peak = trace.peak
    assert len(handed[0]) > EIGHT_MIB
    assert peak <= 1.6 * EIGHT_MIB, f"{peak / EIGHT_MIB:.2f} x the files (before the item: 5.6 x)"
    assert lean == [1]


# --------------------------------------------------------------------------- #
# 8. The ARC set
# --------------------------------------------------------------------------- #

FROZEN_TIME = 1_788_000_000


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """One clock for the ``t=`` of every signature in a test, so that two sealers can be equal."""
    monkeypatch.setattr(time, "time", lambda: FROZEN_TIME)


def _rsa_pem() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )


def _txt_of(pem: bytes) -> bytes:
    key = serialization.load_pem_private_key(pem, password=None)
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return b"v=DKIM1; k=rsa; p=" + base64.b64encode(public)


@pytest.fixture(scope="module")
def keys() -> dict[str, bytes]:
    return {"ours": _rsa_pem(), "upstream": _rsa_pem(), "sender": _rsa_pem()}


@pytest.fixture
def seal_config(tmp_path: Path, keys: dict[str, bytes]) -> Config:
    path = tmp_path / "dkim.pem"
    path.write_bytes(keys["ours"])
    return Config(
        dkim_domain="example.com", dkim_selector="sel", dkim_key_path=path, authserv_id=AUTHSERV_ID
    )


HEADERS = (
    "From: Carol <carol@remote.example>\r\nTo: alice@example.com\r\nSubject: Quarterly ☃\r\n"
    "Date: Mon, 26 Oct 2026 08:00:00 +0000\r\nMessage-ID: <q-1@remote.example>\r\n"
    "MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n"
    "Content-Transfer-Encoding: 8bit\r\n"
)

BODIES: dict[str, bytes] = {
    "crlf": "A line, café.  \r\nand a second\t\r\n\r\n\r\n   last line  \r\n\r\n".encode(),
    "bare lf": "A line, café.  \nand a second\t\n\n\n   last line  \n\n".encode(),
    "all lf": "A line, café.  \nand a second\t\n\n\n   last line  \n\n".encode(),
    "a lone cr": b"first\rsecond\r\nthird\r\r\nfourth\r",
    "empty": b"",
}
#: "bare lf" is a bare-LF body under a CRLF header block; "all lf" is a message written on a Unix
#: box, whose header block has bare LFs too (its blank line is an LF LF).
LF_ONLY = {"all lf"}


def _plain_message(body_kind: str) -> bytes:
    if body_kind in LF_ONLY:
        return HEADERS.replace("\r\n", "\n").encode() + b"\n" + BODIES[body_kind]
    return HEADERS.encode() + b"\r\n" + BODIES[body_kind]


def _signed_by_sender(raw: bytes, keys: dict[str, bytes], canon: tuple[bytes, bytes]) -> bytes:
    """The original sender's DKIM signature over ``raw``: what a redirect has to keep valid."""
    return (
        dkim.sign(
            raw,
            b"s1",
            b"remote.example",
            keys["sender"],
            canonicalize=canon,
            include_headers=[b"from", b"to", b"subject", b"date"],
        )
        + raw
    )


def _with_upstream_sets(raw: bytes, count: int, keys: dict[str, bytes]) -> bytes:
    """``raw`` with ``count`` ARC sets of earlier hops, each in front of the last, each hop's own
    Authentication-Results above them (a real message carries them so)."""
    out = raw
    for number in range(1, count + 1):
        hop = f"hop{number}.example"
        results = "spf=pass smtp.mailfrom=carol@remote.example; dkim=pass; dmarc=pass"
        if number > 1:
            results += "; arc=pass"
        stepped = f"Authentication-Results: {hop}; {results}\r\n".encode() + out
        arc_set = dkim.arc_sign(
            stepped, f"sel{number}".encode(), hop.encode(), keys["upstream"], srv_id=hop.encode()
        )
        out = b"".join(arc_set) + stepped
    return out


def _stamped(raw: bytes, verdict: str | None) -> bytes:
    """``raw`` with OUR Authentication-Results, as inbound delivery stamps it, recording ``arc=``
    ``verdict`` when there is one."""
    methods = [
        "spf=pass smtp.mailfrom=carol@remote.example",
        "dkim=pass header.d=remote.example",
        "dmarc=pass",
    ]
    if verdict is not None:
        methods.append(f"arc={verdict}")
    return stamp_inbound(
        raw,
        authserv_id=AUTHSERV_ID,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=methods,
    )


def _oracle(message: bytes, pem: bytes) -> list[bytes]:
    """The ARC set dkimpy makes of the message: the sanitized message handed to ``arc_sign`` whole,
    as the wire carries it (a lone CR is a CRLF there: ``signing_view``, as for the DKIM signature),
    and none where dkimpy makes none or refuses (what ``_arc_seal`` does with an error)."""
    sanitized = _sanitize_arc_verdict(message, AUTHSERV_ID)
    try:
        return dkim.arc_sign(
            signing_view(sanitized), b"sel", b"example.com", pem, srv_id=AUTHSERV_ID.encode()
        )
    except Exception:  # noqa: BLE001
        return []


VERDICTS = ("pass", "fail", "none", "temperror", "absent")
CHAINS = [(count, verdict) for count in (0, 1, 2) for verdict in VERDICTS]
#: The cells in which dkimpy makes a set (a verdict needs a chain behind it, and ``none`` or no
#: verdict needs there to be no chain).
SEALS = {(0, "none"), (0, "absent")} | {
    (count, verdict) for count in (1, 2) for verdict in ("pass", "fail", "temperror")
}


@pytest.mark.parametrize("chain", CHAINS, ids=[f"{n} sets, arc={v}" for n, v in CHAINS])
def test_the_arc_set_is_the_three_headers_dkimpy_makes(
    chain: tuple[int, str], keys: dict[str, bytes], seal_config: Config, frozen_clock: None
) -> None:
    """Relaxed and simple originals, the verdicts (``temperror`` sanitized as before), the four
    bodies: ``_arc_seal`` puts in front of the message exactly the headers ``dkim.arc_sign`` makes
    of the message, byte for byte, or none where dkimpy makes none (a verdict with no chain behind
    it, a verdict ``none`` behind one)."""
    count, verdict = chain
    sealed_any = False
    for canon in ((b"relaxed", b"relaxed"), (b"simple", b"simple")):
        for body in BODIES:
            signed = _signed_by_sender(_plain_message(body), keys, canon)
            message = _stamped(
                _with_upstream_sets(signed, count, keys), None if verdict == "absent" else verdict
            )
            expected = _oracle(message, keys["ours"])
            got = _arc_seal(message, seal_config)
            assert got.endswith(message), (canon, body)
            assert got[: len(got) - len(message)] == b"".join(expected), (canon, body)
            sealed_any = sealed_any or bool(expected)
    assert sealed_any == (chain in SEALS)


def test_a_message_with_no_matching_authentication_results_is_returned_as_it_is(
    seal_config: Config,
) -> None:
    message = _plain_message("crlf")
    assert _arc_seal(message, seal_config) is message
    other = b"Authentication-Results: elsewhere.example; spf=pass\r\n" + _plain_message("bare lf")
    assert _arc_seal(other, seal_config) is other


def test_a_lone_cr_is_hashed_as_the_wire_carries_it(
    seal_config: Config, keys: dict[str, bytes], frozen_clock: None
) -> None:
    """dkimpy keeps a lone CR in the body it hashes and aiosmtplib sends it as a CRLF, so a seal of
    the stored bytes did not verify at the far end (the same measurement that made the relay's DKIM
    signature follow ``signing_view``). The ARC-Message-Signature covers the body as DATA carries it
    and the seal verifies on what arrives; the message itself keeps its bytes."""
    message = _stamped(_plain_message("a lone cr"), None)
    sealed = _arc_seal(message, seal_config)
    assert sealed.endswith(message) and sealed != message
    on_the_wire = re.sub(rb"\r\n|\r|\n", b"\r\n", sealed)
    txt = _txt_of(keys["ours"])
    cv, _results, reason = dkim.arc_verify(on_the_wire, dnsfunc=lambda name, timeout=5: txt)
    assert cv == dkim.CV_Pass, reason


@pytest.mark.parametrize("canon", [(b"relaxed", b"relaxed"), (b"simple", b"simple")])
def test_the_redirect_keeps_its_bytes_and_the_original_dkim_signature_verifies(
    canon: tuple[bytes, bytes], keys: dict[str, bytes], seal_config: Config
) -> None:
    from pyexchangeserver.pendingsend import ComposeSpec, HeldFacts, PendingAction
    from pyexchangeserver.rules.engine import compose_pending

    signed = _signed_by_sender(_plain_message("crlf"), keys, canon)
    stored = b"Return-Path: <carol@remote.example>\r\n" + _stamped(
        signed, None
    )  # as delivery kept it
    spec = ComposeSpec(PendingAction.REDIRECT, (REMOTE,), 1, "token", "srs@example.com")
    redirect = compose_pending(spec, HeldFacts(OWNER, stored))

    sealed = _arc_seal(redirect, seal_config)

    assert sealed.endswith(redirect), "the redirect's bytes are the bytes of the message"
    assert dkim.verify(sealed, dnsfunc=lambda name, timeout=5: _txt_of(keys["sender"]))
    cv, _results, reason = dkim.arc_verify(
        sealed, dnsfunc=lambda name, timeout=5: _txt_of(keys["ours"])
    )
    assert cv == dkim.CV_Pass, reason


def test_the_arc_set_module_makes_the_set_from_the_header_part_and_the_body_in_pieces(
    keys: dict[str, bytes], frozen_clock: None
) -> None:
    """The module's own entry: the header part and the body as views (``dkim_view``)."""
    from pyexchangeserver.smtp import arcseal
    from pyexchangeserver.smtp.instream import dkim_view

    message = _stamped(_plain_message("crlf"), None)
    header, body = dkim_view(message)
    made = arcseal.arc_set(
        header,
        body,
        selector=b"sel",
        domain=b"example.com",
        private_key=keys["ours"],
        srv_id=AUTHSERV_ID.encode(),
    )
    assert made == _oracle(message, keys["ours"])
    assert [line.split(b":", 1)[0] for line in made] == [
        b"ARC-Seal",
        b"ARC-Message-Signature",
        b"ARC-Authentication-Results",
    ]


def _message_of_8_mib() -> bytes:
    message = EmailMessage(policy=SMTP_POLICY)
    message["From"] = "carol@remote.example"
    message["To"] = OWNER
    message["Subject"] = "photos"
    message["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    message["Message-ID"] = "<big@remote.example>"
    message.set_content("photos\n")
    for f in _photos(seed=60):
        message.add_attachment(f.data, maintype="image", subtype="jpeg", filename=f.name)
    return _stamped(message.as_bytes(), None)


def test_sealing_8_mib_peaks_at_its_own_result_and_a_piece(
    seal_config: Config, keys: dict[str, bytes]
) -> None:
    """``dkim.arc_sign`` split the message into every line and joined the body again before it
    read the first header: 3.64 x the message above it, once. The seal is now made from the header
    block and a body hash taken in pieces. What is left is the sealed message itself, the headers
    in front of a new copy of the message (1.0 x: a ``bytes`` cannot grow in front), and 0.3 x
    beyond it; the set alone (no copy of the message at all) peaks at 0.3 x above the message."""
    message = _message_of_8_mib()
    size = len(message)
    assert size > 10 * MIB

    with Trace() as trace:
        sealed = _arc_seal(message, seal_config)
        peak = trace.peak
    assert sealed.endswith(message) and len(sealed) > size
    assert peak <= len(sealed) + 0.3 * size, f"{peak / size:.2f} x the message (before: 3.64 x)"
    del sealed

    from pyexchangeserver.smtp import arcseal
    from pyexchangeserver.smtp.instream import dkim_view

    with Trace() as trace:
        header, body = dkim_view(message)
        made = arcseal.arc_set(
            header,
            body,
            selector=b"sel",
            domain=b"example.com",
            private_key=keys["ours"],
            srv_id=AUTHSERV_ID.encode(),
        )
        set_peak = trace.peak
    assert len(made) == 3
    assert set_peak <= 0.3 * size, f"{set_peak / size:.2f} x the message"


# --------------------------------------------------------------------------- #
# 9. The pins
# --------------------------------------------------------------------------- #

_PINNED_SOURCES = {
    # sha256 of dkimpy 1.1.8's source of what smtp/arcseal.py relies on or mirrors
    "ARC.sign": "1bf388b3fd48ffc59eb418bd08ad79ffab35f2f253df33dc07798b923984cc10",
    "arc_sign": "73828d63d125888036ad8668b4a43f99ae8257ab3976a57aa8ee4b9349dbe82d",
    "DomainSigner.gen_header": "e86f61152fe5939815530ae770bc54ffd03f2616b02e5b757b54255a8a2ba4b5",
    "DomainSigner.default_sign_headers": (
        "3411f45b83df783814cedca46ae13703c28df6a465bdb6f50acfb3b7dcf30592"
    ),
    "DomainSigner.__init__": "6ae6eb0b80853f026b19d290c96e2a7f81c8492527b10d936e68e8476a5db930",
}


def test_the_installed_dkimpy_is_the_one_whose_arc_signer_was_read() -> None:
    """``smtp/arcseal.py`` runs dkimpy's own ``ARC.sign`` over the header part and puts the body
    hash it took in pieces where ``sign`` would have put its own (in ``gen_header``, for the
    ARC-Message-Signature). It copies the four lines of ``arc_sign``. A different version may have
    moved the body hash or the call, so this fails until someone has read it against that file."""
    assert metadata.version("dkimpy") == "1.1.8"
    targets = {
        "ARC.sign": dkim.ARC.sign,
        "arc_sign": dkim.arc_sign,
        "DomainSigner.gen_header": dkim.DomainSigner.gen_header,
        "DomainSigner.default_sign_headers": dkim.DomainSigner.default_sign_headers,
        "DomainSigner.__init__": dkim.DomainSigner.__init__,
    }
    for name, expected in _PINNED_SOURCES.items():
        found = hashlib.sha256(inspect.getsource(targets[name]).encode()).hexdigest()
        assert found == expected, f"dkimpy's {name} is not the source that was read"


def test_pyproject_says_dkimpy_is_used_through_the_arc_signer() -> None:
    text = (Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(encoding="utf-8")
    assert "smtp/arcseal.py" in text
    assert '"dkimpy[ARC]==1.1.8"' in text
