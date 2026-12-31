"""The EWS sends composed inside the write transaction leave it.

Three EWS paths composed a message INSIDE the request's write transaction, from client content or
from a message of the store, so that SQLite's one write lock was held for the whole composition, the
gate, the stamp, the wire copy and the reading of the copies (a forward of 45 MiB with its files:
seconds), and every other writer gave up at its 5 s busy timeout:

* **CreateItem's response objects** (``t:ReplyToItem``, ``t:ReplyAllToItem``, ``t:ForwardItem``)
  with ``MessageDisposition`` SendOnly, SendAndSaveCopy or SaveOnly;
* **UpdateItem's sending dispositions** (``SendOnly``, ``SendAndSaveCopy``);
* and, found with them, the meeting responses (EAS ``MeetingResponse``, EWS ``AcceptItem`` /
  ``TentativelyAcceptItem`` / ``DeclineItem``), whose comment is client content of any size; they
  are tested in ``tests/sending/test_meeting_replies.py``.

Each has the three phases the other sends have: READ the
facts (the message answered, the caller's identity and own addresses, the saved folder), COMPUTE
with no session inside a large-message slot that is **waited for with no transaction open** (the
message composed, gated, stamped, made ready and read for its copies), and COMMIT in a short write
transaction that re-checks what was read and stores it. UpdateItem stores the edit first and commits
it (an update whose send is refused keeps its edit, as it always did), then reads, composes and
sends, then stores the send in a second short transaction.

The tests, in the order of the brief:

1. **the phases**: under the lock probe of ``tests/support/write_lock_probe.py`` no write
transaction is open
   while the message is composed, made ready or read; no connection is held; the compute step needs
   no database; another writer is not held up by a slow composition;
2. **every re-check inside the commit**: the message answered deleted or edited between the phases,
   the caller's aliases, grants and own addresses changed, the saved folder or the draft gone;
3. **every answer and its order**: the codes of a request that mixes message items and response
   objects, of UpdateItem with several changes, of every refusal;
4. **the slot, waited for** outside any transaction, and held through the commit;
5. **the digests** of what is stored and sent for shapes the earlier tables lack (``GOLDEN25``,
   recorded on ae00a0f).

Each test says whether it fails on ae00a0f. Names the item adds are used where they are needed
(never at import), so that each test fails by itself on the code before it.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import random
import re
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack, contextmanager
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape, quoteattr

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.pool import QueuePool

import one_reading_scenarios as sc
from pyexchangeserver.content.mime import header_section, parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClientError
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH
from pyexchangeserver.smtp import submission
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    Recipient,
    RecipientType,
    SpecialFolder,
    UserAddress,
    add_alias,
    create_item,
    delete_folder,
    remove_alias,
    session_scope,
    set_delegate,
    touch_item,
    update_item,
)
from pyexchangeserver.store.service import add_attachment, delete_item, folder_by_role
from sending.test_ews_senditem import (
    ALICE,
    ALICE_ALIAS,
    ASST,
    BOB,
    BOSS,
    CAROL,
    DAN,
    MALLORY,
    PHOTO,
    World,
    _boxes,
    _cheap_passwords,  # noqa: F401
    _code,
    _draft,
    _ews,
    _has,
    _header,
    _impersonating,
    _item,
    _item_ids,
    _items,
    _mailbox,
    _mime,
    _outbound,
    _saved_in,
    _send_all,
    _until,
    _user,
    no_database,
)
from sending.test_ews_senditem import world as world  # noqa: F401
from write_lock_probe import lock_probe, slow_first_large_parse

OLIVIA = "olivia@remote.example"

#: The log of the work a send does again inside its transaction, as the journal words it.
AGAIN = "is prepared again inside its transaction"


# --------------------------------------------------------------------------- #
# Messages, requests and what they leave
# --------------------------------------------------------------------------- #


def _incoming(
    *,
    subject: str = "Photos",
    photos: tuple[tuple[str, int], ...] = (),
    chars: int = 0,
    to: str = ALICE,
    cc: str | None = None,
    references: str | None = None,
    message_id: str = "<source-1@remote.example>",
) -> bytes:
    """Mail from Olivia, from outside: a line of text (``chars`` of it, if asked), and the photos,
    of random bytes. What a reply or a forward answers."""
    message = EmailMessage()
    message["From"] = f"Olivia <{OLIVIA}>"
    message["To"] = to
    if cc is not None:
        message["Cc"] = cc
    message["Subject"] = subject
    message["Message-ID"] = message_id
    message["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    if references is not None:
        message["References"] = references
    text = "The numbers follow.\n" * (chars // 20) if chars else "The numbers follow.\n"
    message.set_content(text)
    for number, (name, size) in enumerate(photos):
        message.add_attachment(
            random.Random(number + 1).randbytes(size),
            maintype="image",
            subtype="jpeg",
            filename=name,
        )
    return message.as_bytes()


def _inbox(world: World, raw: bytes, *, user: str = ALICE) -> tuple[int, str]:
    """``raw`` delivered into ``user``'s Inbox (no rules, no replies): ``(mid, ItemId)``."""
    with session_scope(world.factory) as session:
        mailbox = _mailbox(session, user)
        item = deliver(session, mailbox, raw, folder_role=SpecialFolder.INBOX, hooks=False)
        session.flush()
        return item.mid, encode_item_id(mailbox.id, item.mid)


def _response(
    element: str,
    ref: str,
    *,
    to: tuple[str, ...] = (),
    cc: tuple[str, ...] = (),
    bcc: tuple[str, ...] = (),
    subject: str | None = None,
    text: str = "Thanks, more below.",
    whole: str | None = None,
    sender: str | None = None,
    extra: str = "",
) -> str:
    """One ``t:ReplyToItem`` / ``t:ReplyAllToItem`` / ``t:ForwardItem`` as a client sends it."""
    parts = [
        _boxes("ToRecipients", *to) if to else "",
        _boxes("CcRecipients", *cc) if cc else "",
        _boxes("BccRecipients", *bcc) if bcc else "",
        (
            f"<t:From><t:Mailbox><t:EmailAddress>{sender}</t:EmailAddress></t:Mailbox></t:From>"
            if sender
            else ""
        ),
        f"<t:Subject>{escape(subject)}</t:Subject>" if subject is not None else "",
        (
            f'<t:Body BodyType="Text">{escape(whole)}</t:Body>'
            if whole is not None
            else f'<t:NewBodyContent BodyType="Text">{escape(text)}</t:NewBodyContent>'
        ),
        extra,
        f"<t:ReferenceItemId Id={quoteattr(ref)}/>",
    ]
    return f"<t:{element}>{''.join(parts)}</t:{element}>"


def _create_xml(disposition: str | None, *children: str, saved: str = "") -> str:
    attribute = f' MessageDisposition="{disposition}"' if disposition is not None else ""
    return f"<m:CreateItem{attribute}>{saved}<m:Items>{''.join(children)}</m:Items></m:CreateItem>"


async def _create_all(
    world: World, xml: str, *, user: str = ALICE, header_xml: str = ""
) -> list[Element]:
    """A CreateItem; its response messages, one per child of ``m:Items``."""
    response = await _ews(world, user).call(xml, header_xml=header_xml)
    return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")


async def _respond(
    world: World,
    element: str,
    ref: str,
    disposition: str,
    *,
    user: str = ALICE,
    header_xml: str = "",
    saved: str = "",
    **fields: Any,
) -> Element:
    """A CreateItem of one response object; its one response message."""
    xml = _create_xml(disposition, _response(element, ref, **fields), saved=saved)
    (message,) = await _create_all(world, xml, user=user, header_xml=header_xml)
    return message


def _properties(world: World, address: str, mid: int) -> dict[str, str | None]:
    """The property rows of the item of ``address``'s mailbox with this ``mid``."""
    with session_scope(world.factory) as session:
        item = _item(session, address, mid)
        return {p.prop_key: p.value_text for p in item.properties}


def _answered_with(world: World, address: str, mid: int) -> str | None:
    """The verb the server recorded on the message when it was replied to or forwarded (102 reply,
    103 reply to all, 104 forward), None for a message nothing has been done with."""
    return _properties(world, address, mid).get("mail:lastverb")


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _photo(number: int, size: int) -> bytes:
    return random.Random(number + 1).randbytes(size)


@contextmanager
def after_the_first_preparation(
    monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]
) -> Iterator[list[int]]:
    """Run ``action`` once, in the thread of the first CreateItem, right after its messages have
    been prepared: between the phases. Yields the list of preparations so far."""
    from pyexchangeserver.ews.operations.base import PREPARERS, Preparer

    original = PREPARERS["CreateItem"]
    calls: list[int] = []

    def compute(facts: Any, held: ExitStack) -> object:
        result = original.compute(facts, held)
        calls.append(1)
        if len(calls) == 1:
            action()
        return result

    monkeypatch.setitem(
        PREPARERS,
        "CreateItem",
        Preparer(read=original.read, compute=compute, load=original.load),
    )
    yield calls


@contextmanager
def after_the_first_draft_preparation(
    monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]
) -> Iterator[list[int]]:
    """Run ``action`` once, in the thread of the first UpdateItem that sends, right after its draft
    has been prepared: between its two transactions. Before the item that moment was inside the
    request's one transaction. Yields the list of preparations so far."""
    from pyexchangeserver.ews.operations import sending

    original = sending.prepare_draft
    calls: list[int] = []

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        calls.append(1)
        if len(calls) == 1:
            action()
        return result

    monkeypatch.setattr(sending, "prepare_draft", wrapper)
    yield calls


def _checked_out(engine: Engine) -> int:
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    return pool.checkedout()


def _says(caplog: pytest.LogCaptureFixture, *words: str) -> list[str]:
    """The log lines that contain every one of ``words``."""
    return [r.getMessage() for r in caplog.records if all(w in r.getMessage() for w in words)]


def _direct_write(world: World) -> str:
    """Another writer: a row added by a thread of its own, which needs the write lock. It is an
    address of Mallory's: a change of Alice's own would make a prepared send prepare again."""
    with session_scope(world.factory) as session:
        session.add(UserAddress(user_id=_user(session, MALLORY).id, address="mal@example.com"))
    return "written"


# --------------------------------------------------------------------------- #
# 1. The phases: nothing large is composed, gated or read while a write transaction is open
# --------------------------------------------------------------------------- #


def _check_a_forward(world: World, disposition: str, mid: int) -> None:
    """What a forward of the megabyte message leaves, for each disposition."""
    wanted = _hash(_photo(0, PHOTO))
    if disposition == "SaveOnly":
        assert _outbound(world.factory) == [], "a draft is not sent"
        (draft,) = _items(world.factory, ALICE, SpecialFolder.DRAFTS)
        assert draft["attachment_hashes"] == [wanted] and draft["subject"] == "FW: Photos"
        assert _answered_with(world, ALICE, mid) is None, "a draft does not mark the message"
        return
    (row,) = _outbound(world.factory)
    assert json.loads(row.envelope_to) == [CAROL] and row.envelope_from == ALICE
    assert _header(row.mime_blob, "Subject") == "FW: Photos"
    assert _has(row.mime_blob, "Message-ID") and _has(row.mime_blob, "Date")
    (inbox,) = _items(world.factory, BOB, SpecialFolder.INBOX)
    assert inbox["attachment_hashes"] == [wanted], "the local recipient's copy has the file"
    sent = _items(world.factory, ALICE, SpecialFolder.SENT)
    if disposition == "SendAndSaveCopy":
        (copy,) = sent
        assert copy["attachment_hashes"] == [wanted]
        assert (
            copy["subject"] == "FW: Photos" and (int(RecipientType.TO), CAROL) in copy["recipients"]
        )
    else:
        assert sent == []
    assert _answered_with(world, ALICE, mid) == "104", "the message shows it was forwarded"


