"""EWS CreateAttachment and DeleteAttachment compose outside the write
transaction.

A draft's MIME is its rows composed, every file read and base64-encoded again, and these two
operations composed it inside the request's write transaction, once for each file they added or took
off: a draft of 10 MiB of files held the database's one write lock for as long as that takes (0.6 s
on a quiet box, 2.5 to 2.8 s in the harness's first pass), with every other writer waiting.
Each now runs the three phases of the other sends (``createattachment.py``, ``deleteattachment.py``,
``draftplan.py``): READ (the parent, whether its MIME is rewritten from its rows, what the message
will weigh), LOAD (the large-message slot, then the draft as plain data), COMPUTE (no session: every
file decoded and the draft composed ONCE, however many files the request names), COMMIT (the draft
found again; the plan stored by ``compose.PlannedEdit`` in one write of the item if it still stands,
else the draft composed again from its rows, in the transaction, as it always was).

The tests, in the order of the brief:

* the phases (a lock probe: nothing of the composition, nor the decode of a file, runs with a write
  transaction open; the draft is composed once however many files a request names; the item is
  written once; no connection is held while it is composed), the inline path that remains (an
  unprepared handler, a stale plan) held to the digests of ae00a0f;
* the large-message slot (taken before the draft is read, waited for outside any transaction, held
  through the commit, given back on every path);
* the re-checks: a draft that changed between the phases (another file, a file off, a new subject, a
  move out of Drafts, a send, a delete, an unrelated write) is answered as it always was. EWS never
  compared the ChangeKey a request names, so there is no stale-ChangeKey error to give: a draft
  that changed is composed again from its rows inside the transaction (as the web's upload does),
  one INFO line says so and names nothing, and a draft that is gone is
  ErrorItemNotFound (or, for DeleteAttachment, ErrorInvalidAttachmentId). Each case runs RACED (the
  other request lands between the phases), FIRST (it lands before ours) and INLINE (before ours,
  with our preparer taken away: the code before), and the three must be one;
* the caller's rights (impersonation; an owner whose address changed meanwhile);
* every answer (the AttachmentIds, each ChangeKey, every ResponseCode, in the order asked);
* the steps on their own (plain data, no database for the compute step), ``PlannedEdit`` against
  the two functions it stands in for, and the measures (the write-lock hold, another writer's wait,
  the peak, two at once).

**The digests** (``GOLDEN27``): the sequences of the brief (a file, then two; a file, then one off;
the last file off; an empty file, an inline image, an item attachment and names that need RFC 2231;
a draft with a Bcc; a draft stored LF; then SendItem) and the others, which put the rest of the
code to the test (headers of every kind, one file at a time and three at once; files that go in
with blob I/O; drafts of the Outbox, a signed draft, a received message, a draft held as rows
alone, one a client made from fields; every answer that is an error; ids of several items), 49
cases in all, each with and without a SendItem after it where there is a draft to send: every
answer, the state of each message after each request, the rows, the queue and what EWS, EAS and
the web serve, digested in three parts. They were recorded on a
``git archive`` of ae00a0f (``PYX_GOLDEN_DIR=<dir>`` records instead of asserting; with this file
copied into the archive's ``tests/`` and ``PYTHONPATH=<archive>/src:<archive>/tests``, the package
being installed editable from the worktree otherwise) TWICE, and the two recordings are the same
in every dump. Each test says whether it fails on ae00a0f; the names the item adds are used where
they are needed (never at import), so that each fails by itself on the code before it.

``PYX_ATTACH_MIB=10`` runs the measures at the report's sizes (10 MiB onto 10 MiB and 30 MiB onto
10 MiB); the default, 4, is the same shapes at less than half the time and memory. Run them one
at a time, under the heavy lock. What is left in the lock once the composition is out of it is
SQLite writing and freeing the pages of the files and the message (100 to 200 MiB of them at the
report's sizes), which is I/O: on a box with other heavy writers the wall clock of a hold at 30 MiB
is several times its CPU (1.4 to 3.4 s of wall for 0.45 to 0.66 s of CPU, at a load of 8), and the
bound of one second on another writer's wait is met on a quiet box and not on that one. The CPU and
the lock probe's record of where the composition ran are what a loaded box does not move.
"""

from __future__ import annotations

import asyncio
import base64
import gc
import hashlib
import json
import logging
import os
import random
import re
import shutil
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

import pytest
import pytest_asyncio
from sqlalchemy import Engine, event, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

import one_reading_scenarios as sc
import served_bytes
import shared_store_scenarios as s2b
from pyexchangeserver import compose
from pyexchangeserver.ews.attachments import encode_attachment_id
from pyexchangeserver.ews.client import EwsClient, EwsClientError
from pyexchangeserver.ews.items import decode_item_id, encode_item_id
from pyexchangeserver.smtp import submission
from pyexchangeserver.store import (
    Folder,
    Item,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_item,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from sending.test_slots import HeldSlots, _waits
from sending.test_slots import slots as slots  # noqa: F401
from write_lock_probe import LockProbe, lock_probe

KIB = 1024
MIB = 1024 * 1024

#: A PNG of one pixel (the inline image of the scenarios).
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)


def blob_of(tag: str, size: int) -> bytes:
    """``size`` bytes that are the same every run, whatever ``tag`` names."""
    return random.Random(tag).randbytes(size)