@pytest.mark.parametrize("disposition", ["SendOnly", "SendAndSaveCopy", "SaveOnly"])
async def test_a_forward_runs_no_large_work_inside_a_write_transaction(
    world: World, disposition: str
) -> None:
    """A message of a megabyte with a photo, forwarded to a remote and a local address: composing
    the forward (its files encoded), the gate, the stamp, the wire copy and the reading of the
    copies are all done with no write transaction open on the thread that does them, and the answer
    and the rows are those of the code before. (Fails on ae00a0f: all of it was inside the
    transaction.)"""
    mid, ref = _inbox(world, _incoming(photos=(("a.jpg", PHOTO),)))
    with lock_probe() as probe:
        message = await _respond(world, "ForwardItem", ref, disposition, to=(CAROL, BOB))
    probe.assert_nothing_inside_lock()
    assert probe.operations, "the probe saw the large operations (it is not blind)"
    assert _code(message) == "NoError"
    assert len(_item_ids(message)) == (1 if disposition == "SaveOnly" else 0)
    _check_a_forward(world, disposition, mid)


@pytest.mark.parametrize("disposition", ["SendOnly", "SendAndSaveCopy", "SaveOnly"])
@pytest.mark.parametrize("element", ["ReplyToItem", "ReplyAllToItem"])
async def test_a_reply_runs_no_large_work_inside_a_write_transaction(
    world: World, element: str, disposition: str
) -> None:
    """A reply quotes the message it answers: here a text of 600 KB, so that the reply is a message
    of that size. Composed, stamped, made ready and read with no write transaction open. (Fails on
    ae00a0f.)"""
    mid, ref = _inbox(world, _incoming(chars=600_000, cc=BOB))
    with lock_probe() as probe:
        message = await _respond(world, element, ref, disposition)
    probe.assert_nothing_inside_lock()
    assert probe.operations
    assert _code(message) == "NoError"
    if disposition == "SaveOnly":
        (draft,) = _items(world.factory, ALICE, SpecialFolder.DRAFTS)
        assert draft["subject"] == "RE: Photos" and len(draft["mime"]) > 600_000
        assert _outbound(world.factory) == [] and _answered_with(world, ALICE, mid) is None
        return
    (row,) = _outbound(world.factory)
    assert json.loads(row.envelope_to)[0] == OLIVIA and len(row.mime_blob) > 600_000
    assert _answered_with(world, ALICE, mid) == ("103" if element == "ReplyAllToItem" else "102")


async def test_a_response_takes_the_write_lock_once(world: World) -> None:
    """The sign-in check of the request, the look-up of the message answered and the read of it are
    reads: the request's one write transaction is the one that stores the response. (Passes on
    ae00a0f: it was all one transaction.)"""
    _mid, ref = _inbox(world, _incoming(photos=(("a.jpg", 50_000),)))
    with lock_probe() as probe:
        message = await _respond(world, "ForwardItem", ref, "SendAndSaveCopy", to=(CAROL,))
    assert _code(message) == "NoError"
    assert len(probe.transactions) == 1, [t.site for t in probe.transactions]


async def test_no_connection_is_held_while_a_response_is_composed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read sessions are closed before the work starts and the write transaction is not yet
    open: while the response is made ready neither engine has a connection checked out. (Fails on
    ae00a0f: the write engine had one.)"""
    _mid, ref = _inbox(world, _incoming(photos=(("a.jpg", 50_000),)))
    original = submission._prepare_for_transmission
    checked_out: list[tuple[int, int]] = []

    def look(raw: bytes, sender_domain: str, **kwargs: Any) -> Any:
        checked_out.append((_checked_out(world.engine), _checked_out(world.read_engine)))
        return original(raw, sender_domain, **kwargs)

    monkeypatch.setattr(submission, "_prepare_for_transmission", look)
    message = await _respond(world, "ForwardItem", ref, "SendOnly", to=(CAROL,))
    assert _code(message) == "NoError"
    assert checked_out == [(0, 0)], "(write engine, read engine)"


async def test_the_compute_step_of_a_response_needs_no_database(world: World) -> None:
    """The facts are plain data: with the read-only session closed, the response is composed and
    made ready with no session and no connection to be had. (Fails on ae00a0f: no such facts.)"""
    from pyexchangeserver.ews.access import build_access_context
    from pyexchangeserver.ews.operations import createitem
    from pyexchangeserver.ews.operations.base import EwsReadContext
    from pyexchangeserver.ews.soap import RequestHeader, parse_envelope

    mid, ref = _inbox(world, _incoming(photos=(("a.jpg", 30_000),), to=f"{ALICE}, {BOB}"))
    xml = _create_xml("SendAndSaveCopy", _response("ReplyAllToItem", ref))
    from pyexchangeserver.ews.soap import build_request_envelope

    header, request = parse_envelope(build_request_envelope(xml).encode("utf-8"))
    assert isinstance(header, RequestHeader)
    with world.read_factory() as session:
        alice = _user(session, ALICE)
        access = build_access_context(session, alice, _mailbox(session, ALICE), header)
        facts = createitem._read_step(EwsReadContext(session, alice, access, request, header, None))
        assert facts is not None and [r.position for r in facts.responses] == [0]
        assert facts.responses[0].source is None, "nothing is read before the slot is taken"
    with ExitStack() as held:
        facts = createitem._load_step(facts, world.read_factory, held)
        source = facts.responses[0].source
        assert source is not None and source.draft.mid == mid
        with no_database():
            prepared = createitem._compute(facts, held)
    ready = prepared.responses[0]
    assert ready.refusal is None and ready.submission is not None
    assert ready.submission.sender == ALICE
    assert ready.submission.envelope_recipients == (OLIVIA, BOB)
    assert ready.reading is not None and ready.raw is not None


#: How long the forward's first large parse sleeps in the test below.
SLOW_PARSE = 8.0


async def test_other_writers_are_not_held_up_by_a_slow_forward(world: World) -> None:
    """The first large parse of a forward of a megabyte message (the reading of the Sent copy)
    sleeps 8 s. While it does, a direct write from another thread and a second client's requests
    go through within half of that sleep (a second client's request includes its argon2 password
    check, which on a small, loaded box can take seconds). When the parse ran inside the write
    lock they waited the whole sleep."""
    _mid, ref = _inbox(world, _incoming(photos=(("a.jpg", PHOTO),)))

    async def second_clients_requests() -> list[str]:
        other = _ews(world, BOB)
        (folders,) = await other.get_folder("inbox")
        return [_code(folders)]

    with slow_first_large_parse(SLOW_PARSE) as slow:
        sending = asyncio.create_task(
            _respond(world, "ForwardItem", ref, "SendAndSaveCopy", to=(CAROL,))
        )
        await _until(lambda: slow.fired, "the large parse to start")
        began = time.monotonic()
        outcomes = await asyncio.gather(
            second_clients_requests(),
            asyncio.to_thread(_direct_write, world),
            return_exceptions=True,
        )
        waited = time.monotonic() - began
        still_composing = not sending.done()
        message = await sending
    failed = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert not failed, f"after {waited:.1f} s: {failed!r}"
    assert still_composing, "the others finished while the forward was still being composed"
    assert waited < SLOW_PARSE / 2, f"another writer waited {waited:.1f} s"
    assert _code(message) == "NoError"


# --------------------------------------------------------------------------- #
# 2. The re-checks inside the commit (response objects)
# --------------------------------------------------------------------------- #


async def test_a_message_deleted_between_the_phases_is_told_item_not_found(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The response was prepared. Before the write phase another request deletes the message it
    answers. The write phase looks it up again: ErrorItemNotFound, as for a message that was never
    there, and nothing is sent, filed or marked. (Fails on ae00a0f: nothing was prepared in
    advance, and the hook that deletes the message never ran.)"""
    mid, ref = _inbox(world, _incoming(photos=(("a.jpg", 30_000),)))

    def delete_the_message() -> None:
        with session_scope(world.factory) as session:
            delete_item(session, _item(session, ALICE, mid))

    with after_the_first_preparation(monkeypatch, delete_the_message) as calls:
        message = await _respond(world, "ForwardItem", ref, "SendAndSaveCopy", to=(CAROL,))

    assert calls == [1], "the response was prepared first"
    assert _code(message) == "ErrorItemNotFound" and message.get("ResponseClass") == "Error"
    assert _outbound(world.factory) == []
    assert _items(world.factory, ALICE, SpecialFolder.SENT) == []
    assert _items(world.factory, ALICE, SpecialFolder.DRAFTS) == []


async def test_a_reply_to_a_message_edited_between_the_phases_carries_the_edit(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The reply was prepared as the message was. Before the write phase another request gives the
    message a new subject: its change number moves, so the reply is prepared again inside the
    transaction from the message as it is now, and the one sent says ``RE:`` and the new subject.
    The journal says that the work was done again, and why. (Fails on ae00a0f.)"""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.createitem")
    mid, ref = _inbox(world, _incoming(subject="Budget"))

    def rename() -> None:
        with session_scope(world.factory) as session:
            update_item(session, _item(session, ALICE, mid), subject="Budget, revised")

    with after_the_first_preparation(monkeypatch, rename) as calls:
        message = await _respond(world, "ReplyToItem", ref, "SendOnly")

    assert calls == [1] and _code(message) == "NoError"
    (row,) = _outbound(world.factory)
    assert _header(row.mime_blob, "Subject") == "RE: Budget, revised"
    assert _says(caplog, AGAIN) == [
        "EWS CreateItem is prepared again inside its transaction: the message it answers "
        "changed since it was read"
    ]
    assert _answered_with(world, ALICE, mid) == "102"


@pytest.mark.parametrize("edit", ["a file added", "a file taken away"])
async def test_a_forward_of_a_message_edited_between_the_phases_carries_its_files_as_they_are(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, edit: str
) -> None:
    """The forward was prepared with the files the message had. Before the write phase another
    request adds a file to it, or takes one away: the forward sent carries the files the message
    has when it is sent. (Fails on ae00a0f.)"""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.createitem")
    mid, ref = _inbox(world, _incoming(photos=(("a.jpg", 20_000), ("b.jpg", 30_000))))

    def change_the_files() -> None:
        with session_scope(world.factory) as session:
            item = _item(session, ALICE, mid)
            if edit == "a file added":
                add_attachment(
                    session,
                    item,
                    Attachment(
                        name="added.pdf",
                        content_type="application/pdf",
                        content=b"%PDF-1.4 added",
                        size=14,
                    ),
                )
            else:
                taken = next(a for a in item.attachments if a.name == "b.jpg")
                item.attachments.remove(taken)
                touch_item(session, item)

    with after_the_first_preparation(monkeypatch, change_the_files) as calls:
        message = await _respond(world, "ForwardItem", ref, "SendOnly", to=(CAROL,))

    assert calls == [1] and _code(message) == "NoError"
    (row,) = _outbound(world.factory)
    names = sorted(a.name for a in parse_message(row.mime_blob).attachments)
    assert names == (["a.jpg", "added.pdf", "b.jpg"] if edit == "a file added" else ["a.jpg"])
    assert len(_says(caplog, AGAIN)) == 1


async def test_a_message_that_changed_nothing_between_the_phases_is_not_prepared_again(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing moved between the phases: what was prepared is stored as it is, and the journal does
    not say that work was done again. (Fails on ae00a0f: nothing was prepared in advance, and the
    hook that looks for it never ran; the journal is as silent there.)"""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.createitem")
    _mid, ref = _inbox(world, _incoming(photos=(("a.jpg", 30_000),)))
    with after_the_first_preparation(monkeypatch, lambda: None) as calls:
        message = await _respond(world, "ForwardItem", ref, "SendOnly", to=(CAROL,))
    assert _code(message) == "NoError" and calls == [1]
    assert not _says(caplog, AGAIN)


@pytest.mark.parametrize(
    ("change", "answer", "sent_from"),
    [
        pytest.param("removed", "ErrorSendAsDenied", None, id="an alias removed"),
        pytest.param("added", "NoError", "late@alias.test", id="an alias added"),
    ],
)
async def test_a_callers_aliases_changed_between_the_phases_are_gated_again(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    change: str,
    answer: str,
    sent_from: str | None,
) -> None:
    """The reply asks to come from an address. The gate decided on the aliases Alice had when the
    reply was prepared; at the commit her identity reads differently, and the reply is gated again,
    inside the transaction: refused once the alias is gone (a message prepared as allowed must not
    go out), sent once the alias has come (one prepared as refused must not be refused). The
    journal says that the work was done again, and why. (Fails on ae00a0f.)"""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.createitem")
    alias = ALICE_ALIAS if change == "removed" else "late@alias.test"
    mid, ref = _inbox(world, _incoming())

    def change_the_alias() -> None:
        with session_scope(world.factory) as session:
            if change == "removed":
                assert remove_alias(session, alias) is not None
            else:
                add_alias(session, _user(session, ALICE), alias)

    with after_the_first_preparation(monkeypatch, change_the_alias) as calls:
        message = await _respond(world, "ReplyToItem", ref, "SendOnly", sender=alias)

    assert calls == [1] and _code(message) == answer
    assert _says(caplog, AGAIN) == [
        "EWS CreateItem is prepared again inside its transaction: the caller's addresses changed "
        "since it was read"
    ]
    if sent_from is None:
        assert _outbound(world.factory) == [] and _answered_with(world, ALICE, mid) is None
    else:
        (row,) = _outbound(world.factory)
        assert row.envelope_from == sent_from and _header(row.mime_blob, "From") == sent_from


async def test_a_grant_revoked_between_the_phases_is_gated_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asst replies to a message of his own on Boss's behalf; Boss revokes the grant after the
    reply was prepared: the commit sees a different identity and refuses it, which was prepared as
    allowed. (Fails on ae00a0f.)"""
    _mid, ref = _inbox(world, _incoming(to=ASST), user=ASST)

    def revoke() -> None:
        with session_scope(world.factory) as session:
            set_delegate(
                session,
                _mailbox(session, BOSS),
                _user(session, ASST),
                can_impersonate=True,
                can_send_on_behalf=False,
            )

    with after_the_first_preparation(monkeypatch, revoke):
        message = await _respond(world, "ReplyToItem", ref, "SendOnly", user=ASST, sender=BOSS)
    assert _code(message) == "ErrorSendAsDenied"
    assert _outbound(world.factory) == []


async def test_the_callers_own_addresses_changed_between_the_phases_change_a_reply_all(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A reply to all leaves the caller's own addresses out of who it implies. Alice's own addresses
    are read in advance; an address that is another account's primary address is hers by her alias
    rows but not by the gate's look-up (``CallerIdentity`` leaves it out: it resolves to the other
    account), so a row that gives her Bob's address changes who is "own" and not her identity. The
    commit looks at her addresses as well as her identity, and prepares the reply again: Bob is no
    longer written to. (Fails on ae00a0f.)"""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.createitem")
    _mid, ref = _inbox(world, _incoming(to=f"{ALICE}, {BOB}"))

    def an_address_that_is_hers_by_a_row() -> None:
        with session_scope(world.factory) as session:
            session.add(UserAddress(user_id=_user(session, ALICE).id, address=BOB))

    with after_the_first_preparation(monkeypatch, an_address_that_is_hers_by_a_row) as calls:
        message = await _respond(world, "ReplyAllToItem", ref, "SendOnly")

    assert calls == [1] and _code(message) == "NoError"
    (row,) = _outbound(world.factory)
    assert json.loads(row.envelope_to) == [OLIVIA]
    assert _items(world.factory, BOB, SpecialFolder.INBOX) == []
    assert len(_says(caplog, AGAIN, "addresses")) == 1


async def test_a_saved_folder_deleted_between_the_phases_is_told_folder_not_found(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reply is to be saved in a folder the client made. It is deleted after the reply was
    prepared: the request is answered ErrorFolderNotFound at the write phase, as a folder that was
    never there is, and nothing is saved. (Fails on ae00a0f: nothing was prepared in advance.)"""
    (created,) = await _ews(world).create_folder("inbox", "Receipts")
    folder_id = next(created.iter(f"{{{NS_T}}}FolderId")).get("Id", "")
    mid, ref = _inbox(world, _incoming())

    def delete_the_folder() -> None:
        with session_scope(world.factory) as session:
            folder = session.scalar(select(Folder).where(Folder.display_name == "Receipts"))
            assert folder is not None
            delete_folder(session, folder)

    with after_the_first_preparation(monkeypatch, delete_the_folder) as calls:
        message = await _respond(
            world,
            "ReplyToItem",
            ref,
            "SaveOnly",
            saved=_saved_in(folder_id, distinguished=False),
        )

    assert calls, "the reply was prepared first"
    assert _code(message) == "ErrorFolderNotFound"
    assert _items(world.factory, ALICE, SpecialFolder.DRAFTS) == []
    assert _answered_with(world, ALICE, mid) is None


async def test_two_responses_to_one_message_are_not_prepared_again_for_each_other(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A request answers the same message twice (a reply, then a forward). The first marks the
    message answered, which moves its change number; the second was prepared from the message as it
    was and must still be stored as prepared, because nothing but the first's own mark moved it.
    (Fails on ae00a0f: nothing was prepared in advance; both are composed in the transaction.)"""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.createitem")
    mid, ref = _inbox(world, _incoming(photos=(("a.jpg", 30_000),)))
    xml = _create_xml(
        "SendOnly",
        _response("ReplyToItem", ref),
        _response("ForwardItem", ref, to=(CAROL,)),
    )
    seen: list[Any] = []
    from pyexchangeserver.ews.operations.base import PREPARERS, Preparer

    original = PREPARERS["CreateItem"]

    def compute(facts: Any, held: ExitStack) -> object:
        seen.append(original.compute(facts, held))
        return seen[-1]

    monkeypatch.setitem(
        PREPARERS, "CreateItem", Preparer(read=original.read, compute=compute, load=original.load)
    )
    messages = await _create_all(world, xml)

    assert [_code(m) for m in messages] == ["NoError", "NoError"]
    assert [json.loads(r.envelope_to) for r in _outbound(world.factory)] == [[OLIVIA], [CAROL]]
    (prepared,) = seen
    assert [r.in_advance and r.source is not None for r in prepared.facts.responses] == [True] * 2
    assert not _says(caplog, AGAIN)
    assert _answered_with(world, ALICE, mid) == "104", "the last verb stays"


async def test_a_request_naming_more_than_fits_prepares_the_rest_inside_its_transaction(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request may name as many messages as the mailbox holds, each as large as the server takes.
    The first is always prepared in advance and a later one only while all together stay under
    ``PREPARED_TOGETHER_BYTES``; the others are prepared one at a time inside the transaction, when
    their turn comes, and every one is answered, sent and marked as if all had been prepared in
    advance. (Fails on ae00a0f: it has no such bound, and no preparation in advance.)"""
    from pyexchangeserver.ews.operations import createitem
    from pyexchangeserver.ews.operations.base import PREPARERS, Preparer

    monkeypatch.setattr(createitem, "PREPARED_TOGETHER_BYTES", 50_000)
    sources = [
        _inbox(
            world,
            _incoming(photos=((f"p{n}.jpg", 40_000),), subject=f"m{n}", message_id=f"<s{n}@x>"),
        )
        for n in range(3)
    ]
    original = PREPARERS["CreateItem"]
    seen: list[Any] = []

    def compute(facts: Any, held: ExitStack) -> object:
        seen.append(original.compute(facts, held))
        return seen[-1]

    monkeypatch.setitem(
        PREPARERS, "CreateItem", Preparer(read=original.read, compute=compute, load=original.load)
    )
    xml = _create_xml(
        "SendAndSaveCopy", *(_response("ForwardItem", ref, to=(CAROL,)) for _, ref in sources)
    )
    messages = await _create_all(world, xml)

    assert [_code(m) for m in messages] == ["NoError"] * 3
    (prepared,) = seen
    assert [r.position for r in prepared.facts.responses] == [0, 1, 2]
    assert [r.in_advance for r in prepared.facts.responses] == [True, False, False]
    assert [_header(r.mime_blob, "Subject") for r in _outbound(world.factory)] == [
        "FW: m0",
        "FW: m1",
        "FW: m2",
    ]
    assert [i["subject"] for i in _items(world.factory, ALICE, SpecialFolder.SENT)] == [
        "FW: m0",
        "FW: m1",
        "FW: m2",
    ]
    assert [_answered_with(world, ALICE, mid) for mid, _ in sources] == ["104"] * 3


# --------------------------------------------------------------------------- #
# 3. Every answer, and its order (response objects)
# --------------------------------------------------------------------------- #


def _contact_reference(world: World) -> str:
    """The ItemId of a contact in Alice's Contacts (not a message)."""
    with session_scope(world.factory) as session:
        mailbox = _mailbox(session, ALICE)
        folder = folder_by_role(session, mailbox.id, SpecialFolder.CONTACTS)
        assert folder is not None
        item = create_item(session, folder=folder, message_class="IPM.Contact", subject="Pat")
        session.flush()
        return encode_item_id(mailbox.id, item.mid)


async def test_the_answers_of_a_mixed_request_come_in_the_order_of_the_request(
    world: World,
) -> None:
    """A request with a message item, a reply, ids that name nothing (a malformed one, and a
    well-formed one of no item), a forward to nobody, a reply to a contact, a forward From someone
    else, a forward and a contact to create: each child is answered as it has always been, in the
    order of the request, and the three that are sent are sent in that order. (Passes on ae00a0f:
    the answers are the same; the order of the sends is too.)"""
    import base64

    _mid, ref = _inbox(world, _incoming(photos=(("a.jpg", 20_000),)))
    contact = _contact_reference(world)
    with session_scope(world.factory) as session:
        nothing = encode_item_id(_mailbox(session, ALICE).id, 99_999)
    note = base64.b64encode(_mime(subject="a message item", to=CAROL, cc=None)).decode("ascii")
    xml = _create_xml(
        "SendAndSaveCopy",
        f"<t:Message><t:MimeContent>{note}</t:MimeContent></t:Message>",
        _response("ReplyToItem", ref, subject="the reply"),
        _response("ReplyToItem", "not-an-id"),
        _response("ReplyToItem", nothing),
        _response("ForwardItem", ref),
        _response("ReplyToItem", contact),
        _response("ForwardItem", ref, to=(CAROL,), sender="eve@evil.example"),
        _response("ForwardItem", ref, to=(CAROL,), subject="the forward"),
        "<t:Contact><t:GivenName>Pat</t:GivenName></t:Contact>",
    )
    messages = await _create_all(world, xml)

    assert [_code(m) for m in messages] == [
        "NoError",
        "NoError",
        "ErrorInvalidIdMalformed",
        "ErrorItemNotFound",
        "ErrorInvalidRecipients",
        "ErrorInvalidReferenceItem",
        "ErrorSendAsDenied",
        "NoError",
        "NoError",
    ]
    assert [m.get("ResponseClass") for m in messages] == (
        ["Success", "Success"] + ["Error"] * 5 + ["Success", "Success"]
    )
    assert [_header(r.mime_blob, "Subject") for r in _outbound(world.factory)] == [
        "a message item",
        "the reply",
        "the forward",
    ]
    assert [i["subject"] for i in _items(world.factory, ALICE, SpecialFolder.SENT)] == [
        "a message item",
        "the reply",
        "the forward",
    ]
    assert len(_item_ids(messages[8])) == 1, "the contact is answered with its id"


async def test_a_response_object_without_a_disposition_is_refused_before_anything_is_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``MessageDisposition`` is required of a response object (ErrorMessageDispositionRequired):
    the request is not prepared (a megabyte of work for nothing). (Passes on ae00a0f for the code;
    the hook that would have noticed a preparation is there to see none is made.)"""
    _mid, ref = _inbox(world, _incoming(photos=(("a.jpg", 30_000),)))
    prepared: list[int] = []
    original = submission._prepare_for_transmission

    def note(raw: bytes, sender_domain: str, **kwargs: Any) -> Any:
        prepared.append(len(raw))
        return original(raw, sender_domain, **kwargs)

    monkeypatch.setattr(submission, "_prepare_for_transmission", note)
    (message,) = await _create_all(
        world, _create_xml(None, _response("ForwardItem", ref, to=(CAROL,)))
    )
    assert _code(message) == "ErrorMessageDispositionRequired"
    assert prepared == [] and _outbound(world.factory) == []


async def test_a_save_answers_with_the_saved_draft_and_a_send_with_nothing(world: World) -> None:
    """A SaveOnly answers with the id of the draft it saved, a SendOnly and a SendAndSaveCopy with
    no item at all ([MS-OXWSMSG] 2.2.5.1). (Passes on ae00a0f: the answers are the same.)"""
    _mid, ref = _inbox(world, _incoming(photos=(("a.jpg", 20_000),)))
    saved = await _respond(world, "ForwardItem", ref, "SaveOnly", to=(CAROL,))
    sent = await _respond(world, "ForwardItem", ref, "SendOnly", to=(CAROL,))
    copied = await _respond(world, "ForwardItem", ref, "SendAndSaveCopy", to=(CAROL,))
    assert [len(_item_ids(m)) for m in (saved, sent, copied)] == [1, 0, 0]
    (draft,) = _items(world.factory, ALICE, SpecialFolder.DRAFTS)
    assert draft["subject"] == "FW: Photos"
    assert (int(RecipientType.TO), CAROL) in draft["recipients"]


async def test_a_reply_sent_on_behalf_of_another_is_from_him_with_the_senders_name(
    world: World,
) -> None:
    """Asst replies as Boss: From Boss, Sender Asst, the envelope Asst's, the copy in Boss's Sent
    Items (send-on-behalf). Under impersonation (Asst acts wholly as Boss) it is From Boss alone,
    in Boss's mailbox, from a message of Boss's. (Passes on ae00a0f: the same decisions.)"""
    _mid, ref = _inbox(world, _incoming(to=ASST), user=ASST)
    sent = await _respond(world, "ReplyToItem", ref, "SendAndSaveCopy", user=ASST, sender=BOSS)
    assert _code(sent) == "NoError"
    (row,) = _outbound(world.factory)
    assert _header(row.mime_blob, "From") == BOSS and _header(row.mime_blob, "Sender") == ASST
    assert row.envelope_from == ASST
    (copy,) = _items(world.factory, BOSS, SpecialFolder.SENT)
    assert copy["subject"] == "RE: Photos"
    assert _items(world.factory, ASST, SpecialFolder.SENT) == []

    _boss_mid, boss_ref = _inbox(world, _incoming(to=BOSS, message_id="<boss-1@x>"), user=BOSS)
    acting = await _respond(
        world,
        "ReplyToItem",
        boss_ref,
        "SendAndSaveCopy",
        user=ASST,
        header_xml=_impersonating(BOSS),
    )
    assert _code(acting) == "NoError"
    row = _outbound(world.factory)[-1]
    assert _header(row.mime_blob, "From") == BOSS and not _has(row.mime_blob, "Sender")
    assert row.envelope_from == BOSS and len(_items(world.factory, BOSS, SpecialFolder.SENT)) == 2


async def test_a_response_with_attachments_of_its_own_keeps_them_for_its_copy(
    world: World,
) -> None:
    """A response object that carries a ``t:Attachments`` of its own: the saved item's attachment
    rows are those files, in the order sent, in place of the ones its MIME gave it (the forwarded
    files); an empty ``t:Attachments`` takes the rows away. (Passes on ae00a0f: the same rows.)"""
    import base64

    _mid, ref = _inbox(world, _incoming(photos=(("a.jpg", 20_000),)))
    own = (
        "<t:Attachments><t:FileAttachment><t:Name>own.txt</t:Name>"
        "<t:ContentType>text/plain</t:ContentType>"
        f"<t:Content>{base64.b64encode(b'own words').decode('ascii')}</t:Content>"
        "</t:FileAttachment></t:Attachments>"
    )
    await _respond(world, "ForwardItem", ref, "SaveOnly", to=(CAROL,), extra=own)
    await _respond(
        world, "ForwardItem", ref, "SaveOnly", to=(CAROL,), extra="<t:Attachments/>", subject="none"
    )
    first, second = _items(world.factory, ALICE, SpecialFolder.DRAFTS)
    assert first["attachments"] == ["own.txt"]
    assert first["attachment_hashes"] == [_hash(b"own words")]
    assert second["attachments"] == []


# --------------------------------------------------------------------------- #
# 4. The slot, waited for outside any transaction, and held through the commit
# --------------------------------------------------------------------------- #


def _slots(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, count: int) -> None:
    """Large messages from 30 KB, ``count`` slots, and the keeper's lines in the log."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", count)
    caplog.set_level(logging.INFO, logger=submission.logger.name)


def _waiting(caplog: pytest.LogCaptureFixture) -> bool:
    return any("waits for a large-send slot" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("element", "disposition", "source", "to"),
    [
        pytest.param(
            "ForwardItem", "SendAndSaveCopy", {"photos": (("a.jpg", 40_000),)}, (CAROL,), id="fwd"
        ),
        pytest.param("ReplyToItem", "SendOnly", {"chars": 60_000}, (), id="reply, a long body"),
    ],
)
async def test_a_large_response_waits_for_its_slot_outside_any_write_transaction(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    element: str,
    disposition: str,
    source: dict[str, Any],
    to: tuple[str, ...],
) -> None:
    """The slot is taken before the transaction opens, sized from the message answered and the
    request (a reply is a few lines of its own and the long text it quotes). While a large response
    waits for one, a second client's request and a direct write go through: it holds no write lock
    while it waits (inside the transaction it went ahead WITHOUT a slot: nothing may wait there).
    (Fails on ae00a0f: it composed inside the transaction and never waited.)"""
    _slots(monkeypatch, caplog, 1)
    other = _ews(world, BOB)
    _mid, ref = _inbox(world, _incoming(**source))
    held = submission.large_message_slot(31_000)  # the one slot, held by someone else
    held.__enter__()
    try:
        waiting = asyncio.create_task(_respond(world, element, ref, disposition, to=to))
        await _until(lambda: _waiting(caplog), "the large response to wait for the slot", 8.0)
        # (a write that could not get the write lock within the 5 s busy timeout raises here)
        await asyncio.gather(other.get_folder("inbox"), asyncio.to_thread(_direct_write, world))
        assert not waiting.done()
    finally:
        held.__exit__(None, None, None)
    assert _code(await waiting) == "NoError"
    assert not _says(caplog, "found no free large-send slot"), "it waited: it did not go without"
    line = _says(caplog, "waits for a large-send slot")[0]
    assert not any(a in line for a in (ALICE, CAROL, OLIVIA, "Photos")), "size only"


async def test_a_large_response_holds_its_slot_through_the_commit(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With one slot, a response that is in its commit still holds it: the next large send waits
    for it, and gets in when the commit is over. (Fails on ae00a0f: it held none.)"""
    from pyexchangeserver.ews.operations import createitem

    _slots(monkeypatch, caplog, 1)
    entered: list[bytes] = []
    original_prepare = submission._prepare_for_transmission

    def note(raw: bytes, sender_domain: str, **kwargs: Any) -> Any:
        entered.append(raw[:200])
        return original_prepare(raw, sender_domain, **kwargs)

    monkeypatch.setattr(submission, "_prepare_for_transmission", note)
    committing, resume = threading.Event(), threading.Event()
    original_commit = createitem.commit_submission

    def commit_when_told(*args: Any, **kwargs: Any) -> Any:
        committing.set()
        assert resume.wait(30), "the test never let the commit go"
        return original_commit(*args, **kwargs)

    monkeypatch.setattr(createitem, "commit_submission", commit_when_told)
    _first, first_ref = _inbox(world, _incoming(photos=(("a.jpg", 40_000),)))
    _second, second_ref = _inbox(
        world, _incoming(photos=(("b.jpg", 40_000),), to=BOB, subject="second"), user=BOB
    )
    first = asyncio.create_task(_respond(world, "ForwardItem", first_ref, "SendOnly", to=(CAROL,)))
    await _until(committing.is_set, "the first response to be in its commit", 8.0)
    second = asyncio.create_task(
        _respond(world, "ForwardItem", second_ref, "SendOnly", user=BOB, to=(CAROL,))
    )
    try:
        await _until(lambda: _waiting(caplog), "the second response to wait for the slot", 8.0)
        assert len(entered) == 1, "the second began its work beside the first's commit"
    finally:
        resume.set()
    assert _code(await first) == "NoError" and _code(await second) == "NoError"
    assert len(entered) == 2 and len(_outbound(world.factory)) == 2


async def test_a_response_that_fails_in_its_commit_gives_its_slot_back(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The slot is let go when the request ends, whatever way it ends: with one slot, the response
    after a failed one is not left waiting for it. (Fails on ae00a0f: its commit never reaches
    ``commit_submission``, so nothing fails.)"""
    from pyexchangeserver.ews.operations import createitem

    _slots(monkeypatch, caplog, 1)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 5.0)
    original = createitem.commit_submission
    calls: list[int] = []

    def fail_the_first(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the commit failed (a test)")
        return original(*args, **kwargs)

    monkeypatch.setattr(createitem, "commit_submission", fail_the_first)
    _mid, ref = _inbox(world, _incoming(photos=(("a.jpg", 40_000),)))
    with pytest.raises(EwsClientError) as caught:
        await _respond(world, "ForwardItem", ref, "SendOnly", to=(CAROL,))
    assert caught.value.status == 500
    assert _outbound(world.factory) == [] and _answered_with(world, ALICE, _mid) is None

    message = await _respond(world, "ForwardItem", ref, "SendOnly", to=(CAROL,))
    assert _code(message) == "NoError"
    # (the keeper says so when a send has to wait for a slot: by the log and not by the clock, which
    # a loaded box makes late whatever the send does)
    assert not _waiting(caplog), "it waited for a slot that was not given back"
    assert len(_outbound(world.factory)) == 1


# --------------------------------------------------------------------------- #
# 5. UpdateItem with a sending disposition: the edit, then the send in its own transaction
# --------------------------------------------------------------------------- #

EDITED = "Final subject"


def _change(item_id: str, directive: str) -> str:
    return (
        f"<t:ItemChange><t:ItemId Id={quoteattr(item_id)}/>"
        f"<t:Updates>{directive}</t:Updates></t:ItemChange>"
    )


def _set_subject(subject: str) -> str:
    return (
        '<t:SetItemField><t:FieldURI FieldURI="item:Subject"/>'
        f"<t:Message><t:Subject>{escape(subject)}</t:Subject></t:Message></t:SetItemField>"
    )


_MARK_READ = (
    '<t:SetItemField><t:FieldURI FieldURI="message:IsRead"/>'
    "<t:Message><t:IsRead>true</t:IsRead></t:Message></t:SetItemField>"
)


def _update_xml(disposition: str | None, *changes: str, saved: str = "") -> str:
    attribute = f' MessageDisposition="{disposition}"' if disposition is not None else ""
    return (
        f'<m:UpdateItem ConflictResolution="AlwaysOverwrite"{attribute}>{saved}'
        f"<m:ItemChanges>{''.join(changes)}</m:ItemChanges></m:UpdateItem>"
    )


async def _update_all(
    world: World, xml: str, *, user: str = ALICE, header_xml: str = ""
) -> list[Element]:
    """An UpdateItem; its response messages, one per change."""
    response = await _ews(world, user).call(xml, header_xml=header_xml)
    return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")


async def _update(
    world: World,
    ref: str,
    disposition: str | None,
    directive: str = "",
    *,
    saved: str = "",
    user: str = ALICE,
) -> Element:
    """An UpdateItem of one draft (a new subject unless told otherwise); its response message."""
    (message,) = await _update_all(
        world,
        _update_xml(disposition, _change(ref, directive or _set_subject(EDITED)), saved=saved),
        user=user,
    )
    return message


def _check_the_update_was_sent(world: World, *, subject: str, copy: bool) -> None:
    """What an UpdateItem of the megabyte draft leaves: the remote recipients (the blind one among
    them) queued, the local one delivered, nothing on the wire naming the blind one, the Sent copy
    with the blind recipient as a row, and the draft consumed."""
    from sending.test_ews_senditem import _check_sent

    _check_sent(world, subject=subject, copy=copy)


@pytest.mark.parametrize("disposition", ["SendOnly", "SendAndSaveCopy"])
@pytest.mark.parametrize("edit", ["subject", "read mark"])
async def test_an_update_that_sends_runs_no_large_work_inside_a_write_transaction(
    world: World, edit: str, disposition: str
) -> None:
    """A draft with a megabyte photo, edited (a new subject: the MIME is composed from the rows; or
    marked read: it is sent as it stands) and sent by one UpdateItem. The edit is a transaction of
    its own and the send is another; the gate, the stamp, the wire copy and the reading of the
    copies are done between them, with none open. (Fails on ae00a0f: the request had one
    transaction, and all of it was in it.)"""
    _mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", PHOTO)]))
    directive = _set_subject(EDITED) if edit == "subject" else _MARK_READ
    with lock_probe() as probe:
        message = await _update(world, ref, disposition, directive)
    probe.assert_nothing_inside_lock()
    assert probe.operations, "the probe saw the large operations (it is not blind)"
    assert _code(message) == "NoError"
    assert len(probe.transactions) == 2, [t.site for t in probe.transactions]
    _check_the_update_was_sent(
        world,
        subject=EDITED if edit == "subject" else "Photos",
        copy=disposition == "SendAndSaveCopy",
    )
    assert len(_item_ids(message)) == (1 if disposition == "SendAndSaveCopy" else 0)


async def test_an_update_that_does_not_send_is_one_transaction_as_it_was(world: World) -> None:
    """Without a sending disposition (or with SaveOnly) the edit is the request's one write
    transaction, and a draft's MIME is rewritten in it, as it always was. (Passes on ae00a0f.)"""
    _mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", 30_000)]))
    with lock_probe() as probe:
        kept = await _update(world, ref, None)
        saved = await _update(world, ref, "SaveOnly", _set_subject("Saved again"))
    assert _code(kept) == "NoError" and _code(saved) == "NoError"
    assert len(probe.transactions) == 2, "one for each request"
    (draft,) = _items(world.factory, ALICE, SpecialFolder.DRAFTS)
    assert draft["subject"] == "Saved again"
    assert _header(draft["mime"], "Subject") == "Saved again", "the MIME says what the rows say"
    assert _outbound(world.factory) == []


async def test_the_edit_is_stored_before_the_send_is_composed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the two transactions the edit is stored and committed: another reader sees the new
    subject on the draft. The stored MIME has not been rewritten (the send composes its message from
    the rows, and a draft that is sent is gone: composing the same MIME to store beside it would
    hold the write lock for the length of the draft's files). (Fails on ae00a0f: the hook runs
    inside the one transaction, where the edit is not committed.)"""
    mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", 30_000)]))
    seen: dict[str, str] = {}

    def look() -> None:
        with session_scope(world.read_factory) as session:
            item = _item(session, ALICE, mid)
            seen["subject"] = item.subject
            seen["mime subject"] = _header(item.mime_blob or b"", "Subject")

    with after_the_first_draft_preparation(monkeypatch, look):
        message = await _update(world, ref, "SendOnly")

    assert _code(message) == "NoError"
    assert seen == {"subject": EDITED, "mime subject": "Photos"}
    _check_the_update_was_sent(world, subject=EDITED, copy=False)


async def test_a_refused_send_keeps_the_edit_and_the_drafts_mime_says_it(world: World) -> None:
    """The send is refused (nobody to send to): the answer says so, the edit stays, and the draft's
    MIME is rewritten from its rows afterwards, as it was by the edit when it was made first. A
    blind recipient that only the old MIME's header named is gone from it, as an edit has always
    dropped it. (Passes on ae00a0f: the same state.)"""
    mime = _mime(to=None, cc=None, bcc=DAN, photos=[("IMG_0001.jpg", 20_000)])
    mid, ref = _draft(world, mime, bcc=())
    message = await _update(world, ref, "SendOnly")
    assert _code(message) == "ErrorMissingRecipients" and message.get("ResponseClass") == "Error"
    assert _outbound(world.factory) == []
    (draft,) = _items(world.factory, ALICE, SpecialFolder.DRAFTS)
    assert draft["subject"] == EDITED
    assert _header(draft["mime"], "Subject") == EDITED
    assert not _has(draft["mime"], "Bcc") and DAN.encode() not in header_section(draft["mime"])
    assert draft["attachments"] == ["IMG_0001.jpg"]
    with session_scope(world.factory) as session:
        assert _item(session, ALICE, mid).size == len(draft["mime"])


async def test_a_draft_deleted_between_the_two_transactions_is_told_item_not_found(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edit is stored and the message prepared. Before the second transaction another request
    deletes the draft. The second looks it up again: ErrorItemNotFound (an answer that could not
    be given when the whole request was one transaction), and nothing is sent. (Fails on ae00a0f:
    the hook runs inside the one transaction, where the delete waits for the lock for 5 s.)"""
    mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", 30_000)]))

    def delete_the_draft() -> None:
        with session_scope(world.factory) as session:
            delete_item(session, _item(session, ALICE, mid))

    with after_the_first_draft_preparation(monkeypatch, delete_the_draft) as calls:
        message = await _update(world, ref, "SendAndSaveCopy")

    assert calls == [1]
    assert _code(message) == "ErrorItemNotFound" and message.get("ResponseClass") == "Error"
    assert _outbound(world.factory) == []
    assert _items(world.factory, ALICE, SpecialFolder.SENT) == []
    assert _items(world.factory, BOB, SpecialFolder.INBOX) == []


@pytest.mark.parametrize("edit", ["subject", "recipient", "a file added"])
async def test_a_draft_edited_between_the_two_transactions_sends_the_edited_one(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, edit: str
) -> None:
    """The message was prepared from the draft as the first transaction left it. Before the second
    another request edits it (a new subject, another recipient, a file attached): its change number
    moves, so the message is prepared again inside the transaction from the draft as it is now, and
    the one sent is the edited one. The journal says that the work was done again, and why. (Fails
    on ae00a0f.)"""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.sending")
    mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", 30_000)]), bcc=())

    def edit_the_draft() -> None:
        with session_scope(world.factory) as session:
            item = _item(session, ALICE, mid)
            if edit == "subject":
                update_item(session, item, subject="Edited between the transactions")
            elif edit == "recipient":
                item.recipients.append(
                    Recipient(
                        recipient_type=RecipientType.TO,
                        email_address=MALLORY,
                        display_name="Mallory",
                    )
                )
                touch_item(session, item)
            else:
                add_attachment(
                    session,
                    item,
                    Attachment(
                        name="added.pdf",
                        content_type="application/pdf",
                        content=b"%PDF-1.4 added",
                        size=14,
                    ),
                )

    with after_the_first_draft_preparation(monkeypatch, edit_the_draft) as calls:
        message = await _update(world, ref, "SendOnly")

    assert calls == [1, 1] and _code(message) == "NoError"
    (row,) = _outbound(world.factory)
    wire = parse_message(row.mime_blob)
    if edit == "subject":
        assert wire.subject == "Edited between the transactions"
    elif edit == "recipient":
        assert MALLORY in [a.address for a in wire.to] and wire.subject == EDITED
    else:
        assert sorted(a.name for a in wire.attachments) == ["IMG_0001.jpg", "added.pdf"]
    assert _says(caplog, AGAIN) == [
        "EWS UpdateItem is prepared again inside its transaction: the draft changed since it "
        "was read"
    ]
    assert _items(world.factory, ALICE, SpecialFolder.DRAFTS) == []


async def test_a_draft_that_changed_nothing_between_the_two_transactions_is_not_prepared_again(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing moved between the transactions: what was prepared is stored as it is, and the
    journal does not say that work was done again. (Passes on ae00a0f: the hook ran in the one
    transaction, and nothing was done again there either.)"""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.sending")
    _mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", 30_000)]))
    with after_the_first_draft_preparation(monkeypatch, lambda: None) as calls:
        message = await _update(world, ref, "SendOnly")
    assert _code(message) == "NoError" and calls == [1]
    assert not _says(caplog, AGAIN)
    assert len(_outbound(world.factory)) == 1


@pytest.mark.parametrize(
    ("change", "answer", "sent_from"),
    [
        pytest.param("removed", "ErrorSendAsDenied", None, id="an alias removed"),
        pytest.param("added", "NoError", "late@alias.test", id="an alias added"),
    ],
)
async def test_a_callers_aliases_changed_between_the_two_transactions_are_gated_again(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    change: str,
    answer: str,
    sent_from: str | None,
) -> None:
    """The draft says it is From an alias. The gate decided on the aliases Alice had when the
    message was prepared; at the second transaction her identity reads differently, and it is gated
    again, inside it: refused once the alias is gone, sent once the alias has come. The refused
    draft stays (with the edit). The journal says why the work was done again. (Fails on
    ae00a0f.)"""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.operations.sending")
    alias = ALICE_ALIAS if change == "removed" else "late@alias.test"
    _mid, ref = _draft(world, _mime(from_=alias), bcc=())

    def change_the_alias() -> None:
        with session_scope(world.factory) as session:
            if change == "removed":
                assert remove_alias(session, alias) is not None
            else:
                add_alias(session, _user(session, ALICE), alias)

    with after_the_first_draft_preparation(monkeypatch, change_the_alias) as calls:
        message = await _update(world, ref, "SendOnly")

    assert calls == [1, 1] and _code(message) == answer
    assert _says(caplog, AGAIN) == [
        "EWS UpdateItem is prepared again inside its transaction: the caller's addresses "
        "changed since it was read"
    ]
    if sent_from is None:
        assert _outbound(world.factory) == []
        (draft,) = _items(world.factory, ALICE, SpecialFolder.DRAFTS)
        assert draft["subject"] == EDITED and _header(draft["mime"], "Subject") == EDITED
    else:
        (row,) = _outbound(world.factory)
        assert row.envelope_from == sent_from and _header(row.mime_blob, "From") == sent_from


async def test_a_saved_folder_deleted_between_the_two_transactions_is_told_folder_not_found(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy is to be filed in a folder the client made. It is deleted after the message was
    prepared: ErrorFolderNotFound at the second transaction, as for a folder that was never there,
    nothing is sent, and the draft stays with its edit and its MIME rewritten. (Fails on
    ae00a0f.)"""
    (created,) = await _ews(world).create_folder("inbox", "Receipts")
    folder_id = next(created.iter(f"{{{NS_T}}}FolderId")).get("Id", "")
    _mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", 30_000)]))

    def delete_the_folder() -> None:
        with session_scope(world.factory) as session:
            folder = session.scalar(select(Folder).where(Folder.display_name == "Receipts"))
            assert folder is not None
            delete_folder(session, folder)

    with after_the_first_draft_preparation(monkeypatch, delete_the_folder) as calls:
        message = await _update(
            world, ref, "SendAndSaveCopy", saved=_saved_in(folder_id, distinguished=False)
        )

    assert calls
    assert _code(message) == "ErrorFolderNotFound"
    assert _outbound(world.factory) == []
    (draft,) = _items(world.factory, ALICE, SpecialFolder.DRAFTS)
    assert draft["subject"] == EDITED and _header(draft["mime"], "Subject") == EDITED


async def test_a_saved_folder_that_is_not_there_is_told_folder_not_found_before_any_send(
    world: World,
) -> None:
    """A copy to be filed in a folder that does not exist is refused before the draft is read for a
    send; the edit is kept, with its MIME. (Passes on ae00a0f: the same answer.)"""
    _mid, ref = _draft(world, _mime())
    message = await _update(
        world,
        ref,
        "SendAndSaveCopy",
        saved='<m:SavedItemFolderId><t:FolderId Id="AAAAAAAA"/></m:SavedItemFolderId>',
    )
    assert _code(message) == "ErrorFolderNotFound"
    (draft,) = _items(world.factory, ALICE, SpecialFolder.DRAFTS)
    assert draft["subject"] == EDITED and _header(draft["mime"], "Subject") == EDITED


async def test_other_writers_are_not_held_up_by_a_slow_update_send(world: World) -> None:
    """The first large parse of an UpdateItem send of a megabyte draft sleeps 4 s. While it does, a
    direct write and a second client's request go through at once (inside 2 s, as above). (Fails on
    ae00a0f: the sleep was inside the one transaction.)"""
    _mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", PHOTO)]))

    async def second_clients_request() -> str:
        (folders,) = await _ews(world, BOB).get_folder("inbox")
        return _code(folders)

    with slow_first_large_parse(4.0) as slow:
        sending = asyncio.create_task(_update(world, ref, "SendAndSaveCopy"))
        await _until(lambda: slow.fired, "the large parse to start")
        began = time.monotonic()
        outcomes = await asyncio.gather(
            second_clients_request(),
            asyncio.to_thread(_direct_write, world),
            return_exceptions=True,
        )
        waited = time.monotonic() - began
        still_composing = not sending.done()
        message = await sending
    failed = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert not failed, f"after {waited:.1f} s: {failed!r}"
    assert still_composing and waited < 2.0, f"another writer waited {waited:.1f} s"
    assert _code(message) == "NoError"


async def test_no_connection_is_held_while_an_updated_draft_is_prepared(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the two transactions neither engine has a connection checked out. (Fails on
    ae00a0f: the write engine had the transaction's.)"""
    _mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", 30_000)]))
    original = submission._prepare_for_transmission
    checked_out: list[tuple[int, int]] = []

    def look(raw: bytes, sender_domain: str, **kwargs: Any) -> Any:
        checked_out.append((_checked_out(world.engine), _checked_out(world.read_engine)))
        return original(raw, sender_domain, **kwargs)

    monkeypatch.setattr(submission, "_prepare_for_transmission", look)
    message = await _update(world, ref, "SendOnly")
    assert _code(message) == "NoError"
    assert checked_out == [(0, 0)], "(write engine, read engine)"


@pytest.mark.parametrize("disposition", ["SendOnly", "SendAndSaveCopy"])
async def test_a_large_update_waits_for_its_slot_outside_any_write_transaction(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    disposition: str,
) -> None:
    """The slot is taken after the edit is committed and before the draft is read: while an update
    waits for one, a second client's request and a direct write go through, and the draft that was
    edited can be read with its new subject. (It went ahead WITHOUT a slot when nothing could wait
    inside its transaction.) Fails on ae00a0f."""
    _slots(monkeypatch, caplog, 1)
    other = _ews(world, BOB)
    mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", 40_000)]))
    held = submission.large_message_slot(31_000)  # the one slot, held by someone else
    held.__enter__()
    try:
        waiting = asyncio.create_task(_update(world, ref, disposition))
        await _until(lambda: _waiting(caplog), "the large update to wait for the slot", 8.0)
        # (a write that could not get the write lock within the 5 s busy timeout raises here)
        await asyncio.gather(other.get_folder("inbox"), asyncio.to_thread(_direct_write, world))
        assert not waiting.done()
        with session_scope(world.read_factory) as session:
            assert _item(session, ALICE, mid).subject == EDITED, "the edit is stored already"
    finally:
        held.__exit__(None, None, None)
    assert _code(await waiting) == "NoError"
    assert not _says(caplog, "found no free large-send slot")
    line = _says(caplog, "waits for a large-send slot")[0]
    assert not any(a in line for a in (ALICE, CAROL, EDITED)), "size only"


async def test_a_large_update_holds_its_slot_through_the_second_commit(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With one slot, an update that is in its second commit still holds it: the next large send
    waits for it, and gets in when the commit is over. (Passes on ae00a0f: it took a slot if one
    was free, inside its transaction, and held it through its commit.)"""
    from pyexchangeserver.ews.operations import sending

    _slots(monkeypatch, caplog, 1)
    entered: list[bytes] = []
    original_prepare = submission._prepare_for_transmission

    def note(raw: bytes, sender_domain: str, **kwargs: Any) -> Any:
        entered.append(raw[:200])
        return original_prepare(raw, sender_domain, **kwargs)

    monkeypatch.setattr(submission, "_prepare_for_transmission", note)
    committing, resume = threading.Event(), threading.Event()
    original_commit = sending.commit_submission

    def commit_when_told(*args: Any, **kwargs: Any) -> Any:
        committing.set()
        assert resume.wait(30), "the test never let the commit go"
        return original_commit(*args, **kwargs)

    monkeypatch.setattr(sending, "commit_submission", commit_when_told)
    _first, first_ref = _draft(world, _mime(photos=[("a.jpg", 40_000)]))
    _second, second_ref = _draft(
        world, _mime(from_=BOB, cc=None, photos=[("b.jpg", 40_000)], subject="second"), user=BOB
    )
    first = asyncio.create_task(_update(world, first_ref, "SendOnly"))
    await _until(committing.is_set, "the first update to be in its commit", 8.0)
    # (a SendItem: it reads before it writes, so it can wait for the slot while the first update
    # holds the write lock in its commit; a second update could not even store its edit)
    second = asyncio.create_task(_send_all(world, second_ref, user=BOB, save=False))
    try:
        await _until(lambda: _waiting(caplog), "the second send to wait for the slot", 8.0)
        assert len(entered) == 1, "the second began its work beside the first's commit"
    finally:
        resume.set()
    assert _code(await first) == "NoError" and [_code(m) for m in await second] == ["NoError"]
    assert len(entered) == 2 and len(_outbound(world.factory)) == 2


async def test_the_answers_of_an_update_with_several_changes_come_in_order(world: World) -> None:
    """Two drafts to edit and send, a contact to edit, an id that names nothing, and the first
    draft again (it is gone: the send consumed it): one answer for each change, in the order of the
    request, and the two sends in that order. Each change is a send of its own, with its own edit.
    (Passes on ae00a0f: the answers are the same.)"""
    with session_scope(world.factory) as session:
        mailbox = _mailbox(session, ALICE)
        folder = folder_by_role(session, mailbox.id, SpecialFolder.CONTACTS)
        assert folder is not None
        contact = create_item(session, folder=folder, message_class="IPM.Contact", subject="Pat")
        session.flush()
        contact_ref = encode_item_id(mailbox.id, contact.mid)
        nothing = encode_item_id(mailbox.id, 99_999)
    _a, first = _draft(world, _mime(subject="first", cc=None), bcc=())
    _b, second = _draft(world, _mime(subject="second", cc=None), bcc=())
    xml = _update_xml(
        "SendOnly",
        _change(first, _set_subject("first, sent")),
        _change(
            contact_ref,
            '<t:SetItemField><t:FieldURI FieldURI="contacts:Surname"/>'
            "<t:Contact><t:Surname>Doe</t:Surname></t:Contact></t:SetItemField>",
        ),
        _change(second, _set_subject("second, sent")),
        _change(nothing, _set_subject("nothing")),
        _change(first, _set_subject("first again")),
    )
    messages = await _update_all(world, xml)

    assert [_code(m) for m in messages] == [
        "NoError",
        "NoError",
        "NoError",
        "ErrorItemNotFound",
        "ErrorItemNotFound",
    ]
    assert [m.get("ResponseClass") for m in messages] == ["Success"] * 3 + ["Error"] * 2
    assert [_header(r.mime_blob, "Subject") for r in _outbound(world.factory)] == [
        "first, sent",
        "second, sent",
    ]
    assert _items(world.factory, ALICE, SpecialFolder.DRAFTS) == []
    assert len(_item_ids(messages[1])) == 1, "an update of a contact answers with the contact"


async def test_a_sending_update_called_without_a_transport_is_one_transaction(
    world: World,
) -> None:
    """The handler called as a test calls it (no transport, so no factories to run the phases
    between): the edit, the preparation and the send are done in the caller's transaction, with the
    same answers and rows. (Fails on ae00a0f only at its check that the context has no factory,
    ``EwsContext.factory`` being new; the one transaction, the answers and the rows held there.)"""
    from pyexchangeserver.ews.access import build_access_context
    from pyexchangeserver.ews.operations import EwsContext, updateitem
    from pyexchangeserver.ews.soap import build_request_envelope, parse_envelope

    _mid, ref = _draft(world, _mime(photos=[("IMG_0001.jpg", 30_000)]))
    header, request = parse_envelope(
        build_request_envelope(
            _update_xml("SendAndSaveCopy", _change(ref, _set_subject(EDITED)))
        ).encode("utf-8")
    )
    with lock_probe() as probe, session_scope(world.factory) as session:
        user = _user(session, ALICE)
        access = build_access_context(session, user, _mailbox(session, ALICE), header)
        ctx = EwsContext(
            session=session,
            user=user,
            mailbox=access.effective_mailbox,
            access=access,
            request=request,
            header=header,
        )
        assert ctx.factory is None and ctx.prepared is None
        answer = updateitem.handle_update_item(ctx)
    assert "NoError" in answer and len(probe.transactions) == 1
    _check_the_update_was_sent(world, subject=EDITED, copy=True)


# --------------------------------------------------------------------------- #
# 6. What a client and a recipient see: the digests of shapes the earlier tables lack
# --------------------------------------------------------------------------- #
#
# ``GOLDEN18`` and ``GOLDEN19`` hold the digests of replies, forwards and UpdateItem sends on the
# messages of the scenarios' corpus. These are the shapes they lack: every field a response object
# takes, the batches, the identities (an alias, a delegate, an impersonator), and the requests that
# have more than one change. Each is run in a fresh world over HTTP, and what it stored and sent is
# boiled down to a dump that does not depend on the clock, the ids or the order the rows were made
# in (``one_reading_scenarios.dump_world``) and digested. The digests are those of ae00a0f.
#
# ``PYX_GOLDEN_DIR=<dir>`` records instead of asserting: each scenario's dump is written to
# ``<dir>/<path>--<shape>.json`` and its digest appended to ``<dir>/golden.txt``. Run on a ``git
# archive`` of ae00a0f with this file copied into its ``tests/`` and
# ``PYTHONPATH=<archive>/src:<archive>/tests`` (the package is installed editable from the worktree
# otherwise), it is how ``GOLDEN25`` below was made; run on any version, it gives the dumps to
# compare when a digest differs.

GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")

Runner = Callable[[sc.Env], Awaitable[list[str]]]


async def _codes(env: sc.Env, inner: str, *, user: str = sc.ALICE, header_xml: str = "") -> str:
    """The response codes of one request as ``user`` (``NoError,ErrorItemNotFound``, one for each
    response message)."""
    assert env.client is not None
    auth = base64.b64encode(f"{user}:{sc.PASSWORD}".encode()).decode()
    response = await env.client.post(
        EWS_PATH,
        data=build_request_envelope(inner, header_xml=header_xml).encode("utf-8"),
        headers={"Authorization": f"Basic {auth}", "Content-Type": "text/xml"},
    )
    assert response.status == 200, await response.text()
    text = await response.text()
    return ",".join(re.findall(r"<m:ResponseCode>([^<]*)</m:ResponseCode>", text))


def _id_of(item: Item) -> str:
    return encode_item_id(item.mailbox_id, item.mid)


async def _source(
    env: sc.Env,
    name: str = "a plain note",
    *,
    address: str = sc.ALICE,
    role: SpecialFolder = SpecialFolder.INBOX,
) -> str:
    """The ItemId of a message of the corpus stored in ``address``'s ``role`` folder."""
    return _id_of(sc.store(env, sc.SOURCES_219[name](), role, address))


def _delegate(env: sc.Env, grantor: str, grantee: str) -> None:
    """``grantee`` may send on behalf of ``grantor`` and act as him."""
    with session_scope(env.factory) as session:
        set_delegate(
            session,
            sc.mailbox_of(session, grantor),
            _user(session, grantee),
            can_impersonate=True,
        )


def _contact(env: sc.Env) -> str:
    with session_scope(env.factory) as session:
        mailbox = sc.mailbox_of(session)
        folder = folder_by_role(session, mailbox.id, SpecialFolder.CONTACTS)
        assert folder is not None
        item = create_item(session, folder=folder, message_class="IPM.Contact", subject="Pat")
        session.flush()
        return encode_item_id(mailbox.id, item.mid)


_OWN_FILE = (
    "<t:Attachments><t:FileAttachment><t:Name>own.txt</t:Name>"
    "<t:ContentType>text/plain</t:ContentType>"
    f"<t:Content>{base64.b64encode(b'own words').decode('ascii')}</t:Content>"
    "</t:FileAttachment></t:Attachments>"
)
_RECEIPT = "<t:IsReadReceiptRequested>true</t:IsReadReceiptRequested>"


def _one(element: str, ref: str, disposition: str = "SendAndSaveCopy", **fields: Any) -> str:
    return _create_xml(disposition, _response(element, ref, **fields))


async def _a_reply_with_every_field(env: sc.Env) -> list[str]:
    ref = await _source(env, "a note with References, folded")
    xml = _one(
        "ReplyToItem",
        ref,
        whole="All of it.\nCafé ☃\n",
        subject="Custom subject",
        cc=(sc.BOB,),
        bcc=(sc.DAN,),
        extra=_RECEIPT,
    )
    return [await _codes(env, xml)]


async def _a_reply_all_with_html_over_a_plain_note(env: sc.Env) -> list[str]:
    ref = await _source(env, "nine small photos")
    new = (
        '<t:NewBodyContent BodyType="HTML">&lt;p&gt;Thanks, &lt;b&gt;caf&#233;&lt;/b&gt;&lt;/p&gt;'
    )
    xml = _create_xml(
        "SendAndSaveCopy",
        f"<t:ReplyAllToItem>{new}</t:NewBodyContent>"
        f'<t:ReferenceItemId Id="{ref}"/></t:ReplyAllToItem>',
    )
    return [await _codes(env, xml)]


async def _a_reply_all_to_a_note_for_the_alias(env: sc.Env) -> list[str]:
    raw = sc.SOURCES_219["a plain note"]().replace(
        f"To: {sc.ALICE}".encode(), f"To: {sc.ALICE_ALIAS}, {sc.BOB}, {sc.DORA}".encode(), 1
    )
    ref = _id_of(sc.store(env, raw, SpecialFolder.INBOX))
    return [await _codes(env, _one("ReplyAllToItem", ref))]


async def _a_forward_of_photos_to_a_local_and_a_remote_address(env: sc.Env) -> list[str]:
    ref = await _source(env, "nine large photos")
    xml = _one("ForwardItem", ref, to=(sc.BOB, sc.CAROL), bcc=(sc.DAN,))
    return [await _codes(env, xml)]


async def _a_forward_saved_as_a_draft_in_sent_items(env: sc.Env) -> list[str]:
    ref = await _source(env, "html with inline images")
    saved = '<m:SavedItemFolderId><t:DistinguishedFolderId Id="sentitems"/></m:SavedItemFolderId>'
    xml = _create_xml("SaveOnly", _response("ForwardItem", ref, to=(sc.CAROL,)), saved=saved)
    return [await _codes(env, xml)]


async def _a_forward_of_a_message_over_the_blob_threshold(env: sc.Env) -> list[str]:
    raw = sc.inbound_of(sc.photos(count=1, each=300_000, seed=7))
    ref = _id_of(sc.store(env, raw, SpecialFolder.INBOX))
    return [await _codes(env, _one("ForwardItem", ref, to=(sc.CAROL,)))]


async def _a_forward_to_local_recipients_only(env: sc.Env) -> list[str]:
    ref = await _source(env, "nine small photos")
    return [await _codes(env, _one("ForwardItem", ref, "SendOnly", to=(sc.BOB, sc.DORA)))]


async def _a_reply_saved_as_a_draft(env: sc.Env) -> list[str]:
    ref = await _source(env, "a note with References on one line")
    return [await _codes(env, _one("ReplyToItem", ref, "SaveOnly"))]


async def _a_reply_and_a_forward_of_one_message_in_one_request(env: sc.Env) -> list[str]:
    ref = await _source(env, "nine small photos")
    xml = _create_xml(
        "SendAndSaveCopy",
        _response("ReplyToItem", ref),
        _response("ForwardItem", ref, to=(sc.CAROL,)),
        _response("ReplyAllToItem", ref),
    )
    return [await _codes(env, xml)]


async def _a_batch_of_everything(env: sc.Env) -> list[str]:
    ref = await _source(env, "a plain note")
    contact = _contact(env)
    note = base64.b64encode(sc.note()).decode("ascii")
    xml = _create_xml(
        "SendAndSaveCopy",
        f"<t:Message><t:MimeContent>{note}</t:MimeContent></t:Message>",
        _response("ReplyToItem", ref, subject="the reply"),
        _response("ReplyToItem", "not-an-id"),
        _response("ForwardItem", ref),
        _response("ReplyToItem", contact),
        _response("ForwardItem", ref, to=(sc.CAROL,), sender="eve@evil.example"),
        _response("ForwardItem", ref, to=(sc.CAROL,), subject="the forward"),
        "<t:Contact><t:GivenName>Pat</t:GivenName></t:Contact>",
    )
    return [await _codes(env, xml)]


async def _a_reply_from_the_alias(env: sc.Env) -> list[str]:
    ref = await _source(env, "a plain note")
    return [await _codes(env, _one("ReplyToItem", ref, sender=sc.ALICE_ALIAS))]


async def _a_reply_to_a_message_of_her_own(env: sc.Env) -> list[str]:
    ref = _id_of(sc.store(env, sc.note(), SpecialFolder.SENT))
    return [await _codes(env, _one("ReplyAllToItem", ref))]


async def _a_forward_with_files_of_its_own(env: sc.Env) -> list[str]:
    ref = await _source(env, "nine small photos")
    own = _one("ForwardItem", ref, "SaveOnly", to=(sc.CAROL,), extra=_OWN_FILE)
    none = _one("ForwardItem", ref, "SaveOnly", to=(sc.CAROL,), extra="<t:Attachments/>")
    return [await _codes(env, own), await _codes(env, none)]


async def _a_reply_on_behalf_of_another(env: sc.Env) -> list[str]:
    _delegate(env, sc.DORA, sc.BOB)
    ref = await _source(env, "a plain note", address=sc.BOB)
    return [await _codes(env, _one("ReplyToItem", ref, sender=sc.DORA), user=sc.BOB)]


async def _a_reply_under_impersonation(env: sc.Env) -> list[str]:
    _delegate(env, sc.DORA, sc.BOB)
    ref = await _source(env, "a plain note", address=sc.DORA)
    return [
        await _codes(env, _one("ReplyToItem", ref), user=sc.BOB, header_xml=_impersonating(sc.DORA))
    ]


async def _a_refused_reply_and_forward(env: sc.Env) -> list[str]:
    ref = await _source(env, "a plain note")
    return [
        await _codes(env, _one("ForwardItem", ref)),
        await _codes(env, _one("ReplyToItem", ref, sender="eve@evil.example")),
        await _codes(env, _one("ReplyToItem", ref, whole="x", extra=_RECEIPT), user=sc.BOB),
        await _codes(env, _create_xml(None, _response("ReplyToItem", ref))),
    ]


async def _a_draft(env: sc.Env, raw: bytes, role: SpecialFolder = SpecialFolder.DRAFTS) -> str:
    return _id_of(sc.store(env, raw, role))


def _updates(*changes: str, disposition: str = "SendOnly", saved: str = "") -> str:
    return _update_xml(disposition, *changes, saved=saved)


async def _two_drafts_and_a_contact(env: sc.Env) -> list[str]:
    first = await _a_draft(env, sc.note(bcc=sc.DAN))
    second = await _a_draft(env, sc.photos(count=3, each=20_000, bcc=sc.DAN, seed=2))
    contact = _contact(env)
    xml = _updates(
        _change(first, _set_subject("first, sent")),
        _change(
            contact,
            '<t:SetItemField><t:FieldURI FieldURI="contacts:Surname"/>'
            "<t:Contact><t:Surname>Doe</t:Surname></t:Contact></t:SetItemField>",
        ),
        _change(second, _set_subject("second, sent")),
        disposition="SendAndSaveCopy",
    )
    return [await _codes(env, xml)]


async def _the_same_draft_twice(env: sc.Env) -> list[str]:
    draft = await _a_draft(env, sc.note(bcc=sc.DAN))
    xml = _updates(_change(draft, _set_subject("once")), _change(draft, _set_subject("twice")))
    return [await _codes(env, xml)]


async def _a_received_message_marked_read_and_sent(env: sc.Env) -> list[str]:
    ref = await _source(env, "a plain note")
    return [await _codes(env, _updates(_change(ref, _MARK_READ), disposition="SendAndSaveCopy"))]


async def _a_draft_in_the_outbox(env: sc.Env) -> list[str]:
    draft = await _a_draft(env, sc.note(bcc=sc.DAN), SpecialFolder.OUTBOX)
    return [await _codes(env, _updates(_change(draft, _set_subject("from the outbox"))))]


async def _a_draft_sent_on_behalf_of_another(env: sc.Env) -> list[str]:
    _delegate(env, sc.DORA, sc.BOB)
    raw = sc.note(bcc=sc.DAN).replace(
        f"From: Alice <{sc.ALICE}>".encode(), f"From: {sc.DORA}".encode()
    )
    draft = _id_of(sc.store(env, raw, SpecialFolder.DRAFTS, sc.BOB))
    xml = _updates(_change(draft, _set_subject("on behalf")), disposition="SendAndSaveCopy")
    return [await _codes(env, xml, user=sc.BOB)]


async def _a_draft_sent_under_impersonation(env: sc.Env) -> list[str]:
    _delegate(env, sc.DORA, sc.BOB)
    raw = sc.note(bcc=sc.DAN).replace(
        f"From: Alice <{sc.ALICE}>".encode(), f"From: {sc.DORA}".encode()
    )
    draft = _id_of(sc.store(env, raw, SpecialFolder.DRAFTS, sc.DORA))
    xml = _updates(_change(draft, _set_subject("as Dora")), disposition="SendAndSaveCopy")
    return [await _codes(env, xml, user=sc.BOB, header_xml=_impersonating(sc.DORA))]


async def _a_large_draft_saved_in_sent_items(env: sc.Env) -> list[str]:
    draft = await _a_draft(env, sc.photos(count=1, each=300_000, bcc=sc.DAN, seed=9))
    saved = '<m:SavedItemFolderId><t:DistinguishedFolderId Id="sentitems"/></m:SavedItemFolderId>'
    xml = _updates(
        _change(draft, _set_subject("large")), disposition="SendAndSaveCopy", saved=saved
    )
    return [await _codes(env, xml)]


async def _a_draft_with_inline_images_given_a_new_body(env: sc.Env) -> list[str]:
    draft = await _a_draft(env, sc.html_with_inline_images())
    body = (
        '<t:SetItemField><t:FieldURI FieldURI="item:Body"/>'
        '<t:Message><t:Body BodyType="HTML">&lt;p&gt;New, caf&#233;&lt;/p&gt;</t:Body></t:Message>'
        "</t:SetItemField>"
    )
    return [await _codes(env, _updates(_change(draft, body), disposition="SendAndSaveCopy"))]


async def _a_signed_draft_given_a_new_subject(env: sc.Env) -> list[str]:
    draft = await _a_draft(env, sc._signed_draft())
    return [await _codes(env, _updates(_change(draft, _set_subject("signed"))))]


async def _a_draft_that_is_not_there_and_one_that_is(env: sc.Env) -> list[str]:
    draft = await _a_draft(env, sc.note(bcc=sc.DAN))
    with session_scope(env.factory) as session:
        nothing = encode_item_id(sc.mailbox_of(session).id, 99_999)
    xml = _updates(
        _change(nothing, _set_subject("nothing")),
        _change(draft, _set_subject("here")),
        _change("not-an-id", _set_subject("malformed")),
    )
    return [await _codes(env, xml)]


SCENARIOS_25: dict[str, dict[str, Runner]] = {
    "ews_respond_25": {
        "a reply with every field": _a_reply_with_every_field,
        "a reply all with html over a plain note": _a_reply_all_with_html_over_a_plain_note,
        "a reply all to a note for the alias": _a_reply_all_to_a_note_for_the_alias,
        "a forward of photos to a local and a remote address": (
            _a_forward_of_photos_to_a_local_and_a_remote_address
        ),
        "a forward saved as a draft in Sent Items": _a_forward_saved_as_a_draft_in_sent_items,
        "a forward over the blob threshold": _a_forward_of_a_message_over_the_blob_threshold,
        "a forward to local recipients only": _a_forward_to_local_recipients_only,
        "a reply saved as a draft": _a_reply_saved_as_a_draft,
        "a reply, a forward and a reply all of one message": (
            _a_reply_and_a_forward_of_one_message_in_one_request
        ),
        "a batch of everything": _a_batch_of_everything,
        "a reply from the alias": _a_reply_from_the_alias,
        "a reply to a message of her own": _a_reply_to_a_message_of_her_own,
        "a forward with files of its own": _a_forward_with_files_of_its_own,
        "a reply on behalf of another": _a_reply_on_behalf_of_another,
        "a reply under impersonation": _a_reply_under_impersonation,
        "refused replies and forwards": _a_refused_reply_and_forward,
    },
    "ews_update_25": {
        "two drafts and a contact": _two_drafts_and_a_contact,
        "the same draft twice": _the_same_draft_twice,
        "a received message marked read and sent": _a_received_message_marked_read_and_sent,
        "a draft in the Outbox": _a_draft_in_the_outbox,
        "a draft sent on behalf of another": _a_draft_sent_on_behalf_of_another,
        "a draft sent under impersonation": _a_draft_sent_under_impersonation,
        "a large draft saved in Sent Items": _a_large_draft_saved_in_sent_items,
        "a draft with inline images given a new body": (
            _a_draft_with_inline_images_given_a_new_body
        ),
        "a signed draft given a new subject": _a_signed_draft_given_a_new_subject,
        "a draft that is not there and one that is": _a_draft_that_is_not_there_and_one_that_is,
    },
}

CASES_25 = [(path, shape) for path, shapes in SCENARIOS_25.items() for shape in shapes]


async def run_case_25(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """One scenario in a fresh world: its answers, the refusals logged, and the dump."""
    with sc.scenario_world(tmp_path, monkeypatch) as (env, logs):
        try:
            await sc.with_servers(env)
            answers = await SCENARIOS_25[path][shape](env)
        finally:
            if env.client is not None:
                await env.client.close()
        await asyncio.sleep(0)
        return {"answers": answers, "logs": sorted(logs), **sc.dump_world(env.factory)}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


#: (path, shape) -> the digest of the dump of the code before the item (ae00a0f), recorded twice.
#: Those of the drafts that ``ews_update_25`` sends were recorded again when a draft got the time it
#: is sent for its Date: that field (and ``date_sent``) is all that differs in the dumps.
GOLDEN25: dict[tuple[str, str], str] = {
    ("ews_respond_25", "a batch of everything"): "583ec50df5ae1c0cfa447c49",
    ("ews_respond_25", "a forward of photos to a local and a remote address"): (
        "767f847e4a20890648c71c52"
    ),
    ("ews_respond_25", "a forward over the blob threshold"): "4c35e93b7787986c3080021c",
    ("ews_respond_25", "a forward saved as a draft in Sent Items"): "b01175cf71bc6dbf18e0dce5",
    ("ews_respond_25", "a forward to local recipients only"): "c83555124a5c77bb9ce594a5",
    ("ews_respond_25", "a forward with files of its own"): "fb547fe4d6d6ba284200e5df",
    ("ews_respond_25", "a reply, a forward and a reply all of one message"): (
        "515e28fd3a1e03a536696bfb"
    ),
    ("ews_respond_25", "a reply all to a note for the alias"): "83d84579d666da59e818f0ed",
    ("ews_respond_25", "a reply all with html over a plain note"): "25e18660590d219486feca5a",
    ("ews_respond_25", "a reply from the alias"): "5ce055eb31d0bc1d3363bcc8",
    ("ews_respond_25", "a reply on behalf of another"): "ab06c9fb3508fd8bf1917567",
    ("ews_respond_25", "a reply saved as a draft"): "50cc9c68b96fa8fb75a60329",
    ("ews_respond_25", "a reply to a message of her own"): "63bff3238dbfb9e2b0c26e96",
    ("ews_respond_25", "a reply under impersonation"): "a100b668f820c710b2ed32a5",
    ("ews_respond_25", "a reply with every field"): "aae5e3890e9b4021d225c206",
    ("ews_respond_25", "refused replies and forwards"): "7708bf0ed5aa827d53cc8872",
    ("ews_update_25", "a draft in the Outbox"): "a9e2971c06f6f8ec4477e8f2",
    ("ews_update_25", "a draft sent on behalf of another"): "81a89cafcc8e3460ba8147f8",
    ("ews_update_25", "a draft sent under impersonation"): "7d71ec0e4c7eb546b6354d39",
    ("ews_update_25", "a draft that is not there and one that is"): "9ff8b21fec976e919a52234d",
    ("ews_update_25", "a draft with inline images given a new body"): "173217e42ec8a1bd4bb33e57",
    ("ews_update_25", "a large draft saved in Sent Items"): "83d0651f1519a95b66adde94",
    ("ews_update_25", "a received message marked read and sent"): "f60ba01d251a44405810efab",
    ("ews_update_25", "a signed draft given a new subject"): "9fb2ab5c4000d7fcc7b49d10",
    ("ews_update_25", "the same draft twice"): "1cd5709e858f4a642786d3f9",
    ("ews_update_25", "two drafts and a contact"): "c0baa92639017ca6d0e32c34",
}


@pytest.mark.parametrize(
    ("path", "shape"), CASES_25, ids=[f"{path}: {shape}" for path, shape in CASES_25]
)
async def test_what_is_stored_and_sent_is_what_the_code_before_stored_and_sent(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every scenario of ``SCENARIOS_25``: the wire message and the queue, the rows of every copy
    (item, recipients, attachments, properties), the answers the client got and the refusals
    logged, digested. The digests are those of the code before the item. (Passes on ae00a0f, where
    they were recorded: it is the code after that is held to them, and it fails on the first byte,
    row or answer that differs.)"""
    result = await run_case_25(path, shape, tmp_path, monkeypatch)
    digest = sc.digest(result)
    if GOLDEN_DIR:
        out = Path(GOLDEN_DIR)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{_slug(path)}--{_slug(shape)}.json").write_text(
            json.dumps(result, indent=1, sort_keys=True, default=str), encoding="utf-8"
        )
        with open(out / "golden.txt", "a", encoding="utf-8") as table:
            table.write(f"{path}|{shape}|{digest}\n")
        return
    assert GOLDEN25, "the digests of the code before the item have not been recorded"
    assert digest == GOLDEN25[(path, shape)], f"{path} / {shape}: {digest}"


def test_every_scenario_has_its_digest_and_every_digest_its_scenario() -> None:
    """A shape added without being recorded on the code before the item fails here, and so does a
    digest whose scenario is gone. (Passes on ae00a0f: the table is complete there too.)"""
    assert set(GOLDEN25) == set(CASES_25)