def _sha(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()[:20]


# --------------------------------------------------------------------------- #
# The requests
# --------------------------------------------------------------------------- #


def file_xml(
    name: str,
    content: bytes = b"",
    *,
    content_type: str | None = None,
    content_id: str | None = None,
    location: str | None = None,
    inline: bool | None = None,
    encoded: str | None = None,
    no_content: bool = False,
) -> str:
    """A ``t:FileAttachment`` (the children in the schema's order). ``encoded`` is the text of
    ``t:Content`` as the client wrote it (default: ``content`` as base64), ``no_content`` leaves
    the element out."""
    parts = [f"<t:Name>{escape(name)}</t:Name>"]
    if content_type is not None:
        parts.append(f"<t:ContentType>{escape(content_type)}</t:ContentType>")
    if content_id is not None:
        parts.append(f"<t:ContentId>{escape(content_id)}</t:ContentId>")
    if location is not None:
        parts.append(f"<t:ContentLocation>{escape(location)}</t:ContentLocation>")
    if inline is not None:
        parts.append(f"<t:IsInline>{'true' if inline else 'false'}</t:IsInline>")
    if not no_content:
        text = encoded if encoded is not None else base64.b64encode(content).decode("ascii")
        parts.append(f"<t:Content>{text}</t:Content>")
    return "<t:FileAttachment>" + "".join(parts) + "</t:FileAttachment>"


#: A message attached as an item (the store attaches files by value only: it is refused).
ITEM_MESSAGE = (
    "<t:ItemAttachment><t:Name>an attached message</t:Name><t:Message><t:Subject>Inner</t:Subject>"
    '<t:Body BodyType="Text">inner text</t:Body></t:Message></t:ItemAttachment>'
)
#: An item attachment that names no item, and one whose item is a meeting message.
ITEM_NOTHING = "<t:ItemAttachment><t:Name>nothing attached</t:Name></t:ItemAttachment>"
ITEM_MEETING = (
    "<t:ItemAttachment><t:Name>a meeting</t:Name><t:MeetingRequest><t:Subject>M</t:Subject>"
    "</t:MeetingRequest></t:ItemAttachment>"
)
#: Not a file and not an item either.
REFERENCE = "<t:ReferenceAttachment><t:Name>a link</t:Name></t:ReferenceAttachment>"


def create_xml(parent: str, *attachments: str) -> str:
    return (
        f"<m:CreateAttachment><m:ParentItemId Id={quoteattr(parent)}/>"
        f"<m:Attachments>{''.join(attachments)}</m:Attachments></m:CreateAttachment>"
    )


def delete_xml(*ids: str) -> str:
    inner = "".join(f"<t:AttachmentId Id={quoteattr(value)}/>" for value in ids)
    return f"<m:DeleteAttachment><m:AttachmentIds>{inner}</m:AttachmentIds></m:DeleteAttachment>"


def send_xml(*refs: str) -> str:
    inner = "".join(f"<t:ItemId Id={quoteattr(value)}/>" for value in refs)
    return f'<m:SendItem SaveItemToFolder="true"><m:ItemIds>{inner}</m:ItemIds></m:SendItem>'


def set_fields_xml(ref: str, fields: dict[str, str]) -> str:
    """An UpdateItem that only saves the draft, with these fields set (``item:Importance`` ...)."""
    updates = "".join(
        f"<t:SetItemField><t:FieldURI FieldURI={quoteattr(uri)}/><t:Message>"
        f"<t:{uri.rsplit(':', 1)[-1]}>{escape(value)}</t:{uri.rsplit(':', 1)[-1]}>"
        "</t:Message></t:SetItemField>"
        for uri, value in fields.items()
    )
    return (
        '<m:UpdateItem ConflictResolution="AlwaysOverwrite" MessageDisposition="SaveOnly">'
        f"<m:ItemChanges><t:ItemChange><t:ItemId Id={quoteattr(ref)}/><t:Updates>{updates}"
        "</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )


def structured_xml(photo: bytes, *, to: str = sc.CAROL, bcc: str = sc.DAN) -> str:
    """A CreateItem that saves a draft into Drafts from fields, as a client that sends no MIME does:
    a subject, a text body, a file attachment and the recipients (a blind one among them)."""
    mailbox = "<t:Mailbox><t:EmailAddress>{}</t:EmailAddress></t:Mailbox>"
    return (
        '<m:CreateItem MessageDisposition="SaveOnly"><m:SavedItemFolderId>'
        '<t:DistinguishedFolderId Id="drafts"/></m:SavedItemFolderId><m:Items><t:Message>'
        "<t:Subject>Structured</t:Subject>"
        '<t:Body BodyType="Text">see attached</t:Body>'
        "<t:Attachments>"
        + file_xml("IMG_0001.jpg", photo, content_type="image/jpeg")
        + "</t:Attachments>"
        f"<t:ToRecipients>{mailbox.format(to)}</t:ToRecipients>"
        f"<t:BccRecipients>{mailbox.format(bcc)}</t:BccRecipients>"
        "</t:Message></m:Items></m:CreateItem>"
    )


# --------------------------------------------------------------------------- #
# The drafts
# --------------------------------------------------------------------------- #


def rich_headers_note() -> bytes:
    """A stamped note with a header of every kind the composer owns (thread, importance,
    sensitivity, receipt, reply-to, topic) and every kind it carries over (the client's own, folded,
    8-bit, repeated) or retires (a trace, a return path): what a recomposition does to a header
    block is a function of this, once for each file a request adds."""
    folded = " ".join(f"word{n}" for n in range(40))
    wrapped = "\r\n ".join(folded[i : i + 60] for i in range(0, len(folded), 60))
    return (
        "From: Alice <alice@example.com>\r\n"
        'To: bob@example.com, "Carol, C." <carol@remote.example>\r\n'
        "Cc: dora@example.com\r\n"
        "Reply-To: replies@example.com\r\n"
        "Subject: =?utf-8?q?Caf=C3=A9_menu?=\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\n"
        "Message-ID: <rich-1@example.com>\r\n"
        "Thread-Topic: =?utf-8?q?Caf=C3=A9_menu?=\r\n"
        "Thread-Index: AQHZabcdefghijklmnopqrstuv==\r\n"
        "References: <a@x.example>\r\n <b@x.example>\r\n"
        "In-Reply-To: <b@x.example>\r\n"
        "Importance: high\r\n"
        "X-Priority: 1 (Highest)\r\n"
        "Sensitivity: Private\r\n"
        "Disposition-Notification-To: alice@example.com\r\n"
        "X-Mailer: Apple Mail (2.3826.200.121)\r\n"
        "X-Uniform-Type-Identifier: com.apple.mail-draft\r\n"
        "Organization: =?utf-8?b?5pel5pys6Kqe?= Ltd\r\n"
        f"X-Long: {wrapped}\r\n"
        "X-Dup: one\r\n"
        "X-Dup: two\r\n"
        "X-Spaced:   value with   inner  spaces  \r\n"
        "Received: from client.example by mx.example; Wed, 14 Oct 2026 09:59:00 +0000\r\n"
        "Return-Path: <alice@example.com>\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "Content-Transfer-Encoding: 8bit\r\n"
        "\r\n"
        "Body with café.\r\n"
    ).encode()


def without_from(raw: bytes) -> bytes:
    return raw.replace(f"From: Alice <{sc.ALICE}>\r\n".encode(), b"")


#: name -> (the draft's MIME as a client saved it, what is done to its row after it is stored).
DRAFTS_27: dict[str, tuple[Callable[[], bytes], Callable[[sc.Env, Item], None] | None]] = {
    "a plain note": sc.DRAFTS_219["a plain note"],
    "a note with no From": (lambda: without_from(sc.note()), None),
    "one photo": (lambda: sc.photos(count=1, each=9_000, seed=22), None),
    "three photos": (lambda: sc.photos(count=3, each=14_000, seed=21), None),
    "a Bcc header and a Bcc row": sc.DRAFTS_219["a note with a Bcc header and a Bcc row"],
    "two photos, Bcc rows only": (
        lambda: sc.photos(count=2, each=9_000, seed=23),
        sc._bcc_rows(sc.DAN, sc.ERIN),  # noqa: SLF001
    ),
    "bare LF line ends": sc.DRAFTS_219["bare LF line ends"],
    "a threaded note": (s2b.references_note, None),
    "rich headers": (rich_headers_note, None),
    "long folded headers": sc.DRAFTS_219["long folded headers"],
    "8-bit headers": sc.DRAFTS_219["8-bit headers"],
    "html with inline images": sc.DRAFTS_219["html with inline images"],
    "a signed message": sc.DRAFTS_219["a signed message"],
    "two large photos": (lambda: sc.photos(count=2, each=300_000, seed=24), None),
}


@dataclass(frozen=True)
class Stored:
    """A message the scenario stored: whose it is and the ids a client holds for it."""

    mailbox_id: int
    mid: int

    @property
    def ref(self) -> str:
        return encode_item_id(self.mailbox_id, self.mid)

    def file(self, number: int) -> str:
        return encode_attachment_id(self.mailbox_id, self.mid, number)


def state_of(env: sc.Env, message: Stored) -> dict[str, Any] | None:
    """The message as the database holds it now (None: it is gone): its change number, size, folder,
    MIME and files. What each step of a scenario left. Read through the read-only engine, so that
    looking takes no write lock (a test that counts the write transactions of a request counts
    its own)."""
    with session_scope(env.read_factory) as session:
        item = session.scalar(
            select(Item).where(Item.mailbox_id == message.mailbox_id, Item.mid == message.mid)
        )
        if item is None:
            return None
        folder = session.get(Folder, item.folder_id)
        assert folder is not None
        return {
            "cn": item.change_number,
            "size": item.size,
            "folder": folder.special_role,
            "mime": [len(item.mime_blob or b""), _sha(item.mime_blob)],
            "files": [
                [
                    a.attach_number,
                    a.name,
                    a.content_type,
                    a.content_id,
                    a.content_location,
                    a.is_inline,
                    a.size,
                    _sha(a.content),
                ]
                for a in sorted(item.attachments, key=lambda a: a.attach_number)
            ],
        }


def normalized(response: ET.Element) -> str:
    """An EWS answer as text, the same text every run: the namespaces are prefixed in the order they
    are met, and nothing in an answer to these requests is a moment."""
    return ET.tostring(response, encoding="unicode")


class Play:
    """One scenario in its world: the requests it makes, what each answered and what each left."""

    def __init__(self, env: sc.Env, ews: EwsClient, client: Any = None) -> None:
        self.env = env
        self.ews = ews
        self.client = client  # (the test client the servers are on: for another user's requests)
        self.answers: list[str] = []
        self.states: list[list[dict[str, Any] | None]] = []
        self.messages: list[Stored] = []
        self.sendable: list[Stored] = []

    def as_user(self, address: str) -> EwsClient:
        """A client of the same servers for another user."""
        return EwsClient(self.client, username=address, password=sc.PASSWORD)

    def message(
        self,
        shape: str,
        *,
        folder: SpecialFolder = SpecialFolder.DRAFTS,
        address: str = sc.ALICE,
        sendable: bool | None = None,
    ) -> Stored:
        """A message of the kind ``shape`` names, stored in ``address``'s ``folder`` the way a
        delivery stores one (a draft saved as MIME, with the row changes the shape makes)."""
        maker, setup = DRAFTS_27[shape]
        stored = sc.store(self.env, maker(), folder, address)
        if setup is not None:
            setup(self.env, stored)
        message = Stored(stored.mailbox_id, stored.mid)
        if address == sc.ALICE:
            self.messages.append(message)
            if sendable if sendable is not None else folder is SpecialFolder.DRAFTS:
                self.sendable.append(message)
        return message

    def photos(
        self, count: int, each: int, *, seed: int = 31, folder: SpecialFolder | None = None
    ) -> Stored:
        """A draft of ``count`` photos of ``each`` bytes, saved as MIME, in Alice's Drafts (or in
        ``folder``)."""
        where = folder if folder is not None else SpecialFolder.DRAFTS
        stored = sc.store(self.env, sc.photos(count=count, each=each, seed=seed), where)
        message = Stored(stored.mailbox_id, stored.mid)
        self.messages.append(message)
        if folder is None:
            self.sendable.append(message)
        return message

    def rows_alone(self) -> Stored:
        """A draft the server holds as rows and no MIME (what a draft written by EAS leaves): its
        subject, text body, a To and a blind recipient."""
        with session_scope(self.env.factory) as session:
            mailbox = sc.mailbox_of(session, sc.ALICE)
            folder = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
            assert folder is not None
            item = create_item(
                session,
                folder=folder,
                subject="Rows alone",
                body="Just the rows.\n",
                native_body_type=1,
                recipients=[
                    Recipient(
                        recipient_type=RecipientType.TO, email_address=sc.BOB, display_name="Bob"
                    ),
                    Recipient(
                        recipient_type=RecipientType.BCC, email_address=sc.DAN, display_name=""
                    ),
                ],
            )
            message = Stored(item.mailbox_id, item.mid)
        self.messages.append(message)
        self.sendable.append(message)
        return message

    async def call(self, xml: str) -> str:
        """One request as Alice: its answer is kept, and the state of every message after it."""
        answer = normalized(await self.ews.call(xml))
        self.answers.append(answer)
        self.states.append([state_of(self.env, m) for m in self.messages])
        return answer

    def adopt(self, answer: str) -> Stored:
        """The draft a CreateItem answered with (its ItemId), as one of this scenario's messages."""
        ids = [e.get("Id", "") for e in ET.fromstring(answer).iter() if e.tag.endswith("}ItemId")]
        decoded = decode_item_id(ids[0])
        assert decoded is not None, ids
        message = Stored(*decoded)
        self.messages.append(message)
        self.sendable.append(message)
        return message

    async def create(self, message: Stored, *attachments: str) -> str:
        return await self.call(create_xml(message.ref, *attachments))

    async def delete(self, *ids: str) -> str:
        return await self.call(delete_xml(*ids))

    async def send(self, *messages: Stored) -> str:
        return await self.call(send_xml(*(m.ref for m in messages)))


# --------------------------------------------------------------------------- #
# The scenarios: the sequences of the brief, and the ones that put the rest of the code to the test
# --------------------------------------------------------------------------- #

Scenario = Callable[[Play], Awaitable[None]]


async def add_one_then_two(play: Play) -> None:
    """A file, then two in one request: the second request's answers are in the order of its
    files, each with the change key it left."""
    draft = play.message("a plain note")
    await play.create(draft, file_xml("one.bin", blob_of("one", 3_000)))
    await play.create(
        draft,
        file_xml("two.txt", b"two\r\nlines\r\n", content_type="text/plain"),
        file_xml("three.jpg", blob_of("three", 5_000), content_type="image/jpeg"),
    )


async def add_then_remove(play: Play) -> None:
    """A file added to a draft of three photos, the second photo removed, and another file added:
    the number a file is given is one more than the highest there is, and a removed number is
    not given again."""
    draft = play.message("three photos")
    await play.create(draft, file_xml("added.pdf", blob_of("added", 4_000), content_type="x/pdf"))
    await play.delete(draft.file(1))
    await play.create(draft, file_xml("later.bin", blob_of("later", 1_000)))


async def remove_the_last(play: Play) -> None:
    """The only file of a draft removed: the draft is a note again, and the next file is the
    first (no row is left to be one more than)."""
    draft = play.message("one photo")
    await play.delete(draft.file(0))
    await play.create(draft, file_xml("first-again.bin", blob_of("again", 1_200)))


async def remove_every_file_in_one_request(play: Play) -> None:
    """All three photos in one request, the last first, and one of them twice."""
    draft = play.message("three photos")
    await play.delete(draft.file(2), draft.file(0), draft.file(2), draft.file(1))


async def odd_files_together(play: Play) -> None:
    """An empty file, an inline image, a message attached as an item and two names that need RFC
    2231, in one request: each answers as it did, in order."""
    draft = play.message("a plain note")
    await play.create(
        draft,
        file_xml("empty.txt", b"", content_type="text/plain"),
        file_xml(
            "logo.png",
            PNG,
            content_type="image/png",
            content_id="logo@example.com",
            location="https://example.com/logo.png",
            inline=True,
        ),
        ITEM_MESSAGE,
        file_xml(
            "Zoë ü – 日本語 report.pdf", blob_of("zoe", 2_000), content_type="application/pdf"
        ),
        file_xml("Quarterly résumé " * 6 + ".pdf", blob_of("long", 2_500)),
    )


async def odd_files_one_by_one(play: Play) -> None:
    """The same, one request for each: the draft is recomposed after every one."""
    draft = play.message("a plain note")
    await play.create(draft, file_xml("empty.txt", b"", content_type="text/plain"))
    await play.create(
        draft,
        file_xml(
            "logo.png", PNG, content_type="image/png", content_id="logo@example.com", inline=True
        ),  # fmt: skip
    )
    await play.create(draft, ITEM_MESSAGE)
    await play.create(
        draft,
        file_xml(
            "Zoë ü – 日本語 report.pdf", blob_of("zoe", 2_000), content_type="application/pdf"
        ),
    )
    await play.create(draft, file_xml("Quarterly résumé " * 6 + ".pdf", blob_of("long", 2_500)))


async def a_draft_with_bcc_rows_and_a_header(play: Play) -> None:
    draft = play.message("a Bcc header and a Bcc row")
    await play.create(draft, file_xml("a.bin", blob_of("a", 1_500)))


async def a_draft_with_bcc_rows_only(play: Play) -> None:
    draft = play.message("two photos, Bcc rows only")
    await play.create(draft, file_xml("b.bin", blob_of("b", 2_500)))
    await play.delete(draft.file(0))


async def a_draft_stored_lf(play: Play) -> None:
    draft = play.message("bare LF line ends")
    await play.create(draft, file_xml("lf.bin", blob_of("lf", 3_500)))
    await play.delete(draft.file(1))


async def a_draft_with_no_from(play: Play) -> None:
    draft = play.message("a note with no From")
    await play.create(draft, file_xml("nofrom.bin", blob_of("nofrom", 1_000)))


async def threaded_headers_three_files_at_once(play: Play) -> None:
    """The thread, importance, sensitivity and receipt headers survive three files at once."""
    draft = play.message("a threaded note")
    await play.create(
        draft,
        file_xml("a.bin", blob_of("ta", 1_000)),
        file_xml("b.bin", blob_of("tb", 2_000)),
        file_xml("c.bin", blob_of("tc", 3_000)),
    )


async def rich_headers_three_files_at_once(play: Play) -> None:
    draft = play.message("rich headers")
    await play.create(
        draft,
        file_xml("a.bin", blob_of("ra", 1_000)),
        file_xml("b.bin", blob_of("rb", 2_000)),
        file_xml("c.bin", blob_of("rc", 3_000)),
    )
    await play.delete(draft.file(1))


async def rich_headers_one_file_at_a_time(play: Play) -> None:
    draft = play.message("rich headers")
    for n in range(3):
        await play.create(draft, file_xml(f"{n}.bin", blob_of(f"r{n}", 1_000 + n)))


async def folded_headers_two_files(play: Play) -> None:
    draft = play.message("long folded headers")
    await play.create(
        draft, file_xml("a.bin", blob_of("fa", 800)), file_xml("b.bin", blob_of("fb", 900))
    )


async def eight_bit_headers_two_files(play: Play) -> None:
    draft = play.message("8-bit headers")
    await play.create(
        draft, file_xml("a.bin", blob_of("ea", 800)), file_xml("b.bin", blob_of("eb", 900))
    )


async def large_files(play: Play) -> None:
    """Files of a quarter of a megabyte and more, which the store writes with blob I/O."""
    draft = play.message("two large photos")
    await play.create(
        draft, file_xml("big1.jpg", blob_of("big1", 300_000), content_type="image/jpeg")
    )
    await play.create(
        draft,
        file_xml("big2.jpg", blob_of("big2", 270_000), content_type="image/jpeg"),
        file_xml("small.bin", blob_of("small", 10_000)),
    )
    await play.delete(draft.file(0))


async def html_with_inline_images(play: Play) -> None:
    draft = play.message("html with inline images")
    await play.create(draft, file_xml("added.bin", blob_of("html", 2_000)))
    await play.delete(draft.file(0))


async def a_signed_draft(play: Play) -> None:
    """A signed message keeps its bytes: the file is a row, the MIME is not recomposed, and the
    change number is taken once."""
    draft = play.message("a signed message")
    await play.create(draft, file_xml("extra.bin", blob_of("signed", 1_000)))
    await play.delete(draft.file(0))


async def a_draft_in_the_outbox(play: Play) -> None:
    draft = play.message("three photos", folder=SpecialFolder.OUTBOX, sendable=False)
    await play.create(draft, file_xml("out.bin", blob_of("out", 1_200)))
    await play.delete(draft.file(0))


async def a_received_message(play: Play) -> None:
    """A message in the Inbox is no draft: a file added to it or taken off it is a row and a change
    number, and its MIME stays as it was received."""
    message = play.message("three photos", folder=SpecialFolder.INBOX)
    await play.create(message, file_xml("note.txt", b"my note", content_type="text/plain"))
    await play.delete(message.file(0))


async def the_answers_that_are_errors(play: Play) -> None:
    """Every answer a request can be refused with, in requests that mix them with files that are
    attached; a parent that is not there; ids that are bad, foreign, repeated or of a deleted
    draft."""
    draft = play.message("a plain note")
    stranger = play.message("one photo", address=sc.BOB)
    await play.create(
        draft,
        file_xml("bad.bin", encoded="abc"),
        ITEM_NOTHING,
        ITEM_MEETING,
        ITEM_MESSAGE,
        REFERENCE,
        file_xml("ok.bin", blob_of("ok", 1_000)),
        file_xml("no-content.bin", no_content=True),
        file_xml("wrapped.bin", encoded=base64.encodebytes(blob_of("wrap", 200)).decode()),
    )
    await play.call(create_xml(encode_item_id(draft.mailbox_id, 999_999), file_xml("x.bin", b"x")))
    await play.call(create_xml("not an id", file_xml("x.bin", b"x"), ITEM_MESSAGE))
    await play.call(create_xml(stranger.ref, file_xml("x.bin", b"x")))
    await play.delete(
        "not an id",
        draft.file(1),
        draft.file(1),
        draft.file(77),
        stranger.file(0),
        encode_attachment_id(draft.mailbox_id, 999_999, 0),
    )
    await play.ews.delete_item(draft.ref, delete_type="HardDelete")
    await play.call(create_xml(draft.ref, file_xml("late.bin", b"late")))
    await play.delete(draft.file(0), draft.file(2))


async def delete_across_items(play: Play) -> None:
    """One DeleteAttachment of files of two drafts and a received message, mixed with a bad id, a
    repeated one and a foreign one: the answers come in the order asked, and each change key is
    the draft's after that file."""
    first = play.message("three photos")
    second = play.message("two photos, Bcc rows only")
    received = play.message("three photos", folder=SpecialFolder.INBOX)
    stranger = play.message("one photo", address=sc.BOB)
    await play.delete(
        first.file(0),
        received.file(1),
        second.file(0),
        "garbage",
        first.file(2),
        first.file(0),
        stranger.file(0),
        second.file(1),
    )


async def a_draft_edited_over_ews_first(play: Play) -> None:
    """A draft whose subject, HTML body, importance, sensitivity and read receipt a client set with
    UpdateItem (stored as properties and columns, written into the MIME when it is composed), then a
    file added and a file taken off."""
    draft = play.message("a plain note")
    await play.call(sc.update_xml(draft.ref, "SaveOnly", "subject"))
    await play.call(sc.update_xml(draft.ref, "SaveOnly", "body"))
    await play.call(
        set_fields_xml(
            draft.ref,
            {
                "item:Importance": "High",
                "item:Sensitivity": "Confidential",
                "message:IsReadReceiptRequested": "true",
            },
        )
    )
    await play.create(draft, file_xml("after.bin", blob_of("after", 2_200)))
    await play.create(draft, file_xml("again.bin", blob_of("again", 1_100)))
    await play.delete(draft.file(0))


async def a_draft_held_as_rows_alone(play: Play) -> None:
    """A draft with no stored MIME: the first file makes its MIME, from the rows alone."""
    draft = play.rows_alone()
    await play.create(draft, file_xml("first.bin", blob_of("rows", 1_800)))
    await play.create(draft, file_xml("second.bin", blob_of("rows2", 900)))
    await play.delete(draft.file(0))


async def a_structured_draft(play: Play) -> None:
    """A draft a client made from fields (CreateItem with no MIME: the server composed it, with a
    file, a blind recipient and LF line ends), then a file added and the first one taken off."""
    created = await play.call(structured_xml(blob_of("structured", 4_000)))
    draft = play.adopt(created)
    await play.create(draft, file_xml("second.bin", blob_of("second", 1_500)))
    await play.delete(draft.file(0))


async def two_drafts_sent_together(play: Play) -> None:
    """Both drafts edited, then both sent in one SendItem."""
    first = play.message("three photos")
    second = play.message("a plain note")
    await play.create(second, file_xml("s.bin", blob_of("s", 2_000)))
    await play.delete(first.file(1))
    await play.create(first, file_xml("f.bin", blob_of("f", 2_000)))


SCENARIOS: dict[str, Scenario] = {
    "add one file, then two": add_one_then_two,
    "add a file, then remove one": add_then_remove,
    "remove the last file": remove_the_last,
    "remove every file in one request": remove_every_file_in_one_request,
    "odd files in one request": odd_files_together,
    "odd files one by one": odd_files_one_by_one,
    "a draft with a Bcc header and rows": a_draft_with_bcc_rows_and_a_header,
    "a draft with Bcc rows only": a_draft_with_bcc_rows_only,
    "a draft stored LF": a_draft_stored_lf,
    "a draft with no From": a_draft_with_no_from,
    "a threaded draft, three files at once": threaded_headers_three_files_at_once,
    "rich headers, three files at once": rich_headers_three_files_at_once,
    "rich headers, one file at a time": rich_headers_one_file_at_a_time,
    "folded headers, two files": folded_headers_two_files,
    "8-bit headers, two files": eight_bit_headers_two_files,
    "files of a quarter of a megabyte and more": large_files,
    "html with inline images": html_with_inline_images,
    "a signed draft": a_signed_draft,
    "a draft in the Outbox": a_draft_in_the_outbox,
    "a received message": a_received_message,
    "every answer that is an error": the_answers_that_are_errors,
    "ids of several items": delete_across_items,
    "a draft edited over EWS first": a_draft_edited_over_ews_first,
    "a structured draft": a_structured_draft,
    "a draft held as rows alone": a_draft_held_as_rows_alone,
    "two drafts sent together": two_drafts_sent_together,
}

#: The scenarios that end with the SendItem of what is left in Drafts as well as without it: the
#: ones that leave no draft to send (a received message, a draft in the Outbox, the errors) are
#: run once.
ENDINGS = ("edited", "sent")

NO_SEND = {"a received message", "a draft in the Outbox", "every answer that is an error"}

CASES_27 = [
    (name, ending)
    for name in SCENARIOS
    for ending in (ENDINGS if name not in NO_SEND else ("edited",))
]


async def run_case_27(
    name: str, ending: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """One scenario in a fresh world (``one_reading_scenarios.scenario_world``: the stamps and the
    multipart boundary pinned), then, for the ending ``sent``, the SendItem of the drafts it left:
    every answer, the state of every message after every request, the rows of the world (items,
    recipients, files, properties, the queue) and what the protocols serve of every message."""
    with sc.scenario_world(tmp_path, monkeypatch) as (env, logs):
        client = await sc.with_servers(env)
        try:
            play = Play(env, EwsClient(client, username=sc.ALICE, password=sc.PASSWORD))
            await SCENARIOS[name](play)
            if ending == "sent" and play.sendable:
                await play.send(*(m for m in play.sendable if state_of(env, m) is not None))
            served = await served_bytes.dump_served(env.factory, env.read_factory)
        finally:
            await client.close()
        return {
            "answers": play.answers,
            "states": play.states,
            "logs": sorted(logs),
            **sc.dump_world(env.factory),
            "served": served,
        }


#: The parts of a dump a digest is taken of, each its own, so that a test that fails says which of
#: the answers, the rows and what is served has moved.
PARTS = {
    "answers": ("answers", "states"),
    "rows": ("items", "queue", "logs"),
    "served": ("served",),
}


def fingerprint(result: dict[str, Any]) -> str:
    """The digest of a dump in three parts, ``answers.rows.served`` (eight hex digits each)."""
    return ".".join(
        served_bytes.digest({k: result[k] for k in keys if k in result})[:8]
        for keys in PARTS.values()
    )


# --------------------------------------------------------------------------- #
# The digests of the code before the item
# --------------------------------------------------------------------------- #

#: ``PYX_GOLDEN_DIR=<dir>`` records instead of asserting: each scenario's dump is written to
#: ``<dir>/<scenario>--<ending>.json`` and its digest appended to ``<dir>/golden27.txt``. Run on a
#: ``git archive`` of ae00a0f (with this file in its ``tests/`` and ``PYTHONPATH=<archive>/src:
#: <archive>/tests``: the package is installed editable from the worktree otherwise), it is how
#: ``GOLDEN27`` below was made.
GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")

#: (scenario, ending) -> the digest, ``answers.rows.served``, of what ae00a0f answered, stored and
#: served. (The "sent" lines of drafts that had a Date were recorded again when a draft got the time
#: it is sent for its Date: nothing else differs in their dumps.)
GOLDEN27: dict[tuple[str, str], str] = {
    ("add one file, then two", "edited"): "ea8791bb.5d54b5b4.6212cd4e",
    ("add one file, then two", "sent"): "fcd133c3.25ed3f9f.d6cbaa6a",
    # The "served" part of the next two moved on purpose with the download-type allowlist (a stored
    # ``x/pdf`` is now served by the web as ``application/octet-stream``; the one difference in the
    # dumps, nothing else moved). Answers and rows are those of ae00a0f.
    ("add a file, then remove one", "edited"): "be3ec8ce.c9d2e79c.63ed1e0b",
    ("add a file, then remove one", "sent"): "a9c6c189.dbed012a.88e5f2bf",
    ("remove the last file", "edited"): "2a938c5e.f6766a27.d3921462",
    ("remove the last file", "sent"): "8a18414a.62003fd4.7cf65475",
    ("remove every file in one request", "edited"): "c33f79be.9838ac51.00010917",
    ("remove every file in one request", "sent"): "08bac32e.24d2bad2.578f4398",
    ("odd files in one request", "edited"): "35a104af.2885fd04.5011342e",
    ("odd files in one request", "sent"): "b42046c4.a821b7fb.b76edd02",
    ("odd files one by one", "edited"): "8a273932.567fc055.0758a6bb",
    ("odd files one by one", "sent"): "35ada343.91986f92.418f86cb",
    ("a draft with a Bcc header and rows", "edited"): "a7783ff3.6aa8f2d8.23bfbfcb",
    ("a draft with a Bcc header and rows", "sent"): "76cbee02.b3be4696.fe02f4a2",
    ("a draft with Bcc rows only", "edited"): "c99ec8b1.03e1888d.3b34f711",
    ("a draft with Bcc rows only", "sent"): "8b8af31a.b360247a.3e06827b",
    ("a draft stored LF", "edited"): "2f39fe23.5b3e0f63.f2cf2839",
    ("a draft stored LF", "sent"): "4abfe0ae.0b6f0215.1d1add58",
    ("a draft with no From", "edited"): "35c8abc3.c1bfc53f.46d3d0e0",
    ("a draft with no From", "sent"): "01327ff8.b9d91905.a5713c99",
    ("a threaded draft, three files at once", "edited"): "b9df022d.f98ca186.8af0edf5",
    ("a threaded draft, three files at once", "sent"): "88148c28.a75c39a4.5e6f83a2",
    ("rich headers, three files at once", "edited"): "1879272a.5f866e1e.3d15047f",
    ("rich headers, three files at once", "sent"): "7062c81a.c11d17ee.b45d839e",
    ("rich headers, one file at a time", "edited"): "faf0ea20.2a76eb03.dddcfea8",
    ("rich headers, one file at a time", "sent"): "fb829ceb.6dc47362.24779257",
    ("folded headers, two files", "edited"): "8a3e9e19.778b4c11.a2d53ffa",
    ("folded headers, two files", "sent"): "3f8f0341.8eaf95f0.85be2123",
    ("8-bit headers, two files", "edited"): "63ea1f72.0d41215a.c0125ddf",
    ("8-bit headers, two files", "sent"): "25350e07.483f384a.b23ae232",
    ("files of a quarter of a megabyte and more", "edited"): "c3ac7151.514cbf69.c05d0131",
    ("files of a quarter of a megabyte and more", "sent"): "26b8c0d4.67d79ce7.3dc5f3bc",
    ("html with inline images", "edited"): "49d7a791.1a36bafe.493d9205",
    ("html with inline images", "sent"): "390c7c51.8b5fb38e.84ff8bc2",
    ("a signed draft", "edited"): "df7efa09.1b89f471.62716594",
    ("a signed draft", "sent"): "bd267bad.adb74d0d.1fd5ceec",
    ("a draft in the Outbox", "edited"): "2cd80deb.f7a0c278.876a7f96",
    ("a received message", "edited"): "a9047b51.50c41ef5.fc0ee75e",
    ("every answer that is an error", "edited"): "b1c019d8.987c56b3.503923d4",
    ("ids of several items", "edited"): "fa3eb7cb.61f5f96d.ac620730",
    ("ids of several items", "sent"): "9771a805.92bced46.1f4b99ec",
    ("a draft edited over EWS first", "edited"): "56b88465.a2533709.8038011b",
    ("a draft edited over EWS first", "sent"): "f7ae77ee.b27dbbe0.ccc37d17",
    ("a structured draft", "edited"): "17fb5d65.ef868f94.19b064c4",
    ("a structured draft", "sent"): "5e336a11.f6a89e71.4426eec4",
    ("a draft held as rows alone", "edited"): "5dc1585e.6c14789f.97c9d7d6",
    ("a draft held as rows alone", "sent"): "fc634fad.4b951479.fc5dcfb3",
    ("two drafts sent together", "edited"): "56e48bc1.103b2624.64a66473",
    ("two drafts sent together", "sent"): "5363049c.6f33af38.12a30733",
}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


@pytest.mark.parametrize(("name", "ending"), CASES_27, ids=[f"{n}: {e}" for n, e in CASES_27])
async def test_a_sequence_answers_stores_and_serves_what_ae00a0f_did(
    name: str, ending: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sequences of EWS CreateAttachment and DeleteAttachment (a file, then two; a file, then
    one removed; the last file removed; an empty file, an inline image, an item attachment and names
    that need RFC 2231; a Bcc; a draft stored LF; headers of every kind; files that go in with blob
    I/O; drafts of the Outbox, a signed draft and a received message; every answer that is an
    error; ids of several items), with a SendItem after them (``sent``) or without (``edited``):
    every answer (the AttachmentIds and the ChangeKeys among them), the state of each message after
    each request, the rows, the queue and what EWS, EAS and the web serve, digested. The digests are
    those of ae00a0f, where they were recorded twice (the same). (Passes on ae00a0f: it is the code
    after that is held to them.)"""
    result = await run_case_27(name, ending, tmp_path, monkeypatch)
    digest = fingerprint(result)
    if GOLDEN_DIR:
        out = Path(GOLDEN_DIR)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{_slug(name)}--{ending}.json").write_text(
            json.dumps(result, indent=1, sort_keys=True, default=str), encoding="utf-8"
        )
        with open(out / "golden27.txt", "a", encoding="utf-8") as table:
            table.write(f'    ("{name}", "{ending}"): "{digest}",\n')
        return
    assert GOLDEN27, "the digests of the code before the item have not been recorded"
    assert digest == GOLDEN27[(name, ending)], f"{name}: {ending}: {digest}"


def test_every_scenario_has_its_digest_and_every_digest_its_scenario() -> None:
    """A scenario added without being recorded on ae00a0f fails here, and so does a digest whose
    scenario is gone. (Passes on ae00a0f once recorded.)"""
    assert set(GOLDEN27) == set(CASES_27)


# --------------------------------------------------------------------------- #
# The world of the tests below
# --------------------------------------------------------------------------- #

BOSS = "boss@example.com"
ASST = "asst@example.com"
MALLORY = "mallory@example.com"
#: Every test below runs in a world of ``one_reading_scenarios.scenario_world`` (Alice with an
#: alias, Bob, Dora; the stamps and the multipart boundary pinned) with a read-only engine beside
#: the write one, as ``__main__`` builds the server, and three more accounts: Boss, who lets Asst
#: impersonate him, and Mallory, who may not.

big_request = pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")


@pytest.fixture(autouse=True)
def _let_the_allocator_trim_run() -> Iterator[None]:
    """A draft of a megabyte or more takes a large-message slot to be composed, and the slot that
    goes back with none left schedules the allocator trim a second later, in a daemon thread
    (``malloc-trim``). Nothing here counts threads or log records, but a timer that
    outlives its test fires in the next one: this lets it fire (it is not cancelled: that would
    leave the keeper believing a trim is still scheduled). The bound is 15 s for a timer of 1 s."""
    yield
    deadline = time.monotonic() + 15
    while any(t.name == "malloc-trim" for t in threading.enumerate()):
        assert time.monotonic() < deadline, "a trim timer did not fire"
        time.sleep(0.05)


@pytest_asyncio.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Play]:
    async with playing(tmp_path, monkeypatch) as play:
        yield play


def add_accounts(env: sc.Env) -> None:
    """Boss, Asst (who may impersonate him) and Mallory (who may not)."""
    from pyexchangeserver.store import create_user, set_delegate

    with session_scope(env.factory) as session:
        boss = create_user(session, BOSS, sc.PASSWORD, display_name="Boss")
        asst = create_user(session, ASST, sc.PASSWORD, display_name="Asst")
        create_user(session, MALLORY, sc.PASSWORD, display_name="Mallory")
        session.flush()
        assert boss.mailbox is not None
        set_delegate(session, boss.mailbox, asst, can_impersonate=True)


class playing:  # noqa: N801 - an async context manager, named as one reads
    """A fresh world in ``directory``, its servers started, and a :class:`Play` as Alice in it.
    ``logs`` is what ``one_reading_scenarios`` keeps of the log (the refusals)."""

    def __init__(self, directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self._world = sc.scenario_world(directory, monkeypatch)
        self._client: Any = None
        self.logs: list[str] = []

    async def __aenter__(self) -> Play:
        env, self.logs = self._world.__enter__()
        add_accounts(env)
        self._client = await sc.with_servers(env)
        return Play(
            env, EwsClient(self._client, username=sc.ALICE, password=sc.PASSWORD), self._client
        )

    async def __aexit__(self, *exc: object) -> None:
        try:
            await self._client.close()
        finally:
            self._world.__exit__(None, None, None)


def codes(answer: str) -> list[str]:
    """The response codes of an answer (``Play.call``'s text), in order."""
    return re.findall(r"<ns\d+:ResponseCode>([^<]*)</ns\d+:ResponseCode>", answer)


def keys_of(answer: str) -> list[str]:
    """The ChangeKeys an answer carries (the RootItemChangeKey of each message), in order."""
    return re.findall(r'RootItemChangeKey="([^"]*)"', answer)


def engines_of(env: sc.Env) -> tuple[Engine, Engine]:
    """The write engine and the read-only one."""
    return env.factory.kw["bind"], env.read_factory.kw["bind"]


@contextmanager
def statements_of(engine: Engine) -> Iterator[list[str]]:
    """Every statement the engine executes until the block ends."""
    seen: list[str] = []

    def spy(conn, cursor, statement, parameters, context, executemany) -> None:  # noqa: ANN001
        seen.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", spy)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", spy)


def item_updates(seen: list[str]) -> list[str]:
    return [s for s in seen if s.startswith("UPDATE item SET")]


def _checked_out(engine: Engine) -> int:
    """How many of the engine's pooled connections are in use now."""
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    return pool.checkedout()


def compositions(probe: LockProbe) -> list[bool]:
    """For each message the lean composer wrote under the probe, in order: whether its thread had a
    write transaction open (the probe's threshold decides which messages are seen)."""
    return [op.in_write_transaction for op in probe.serializations() if op.how == "AttachedFiles"]


@contextmanager
def no_database() -> Iterator[None]:
    """Nothing opens a session or a connection inside the block."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the database was touched")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Session, "__init__", refuse)
        patch.setattr(Engine, "connect", refuse)
        patch.setattr(Engine, "begin", refuse)
        yield


def direct_write(env: sc.Env) -> str:
    """Another writer: a row added by a thread of its own, which needs the write lock. It is an
    address of Bob's: a change of Alice's own would make a plan for her draft stale."""
    from pyexchangeserver.store import UserAddress, user_by_address

    with session_scope(env.factory) as session:
        bob = user_by_address(session, sc.BOB)
        assert bob is not None
        session.add(UserAddress(user_id=bob.id, address="robert@example.com"))
    return "written"


async def until(condition: Callable[[], bool], what: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


@contextmanager
def after_the_plan(operation: str, action: Callable[[], None]) -> Iterator[list[int]]:
    """Run ``action`` once, in the thread of the first ``operation`` request, right after its
    compute step: between the phases, with no transaction of its own open. Yields the list of
    compute steps made so far (a request ``action`` makes of the same operation has its own).
    The preparer is put back when the block ends."""
    from pyexchangeserver.ews.operations.base import PREPARERS, Preparer

    original = PREPARERS[operation]
    calls: list[int] = []

    def compute(facts: Any, held: ExitStack) -> object:
        result = original.compute(facts, held)
        calls.append(1)
        if len(calls) == 1:
            action()
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(
            PREPARERS, operation, Preparer(read=original.read, compute=compute, load=original.load)
        )
        yield calls


def on_the_loop(
    loop: asyncio.AbstractEventLoop, make: Callable[[], Awaitable[Any]]
) -> Callable[[], None]:
    """An action for :func:`after_the_plan` that is a request of the test's own client: it runs on
    the test's loop, while the request that waits for it sits in its worker thread."""

    def act() -> None:
        asyncio.run_coroutine_threadsafe(_awaited(make()), loop).result(60)

    return act


async def _awaited(work: Awaitable[Any]) -> Any:
    return await work


# --------------------------------------------------------------------------- #
# 1. The phases: nothing of the composition runs inside the write transaction
# --------------------------------------------------------------------------- #


@big_request
async def test_adding_a_file_to_a_draft_composes_it_with_no_write_transaction_open(
    rig: Play,
) -> None:
    """A draft of four photos (0.5 MiB) and a file of 150 KB added: under the lock probe the draft
    is composed once, on a thread that holds no write transaction, and the request takes the write
    lock once, for the rows. (Fails on ae00a0f: the draft was composed inside the transaction.)"""
    draft = rig.photos(4, 100_000)
    with lock_probe(threshold=64 * KIB) as probe:
        answer = await rig.create(draft, file_xml("new.bin", blob_of("new", 150_000)))
    assert codes(answer) == ["NoError"]
    probe.assert_nothing_inside_lock()
    assert compositions(probe) == [False], "the draft is composed once, outside the lock"
    assert len(probe.transactions) == 1, [t.site for t in probe.transactions]
    state = state_of(rig.env, draft)
    assert state is not None and [f[1] for f in state["files"]][-1] == "new.bin"
    assert state["mime"][0] > 600_000


@big_request
async def test_taking_a_file_off_a_draft_composes_it_with_no_write_transaction_open(
    rig: Play,
) -> None:
    """(Fails on ae00a0f: the draft was composed inside the transaction.)"""
    draft = rig.photos(5, 100_000)
    with lock_probe(threshold=64 * KIB) as probe:
        answer = await rig.delete(draft.file(1))
    assert codes(answer) == ["NoError"]
    probe.assert_nothing_inside_lock()
    assert compositions(probe) == [False]
    assert len(probe.transactions) == 1, [t.site for t in probe.transactions]
    state = state_of(rig.env, draft)
    assert state is not None and [f[0] for f in state["files"]] == [0, 2, 3, 4]


@big_request
async def test_a_draft_is_composed_once_however_many_files_the_request_adds(rig: Play) -> None:
    """Three files in one request: one composition, with all three in it, and the item written once
    (it was composed three times, and written three times, one file at a time, in the lock).
    (Fails on ae00a0f: three compositions inside the transaction.)"""
    draft = rig.photos(3, 100_000)
    write_engine, _ = engines_of(rig.env)
    with lock_probe(threshold=64 * KIB) as probe, statements_of(write_engine) as seen:
        answer = await rig.create(
            draft,
            file_xml("a.bin", blob_of("a", 80_000)),
            file_xml("b.bin", blob_of("b", 90_000)),
            file_xml("c.bin", blob_of("c", 70_000)),
        )
    assert codes(answer) == ["NoError"] * 3
    assert compositions(probe) == [False]
    probe.assert_nothing_inside_lock()
    assert len(item_updates(seen)) == 1, item_updates(seen)
    state = state_of(rig.env, draft)
    assert state is not None and [f[1] for f in state["files"]][-3:] == ["a.bin", "b.bin", "c.bin"]


@big_request
async def test_a_draft_is_composed_once_however_many_files_the_request_takes_off(
    rig: Play,
) -> None:
    """Four ids of one draft (and a repeated one): one composition, the item written once.
    (Fails on ae00a0f: four compositions inside the transaction, four writes of the item.)"""
    draft = rig.photos(6, 100_000)
    write_engine, _ = engines_of(rig.env)
    with lock_probe(threshold=64 * KIB) as probe, statements_of(write_engine) as seen:
        answer = await rig.delete(
            draft.file(5), draft.file(0), draft.file(5), draft.file(2), draft.file(1)
        )
    assert codes(answer) == ["NoError", "NoError", "ErrorInvalidAttachmentId", "NoError", "NoError"]
    assert compositions(probe) == [False]
    probe.assert_nothing_inside_lock()
    assert len(item_updates(seen)) == 1, item_updates(seen)
    state = state_of(rig.env, draft)
    assert state is not None and [f[0] for f in state["files"]] == [3, 4]


@big_request
async def test_the_content_of_a_file_is_decoded_before_the_write_transaction_opens(
    rig: Play, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The base64 of a file of 150 KB is decoded once, on a thread with no write transaction open
    (it was decoded in the transaction). (Fails on ae00a0f.)"""
    draft = rig.photos(1, 20_000)
    seen: list[bool] = []
    original = base64.b64decode
    with lock_probe() as probe:

        def decoding(text: Any, *args: Any, **kwargs: Any) -> bytes:
            if len(text) > 100_000:
                seen.append(probe.write_transaction_open())
            return original(text, *args, **kwargs)

        monkeypatch.setattr(base64, "b64decode", decoding)
        assert codes(await rig.create(draft, file_xml("big.bin", blob_of("big", 150_000)))) == [
            "NoError"
        ]
    assert seen == [False], seen


@big_request
async def test_no_connection_is_held_while_a_draft_is_composed(
    rig: Play, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the draft is composed neither engine has a connection checked out: the read-only
    session is closed, and the write transaction is not yet open (for a removal as for an
    addition). (Fails on ae00a0f: the write engine had one.)"""
    draft = rig.photos(3, 30_000)
    write_engine, read_engine = engines_of(rig.env)
    original = compose.compose_from_store
    checked_out: list[tuple[int, int]] = []

    def look(*args: Any, **kwargs: Any) -> bytes:
        checked_out.append((_checked_out(write_engine), _checked_out(read_engine)))
        return original(*args, **kwargs)

    monkeypatch.setattr(compose, "compose_from_store", look)
    assert codes(await rig.create(draft, file_xml("a.bin", blob_of("a", 5_000)))) == ["NoError"]
    assert codes(await rig.delete(draft.file(0))) == ["NoError"]
    assert checked_out == [(0, 0), (0, 0)], "(write engine, read engine), for each composition"


@big_request
async def test_a_request_with_nothing_prepared_does_it_all_inline_as_before(
    rig: Play, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handler the transport leaves unprepared (the preparers taken away here, as a test that
    calls the handler is) composes inside the transaction, once for each file, and answers the
    same. (Passes on ae00a0f: it is all that code does.)"""
    from pyexchangeserver.ews.operations.base import PREPARERS

    monkeypatch.delitem(PREPARERS, "CreateAttachment", raising=False)
    monkeypatch.delitem(PREPARERS, "DeleteAttachment", raising=False)
    draft = rig.photos(3, 100_000)
    with lock_probe(threshold=64 * KIB) as probe:
        added = await rig.create(
            draft, file_xml("a.bin", blob_of("a", 80_000)), file_xml("b.bin", blob_of("b", 90_000))
        )
        removed = await rig.delete(draft.file(0), draft.file(1))
    assert codes(added) == ["NoError"] * 2 and codes(removed) == ["NoError"] * 2
    assert compositions(probe) == [True] * 4, "inside the transaction, for each file"
    state = state_of(rig.env, draft)
    assert state is not None and [f[1] for f in state["files"]] == ["p2.jpg", "a.bin", "b.bin"]


@pytest.mark.parametrize(
    "name",
    [
        "add one file, then two",
        "add a file, then remove one",
        "odd files in one request",
        "rich headers, three files at once",
        "every answer that is an error",
        "ids of several items",
    ],
)
async def test_the_inline_path_gives_the_digests_of_ae00a0f_too(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the preparers taken away (everything composed inside the transaction, as every request
    was) a sequence is answered, stored and served as ae00a0f did: the inline path that a stale plan
    and an unprepared handler fall back on is the old code. (Passes on ae00a0f.)"""
    from pyexchangeserver.ews.operations.base import PREPARERS

    monkeypatch.delitem(PREPARERS, "CreateAttachment", raising=False)
    monkeypatch.delitem(PREPARERS, "DeleteAttachment", raising=False)
    ending = "edited"
    result = await run_case_27(name, ending, tmp_path, monkeypatch)
    assert fingerprint(result) == GOLDEN27[(name, ending)]


# --------------------------------------------------------------------------- #
# 2. The large-message slot
# --------------------------------------------------------------------------- #
# (the ``slots`` fixture of test_slots: messages from 30 KB are large, two slots as in
# production, a keeper of its own)


def photos_over_the_threshold(rig: Play) -> Stored:
    """A draft of 60 KB of photos: a message of 80 KB, which is large with the lowered threshold."""
    return rig.photos(3, 20_000)


@big_request
async def test_a_large_draft_waits_for_its_slot_outside_any_write_transaction(
    rig: Play, slots: None, caplog: pytest.LogCaptureFixture
) -> None:
    """With both slots taken by others, a request that adds a file to a large draft waits for a
    slot in its worker, with no write transaction begun and another writer not held up, takes the
    first that comes free and is answered. (Fails on ae00a0f: it took no slot, and was answered at
    once.)"""
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    draft = photos_over_the_threshold(rig)
    with HeldSlots(2) as held, lock_probe() as probe:
        sending = asyncio.create_task(rig.create(draft, file_xml("a.bin", blob_of("a", 10_000))))
        await until(lambda: bool(_waits(caplog)), "the request to wait for a slot", 8)
        assert not sending.done()
        assert probe.transactions == [], "a write transaction began while the request waited"
        began = time.monotonic()
        await asyncio.to_thread(direct_write, rig.env)
        assert time.monotonic() - began < 3.0, "another writer was held up by the waiting request"
        held.release(0)
        answer = await asyncio.wait_for(sending, 30)
    assert codes(answer) == ["NoError"]
    assert any("got a large-send slot after" in r.getMessage() for r in caplog.records)


@big_request
async def test_a_large_draft_waits_for_its_slot_before_a_removal_too(
    rig: Play, slots: None, caplog: pytest.LogCaptureFixture
) -> None:
    """(Fails on ae00a0f, as the addition's does.)"""
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    draft = photos_over_the_threshold(rig)
    with HeldSlots(2) as held, lock_probe() as probe:
        sending = asyncio.create_task(rig.delete(draft.file(0)))
        await until(lambda: bool(_waits(caplog)), "the request to wait for a slot", 8)
        assert not sending.done()
        assert probe.transactions == [], "a write transaction began while the request waited"
        held.release(1)
        answer = await asyncio.wait_for(sending, 30)
    assert codes(answer) == ["NoError"]


@big_request
async def test_a_small_draft_takes_no_slot(
    rig: Play, slots: None, caplog: pytest.LogCaptureFixture
) -> None:
    """The slot is sized from the draft and the file: a draft of 7 KB takes none, and with every
    slot taken it is answered at once. (Passes on ae00a0f.)"""
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    draft = rig.photos(1, 5_000)
    with HeldSlots(2):
        answer = await asyncio.wait_for(rig.create(draft, file_xml("a.bin", b"x" * 500)), 10)
        removal = await asyncio.wait_for(rig.delete(draft.file(0)), 10)
    assert codes(answer) == ["NoError"] and codes(removal) == ["NoError"]
    assert _waits(caplog) == []


@big_request
async def test_a_file_that_makes_the_message_large_takes_a_slot_though_the_draft_alone_is_small(
    rig: Play, slots: None, caplog: pytest.LogCaptureFixture
) -> None:
    """The slot is sized from the draft AND the new file: a draft of 7 KB that is given a file of
    60 KB becomes a message of 87 KB, which is large, so with both slots taken by others the
    request waits for one (outside any transaction), and is answered when one comes free. (Fails on
    ae00a0f: it took no slot.)"""
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    draft = rig.photos(1, 5_000)
    with HeldSlots(2) as held, lock_probe() as probe:
        sending = asyncio.create_task(rig.create(draft, file_xml("a.bin", blob_of("a", 60_000))))
        await until(lambda: bool(_waits(caplog)), "the request to wait for a slot", 8)
        assert not sending.done()
        assert probe.transactions == [], "a write transaction began while the request waited"
        held.release(0)
        answer = await asyncio.wait_for(sending, 30)
    assert codes(answer) == ["NoError"]


@big_request
async def test_the_slot_is_held_while_the_draft_is_composed_and_stored_and_given_back(
    rig: Play, slots: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One slot is taken for the request: held while the draft is composed and while it is stored,
    and free after the answer (one request after another do not exhaust the two). (Fails on
    ae00a0f: it took no slot.)"""
    draft = photos_over_the_threshold(rig)
    held_when: dict[str, int] = {}
    original = compose.compose_from_store

    def composing(*args: Any, **kwargs: Any) -> bytes:
        held_when["composing"] = submission._keeper._held  # noqa: SLF001
        return original(*args, **kwargs)

    # (the store is seen where it happens, in the statement that writes the file's row, whatever
    # code issues it)
    @event.listens_for(Engine, "before_cursor_execute")
    def storing(conn, cursor, statement, parameters, context, many) -> None:  # noqa: ANN001
        if statement.lstrip().startswith(("INSERT INTO attachment", "DELETE FROM attachment")):
            held_when.setdefault("storing", submission._keeper._held)  # noqa: SLF001

    monkeypatch.setattr(compose, "compose_from_store", composing)
    try:
        for _ in range(3):  # (three requests one after another: none leaves a slot held)
            held_when.clear()
            answer = await rig.create(draft, file_xml("a.bin", blob_of("a", 10_000)))
            assert codes(answer) == ["NoError"]
            assert held_when == {"composing": 1, "storing": 1}, held_when
            assert submission._keeper._held == 0  # noqa: SLF001
        held_when.clear()
        assert codes(await rig.delete(draft.file(0))) == ["NoError"]
        assert held_when == {"composing": 1, "storing": 1}, held_when
        assert submission._keeper._held == 0  # noqa: SLF001
    finally:
        event.remove(Engine, "before_cursor_execute", storing)


@big_request
async def test_the_slot_is_given_back_when_the_compose_fails(
    rig: Play, slots: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The compose raises: the request fails (HTTP 500, as it did when it raised inside the
    transaction), nothing is stored, and the slot it took is free. (Fails on ae00a0f: it took no
    slot to give back.)"""
    draft = photos_over_the_threshold(rig)
    before = state_of(rig.env, draft)
    held_when: list[int] = []

    def fail(*args: Any, **kwargs: Any) -> bytes:
        held_when.append(submission._keeper._held)  # noqa: SLF001
        raise RuntimeError("the compose failed (a test)")

    monkeypatch.setattr(compose, "compose_from_store", fail)
    with pytest.raises(EwsClientError) as raised:
        await rig.create(draft, file_xml("a.bin", blob_of("a", 10_000)))
    assert raised.value.status == 500
    with pytest.raises(EwsClientError):
        await rig.delete(draft.file(0))
    assert held_when == [1, 1], "the slot was taken before the compose, for both requests"
    assert submission._keeper._held == 0, "a leaked slot would keep every later message waiting"  # noqa: SLF001
    assert state_of(rig.env, draft) == before, "nothing was stored"


# --------------------------------------------------------------------------- #
# 3. The re-checks: a draft that changed between the phases
# --------------------------------------------------------------------------- #
# A request's plan is for the draft as it was read. The commit finds the draft again and, if it is
# no longer that draft (another request edited, moved, sent or deleted it), answers as the code
# before answered at that point. Each case here runs three times, in worlds of their own:
#
# * RACED: the request's compute step is followed by the other request, and then the commit;
# * FIRST: the other request first, then ours, prepared as any request is (the draft it finds is the
#   draft as it is after the other);
# * INLINE: the other request first, then ours with its preparer taken away: the code before.
#
# The three must be one: the same answer, the same rows (the digest of ``dump_world`` and each
# message's state), and the raced one says in the log that it composed again, once, naming nothing.

DRAFTS_LOGGER = "pyexchangeserver.ews.operations.draftplan"


class Infos(logging.Handler):
    """The INFO lines of the logger that says a plan did not stand."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@dataclass
class Lived:
    """What one world made of a request: its answer, everything it stored, the state of each draft,
    the lines the plan logged, and whether the draft was composed inside the write transaction."""

    answer: str
    world: dict[str, Any]
    states: list[dict[str, Any] | None]
    infos: list[str]
    composed_in_the_lock: list[bool]
    mimes: list[bytes | None]


def mime_of(env: sc.Env, message: Stored) -> bytes | None:
    """The MIME the database holds for the message (None: it is gone)."""
    with session_scope(env.read_factory) as session:
        item = session.scalar(
            select(Item).where(Item.mailbox_id == message.mailbox_id, Item.mid == message.mid)
        )
        return None if item is None else item.mime_blob


Request = Callable[[Play, list[Stored]], Awaitable[str]]
Build = Callable[[Play], list[Stored]]
Competing = Callable[[Play, list[Stored]], Awaitable[None]]


async def lived(
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    operation: str,
    build: Build,
    request: Request,
    competing: Competing,
) -> Lived:
    """One world, one of the three runs (``raced``, ``first``, ``inline``) of a request of
    ``operation`` against the other request ``competing``, on the drafts ``build`` makes."""
    from pyexchangeserver.ews.operations.base import PREPARERS

    infos = Infos()
    logger = logging.getLogger(DRAFTS_LOGGER)
    logger.addHandler(infos)
    previous = logger.level
    logger.setLevel(logging.INFO)
    try:
        async with playing(directory, monkeypatch) as play:
            drafts = build(play)
            loop = asyncio.get_running_loop()
            with lock_probe(threshold=32 * KIB) as probe:
                if mode == "raced":
                    act = on_the_loop(loop, lambda: competing(play, drafts))
                    with after_the_plan(operation, act) as computed:
                        answer = await request(play, drafts)
                    assert computed, "the request was prepared"
                else:
                    if mode == "inline":
                        monkeypatch.delitem(PREPARERS, operation, raising=False)
                    await competing(play, drafts)
                    answer = await request(play, drafts)
            return Lived(
                answer,
                sc.dump_world(play.env.factory),
                [state_of(play.env, m) for m in play.messages],
                list(infos.lines),
                compositions(probe),
                [mime_of(play.env, m) for m in play.messages],
            )
    finally:
        logger.setLevel(previous)
        logger.removeHandler(infos)


async def another_file(play: Play, drafts: list[Stored]) -> None:
    """Another request adds a file to the first draft."""
    await play.ews.call(create_xml(drafts[0].ref, file_xml("other.bin", blob_of("other", 40_000))))


async def another_removal(play: Play, drafts: list[Stored]) -> None:
    """Another request takes the first file off the first draft."""
    await play.ews.call(delete_xml(drafts[0].file(0)))


async def a_new_subject(play: Play, drafts: list[Stored]) -> None:
    """Another request changes the subject of the first draft (UpdateItem)."""
    await play.ews.call(sc.update_xml(drafts[0].ref, "SaveOnly", "subject"))


async def a_send(play: Play, drafts: list[Stored]) -> None:
    """The first draft is sent."""
    await play.ews.call(send_xml(drafts[0].ref))


async def a_deletion(play: Play, drafts: list[Stored]) -> None:
    """The first draft is deleted."""
    await play.ews.delete_item(drafts[0].ref, delete_type="HardDelete")


async def moved_to_the_inbox(play: Play, drafts: list[Stored]) -> None:
    """The first draft is moved to the Inbox with the id it has (a move that keeps the mid: the
    web's and EAS's): it is no draft any more, and its change number moved."""
    from pyexchangeserver.store import move_item

    with session_scope(play.env.factory) as session:
        item = session.scalar(
            select(Item).where(Item.mailbox_id == drafts[0].mailbox_id, Item.mid == drafts[0].mid)
        )
        assert item is not None
        inbox = folder_by_role(session, item.mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        move_item(session, item, inbox)


async def an_unrelated_write(play: Play, drafts: list[Stored]) -> None:
    """A write that is no change to the draft: an address added to Bob's account."""
    direct_write(play.env)


async def a_second_draft_is_edited(play: Play, drafts: list[Stored]) -> None:
    """The other draft of the world is edited (the first is not)."""
    await play.ews.call(create_xml(drafts[1].ref, file_xml("elsewhere.bin", b"elsewhere")))


def two_drafts(play: Play) -> list[Stored]:
    return [play.photos(4, 60_000, seed=41), play.photos(3, 50_000, seed=42)]


def one_draft(play: Play) -> list[Stored]:
    return [play.photos(4, 60_000, seed=41)]


async def adds_three_files(play: Play, drafts: list[Stored]) -> str:
    return await play.create(
        drafts[0],
        file_xml("a.bin", blob_of("a", 30_000)),
        file_xml("bad.bin", encoded="abc"),
        file_xml("b.bin", blob_of("b", 31_000)),
        file_xml("c.bin", blob_of("c", 32_000)),
    )


async def takes_two_files_off(play: Play, drafts: list[Stored]) -> str:
    return await play.delete(drafts[0].file(1), "not an id", drafts[0].file(2), drafts[0].file(1))


async def takes_files_off_two_drafts(play: Play, drafts: list[Stored]) -> str:
    return await play.delete(
        drafts[0].file(0), drafts[1].file(2), drafts[0].file(3), drafts[1].file(0)
    )


#: name -> (the other request, whether the plan no longer stands for the draft (the request then
#: composes the draft again, and says so), or None where it stands).
RACES: dict[str, tuple[Competing, bool | None]] = {
    "another file is added": (another_file, True),
    "the first file is taken off": (another_removal, True),
    "the subject is changed": (a_new_subject, True),
    "the draft is moved out of Drafts": (moved_to_the_inbox, True),
    "the draft is sent": (a_send, False),
    "the draft is deleted": (a_deletion, False),
    "an unrelated write": (an_unrelated_write, None),
}


async def settle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    build: Build,
    request: Request,
    competing: Competing,
) -> tuple[Lived, Lived, Lived]:
    raced = await lived(
        tmp_path / "raced", monkeypatch, "raced", operation, build, request, competing
    )
    first = await lived(
        tmp_path / "first", monkeypatch, "first", operation, build, request, competing
    )
    inline = await lived(
        tmp_path / "inline", monkeypatch, "inline", operation, build, request, competing
    )
    return raced, first, inline


def assert_one_world(raced: Lived, first: Lived, inline: Lived) -> None:
    """The three runs left the same answer, rows and states."""
    assert raced.answer == first.answer == inline.answer
    assert raced.world == first.world == inline.world
    assert raced.states == first.states == inline.states
    assert raced.mimes == first.mimes == inline.mimes


@big_request
@pytest.mark.parametrize("race", list(RACES))
@pytest.mark.parametrize(
    ("operation", "request_of", "codes_when_there"),
    [
        (
            "CreateAttachment",
            adds_three_files,
            ["NoError", "ErrorInvalidArgument", "NoError", "NoError"],
        ),
        (
            "DeleteAttachment",
            takes_two_files_off,
            ["NoError", "ErrorInvalidAttachmentId", "NoError", "ErrorInvalidAttachmentId"],
        ),
    ],
    ids=["a request of several files", "a request of several ids"],
)
async def test_a_draft_that_changed_between_the_phases_is_answered_as_it_always_was(
    race: str,
    operation: str,
    request_of: Request,
    codes_when_there: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another request lands between our request's compute step and its commit. Whatever it did to
    the draft, the answer, the rows and the change numbers are those of the request made after it
    (prepared as any is) and of the code before (the preparer taken away): a draft that changed is
    composed again from its rows, in the transaction, and the log says so once and names nothing;
    a draft that is gone is ErrorItemNotFound (every file), or every id an ErrorInvalidAttachmentId;
    a write that is no change to the draft leaves the plan standing: no line, and the draft
    composed outside the lock. (Fails on ae00a0f: it has no compute step to land after.)"""
    competing, composes_again = RACES[race]
    raced, first, inline = await settle(
        tmp_path, monkeypatch, operation, one_draft, request_of, competing
    )
    assert_one_world(raced, first, inline)
    assert first.infos == [] and inline.infos == []
    if composes_again:
        assert len(raced.infos) == 1, raced.infos
        line = raced.infos[0]
        assert operation in line and "composed again inside its transaction" in line, line
        assert "the draft changed" in line, line
        assert "@" not in line and ".bin" not in line, "the line names nothing"
        if race != "the draft is moved out of Drafts":  # (no draft: nothing to compose)
            assert all(raced.composed_in_the_lock[-1:]), "composed again inside the transaction"
    elif composes_again is None:
        assert raced.infos == [], raced.infos
        assert raced.composed_in_the_lock == [False], "the plan stood: composed outside the lock"
        assert codes(raced.answer) == codes_when_there
    else:
        assert raced.infos == [], "a draft that is gone is not composed again"
    if composes_again is False:
        gone = (
            "ErrorItemNotFound" if operation == "CreateAttachment" else "ErrorInvalidAttachmentId"
        )
        assert set(codes(raced.answer)) == {gone}, codes(raced.answer)


@big_request
async def test_only_the_draft_that_changed_is_composed_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ids of two drafts in one request, and one of them is edited between the phases: that one is
    composed again inside the transaction, the other keeps its plan (one line in the log; one
    composition outside the lock, one inside), and the answers, in the order asked, and the rows are
    those of the code before. (Fails on ae00a0f.)"""
    raced, first, inline = await settle(
        tmp_path,
        monkeypatch,
        "DeleteAttachment",
        two_drafts,
        takes_files_off_two_drafts,
        another_file,
    )
    assert_one_world(raced, first, inline)
    assert len(raced.infos) == 1 and "the draft changed" in raced.infos[0]
    # (the first draft: one composition each for its two ids, inside the transaction; the second:
    # one, outside it; and the other request's, outside)
    assert raced.composed_in_the_lock.count(True) == 2, raced.composed_in_the_lock
    assert raced.composed_in_the_lock.count(False) == 3, raced.composed_in_the_lock
    assert codes(raced.answer) == ["NoError"] * 4
    assert first.infos == [] and inline.infos == []
    assert True not in first.composed_in_the_lock, "both drafts planned: nothing in the lock"


@big_request
async def test_a_draft_edited_elsewhere_does_not_disturb_the_plan_of_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other draft of the world is edited between the phases: the plan for ours stands, and the
    draft is composed once, outside the lock. (Fails on ae00a0f.)"""
    raced, first, inline = await settle(
        tmp_path,
        monkeypatch,
        "CreateAttachment",
        two_drafts,
        adds_three_files,
        a_second_draft_is_edited,
    )
    assert_one_world(raced, first, inline)
    assert raced.infos == [] and True not in raced.composed_in_the_lock


@big_request
async def test_the_request_of_a_gone_draft_creates_no_row_and_composes_nothing_in_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The draft is sent between the phases of a request that adds three files: every file is
    ErrorItemNotFound, nothing of them is stored (the draft's rows went with the send), and the
    plan made for it is thrown away. (Fails on ae00a0f.)"""
    raced, _first, _inline = await settle(
        tmp_path, monkeypatch, "CreateAttachment", one_draft, adds_three_files, a_send
    )
    assert codes(raced.answer) == ["ErrorItemNotFound"] * 4
    assert raced.states == [None]
    assert raced.composed_in_the_lock == [False], "composed once, outside the lock, for nothing"


# --------------------------------------------------------------------------- #
# 4. The caller's rights: the mailbox a request acts on
# --------------------------------------------------------------------------- #
# CreateAttachment and DeleteAttachment ask for no right beyond the mailbox they act on: the
# principal's own, or the target of an ExchangeImpersonation the principal is granted. The transport
# resolves it in both phases; a plan is for an item of that mailbox.


def impersonating(address: str) -> str:
    return (
        "<t:ExchangeImpersonation><t:ConnectingSID>"
        f"<t:PrimarySmtpAddress>{address}</t:PrimarySmtpAddress>"
        "</t:ConnectingSID></t:ExchangeImpersonation>"
    )


def bosses_draft(play: Play) -> list[Stored]:
    """A draft of Boss's with no From line (it is composed From its owner's primary address, which
    the plan carries), three photos."""
    raw = without_from(sc.photos(count=3, each=40_000, seed=51))
    stored = sc.store(play.env, raw, SpecialFolder.DRAFTS, BOSS)
    message = Stored(stored.mailbox_id, stored.mid)
    play.messages.append(message)
    return [message]


async def asst_adds(play: Play, drafts: list[Stored]) -> str:
    """Asst, impersonating Boss, adds two files to Boss's draft."""
    response = await play.as_user(ASST).call(
        create_xml(
            drafts[0].ref, file_xml("a.bin", blob_of("a", 20_000)), file_xml("b.bin", b"bee")
        ),
        header_xml=impersonating(BOSS),
    )
    return normalized(response)


async def asst_removes(play: Play, drafts: list[Stored]) -> str:
    response = await play.as_user(ASST).call(
        delete_xml(drafts[0].file(0), drafts[0].file(2)), header_xml=impersonating(BOSS)
    )
    return normalized(response)


async def boss_adds(play: Play, drafts: list[Stored]) -> str:
    response = await play.as_user(BOSS).call(
        create_xml(
            drafts[0].ref, file_xml("a.bin", blob_of("a", 20_000)), file_xml("b.bin", b"bee")
        )
    )
    return normalized(response)


async def nothing_meanwhile(play: Play, drafts: list[Stored]) -> None:
    return None


@big_request
async def test_an_assistant_impersonating_the_boss_edits_his_draft_as_the_boss_would(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request acts on Boss's mailbox, prepared for it and stored in it, with the answers and
    rows the boss's own request leaves; the draft is composed outside the lock. (Fails on
    ae00a0f: it composed inside the transaction.)"""
    mine = await lived(
        tmp_path / "asst", monkeypatch, "first", "CreateAttachment", bosses_draft, asst_adds,
        nothing_meanwhile,
    )  # fmt: skip
    his = await lived(
        tmp_path / "boss", monkeypatch, "first", "CreateAttachment", bosses_draft, boss_adds,
        nothing_meanwhile,
    )  # fmt: skip
    assert mine.answer == his.answer
    assert mine.world == his.world and mine.states == his.states
    assert codes(mine.answer) == ["NoError", "NoError"]
    assert mine.composed_in_the_lock == [False]
    assert mine.infos == []


@big_request
async def test_an_assistant_removing_files_from_the_bosss_draft_is_prepared_for_his_mailbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Fails on ae00a0f: it composed inside the transaction.)"""
    mine = await lived(
        tmp_path, monkeypatch, "first", "DeleteAttachment", bosses_draft, asst_removes,
        nothing_meanwhile,
    )  # fmt: skip
    assert codes(mine.answer) == ["NoError", "NoError"]
    assert mine.composed_in_the_lock == [False]
    assert mine.states[0] is not None and [f[0] for f in mine.states[0]["files"]] == [1]


async def revoke_impersonation(play: Play, drafts: list[Stored]) -> None:
    from pyexchangeserver.store import set_delegate, user_by_address

    with session_scope(play.env.factory) as session:
        boss, asst = user_by_address(session, BOSS), user_by_address(session, ASST)
        assert boss is not None and asst is not None and boss.mailbox is not None
        set_delegate(session, boss.mailbox, asst, can_impersonate=False)


@big_request
async def test_an_impersonation_revoked_between_the_phases_is_denied_at_the_commit_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The grant is gone when the commit resolves the request's mailbox again: the fault the code
    before gave (HTTP 500, ErrorImpersonateUserDenied), nothing stored, and the slot the request
    took is free. (Fails on ae00a0f: it has no compute step to land after.)"""
    async with playing(tmp_path, monkeypatch) as play:
        drafts = bosses_draft(play)
        before = state_of(play.env, drafts[0])
        loop = asyncio.get_running_loop()
        revoke = on_the_loop(loop, lambda: revoke_impersonation(play, drafts))
        with after_the_plan("CreateAttachment", revoke), pytest.raises(EwsClientError) as raised:
            await asst_adds(play, drafts)
        assert raised.value.status == 500
        assert b"ErrorImpersonateUserDenied" in raised.value.body
        assert state_of(play.env, drafts[0]) == before
        assert submission._keeper._held == 0  # noqa: SLF001


@big_request
async def test_a_caller_who_may_not_impersonate_is_denied_before_anything_is_prepared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mallory names Boss in an ExchangeImpersonation header: the same fault, nothing composed,
    nothing stored. (Passes on ae00a0f.)"""
    async with playing(tmp_path, monkeypatch) as play:
        drafts = bosses_draft(play)
        before = state_of(play.env, drafts[0])
        with lock_probe(threshold=32 * KIB) as probe, pytest.raises(EwsClientError) as raised:
            await play.as_user(MALLORY).call(
                create_xml(drafts[0].ref, file_xml("a.bin", blob_of("a", 20_000))),
                header_xml=impersonating(BOSS),
            )
        assert raised.value.status == 500
        assert compositions(probe) == [], "nothing was composed"
        assert state_of(play.env, drafts[0]) == before


async def boss_changes_address(play: Play, drafts: list[Stored]) -> None:
    """Boss's primary address changes (the old one stays his, as an alias, so that the header that
    names it still resolves)."""
    from pyexchangeserver.store import UserAddress, user_by_address

    with session_scope(play.env.factory) as session:
        boss = user_by_address(session, BOSS)
        assert boss is not None
        session.add(UserAddress(user_id=boss.id, address=BOSS))
        boss.primary_address = "boss.renamed@example.com"


@big_request
@pytest.mark.parametrize(
    ("operation", "request_of"),
    [("CreateAttachment", asst_adds), ("DeleteAttachment", asst_removes)],
    ids=["an addition", "a removal"],
)
async def test_an_owner_whose_address_changed_meanwhile_gets_the_draft_composed_again(
    operation: str, request_of: Request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draft with no originator row is composed From the owner's primary address, which is read
    from the mailbox: the change number does not say it moved. The plan carries the address it was
    composed with, and the commit composes again when it is no longer the owner's: the message
    says From the new address, as the request made after the change (or the code before) leaves it,
    and the log names the owner's address, not the address. (Fails on ae00a0f.)"""
    raced, first, inline = await settle(
        tmp_path, monkeypatch, operation, bosses_draft, request_of, boss_changes_address
    )
    assert_one_world(raced, first, inline)
    assert len(raced.infos) == 1 and "owner" in raced.infos[0], raced.infos
    assert "@" not in raced.infos[0] and "boss" not in raced.infos[0]
    assert first.infos == []
    (mime,) = raced.mimes
    assert mime is not None
    head = mime.split(b"\n\n", 1)[0]
    assert b"From: boss.renamed@example.com" in head and b"boss@example.com" not in head


# --------------------------------------------------------------------------- #
# 5. Every answer
# --------------------------------------------------------------------------- #


async def test_every_answer_of_a_createattachment_is_what_it_always_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scenario of the errors, read out: in a request of several files each answers for itself,
    in order, with the ChangeKey it left; a parent that is not there fails every entry; a parent
    that is not the caller's is not there. (Passes on ae00a0f.)"""
    result = await run_case_27("every answer that is an error", "edited", tmp_path, monkeypatch)
    answers = result["answers"]
    assert codes(answers[0]) == [
        "ErrorInvalidArgument",  # bad base64
        "ErrorMissingItemForCreateItemAttachment",
        "ErrorInvalidItemForOperationCreateItemAttachment",
        "ErrorInvalidArgument",  # a message as an item attachment
        "ErrorInvalidArgument",  # not a file or an item
        "NoError",
        "NoError",  # (no t:Content: an empty file)
        "NoError",  # (base64 wrapped at 76 columns)
    ]
    assert keys_of(answers[0]) == ["CK26", "CK28", "CK30"], "two change numbers for each file"
    assert [codes(a) for a in answers[1:4]] == [
        ["ErrorItemNotFound"],  # a parent that is not there
        ["ErrorItemNotFound"] * 2,  # ... an id that is no id, for each entry
        ["ErrorItemNotFound"],  # ... another account's draft
    ]
    assert [f[1] for f in result["states"][0][0]["files"]] == [
        "ok.bin",
        "no-content.bin",
        "wrapped.bin",
    ]


async def test_every_answer_of_a_deleteattachment_is_what_it_always_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ids that are bad, repeated, of a file that was never there, another account's or of a
    missing item: ErrorInvalidAttachmentId, with the RootItemId of the item that is the caller's
    (its ChangeKey as it stands after the files taken off so far) or the placeholder for the rest
    a draft that is gone answers every id so. (Passes on ae00a0f.)"""
    result = await run_case_27("every answer that is an error", "edited", tmp_path, monkeypatch)
    answers = result["answers"]
    assert codes(answers[4]) == [
        "ErrorInvalidAttachmentId",  # not an id
        "NoError",
        "ErrorInvalidAttachmentId",  # the same file again
        "ErrorInvalidAttachmentId",  # a file that was never there
        "ErrorInvalidAttachmentId",  # another account's
        "ErrorInvalidAttachmentId",  # an item that is not there
    ]
    assert keys_of(answers[4]) == ["", "CK32", "CK32", "CK32", "CK0", "CK0"]
    assert codes(answers[5]) == ["ErrorItemNotFound"] * 1
    assert codes(answers[6]) == ["ErrorInvalidAttachmentId"] * 2
    assert keys_of(answers[6]) == ["CK0", "CK0"]


async def test_the_answers_of_several_items_come_in_the_order_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ids of two drafts and a received message, a bad one, a repeated one and a foreign one: one
    answer for each, in order, each with the ChangeKey of its item after that file (the change
    numbers are taken in the order of the ids, two for a draft, one for a received message).
    (Passes on ae00a0f.)"""
    result = await run_case_27("ids of several items", "edited", tmp_path, monkeypatch)
    (answer,) = result["answers"]
    assert codes(answer) == [
        "NoError",
        "NoError",
        "NoError",
        "ErrorInvalidAttachmentId",
        "NoError",
        "ErrorInvalidAttachmentId",
        "ErrorInvalidAttachmentId",
        "NoError",
    ]
    assert keys_of(answer) == ["CK28", "CK29", "CK31", "", "CK33", "CK33", "CK0", "CK35"]


async def test_a_request_that_names_no_file_is_answered_as_it_always_was(
    rig: Play,
) -> None:
    """Neither operation has anything to do with an empty list: the one answer that says the request
    failed its schema, from the transport's own steps, with nothing prepared and nothing
    stored. (Passes on ae00a0f.)"""
    from pyexchangeserver.ews.soap import build_request_envelope, parse_envelope
    from pyexchangeserver.ews.transport import _process_request

    draft = rig.photos(1, 5_000)
    before = state_of(rig.env, draft)
    auth = "Basic " + base64.b64encode(f"{sc.ALICE}:{sc.PASSWORD}".encode()).decode()
    from pyexchangeserver.eas.auth import AuthCache

    for xml in (create_xml(draft.ref), delete_xml()):
        header, request = parse_envelope(build_request_envelope(xml).encode("utf-8"))
        answer = await asyncio.to_thread(
            _process_request,
            rig.env.factory,
            AuthCache(),
            auth,
            header,
            request,
            None,
            None,
            None,
            rig.env.read_factory,
        )
        assert "ErrorSchemaValidation" in answer and "NoError" not in answer
    assert state_of(rig.env, draft) == before


# --------------------------------------------------------------------------- #
# 6. The steps on their own
# --------------------------------------------------------------------------- #


def orm_objects_in(value: Any, path: str = "value") -> list[str]:
    """Where an ORM object is held, in plain data (dataclasses, tuples, lists, dicts)."""
    import dataclasses

    from sqlalchemy.orm import DeclarativeBase

    if isinstance(value, DeclarativeBase):
        return [path]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return [
            found
            for f in dataclasses.fields(value)
            for found in orm_objects_in(getattr(value, f.name), f"{path}.{f.name}")
        ]
    if isinstance(value, tuple | list | set | frozenset):
        return [found for n, v in enumerate(value) for found in orm_objects_in(v, f"{path}[{n}]")]
    if isinstance(value, dict):
        return [
            found
            for k, v in value.items()
            for found in orm_objects_in(k, f"{path}.key") + orm_objects_in(v, f"{path}[{k!r}]")
        ]
    return []


def read_facts(play: Play, module: Any, xml: str, *, user: str = sc.ALICE) -> Any:
    """What a module's read step makes of a request, in a read-only session of the world's read
    engine, as the transport runs it. Nothing may be written."""
    from pyexchangeserver.ews.access import build_access_context
    from pyexchangeserver.ews.operations.base import EwsReadContext
    from pyexchangeserver.ews.soap import build_request_envelope, parse_envelope
    from pyexchangeserver.store import user_by_address

    header, request = parse_envelope(build_request_envelope(xml).encode("utf-8"))
    with play.env.read_factory() as session:
        principal = user_by_address(session, user)
        assert principal is not None and principal.mailbox is not None
        access = build_access_context(session, principal, principal.mailbox, header)
        facts = module._read_step(  # noqa: SLF001
            EwsReadContext(session, principal, access, request, header, None)
        )
        assert not session.new and not session.dirty and not session.deleted
    return facts


def test_the_two_operations_register_their_steps_as_preparers() -> None:
    """(Fails on ae00a0f: neither has a preparer.)"""
    from pyexchangeserver.ews.operations import REGISTRY, createattachment, deleteattachment
    from pyexchangeserver.ews.operations.base import PREPARERS

    for name, module in (
        ("CreateAttachment", createattachment),
        ("DeleteAttachment", deleteattachment),
    ):
        assert name in PREPARERS
        assert PREPARERS[name].read is module._read_step  # noqa: SLF001
        assert PREPARERS[name].load is module._load_step  # noqa: SLF001
        assert PREPARERS[name].compute is module._compute_step  # noqa: SLF001
    assert REGISTRY["CreateAttachment"] is createattachment.handle_create_attachment
    assert REGISTRY["DeleteAttachment"] is deleteattachment.handle_delete_attachment


async def test_the_read_step_of_an_addition_finds_plain_data_and_what_the_message_will_weigh(
    rig: Play,
) -> None:
    """The draft, its slot's weight (its columns' lengths with the files of the request: no blob is
    read) and the files of the request as the client wrote them; no ORM object, nothing written.
    (Fails on ae00a0f: no read step.)"""
    from pyexchangeserver import outgoing
    from pyexchangeserver.ews.operations import createattachment

    draft = rig.photos(2, 30_000)
    first, second = blob_of("a", 3_000), blob_of("b", 3_001)
    xml = create_xml(
        draft.ref,
        file_xml("a.bin", first, content_type="x/a", content_id="cid", inline=True),
        ITEM_MESSAGE,
        file_xml("b.bin", second, location="https://x.example/b"),
        REFERENCE,
    )
    facts = read_facts(rig, createattachment, xml)
    assert isinstance(facts, createattachment._Facts)  # noqa: SLF001
    assert orm_objects_in(facts) == []
    assert facts.snapshot is None, "the draft is read by the load step, once it holds its slot"
    assert [(f.index, f.name) for f in facts.files] == [(0, "a.bin"), (2, "b.bin")]
    a, b = facts.files
    assert (a.content_type, a.content_id, a.is_inline) == ("x/a", "cid", True)
    assert (b.content_type, b.content_location, b.is_inline) == (
        "application/octet-stream",
        "https://x.example/b",
        False,
    )
    assert a.encoded == base64.b64encode(first).decode()
    with session_scope(rig.env.read_factory) as session:
        item = session.scalar(select(Item).where(Item.mid == draft.mid))
        assert item is not None
        sizes = outgoing.draft_sizes(session, item.id)
    # (the request's own text, three quarters of it: 6,001 bytes of files)
    assert facts.size == sizes.wire(extra_files=len(a.encoded) * 3 // 4 + len(b.encoded) * 3 // 4)
    assert facts.size > sizes.mime


async def test_the_read_step_of_a_removal_finds_each_draft_once_and_the_files_that_go(
    rig: Play,
) -> None:
    """Ids of two drafts, a received message, a bad id and a file named twice: one removal for each
    draft, in the order met, with the ordinals once each in the order the ids name them; the
    received message is no draft whose MIME is rewritten and is left to the handler. (Fails on
    ae00a0f: no read step.)"""
    from pyexchangeserver.ews.operations import deleteattachment

    one, two = rig.photos(4, 20_000, seed=61), rig.photos(3, 20_000, seed=62)
    received = rig.photos(2, 20_000, seed=63, folder=SpecialFolder.INBOX)
    xml = delete_xml(
        two.file(2),
        one.file(3),
        received.file(0),
        "not an id",
        one.file(1),
        two.file(2),
        one.file(3),
    )
    facts = read_facts(rig, deleteattachment, xml)
    assert isinstance(facts, deleteattachment._Facts)  # noqa: SLF001
    assert orm_objects_in(facts) == []
    assert [r.numbers for r in facts.removals] == [(2,), (3, 1)]
    assert all(r.snapshot is None and r.size > 0 for r in facts.removals)


async def test_the_read_steps_leave_to_the_handler_what_composes_nothing(rig: Play) -> None:
    """No draft, no parent, no file, a signed draft, a received message: nothing is prepared (the
    handler answers, or stores, with nothing composed). (Fails on ae00a0f: no read step.)"""
    from pyexchangeserver.ews.operations import createattachment, deleteattachment

    draft = rig.photos(1, 10_000)
    signed = rig.message("a signed message")
    received = rig.photos(1, 10_000, seed=64, folder=SpecialFolder.INBOX)
    one_file = file_xml("a.bin", b"abc")
    for xml in (
        create_xml(encode_item_id(draft.mailbox_id, 999_999), one_file),  # no such parent
        create_xml("not an id", one_file),
        create_xml(signed.ref, one_file),  # its MIME is not rewritten
        create_xml(received.ref, one_file),  # no draft
        create_xml(draft.ref, ITEM_MESSAGE, REFERENCE),  # no file in it
        "<m:CreateAttachment><m:Attachments/></m:CreateAttachment>",  # no parent
    ):
        assert read_facts(rig, createattachment, xml) is None, xml
    for xml in (
        delete_xml("not an id", draft.file(77), signed.file(1), received.file(0)),
        delete_xml(),
    ):
        assert read_facts(rig, deleteattachment, xml) is None, xml


async def test_the_compute_steps_need_no_database_and_make_the_mime_and_the_contents(
    rig: Play,
) -> None:
    """Load, then compute with no session to be had: the files decoded (a bad one is None), the
    draft composed once with the good ones in the ordinals the rows will have, and the MIME
    kept in the plan. (Fails on ae00a0f: no such steps.)"""
    from pyexchangeserver.ews.operations import createattachment, deleteattachment

    draft = rig.photos(3, 20_000)
    first, third = blob_of("a", 5_000), blob_of("c", 7_000)
    facts = read_facts(
        rig,
        createattachment,
        create_xml(
            draft.ref,
            file_xml("a.bin", first),
            file_xml("bad.bin", encoded="abc"),
            file_xml("c.bin", third),
        ),
    )
    with ExitStack() as held:
        loaded = createattachment._load_step(facts, rig.env.read_factory, held)  # noqa: SLF001
        assert loaded.snapshot is not None and orm_objects_in(loaded) == []
        assert loaded.snapshot.files_read and len(loaded.snapshot.attachments) == 3
        with no_database():
            prepared = createattachment._compute_step(loaded, held)  # noqa: SLF001
    assert orm_objects_in(prepared) == []
    assert prepared.contents == {0: first, 1: None, 2: third}
    assert (
        prepared.plan is not None and prepared.plan.change_number == loaded.snapshot.change_number
    )
    assert prepared.plan.owner_address == sc.ALICE
    mime = prepared.plan.mime
    assert mime.count(b"Content-Disposition: attachment") == 5
    assert b'filename="a.bin"' in mime and b'filename="c.bin"' in mime
    assert b"bad.bin" not in mime

    removal = read_facts(rig, deleteattachment, delete_xml(draft.file(0), draft.file(2)))
    with ExitStack() as held:
        loaded_removal = deleteattachment._load_step(removal, rig.env.read_factory, held)  # noqa: SLF001
        with no_database():
            planned = deleteattachment._compute_step(loaded_removal, held)  # noqa: SLF001
    assert orm_objects_in(planned) == []
    (plan,) = planned.plans.values()
    assert plan.mime.count(b"Content-Disposition: attachment") == 1 and b"p1.jpg" in plan.mime


async def test_a_file_that_is_going_is_not_read_into_the_snapshot_of_the_draft(
    rig: Play, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal composes the draft from the files that are left: the snapshot read without the
    ordinals that go has every other row exactly as the whole one has it, and the content of the
    file that goes is not read (a file of 300 KB is read from the store: one read for each file
    that stays). (Fails on ae00a0f: no ``without``.)"""
    from pyexchangeserver import outgoing
    from pyexchangeserver.store import Attachment
    from pyexchangeserver.store.accessor import MessageBytes

    draft = rig.photos(3, 300_000)
    read: list[int] = []
    real = MessageBytes.read_row

    def spy(self: MessageBytes, session: Any, row_id: int) -> Any:
        if self is Attachment.content:
            read.append(row_id)
        return real(self, session, row_id)

    monkeypatch.setattr(MessageBytes, "read_row", spy)
    with rig.env.read_factory() as session:
        item = session.scalar(select(Item).where(Item.mid == draft.mid))
        assert item is not None
        whole = outgoing.read_draft_snapshot(session, item, head_only=True)
        everything = len(read)
        read.clear()
        left = outgoing.read_draft_snapshot(session, item, head_only=True, without=(1, 77))
    assert [a.attach_number for a in whole.attachments] == [0, 1, 2]
    assert [a.attach_number for a in left.attachments] == [0, 2]
    assert everything == 3 and len(read) == 2, "the file that goes was not read"
    assert left.attachments == tuple(a for a in whole.attachments if a.attach_number != 1)
    assert left.mime_blob == whole.mime_blob and left.change_number == whole.change_number


async def test_a_draft_that_has_gone_since_the_read_has_no_snapshot_and_no_plan(
    rig: Play,
) -> None:
    """The load step finds nothing for a draft deleted after the read step: no snapshot; the compute
    step then plans nothing (the commit answers ErrorItemNotFound, or finds no file). (Fails on
    ae00a0f.)"""
    from pyexchangeserver.ews.operations import createattachment, deleteattachment

    draft = rig.photos(2, 20_000)
    adding = read_facts(rig, createattachment, create_xml(draft.ref, file_xml("a.bin", b"abc")))
    removing = read_facts(rig, deleteattachment, delete_xml(draft.file(0)))
    await rig.ews.delete_item(draft.ref, delete_type="HardDelete")
    with ExitStack() as held:
        loaded = createattachment._load_step(adding, rig.env.read_factory, held)  # noqa: SLF001
        assert loaded.snapshot is None
        prepared = createattachment._compute_step(loaded, held)  # noqa: SLF001
        assert prepared.plan is None and prepared.contents == {0: b"abc"}
        loaded_removal = deleteattachment._load_step(removing, rig.env.read_factory, held)  # noqa: SLF001
        assert loaded_removal.removals[0].snapshot is None
        assert deleteattachment._compute_step(loaded_removal, held).plans == {}  # noqa: SLF001


@big_request
async def test_the_first_draft_is_always_planned_and_a_later_one_only_while_the_total_is_small(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal that names files of two drafts plans the first however large it is and the second
    only if the two together stay under the bound (here lowered to one byte, which only the first
    is under); the second is composed in the transaction, as it was, and the answers, the rows and
    the change numbers are those of a request that planned both. (Fails on ae00a0f.)"""
    from pyexchangeserver.ews.operations import draftplan

    async def run(path: Path, bound: int | None) -> Lived:
        with pytest.MonkeyPatch.context() as patch:
            if bound is not None:
                patch.setattr(draftplan, "PLANNED_TOGETHER_BYTES", bound)
            return await lived(
                path, monkeypatch, "first", "DeleteAttachment", two_drafts,
                takes_files_off_two_drafts, nothing_meanwhile,
            )  # fmt: skip

    both = await run(tmp_path / "both", None)
    one = await run(tmp_path / "one", 1)
    assert both.composed_in_the_lock == [False, False]
    assert sorted(one.composed_in_the_lock) == [False, True, True], "(the second draft: two ids)"
    assert one.answer == both.answer
    assert one.world == both.world and one.states == both.states and one.mimes == both.mimes


# --------------------------------------------------------------------------- #
# 7. PlannedEdit: the writes of the two functions, for a MIME composed beforehand
# --------------------------------------------------------------------------- #

Step = tuple[str, int, int]  # ("attach", the file's size, a seed) or ("detach", its number, 0)


@contextmanager
def small_world(directory: Path) -> Iterator[tuple[Any, int]]:
    """A database with Alice and a draft of three photos in her Drafts: ``(factory, item id)``."""
    from pyexchangeserver.delivery import deliver
    from pyexchangeserver.store import (
        create_db_engine,
        create_session_factory,
        create_user,
        init_schema,
    )

    directory.mkdir(parents=True, exist_ok=True)
    engine = create_db_engine(f"sqlite+pysqlite:///{directory / 'unit.db'}")
    try:
        init_schema(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            create_user(session, sc.ALICE, "pw", display_name="Alice")
            mailbox = sc.mailbox_of(session)
            item = deliver(
                session,
                mailbox,
                sc.photos(count=3, each=3_000, seed=71),
                folder_role=SpecialFolder.DRAFTS,
                hooks=False,
            )
            session.flush()
            item_id = item.id
        yield factory, item_id
    finally:
        engine.dispose()


def _row(step: Step) -> Any:
    from pyexchangeserver.store import Attachment

    data = blob_of(f"step{step[2]}", step[1])
    return Attachment(
        name=f"s{step[2]}.bin",
        content_type="application/octet-stream",
        size=len(data),
        content=data,
    )


def _file_of(session: Session, item_id: int, number: int) -> Any:
    from pyexchangeserver.store import Attachment

    return session.scalar(
        select(Attachment).where(Attachment.item_id == item_id, Attachment.attach_number == number)
    )


def done_with_the_functions(factory: Any, item_id: int, steps: list[Step]) -> list[tuple[int, int]]:
    """The steps as ``attach_to_draft`` and ``detach_from_draft`` make them, in one transaction:
    for each, the ordinal of the file and the item's change number after it."""
    out = []
    with session_scope(factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        mailbox = item.folder.mailbox
        for kind, a, b in steps:
            if kind == "attach":
                row = _row((kind, a, b))
                compose.attach_to_draft(session, mailbox, item, row, touch="if_refreshed")
                out.append((row.attach_number, item.change_number))
            else:
                compose.detach_from_draft(
                    session, mailbox, _file_of(session, item_id, a), touch="if_refreshed"
                )
                out.append((a, item.change_number))
    return out


def done_with_the_edit(
    factory: Any, item_id: int, steps: list[Step], mime: bytes
) -> list[tuple[int, int]]:
    """The same steps as a :class:`~pyexchangeserver.compose.PlannedEdit` makes them."""
    out = []
    with session_scope(factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        edit = compose.PlannedEdit(session, item, mime)
        for kind, a, b in steps:
            if kind == "attach":
                number = edit.attach(_row((kind, a, b)))
                out.append((number, edit.change_number))
                assert item.change_number == edit.change_number
            else:
                edit.detach(_file_of(session, item_id, a))
                out.append((a, edit.change_number))
            session.execute(select(Item.id))  # (a query between the steps: no autoflush writes)
        edit.finish()
    return out


def what_is_held(factory: Any, item_id: int) -> dict[str, Any]:
    from pyexchangeserver.store import Mailbox

    with session_scope(factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        mailbox = session.get(Mailbox, item.mailbox_id)
        assert mailbox is not None
        return {
            "cn": item.change_number,
            "size": item.size,
            "mime": item.mime_blob,
            "files": [
                (a.attach_number, a.name, a.content_type, a.size, a.content)
                for a in sorted(item.attachments, key=lambda a: a.attach_number)
            ],
            "next_change_number": mailbox.next_change_number,
        }


EDITS: dict[str, list[Step]] = {
    "one file": [("attach", 1_500, 1)],
    "three files": [("attach", 1_000, 1), ("attach", 0, 2), ("attach", 2_500, 3)],
    "one file off": [("detach", 1, 0)],
    "all three off, the last first": [("detach", 2, 0), ("detach", 0, 0), ("detach", 1, 0)],
    "a file on, a file off, a file on": [("attach", 500, 1), ("detach", 0, 0), ("attach", 800, 2)],
    "every file off, then one on": [
        ("detach", 0, 0),
        ("detach", 1, 0),
        ("detach", 2, 0),
        ("attach", 900, 1),
    ],
    "the file just added off, then one on": [
        ("attach", 700, 1),
        ("detach", 3, 0),
        ("attach", 600, 2),
    ],
}


@pytest.mark.parametrize("name", list(EDITS))
def test_a_planned_edit_leaves_the_rows_and_the_numbers_the_two_functions_leave(
    name: str, tmp_path: Path
) -> None:
    """The same steps made by the functions (each composing the draft) and by a PlannedEdit (given
    the MIME the functions ended with): the ordinal and the change number of every step, the item's
    row, the files' rows, the mailbox's counter. The item is written once where the functions wrote
    it once for each step. (Fails on ae00a0f: no PlannedEdit.)"""
    steps = EDITS[name]
    with small_world(tmp_path / "old") as (old_factory, old_id):
        old_steps = done_with_the_functions(old_factory, old_id, steps)
        old = what_is_held(old_factory, old_id)
    with small_world(tmp_path / "new") as (new_factory, new_id):
        write_engine = new_factory.kw["bind"]
        with statements_of(write_engine) as seen:
            new_steps = done_with_the_edit(new_factory, new_id, steps, old["mime"])
        new = what_is_held(new_factory, new_id)
    assert new_steps == old_steps
    assert new == old
    assert len(item_updates(seen)) == 1, item_updates(seen)


def test_a_planned_edit_with_no_step_writes_nothing(tmp_path: Path) -> None:
    """(Fails on ae00a0f: no PlannedEdit.)"""
    with small_world(tmp_path) as (factory, item_id):
        before = what_is_held(factory, item_id)
        with session_scope(factory) as session, statements_of(factory.kw["bind"]) as seen:
            item = session.get(Item, item_id)
            assert item is not None
            seen.clear()
            compose.PlannedEdit(session, item, b"unused").finish()
        assert [s for s in seen if s.startswith(("UPDATE", "INSERT", "DELETE"))] == []
        assert what_is_held(factory, item_id) == before


def test_a_planned_edit_that_is_finished_again_writes_nothing_more(tmp_path: Path) -> None:
    """(Fails on ae00a0f: no PlannedEdit.)"""
    with small_world(tmp_path) as (factory, item_id):
        with session_scope(factory) as session:
            item = session.get(Item, item_id)
            assert item is not None
            mime = b"Subject: planned\n\nbody\n"
            edit = compose.PlannedEdit(session, item, mime)
            edit.attach(_row(("attach", 100, 1)))
            edit.finish()
            with statements_of(factory.kw["bind"]) as seen:
                edit.finish()
            assert [s for s in seen if s.startswith("UPDATE")] == []
        held = what_is_held(factory, item_id)
        assert held["mime"] == mime and held["size"] == len(mime)


# --------------------------------------------------------------------------- #
# 8. The lock and the memory, measured (heavy: run each under the heavy lock, one at a time)
# --------------------------------------------------------------------------- #
# The sizes: a draft of ATTACH_MIB MiB of photos, and a file of ATTACH_MIB or 3 x ATTACH_MIB MiB
# added to it and taken off again. ``PYX_ATTACH_MIB=10`` is the report's (10 MiB onto 10 MiB, and
# 30 MiB onto 10 MiB); the default is 4 (4 onto 4, and 12 onto 4), which is the same shapes at
# less than half the time and memory. The bounds do not depend on it.

ATTACH_MIB = int(os.environ.get("PYX_ATTACH_MIB", "4"))
ADD_SIZES = (ATTACH_MIB, 3 * ATTACH_MIB)


class WriterProbe:
    """Another writer: a tiny write transaction every 20 ms from a thread of its own; how long each
    took to get through (the wait for the write lock) is kept. One that fails (the 5 s busy
    timeout) is kept as a wait of the time it took."""

    def __init__(self, env: sc.Env) -> None:
        self._env = env
        self.waits: list[float] = []
        self.failed: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        from sqlalchemy import text

        while not self._stop.is_set():
            began = time.monotonic()
            try:
                with session_scope(self._env.factory) as session:
                    session.execute(text("SELECT 1"))
            except Exception as error:  # noqa: BLE001 - what the writer met is the answer
                self.failed.append(f"{type(error).__name__}: {error}")
            self.waits.append(time.monotonic() - began)
            self._stop.wait(0.02)

    def __enter__(self) -> WriterProbe:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(30)

    @property
    def longest(self) -> float:
        return max(self.waits, default=0.0)


def prepared_request(xml: str) -> bytes:
    """A request as the bytes a client posts: built before anything is counted."""
    from pyexchangeserver.ews.soap import build_request_envelope

    return build_request_envelope(xml).encode("utf-8")


async def post(play: Play, data: bytes) -> str:
    """Post ``data`` (:func:`prepared_request`) as Alice; every answer in it must be a Success."""
    from pyexchangeserver.ews.transport import EWS_PATH

    auth = "Basic " + base64.b64encode(f"{sc.ALICE}:{sc.PASSWORD}".encode()).decode()
    response = await play.client.post(
        EWS_PATH, data=data, headers={"Authorization": auth, "Content-Type": "text/xml"}
    )
    assert response.status == 200, response.status
    text = await response.text()
    classes = set(re.findall(r'ResponseClass="(\w+)"', text))
    assert classes == {"Success"}, (classes, text[:300])
    return text


async def big_draft_and_request(play: Play, kind: str, add_mib: int) -> tuple[Stored, bytes]:
    """A draft of ATTACH_MIB MiB of photos, and the request to measure: a file of ``add_mib`` MiB
    added, or (``kind`` ``remove``) the same file taken off, once it has been added."""
    draft = play.photos(
        max(1, ATTACH_MIB // 2), ATTACH_MIB * MIB // max(1, ATTACH_MIB // 2), seed=81
    )
    added = create_xml(draft.ref, file_xml("added.jpg", blob_of("added", add_mib * MIB)))
    if kind == "add":
        return draft, prepared_request(added)
    await post(play, prepared_request(added))
    state = state_of(play.env, draft)
    assert state is not None
    return draft, prepared_request(delete_xml(draft.file(state["files"][-1][0])))


@contextmanager
def cpu_in_the_lock() -> Iterator[dict[int, float]]:
    """Until the block ends, for every write transaction the lock probe records, the CPU its thread
    spent from the ``BEGIN IMMEDIATE`` to the commit's return: ``{id(transaction): seconds}``.
    Unlike the wall clock it does not move with the load of a shared box (it is the CPU the thread
    itself was given), which is what the composition added to the lock. Enter it BEFORE
    ``lock_probe()``, whose hooks it wraps."""
    began, ended = LockProbe._began, LockProbe._ended  # noqa: SLF001
    started: dict[int, float] = {}
    spent: dict[int, float] = {}

    def began_with_cpu(self: LockProbe, conn, cursor, statement, parameters, context, many) -> None:  # noqa: ANN001
        began(self, conn, cursor, statement, parameters, context, many)
        if statement == "BEGIN IMMEDIATE":
            with self._guard:  # noqa: SLF001
                started[id(self._transactions[-1])] = time.thread_time()  # noqa: SLF001

    def ended_with_cpu(self: LockProbe, end: str, dbapi_connection: Any) -> None:
        transaction = self._open.get(id(dbapi_connection))  # noqa: SLF001
        ended(self, end, dbapi_connection)
        if transaction is not None and id(transaction) in started:
            spent[id(transaction)] = time.thread_time() - started.pop(id(transaction))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(LockProbe, "_began", began_with_cpu)
        patch.setattr(LockProbe, "_ended", ended_with_cpu)
        yield spent


def longest_hold(probe: LockProbe, spent: dict[int, float]) -> tuple[float, float]:
    """``(the longest write transaction in seconds, its thread's CPU in seconds)``."""
    held = max(probe.transactions, key=lambda t: t.held, default=None)
    assert held is not None, "the probe saw no write transaction"
    return held.held, spent.get(id(held), -1.0)


@big_request
@pytest.mark.parametrize("kind", ["add", "remove"])
@pytest.mark.parametrize("add_mib", ADD_SIZES, ids=lambda n: f"{n} MiB")
async def test_the_write_lock_is_held_for_the_rows_alone_and_no_writer_waits_over_a_second(
    kind: str, add_mib: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file of ``add_mib`` MiB added to a draft of ATTACH_MIB MiB, and taken off again, five
    rounds in a world of its own each, the request composed outside the transaction and (the
    preparers taken away: the code before) inside it, in turn. Held to:

    * the lock probe sees the draft composed once, outside any write transaction in the new
      rounds and inside one in the inline rounds (so the measure does see the composition, and the
      rounds it is compared with are the code before);
    * another writer, trying every 20 ms, never waits over a second (the best of the new rounds;
      the busy timeout is five, and none gave up);
    * the CPU the thread of the longest write transaction spent in it, which does not move with
      the load of a shared box the way the wall clock does (the least a round needed, of each arm:
      the load of a box can only add to a CPU time), is under the code before's for an addition,
      whose composition and decode are most of it (0.55 to 0.75 of it was measured), and no more
      than it, with a margin for noise, for a removal: what a removal does in the lock is mostly
      SQLite freeing and zeroing the pages of what goes and of the message it replaces, so the
      composition is only a fifth of it when the file that goes is three times the draft;
    * the holds are printed with -s (wall and CPU, new and inline), for the report.

    (Fails on ae00a0f: the draft was composed inside the transaction, in every round. The waits
    and the CPU are measures, which the code before meets or not as the box is loaded.)"""
    from pyexchangeserver.ews.operations.base import PREPARERS

    holds: dict[bool, list[tuple[float, float]]] = {False: [], True: []}  # by "inline"
    waits: dict[bool, list[float]] = {False: [], True: []}
    inside: dict[bool, list[bool]] = {False: [], True: []}
    for round_ in range(5):
        for inline in (False, True):
            with pytest.MonkeyPatch.context() as patch:
                if inline:
                    for name in ("CreateAttachment", "DeleteAttachment"):
                        patch.delitem(PREPARERS, name, raising=False)
                async with playing(tmp_path / f"{round_}-{inline}", patch) as play:
                    _draft, data = await big_draft_and_request(play, kind, add_mib)
                    gc.collect()
                    with (
                        cpu_in_the_lock() as spent,
                        lock_probe() as probe,
                        WriterProbe(play.env) as writer,
                    ):
                        await asyncio.sleep(0.1)
                        await post(play, data)
                        await asyncio.sleep(0.1)
                    inside[inline].extend(compositions(probe))
                    holds[inline].append(longest_hold(probe, spent))
                    waits[inline].append(writer.longest)
                    assert writer.failed == []
            del data
            # (ten worlds of up to 100 MiB each: the disk is given back as they are done with)
            shutil.rmtree(tmp_path / f"{round_}-{inline}", ignore_errors=True)
    new, old = holds[False], holds[True]
    report = (
        f"holds (wall, cpu): new {new}, inline {old}; "
        f"another writer's longest wait: new {waits[False]}, inline {waits[True]}"
    )
    print(f"write-lock holds of a {kind} of {add_mib} MiB (s): {report}")  # (shown with -s)
    assert inside[True] == [True] * 5, f"the measure does not see the inline composition: {report}"
    assert inside[False] == [False] * 5, f"the draft was composed inside the lock: {report}"
    assert min(waits[False]) < 1.0, f"another writer waited: {report}"
    new_cpu, old_cpu = min(c for _, c in new), min(c for _, c in old)
    assert new_cpu >= 0 and old_cpu >= 0, "the probe measured no CPU"
    assert new_cpu < old_cpu * CPU_MARGIN[kind], f"the CPU in the lock is not under: {report}"


#: What the least CPU in the lock may be, of the code before's: under it for an addition (the
#: composition and the decode of the content are most of it), and no more than it, with a margin
#: for noise, for a removal (see the test).
CPU_MARGIN = {"add": 0.92, "remove": 1.10}


@big_request
@pytest.mark.parametrize("kind", ["add", "remove"])
@pytest.mark.parametrize("add_mib", ADD_SIZES, ids=lambda n: f"{n} MiB")
async def test_a_request_peaks_at_three_times_the_draft_or_less(
    kind: str, add_mib: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The memory the request holds AT ONCE, Python's and SQLite's together, statement by
    statement (the gates' measure, ``test_gates.measure``), above what the process held
    when it began, against the largest message stored: at most 3 x. (Passes on ae00a0f at these
    sizes: 2.0 x and 1.3 x at 10 MiB; it keeps them.)"""
    from sending.test_gates import measure

    async with playing(tmp_path, monkeypatch) as play:
        _draft, data = await big_draft_and_request(play, kind, add_mib)
        gc.collect()

        async def run() -> None:
            await post(play, data)

        measured = await measure(run, list(engines_of(play.env)))
        with session_scope(play.env.read_factory) as session:
            message = session.scalar(select(func.max(Item.mime_blob.size_sql()))) or 0
    multiple = measured.at_once / message
    print(f"{kind} {add_mib} MiB: {multiple:.2f} x a message of {message / MIB:.1f} MiB")  # (-s)
    assert multiple <= 3.0, f"{multiple:.2f} x ({measured.at_once / MIB:.1f} MiB at once)"


@big_request
async def test_two_requests_at_once_hold_no_more_than_two_and_wait_for_no_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two files of ATTACH_MIB MiB added to two drafts at the same time (a slot each), and a
    removal beside an addition: every one is answered; the pair holds under twice what one
    does at its peak, with a margin (two requests now compose at once, each in a slot of its own,
    where the write lock used to make them one after the other); and another writer never waits
    over a second. A guard for what the item adds, not a failing-first test. (Passes on ae00a0f at
    these sizes: 29 MiB for the pair there against 23 for one, and holds of a fraction of a second;
    it keeps the bounds.)"""
    from sending.test_gates import measure

    async with playing(tmp_path / "one", monkeypatch) as play:
        _draft, data = await big_draft_and_request(play, "add", ATTACH_MIB)
        gc.collect()

        async def run_one() -> None:
            await post(play, data)

        single = await measure(run_one, list(engines_of(play.env)))
        with session_scope(play.env.read_factory) as session:
            message = session.scalar(select(func.max(Item.mime_blob.size_sql()))) or 0
    shutil.rmtree(tmp_path / "one", ignore_errors=True)
    async with playing(tmp_path / "two", monkeypatch) as play:
        first, second = (
            play.photos(2, ATTACH_MIB * MIB // 2, seed=82),
            play.photos(2, ATTACH_MIB * MIB // 2, seed=83),
        )
        requests = [
            prepared_request(
                create_xml(d.ref, file_xml("added.jpg", blob_of(f"added{n}", ATTACH_MIB * MIB)))
            )
            for n, d in enumerate((first, second))
        ]
        gc.collect()

        async def run_two() -> None:
            await asyncio.gather(*(post(play, r) for r in requests))

        pair = await measure(run_two, list(engines_of(play.env)))
    print(f"one {single.at_once / MIB:.1f} MiB, two at once {pair.at_once / MIB:.1f} MiB")  # (-s)
    assert pair.at_once <= 2.2 * single.at_once + 8 * MIB, (pair.at_once, single.at_once, message)

    waits: list[float] = []
    for round_ in range(3):  # (the best of three: a stall of a shared box lands in one of them)
        async with playing(tmp_path / f"mixed{round_}", monkeypatch) as play:
            adds = play.photos(2, ATTACH_MIB * MIB // 2, seed=84)
            removes, removal = await big_draft_and_request(play, "remove", ATTACH_MIB)
            request = prepared_request(
                create_xml(adds.ref, file_xml("added.jpg", blob_of("mixed", ATTACH_MIB * MIB)))
            )
            gc.collect()
            with lock_probe() as probe, WriterProbe(play.env) as writer:
                await asyncio.sleep(0.1)
                await asyncio.gather(post(play, request), post(play, removal))
                await asyncio.sleep(0.1)
            assert writer.failed == [], "a writer gave up at the busy timeout"
            assert removes.mid != adds.mid and len(probe.transactions) >= 2
            waits.append(writer.longest)
        shutil.rmtree(tmp_path / f"mixed{round_}", ignore_errors=True)
    print(f"another writer's longest wait beside an addition and a removal (s): {waits}")  # (-s)
    assert min(waits) < 1.0, waits
