"""The REPLY of a meeting response leaves the transaction.

Answering a meeting invitation mails the organizer an iMIP REPLY, and the REPLY carries the text the
responder wrote with the answer: ``SendResponse/Body`` of the EAS ``MeetingResponse`` and the
``t:Body`` of the EWS ``t:AcceptItem`` / ``t:TentativelyAcceptItem`` / ``t:DeclineItem`` (any size
the request could be: the request is capped at 64 MiB, not the text). The REPLY was composed inside
the request's write transaction -- the text made plain, written into the COMMENT and into the mail's
body, the message read for the copy the organizer's mailbox or the responder's Sent Items stores --
so SQLite's one write lock was held for as long as that takes.

Now it has the three phases the sends have:

* READ, before the write transaction: each answer is judged as the handler judges it, and for those
  that will mail or file a REPLY with a text the facts it is made of are read
  (``meetings.reply_facts``);
* COMPUTE, with no session, in a large-message slot waited for with no transaction open: the text
  made plain, the REPLY composed and read (``meetings.prepare_reply``);
* COMMIT, the write transaction, where the answers are given as they always were: the REPLY stored
  is the one prepared if it is still the message the answer would make (the facts are read again
  and compared), and is composed there otherwise.

The tests, in the order of the brief:

1. **the phases**: under the lock probe of ``tests/support/write_lock_probe.py`` no write
transaction is open
   while the REPLY is composed or read, for EAS and for EWS, for a whole meeting and for one
   occurrence;
2. **every re-check inside the commit**: the meeting, the responder's name and the organizer
   changed between the phases;
3. **every answer and its order**, and the slot: waited for outside any transaction, held through
   the commit, given back on failure; the budget of REPLYs prepared together;
4. **the digests** of what is stored and sent, recorded on ae00a0f (``GOLDEN_MEETING``).

Each test says whether it fails on ae00a0f.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import logging
import os
import re
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import ExitStack, contextmanager
from email import message_from_bytes
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from xml.sax.saxutils import escape

import pytest
import pytest_asyncio
from sqlalchemy import Engine, select
from sqlalchemy.pool import QueuePool

import imip_shapes
import one_reading_scenarios as sc
from pyexchangeserver import meetings
from pyexchangeserver.content import imip
from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.oxwsitemid import encode_occurrence_id
from pyexchangeserver.ews.soap import build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH
from pyexchangeserver.smtp import submission
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    OutboundMessage,
    SpecialFolder,
    UserAddress,
    create_user,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import delete_item, folder_by_role
from write_lock_probe import lock_probe, slow_first_large_parse

ALICE, BOB, CAROL = sc.ALICE, sc.BOB, sc.CAROL

#: The log of the work an answer does again inside its transaction, as the journal words it.
AGAIN = "is prepared again inside its transaction"
#: ... and of the work an answer that is mailed and filed nowhere (EAS MeetingResponse) leaves to
#: the composing after its commit: the REPLY is recorded with the facts
#: read now and composed after the transaction, not inside it.
AGAIN_AFTER = "is prepared again after its transaction"


def _again(via: str) -> str:
    """How the journal words the work an answer by ``via`` does again: EAS mails the REPLY and files
    nothing (recorded, composed after the commit); EWS files a copy beside (composed inside)."""
    return AGAIN_AFTER if via == "eas" else AGAIN


#: Monday 2026-07-13 09:00 London time (08:00 UTC in July), the start of the weekly series below.
#: Its third occurrence is the 27th, at the instant the phone and the Mac name it by.
SERIES_START = "20260713T090000"
SERIES_END = "20260713T093000"
THIRD = "2026-07-27T08:00:00.000Z"
THIRD_COMPACT = "20260727T080000Z"


# --------------------------------------------------------------------------- #
# The world: both servers over one database, and the clock of an iMIP message pinned
# --------------------------------------------------------------------------- #


def _pin_the_clock_of_imip(monkeypatch: pytest.MonkeyPatch) -> None:
    """The REPLY, and the invitations the tests deliver, carry a Date, a Message-ID and a DTSTAMP
    that would differ from run to run: they are pinned (a counter for the Message-ID, which a
    local organizer's copy and the responder's must not share)."""
    count = itertools.count(1)
    monkeypatch.setattr(
        imip, "make_msgid", lambda idstring=None, domain=None: f"<imip-{next(count)}@{domain}>"
    )
    monkeypatch.setattr(imip, "format_datetime", lambda _moment: "Thu, 15 Oct 2026 08:00:00 +0000")
    monkeypatch.setattr(meetings, "_now_compact", lambda: "20261015T080000Z")
    shapes = itertools.count(1)
    monkeypatch.setattr(
        imip_shapes, "make_msgid", lambda idstring=None, domain=None: f"<shape-{next(shapes)}@x>"
    )


@pytest_asyncio.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[sc.Env]:
    """A database with Alice (and an alias), Bob and Dora, behind the EAS and the EWS servers."""
    _pin_the_clock_of_imip(monkeypatch)
    with sc.scenario_world(tmp_path, monkeypatch) as (environment, _logs):
        await sc.with_servers(environment)
        try:
            yield environment
        finally:
            assert environment.client is not None
            await environment.client.close()


# --------------------------------------------------------------------------- #
# Invitations, answers and what they leave
# --------------------------------------------------------------------------- #


def _invite(
    env: sc.Env,
    *,
    organizer: tuple[str, str] = (CAROL, "Carol"),
    uid: str = "m25-1",
    summary: str = "Design review",
    location: str = "Room 1",
    rrule: str | None = None,
    response_requested: bool = True,
    to: str = ALICE,
    sequence: int = 0,
) -> Item:
    """An invitation of ``organizer`` to ``to``, delivered into the Inbox the way inbound SMTP does
    (the meeting request is placed, and a series makes the attendee's calendar copy)."""
    raw = imip_shapes.outlook_mail(
        to,
        sender=organizer[0],
        sender_name=organizer[1],
        summary=summary,
        uid=uid,
        organizer=organizer,
        location=location,
        rrule=rrule,
        sequence=sequence,
        start=SERIES_START,
        end=SERIES_END,
    )
    if not response_requested:
        raw = raw.replace(
            b"X-MICROSOFT-ISRESPONSEREQUESTED:TRUE", b"X-MICROSOFT-ISRESPONSEREQUESTED:FALSE"
        ).replace(b"RSVP=TRUE", b"RSVP=FALSE")
    return imip_shapes.deliver_raw(env.factory, to, raw)


def _ids(env: sc.Env, uid: str, address: str = ALICE) -> tuple[Item, Item | None]:
    """``(the meeting request in the Inbox, the attendee's calendar copy or None)`` of the meeting
    ``uid`` in ``address``'s mailbox."""
    with session_scope(env.factory) as session:
        mailbox = sc.mailbox_of(session, address)
        request = copy = None
        for item in session.scalars(select(Item).where(Item.mailbox_id == mailbox.id)):
            props = {p.prop_key: p.value_text for p in item.properties}
            if props.get("eas:Calendar:UID") != uid:
                continue
            if item.message_class.startswith("IPM.Schedule.Meeting.Request"):
                request = item
            elif item.message_class.startswith("IPM.Appointment"):
                copy = item
        assert request is not None, f"no request for {uid} in {address}'s mailbox"
        for found in (request, copy):
            if found is not None:
                session.expunge(found)
        return request, copy


def _fid(env: sc.Env, role: SpecialFolder, address: str = ALICE) -> int:
    """The folder id a phone names a folder by. Read through the read-only session: building a
    request must take no write lock (a test builds one while another request holds it)."""
    with env.read_factory() as session:
        mailbox = sc.mailbox_of(session, address)
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        return folder.fid


def _ews_id(item: Item) -> str:
    return encode_item_id(item.mailbox_id, item.mid)


def _epoch(compact: str) -> int:
    from datetime import UTC, datetime

    return int(datetime.strptime(compact, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).timestamp())


def _occurrence_id(item: Item, compact: str = THIRD_COMPACT) -> str:
    """The EWS ItemId of ONE occurrence of the series ``item`` (the master), as GetItem hands it
    out."""
    return encode_occurrence_id(item.mailbox_id, item.mid, _epoch(compact))


def _eas_request(env: sc.Env, answers: list[dict[str, Any]], *, user: str = ALICE) -> WbxmlElement:
    """A MeetingResponse of one Request for each of ``answers``: ``response`` (1, 2, 3), ``item``
    (the request, or the calendar copy with ``folder="Calendar"``), and as asked ``instance_id``
    and ``comment`` (the text and its body type)."""
    tree = WbxmlElement("MeetingResponse", "MeetingResponse")
    for answer in answers:
        entry = tree.add(WbxmlElement("MeetingResponse", "Request"))
        entry.add(WbxmlElement("MeetingResponse", "UserResponse", text=str(answer["response"])))
        role = SpecialFolder.CALENDAR if answer.get("folder") == "Calendar" else SpecialFolder.INBOX
        entry.add(WbxmlElement("MeetingResponse", "CollectionId", text=str(_fid(env, role, user))))
        entry.add(WbxmlElement("MeetingResponse", "RequestId", text=str(answer["item"].mid)))
        if answer.get("instance_id") is not None:
            entry.add(WbxmlElement("MeetingResponse", "InstanceId", text=answer["instance_id"]))
        if answer.get("comment") is not None:
            text, kind = answer["comment"]
            send = entry.add(WbxmlElement("MeetingResponse", "SendResponse"))
            body = send.add(WbxmlElement("AirSyncBase", "Body"))
            body.add(WbxmlElement("AirSyncBase", "Type", text=str(kind)))
            body.add(WbxmlElement("AirSyncBase", "Data", text=text))
        elif answer.get("send_response"):
            entry.add(WbxmlElement("MeetingResponse", "SendResponse"))
    return tree


async def _eas(
    env: sc.Env,
    answers: list[dict[str, Any]],
    *,
    version: str = "16.1",
    user: str = ALICE,
) -> list[dict[str, str]]:
    """A MeetingResponse command; the ``Result`` of each Request, by tag."""
    assert env.client is not None
    phone = EasClient(
        env.client,
        username=user,
        password=sc.PASSWORD,
        device_id="phone-1",
        protocol_version=version,
    )
    answer = await phone.send("MeetingResponse", _eas_request(env, answers, user=user))
    assert answer is not None
    return [
        {child.tag: child.text or "" for child in result.children}
        for result in answer.children
        if result.tag == "Result"
    ]


def _ews_answer(
    name: str,
    reference: str,
    *,
    comment: tuple[str, str] | None = None,
    proposed: tuple[str, str] | None = None,
) -> str:
    """One ``t:AcceptItem`` / ``t:TentativelyAcceptItem`` / ``t:DeclineItem``: its comment as
    ``(text, BodyType)`` and, as asked, a proposed new time."""
    parts = []
    if comment is not None:
        text, body_type = comment
        parts.append(f'<t:Body BodyType="{body_type}">{escape(text)}</t:Body>')
    parts.append(f'<t:ReferenceItemId Id="{reference}"/>')
    if proposed is not None:
        parts.append(f"<t:ProposedStart>{proposed[0]}</t:ProposedStart>")
        parts.append(f"<t:ProposedEnd>{proposed[1]}</t:ProposedEnd>")
    return f"<t:{name}>{''.join(parts)}</t:{name}>"


def _create(disposition: str | None, *children: str, saved: str = "") -> str:
    attribute = f' MessageDisposition="{disposition}"' if disposition is not None else ""
    return f"<m:CreateItem{attribute}>{saved}<m:Items>{''.join(children)}</m:Items></m:CreateItem>"


async def _ews(env: sc.Env, inner: str, *, user: str = ALICE) -> list[str]:
    """The response codes of one EWS request as ``user``, one for each response message."""
    assert env.client is not None
    auth = base64.b64encode(f"{user}:{sc.PASSWORD}".encode()).decode()
    response = await env.client.post(
        EWS_PATH,
        data=build_request_envelope(inner).encode("utf-8"),
        headers={"Authorization": f"Basic {auth}", "Content-Type": "text/xml"},
    )
    assert response.status == 200, await response.text()
    return re.findall(r"<m:ResponseCode>([^<]*)</m:ResponseCode>", await response.text())


def _replies(env: sc.Env) -> list[SimpleNamespace]:
    """The REPLYs queued for the outside world (a remote organizer), oldest first: each with its
    ``mime_blob``, ``envelope_from`` and ``envelope_to`` (the rows' deferred columns, read)."""
    with session_scope(env.factory) as session:
        return [
            SimpleNamespace(
                mime_blob=bytes(row.mime_blob or b""),
                envelope_from=row.envelope_from,
                envelope_to=json.loads(row.envelope_to) if row.envelope_to else None,
            )
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]


def _in_folder(env: sc.Env, role: SpecialFolder, address: str = ALICE) -> list[bytes]:
    """The MIME of each item of ``address``'s ``role`` folder, in the order they were made."""
    with session_scope(env.factory) as session:
        mailbox = sc.mailbox_of(session, address)
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        return [
            bytes(item.mime_blob or b"")
            for item in session.scalars(
                select(Item).where(Item.folder_id == folder.id).order_by(Item.id)
            )
        ]


def _text_of(mime: bytes, content_type: str = "text/plain") -> str:
    message = message_from_bytes(mime)
    for part in message.walk():
        if part.get_content_type() == content_type:
            payload = part.get_payload(decode=True)
            assert isinstance(payload, bytes)
            return payload.decode(part.get_content_charset() or "utf-8")
    raise AssertionError(f"no {content_type} part")


def _comment_line(mime: bytes) -> str:
    """The COMMENT of the REPLY's calendar part, unfolded."""
    ical = _text_of(mime, "text/calendar")
    unfolded = re.sub(r"\r?\n[ \t]", "", ical)
    (line,) = [ln for ln in unfolded.splitlines() if ln.startswith("COMMENT")]
    return line


EWS_NAMES = {1: "AcceptItem", 2: "TentativelyAcceptItem", 3: "DeclineItem"}

#: A comment of this many characters makes a REPLY of more than 600 KB.
BIG = 600_000


def _long(chars: int) -> str:
    """A text of ``chars`` characters of short lines, an accent in each."""
    line = "A line of the answer, with an accent: é.\n"
    return (line * (chars // len(line) + 1))[:chars]


def _series(env: sc.Env, organizer: tuple[str, str] = (CAROL, "Carol"), *, to: str = ALICE) -> Item:
    """The attendee's calendar copy of a weekly meeting (an occurrence is answered on it)."""
    _invite(env, uid="m25-w", rrule="FREQ=WEEKLY;BYDAY=MO", organizer=organizer, to=to)
    _request, series = _ids(env, "m25-w", to)
    assert series is not None
    return series


async def _answer(
    env: sc.Env,
    via: str,
    item: Item,
    text: str | None,
    *,
    response: int = 1,
    disposition: str = "SendAndSaveCopy",
    occurrence: bool = False,
    html: bool = False,
    user: str = ALICE,
) -> str:
    """One answer to the invitation ``item`` (for an occurrence, the calendar copy of the series)
    by EAS or by EWS, with ``text`` as its comment: ``"ok"``, or what refused it."""
    if via == "eas":
        entry: dict[str, Any] = {
            "response": response,
            "item": item,
            "comment": None if text is None else (text, 2 if html else 1),
        }
        if occurrence:
            entry |= {"folder": "Calendar", "instance_id": THIRD}
        (result,) = await _eas(env, [entry], user=user)
        return "ok" if result["Status"] == "1" else f"Status {result['Status']}"
    reference = _occurrence_id(item) if occurrence else _ews_id(item)
    body = None if text is None else (text, "HTML" if html else "Text")
    xml = _create(disposition, _ews_answer(EWS_NAMES[response], reference, comment=body))
    (code,) = await _ews(env, xml, user=user)
    return "ok" if code == "NoError" else code


def _reply_mime(env: sc.Env, organizer: str) -> bytes:
    """The one REPLY the organizer got: queued for a remote one, in the Inbox of a local one."""
    if organizer == "remote":
        (row,) = _replies(env)
        return bytes(row.mime_blob)
    (mime,) = _in_folder(env, SpecialFolder.INBOX, BOB)
    return mime


def _who(organizer: str) -> tuple[str, str]:
    return (CAROL, "Carol") if organizer == "remote" else (BOB, "Bob")


async def _until(condition: Callable[[], bool], what: str, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.02)


def _checked_out(engine: Engine) -> int:
    pool = engine.pool
    assert isinstance(pool, QueuePool)
    return pool.checkedout()


def _engines(env: sc.Env) -> tuple[Engine, Engine]:
    """The write engine and the read engine of the world."""
    return env.factory.kw["bind"], env.read_factory.kw["bind"]


def _says(caplog: pytest.LogCaptureFixture, *words: str) -> list[str]:
    """The log lines that contain every one of ``words``."""
    return [r.getMessage() for r in caplog.records if all(w in r.getMessage() for w in words)]


def _direct_write(env: sc.Env) -> str:
    """Another writer: a row added by a thread of its own, which needs the write lock."""
    with session_scope(env.factory) as session:
        dora = user_by_address(session, sc.DORA)
        assert dora is not None
        session.add(UserAddress(user_id=dora.id, address="dora.two@example.com"))
    return "written"


@contextmanager
def composing(
    monkeypatch: pytest.MonkeyPatch, probe: Any | None = None
) -> Iterator[list[tuple[str, bool]]]:
    """Every REPLY composed while the block runs: its subject, and whether the thread that composed
    it had a write transaction open (``probe``: a :func:`lock_probe` that is running)."""
    original = meetings.build_meeting_email
    seen: list[tuple[str, bool]] = []

    def spy(**kwargs: Any) -> bytes:
        seen.append((kwargs["subject"], probe.write_transaction_open() if probe else False))
        return original(**kwargs)

    monkeypatch.setattr(meetings, "build_meeting_email", spy)
    yield seen


@contextmanager
def after_the_first_preparation(
    monkeypatch: pytest.MonkeyPatch, via: str, action: Callable[[], None]
) -> Iterator[list[int]]:
    """Run ``action`` once, in the thread of the first request, right after its REPLYs have been
    prepared: between the phases. Yields the list of preparations so far."""
    calls: list[int] = []

    def after(result: object) -> object:
        calls.append(1)
        if len(calls) == 1:
            action()
        return result

    if via == "eas":
        from pyexchangeserver.eas.commands import base as eas

        eas_original = eas.PREPARERS["MeetingResponse"]

        def eas_compute(facts: Any, held: ExitStack) -> object:
            return after(eas_original.compute(facts, held))

        monkeypatch.setitem(
            eas.PREPARERS, "MeetingResponse", eas.Preparer(eas_original.read, eas_compute)
        )
    else:
        from pyexchangeserver.ews.operations import base as ews

        ews_original = ews.PREPARERS["CreateItem"]

        def ews_compute(facts: Any, held: ExitStack) -> object:
            return after(ews_original.compute(facts, held))

        monkeypatch.setitem(
            ews.PREPARERS,
            "CreateItem",
            ews.Preparer(ews_original.read, ews_compute, ews_original.load),
        )
    yield calls


# --------------------------------------------------------------------------- #
# 1. The phases: no write transaction is open while the REPLY is composed or read
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("occurrence", [False, True], ids=["meeting", "occurrence"])
@pytest.mark.parametrize("organizer", ["remote", "local"])
@pytest.mark.parametrize("via", ["eas", "ews"])
async def test_a_reply_is_composed_and_read_with_no_write_transaction_open(
    env: sc.Env, via: str, organizer: str, occurrence: bool
) -> None:
    """A comment of 600 KB: the REPLY is a message of that size. Its composition (the text made
    plain, the calendar part, the mail), and the reading of the copy that the organizer's mailbox or
    the responder's Sent Items stores, are done with no write transaction open on the thread that
    does them; the answer and the REPLY are those of the code before. (Fails on ae00a0f: all of it
    was inside the transaction.)"""
    item = _series(env, _who(organizer)) if occurrence else _invite(env, organizer=_who(organizer))
    with lock_probe() as probe:
        outcome = await _answer(env, via, item, _long(BIG), occurrence=occurrence)
    probe.assert_nothing_inside_lock()
    assert probe.operations, "the probe saw the large operations (it is not blind)"
    assert outcome == "ok"
    mime = _reply_mime(env, organizer)
    ical = _text_of(mime, "text/calendar")
    assert len(_comment_line(mime)) > BIG and ("RECURRENCE-ID" in ical) == occurrence
    assert len(_text_of(mime)) > BIG * 0.9, "the body of the mail is the comment"


@pytest.mark.parametrize("disposition", ["SendOnly", "SendAndSaveCopy", "SaveOnly"])
async def test_an_ews_reply_saved_or_sent_is_composed_with_no_write_transaction_open(
    env: sc.Env, disposition: str
) -> None:
    """The three dispositions of an EWS answer to a local organizer: sent, sent and filed in Sent
    Items, or kept as a draft; the REPLY is composed and read outside the transaction for each, and
    the copy that is stored is the one that was read. (Fails on ae00a0f.)"""
    item = _invite(env, organizer=(BOB, "Bob"))
    with lock_probe() as probe:
        outcome = await _answer(env, "ews", item, _long(BIG), disposition=disposition)
    probe.assert_nothing_inside_lock()
    assert probe.operations and outcome == "ok"
    # (to the organizer, in Alice's Drafts, in her Sent Items)
    expected = {"SendOnly": (1, 0, 0), "SendAndSaveCopy": (1, 0, 1), "SaveOnly": (0, 1, 0)}
    found = (
        len(_in_folder(env, SpecialFolder.INBOX, BOB)),
        len(_in_folder(env, SpecialFolder.DRAFTS)),
        len(_in_folder(env, SpecialFolder.SENT)),
    )
    assert found == expected[disposition]
    for mime in (
        *_in_folder(env, SpecialFolder.INBOX, BOB),
        *_in_folder(env, SpecialFolder.DRAFTS),
        *_in_folder(env, SpecialFolder.SENT),
    ):
        assert len(_comment_line(mime)) > BIG


@pytest.mark.parametrize("via", ["eas", "ews"])
async def test_an_answer_takes_the_write_lock_once(env: sc.Env, via: str) -> None:
    """The sign-in check, the look-ups of the invitation and the reading of what the REPLY is made
    of are reads: the request's one write transaction is the one that records the answer and
    stores the REPLY. (Passes on ae00a0f: it was all one transaction.)"""
    item = _invite(env, organizer=(BOB, "Bob"))
    with lock_probe() as probe:
        assert await _answer(env, via, item, PLAIN) == "ok"
    assert len(probe.transactions) == 1, [t.site for t in probe.transactions]


@pytest.mark.parametrize("via", ["eas", "ews"])
async def test_no_connection_is_held_while_a_reply_is_composed(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    """The read session is closed before the work starts and the write transaction is not yet open:
    while the REPLY is composed, neither engine has a connection checked out, and it is composed
    once. (Fails on ae00a0f: the write engine had one.)"""
    write, read = _engines(env)
    original = meetings.build_meeting_email
    seen: list[tuple[int, int]] = []

    def look(**kwargs: Any) -> bytes:
        seen.append((_checked_out(write), _checked_out(read)))
        return original(**kwargs)

    monkeypatch.setattr(meetings, "build_meeting_email", look)
    item = _invite(env)
    assert await _answer(env, via, item, PLAIN) == "ok"
    assert seen == [(0, 0)], "(write engine, read engine), once"


async def test_the_compute_step_of_an_eas_answer_needs_no_database(env: sc.Env) -> None:
    """The facts are plain data: with the read-only session closed, the text is made plain and the
    REPLY composed and read with no session and no connection to be had. (Fails on ae00a0f: no
    such steps.)"""
    from pyexchangeserver.eas.commands import meetingresponse
    from pyexchangeserver.eas.commands.base import ReadContext
    from pyexchangeserver.eas.query import EasQuery
    from pyexchangeserver.eas.transport import find_device
    from pyexchangeserver.store import user_by_address
    from sending.test_ews_senditem import no_database

    request = _invite(env, organizer=(BOB, "Bob"))
    tree = _eas_request(env, [{"response": 1, "item": request, "comment": (HTML, 2)}])
    query = EasQuery("MeetingResponse", "phone-1", "TestClient", protocol_version="16.1")
    with env.read_factory() as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        device = find_device(session, user, query)
        assert device is None, "the device has never been seen: its row is made by the write phase"
        facts = meetingresponse._read_step(ReadContext(session, user, device, query, tree))
    assert facts is not None and [r.index for r in facts.replies] == [0]
    with ExitStack() as held, no_database():
        prepared = meetingresponse._compute_step(facts, held)
    reply = prepared.replies[0]
    assert reply.comment == "Be there soon & the map (https://x.example/m)"
    assert reply.reading is not None, "a local organizer: the message is read for its copy"
    assert reply.facts.organizer.email == BOB and reply.facts.partstat == "ACCEPTED"
    assert _comment_line(reply.email).startswith("COMMENT:Be there soon")


async def test_the_compute_step_of_an_ews_answer_needs_no_database(env: sc.Env) -> None:
    """The same for CreateItem: the REPLYs of its meeting responses are prepared with no session.
    (Fails on ae00a0f: no such facts.)"""
    from pyexchangeserver.ews.access import build_access_context
    from pyexchangeserver.ews.operations import createitem
    from pyexchangeserver.ews.operations.base import EwsReadContext
    from pyexchangeserver.ews.soap import RequestHeader, parse_envelope
    from pyexchangeserver.store import user_by_address
    from sending.test_ews_senditem import no_database

    request = _invite(env)
    xml = _create(
        "SendAndSaveCopy",
        _ews_answer("DeclineItem", _ews_id(request), comment=(PLAIN, "Text")),
    )
    header, tree = parse_envelope(build_request_envelope(xml).encode("utf-8"))
    assert isinstance(header, RequestHeader)
    with env.read_factory() as session:
        alice = user_by_address(session, ALICE)
        assert alice is not None
        mailbox = sc.mailbox_of(session, ALICE)
        access = build_access_context(session, alice, mailbox, header)
        facts = createitem._read_step(EwsReadContext(session, alice, access, tree, header, None))
        assert facts is not None and [r.position for r in facts.meeting_replies] == [0]
    with ExitStack() as held:
        facts = createitem._load_step(facts, env.read_factory, held)
        with no_database():
            prepared = createitem._compute(facts, held)
    reply = prepared.replies[0]
    assert reply.comment == PLAIN.strip() and reply.facts.partstat == "DECLINED"
    assert reply.reading is not None, "a copy is filed in Sent Items: the message is read for it"
    assert prepared.items == {} and prepared.responses == {}


@pytest.mark.parametrize("via", ["eas", "ews"])
async def test_other_writers_are_not_held_up_by_a_slow_reply(env: sc.Env, via: str) -> None:
    """The first large parse of the REPLY (the reading of the copy the organizer's mailbox stores)
    sleeps 4 s. While it does, a direct write from another thread and a second client's request go
    through at once (inside 2 s: the box the suite runs on may be loaded, and the others only have
    to be clear of a sleep that long). Before the item the sleep was inside the lock. (Fails on
    ae00a0f: they waited for the lock the parse held.)"""
    from pyexchangeserver.ews.client import EwsClient

    item = _invite(env, organizer=(BOB, "Bob"))

    async def second_clients_request() -> str:
        assert env.client is not None
        other = EwsClient(env.client, username=BOB, password=sc.PASSWORD)
        await other.get_folder("inbox")
        return "answered"

    with slow_first_large_parse(4.0) as slow:
        answering = asyncio.create_task(_answer(env, via, item, _long(BIG)))
        await _until(lambda: slow.fired, "the large parse to start")
        began = time.monotonic()
        outcomes = await asyncio.gather(
            second_clients_request(),
            asyncio.to_thread(_direct_write, env),
            return_exceptions=True,
        )
        waited = time.monotonic() - began
        still_composing = not answering.done()
        outcome = await answering
    failed = [o for o in outcomes if isinstance(o, BaseException)]
    assert not failed, f"after {waited:.1f} s: {failed!r}"
    assert still_composing, "the others finished while the REPLY was still being composed"
    assert waited < 2.0, f"another writer waited {waited:.1f} s"
    assert outcome == "ok"


# --------------------------------------------------------------------------- #
# 2. The re-checks inside the commit
# --------------------------------------------------------------------------- #


def _set_property(env: sc.Env, item: Item, key: str, value: str) -> None:
    with session_scope(env.factory) as session:
        row = session.scalar(
            select(ItemProperty).where(
                ItemProperty.item_id == item.id, ItemProperty.prop_key == key
            )
        )
        assert row is not None
        row.value_text = value


def _rename(env: sc.Env, address: str, name: str) -> None:
    with session_scope(env.factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        user.display_name = name


@pytest.mark.parametrize("via", ["eas", "ews"])
async def test_a_meeting_changed_between_the_phases_is_answered_as_it_is_now(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, via: str
) -> None:
    """The REPLY was prepared for a meeting in Room 1. Before the write phase the invitation says
    Room 2. The facts are read again where the REPLY is stored and are not those it was made of: it
    is composed again, inside the transaction, from the meeting as it is (EAS, which files nothing:
    after it, from the facts the transaction recorded), and the journal says that the
    work was done again, and why (the names of the facts, never their values). (Fails on ae00a0f:
    nothing was prepared in advance, and the hook never ran.)"""
    caplog.set_level(logging.INFO, logger=meetings.logger.name)
    item = _invite(env, location="Room 1")
    with after_the_first_preparation(
        monkeypatch, via, lambda: _set_property(env, item, "eas:Calendar:Location", "Room 2")
    ) as calls:
        assert await _answer(env, via, item, PLAIN) == "ok"
    assert calls == [1], "the REPLY was prepared first"
    (row,) = _replies(env)
    ical = _text_of(bytes(row.mime_blob), "text/calendar")
    assert "LOCATION:Room 2" in ical and "Room 1" not in ical
    assert "Room 2" in _text_of(bytes(row.mime_blob))
    (line,) = _says(caplog, _again(via))
    assert "location" in line and "Room" not in line and CAROL not in line


@pytest.mark.parametrize("via", ["eas", "ews"])
async def test_a_reply_that_changed_nothing_between_the_phases_is_not_composed_again(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, via: str
) -> None:
    """With nothing changed in between, the REPLY stored is the one that was prepared: it is
    composed once, before the transaction, and the journal says nothing of doing it again. (Fails
    on ae00a0f: it was composed inside the transaction.)"""
    caplog.set_level(logging.INFO, logger=meetings.logger.name)
    item = _invite(env)
    with lock_probe() as probe, composing(monkeypatch, probe) as seen:
        assert await _answer(env, via, item, PLAIN) == "ok"
    assert seen == [("Accepted: Design review", False)]
    assert _says(caplog, AGAIN) == [] and _says(caplog, AGAIN_AFTER) == []


@pytest.mark.parametrize("via", ["eas", "ews"])
async def test_a_responders_name_changed_between_the_phases_is_the_name_the_reply_is_from(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, via: str
) -> None:
    """The REPLY was prepared from Alice. Before the write phase her display name changes: the
    REPLY is composed again from the name she has now. (Fails on ae00a0f: nothing was prepared.)"""
    caplog.set_level(logging.INFO, logger=meetings.logger.name)
    item = _invite(env)
    with after_the_first_preparation(
        monkeypatch, via, lambda: _rename(env, ALICE, "Alice Smith")
    ) as calls:
        assert await _answer(env, via, item, PLAIN) == "ok"
    assert calls == [1]
    (row,) = _replies(env)
    sender = message_from_bytes(bytes(row.mime_blob))["From"]
    assert sender is not None and "Alice Smith" in sender
    (line,) = _says(caplog, _again(via))
    assert "responder" in line and "Alice" not in line


@pytest.mark.parametrize("via", ["eas", "ews"])
async def test_an_organizer_who_became_local_between_the_phases_is_delivered_to(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    """The REPLY was prepared for an organizer on another server (so nothing was read for a copy of
    it). Before the write phase the organizer is given a mailbox here: the REPLY is delivered to its
    Inbox, read there, and nothing is queued for the relay. (Fails on ae00a0f: nothing was
    prepared, and the hook never ran.)"""

    def carol_gets_a_mailbox() -> None:
        with session_scope(env.factory) as session:
            create_user(session, CAROL, sc.PASSWORD, display_name="Carol")

    item = _invite(env)
    with after_the_first_preparation(monkeypatch, via, carol_gets_a_mailbox) as calls:
        assert await _answer(env, via, item, PLAIN, disposition="SendOnly") == "ok"
    assert calls == [1] and _replies(env) == []
    (mime,) = _in_folder(env, SpecialFolder.INBOX, CAROL)
    assert "COMMENT:Running ten minutes late" in _comment_line(mime)


@pytest.mark.parametrize(("via", "gone"), [("eas", "Status 2"), ("ews", "ErrorItemNotFound")])
async def test_an_invitation_deleted_between_the_phases_is_answered_as_one_that_was_never_there(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, via: str, gone: str
) -> None:
    """The REPLY was prepared. Before the write phase another request deletes the invitation. The
    write phase looks it up again: Status 2 for the phone, ErrorItemNotFound for the Mac, as for an
    invitation that was never there, and nothing is sent, filed or recorded. (Fails on ae00a0f:
    nothing was prepared, and the hook never ran.)"""

    def delete_it() -> None:
        with session_scope(env.factory) as session:
            doomed = session.get(Item, item.id)
            assert doomed is not None
            delete_item(session, doomed)

    item = _invite(env)
    with after_the_first_preparation(monkeypatch, via, delete_it) as calls:
        outcome = await _answer(env, via, item, PLAIN)
    assert calls == [1] and outcome == gone
    assert _replies(env) == [] and _in_folder(env, SpecialFolder.SENT) == []


@pytest.mark.parametrize("via", ["eas", "ews"])
async def test_a_read_that_cannot_be_made_leaves_the_answer_to_the_transaction(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    """The read step is a guess about what the transaction will ask for: when reading the facts of
    a REPLY fails, nothing is prepared and the answer is given as it always was, never turned into
    an error: the REPLY is made where the answer decides it, in the transaction when a copy of it
    is filed there (EWS SendAndSaveCopy) and after the commit from the facts the
    transaction recorded when none is (EAS). (Fails on ae00a0f: no such step.)"""
    if via == "eas":
        from pyexchangeserver.eas.commands import meetingresponse as front
    else:
        from pyexchangeserver.ews.operations import createitem as front

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the facts cannot be read (a test)")

    monkeypatch.setattr(front, "reply_facts", fail)
    item = _invite(env)
    with lock_probe() as probe, composing(monkeypatch, probe) as seen:
        assert await _answer(env, via, item, PLAIN) == "ok"
    assert seen == [("Accepted: Design review", via == "ews")], "composed once, where it is decided"
    assert len(_replies(env)) == 1


async def test_a_reply_that_nothing_is_done_with_is_not_composed(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SendOnly answer to an organizer who asked for no responses: the REPLY is not mailed and
    nowhere filed, so it is not composed (it was, and thrown away, inside the transaction), nor
    prepared before it. (Fails on ae00a0f: it was composed.)"""
    item = _invite(env, response_requested=False)
    with composing(monkeypatch) as seen:
        outcome = await _answer(env, "ews", item, _long(10_000), disposition="SendOnly")
    assert outcome == "ok" and seen == []
    assert _replies(env) == [] and _in_folder(env, SpecialFolder.SENT) == []


@pytest.mark.parametrize(
    "case", ["eas, no response requested", "ews, no response requested", "ews, refused"]
)
async def test_a_comment_that_nothing_will_read_is_not_made_plain(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The words of an answer are made plain (an HTML text of megabytes: seconds) only when the
    REPLY that carries them is used: not when the organizer asked for no responses and the REPLY is
    neither mailed nor filed, and not when the answer is refused (it names a note). They were,
    first thing, inside the transaction. (Fails on ae00a0f.)"""
    from pyexchangeserver.eas.commands import meetingresponse
    from pyexchangeserver.ews.operations import createitem

    converted: list[int] = []
    if case.startswith("eas"):
        original_plain = meetingresponse.plain_text

        def plain(body: str, kind: int | None) -> str:
            converted.append(len(body))
            return original_plain(body, kind)

        monkeypatch.setattr(meetingresponse, "plain_text", plain)
        item = _invite(env, response_requested=False)
        assert await _answer(env, "eas", item, HTML, html=True) == "ok"
    else:
        original_html = createitem.html_to_text

        def html(text: str, **kwargs: Any) -> str:
            converted.append(len(text))
            return original_html(text, **kwargs)

        monkeypatch.setattr(createitem, "html_to_text", html)
        if case == "ews, refused":
            note = sc.store(env, sc.SOURCES_219["a plain note"](), SpecialFolder.INBOX)
            refused = await _answer(env, "ews", note, HTML, html=True)
            assert refused == "ErrorInvalidReferenceItem"
        else:
            item = _invite(env, response_requested=False)
            assert await _answer(env, "ews", item, HTML, html=True, disposition="SendOnly") == "ok"
    assert converted == [], "the text was made plain for nothing"
    assert _replies(env) == []


async def test_a_response_no_longer_requested_between_the_phases_mails_no_reply(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The REPLY was prepared. Before the write phase the invitation says its organizer wants no
    responses: the answer is given and nothing is mailed (the phone's REPLY is the server's to send
    only when the organizer wants it). (Fails on ae00a0f: nothing was prepared.)"""
    item = _invite(env)
    with after_the_first_preparation(
        monkeypatch, "eas", lambda: _set_property(env, item, "eas:Calendar:ResponseRequested", "0")
    ) as calls:
        assert await _answer(env, "eas", item, PLAIN) == "ok"
    assert calls == [1] and _replies(env) == []


async def test_a_prepared_reply_is_stored_when_it_is_the_message_the_answer_makes(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The contract of :func:`meetings.enqueue_reply`: given the REPLY composed in advance, it is
    stored as it is when the facts read now and the comment are those it was made of. (Fails on
    ae00a0f: no such REPLY.)"""
    caplog.set_level(logging.INFO, logger=meetings.logger.name)
    item = _invite(env)
    spent: list[int] = []
    original = meetings.compose_reply
    monkeypatch.setattr(
        meetings,
        "compose_reply",
        lambda *args, **kwargs: spent.append(1) or original(*args, **kwargs),
    )
    with session_scope(env.factory) as session:
        mailbox = sc.mailbox_of(session)
        request = session.get(Item, item.id)
        assert request is not None
        facts = meetings.reply_facts(mailbox, request, "ACCEPTED")
        assert facts is not None
        prepared = meetings.prepare_reply(facts, "On my way", read=False)
        spent.clear()
        meetings.enqueue_reply(
            session, mailbox, request, "ACCEPTED", comment="On my way", prepared=prepared
        )
    (row,) = _replies(env)
    assert bytes(row.mime_blob) == prepared.email and spent == []
    assert _says(caplog, AGAIN) == []


@pytest.mark.parametrize("what", ["the comment", "the partstat", "the responder"])
async def test_a_prepared_reply_made_of_something_else_is_not_stored(
    env: sc.Env, caplog: pytest.LogCaptureFixture, what: str
) -> None:
    """Whatever differs -- the comment, the answer, who answers -- the REPLY is composed from what
    is true now, and the prepared one is let go. (Fails on ae00a0f: no such REPLY.)"""
    caplog.set_level(logging.INFO, logger=meetings.logger.name)
    item = _invite(env)
    with session_scope(env.factory) as session:
        mailbox = sc.mailbox_of(session)
        request = session.get(Item, item.id)
        assert request is not None
        facts = meetings.reply_facts(mailbox, request, "ACCEPTED")
        assert facts is not None
        prepared = meetings.prepare_reply(facts, "On my way", read=False)
        partstat, comment = "ACCEPTED", "On my way"
        if what == "the comment":
            comment = "Not coming"
        elif what == "the partstat":
            partstat = "DECLINED"
        else:
            mailbox.owner.display_name = "Someone Else"
        meetings.enqueue_reply(
            session, mailbox, request, partstat, comment=comment, prepared=prepared
        )
    (row,) = _replies(env)
    mime = bytes(row.mime_blob)
    assert mime != prepared.email
    assert comment in _text_of(mime)
    assert len(_says(caplog, AGAIN)) == 1


# --------------------------------------------------------------------------- #
# 3. Every answer and its order; the slot, waited for outside any transaction
# --------------------------------------------------------------------------- #


async def test_the_results_of_an_eas_command_come_in_the_order_of_its_requests(
    env: sc.Env,
) -> None:
    """Five Requests: an answer with a comment, one that names nothing, one with no comment, a
    malformed id, one with a comment. The Results are those of the code before, in the order of the
    Requests, and the REPLYs are queued in that order too (the one with no comment is composed in
    the transaction, the others before it). (Passes on ae00a0f: it was all in order.)"""
    first = _invite(env, uid="m25-a", summary="First")
    second = _invite(env, uid="m25-b", summary="Second")
    third = _invite(env, uid="m25-c", summary="Third")

    class Missing:
        mid = 999_999

    results = await _eas(
        env,
        [
            {"response": 1, "item": first, "comment": (PLAIN, 1)},
            {"response": 1, "item": Missing(), "comment": (PLAIN, 1)},
            {"response": 2, "item": second},
            {"response": 4, "item": third, "comment": (PLAIN, 1)},
            {"response": 3, "item": third, "comment": (HTML, 2)},
        ],
    )
    assert [r["Status"] for r in results] == ["1", "2", "1", "2", "1"]
    subjects = [message_from_bytes(bytes(row.mime_blob))["Subject"] for row in _replies(env)]
    assert subjects == ["Accepted: First", "Tentative: Second", "Declined: Third"]


async def test_the_answers_of_a_request_that_mixes_messages_responses_and_meetings_come_in_order(
    env: sc.Env,
) -> None:
    """A CreateItem of an answer with a comment, a new message, a reply, an answer that names
    nothing and another answer with a comment: the response messages come in the order of the
    request, each REPLY is stored for its own answer, and the message and the reply are sent.
    (Passes on ae00a0f: it was all in order.)"""
    first = _invite(env, uid="m25-a", summary="First")
    second = _invite(env, uid="m25-b", summary="Second", organizer=(BOB, "Bob"))
    note = sc.store(env, sc.SOURCES_219["a plain note"](), SpecialFolder.INBOX)
    new_message = base64.b64encode(sc.note()).decode("ascii")
    reply = (
        '<t:ReplyToItem><t:NewBodyContent BodyType="Text">thanks</t:NewBodyContent>'
        f'<t:ReferenceItemId Id="{_ews_id(note)}"/></t:ReplyToItem>'
    )
    xml = _create(
        "SendAndSaveCopy",
        _ews_answer("AcceptItem", _ews_id(first), comment=(PLAIN, "Text")),
        f"<t:Message><t:MimeContent>{new_message}</t:MimeContent></t:Message>",
        reply,
        _ews_answer("TentativelyAcceptItem", "not-an-id", comment=(PLAIN, "Text")),
        _ews_answer("DeclineItem", _ews_id(second), comment=(HTML, "HTML")),
    )
    codes = await _ews(env, xml)
    assert codes == ["NoError", "NoError", "NoError", "ErrorInvalidIdMalformed", "NoError"]
    subjects = [message_from_bytes(bytes(row.mime_blob))["Subject"] for row in _replies(env)]
    assert "Accepted: First" in subjects and "RE: Hello" in subjects
    (to_bob,) = _in_folder(env, SpecialFolder.INBOX, BOB)[-1:]
    assert message_from_bytes(to_bob)["Subject"] == "Declined: Second"


async def test_more_than_a_hundred_requests_are_refused_and_nothing_is_prepared(
    env: sc.Env,
) -> None:
    """[MS-ASCMD] 3.1.5.10: over 100 Requests are all refused with Status 103; their texts are not
    converted, composed or queued. (Passes on ae00a0f.)"""
    item = _invite(env)
    results = await _eas(
        env, [{"response": 1, "item": item, "comment": (PLAIN, 1)} for _ in range(101)]
    )
    assert [r["Status"] for r in results] == ["103"] * 101
    assert _replies(env) == []


async def test_a_command_below_16_0_prepares_nothing_and_mails_nothing(env: sc.Env) -> None:
    """Before 16.0 the phone sends the REPLY itself (the server would answer twice): the handler,
    called as a test calls it with a request of 14.1, answers the invitation and mails nothing, and
    the read step finds nothing to prepare. (Fails on ae00a0f only at its last line: the handler
    answers the same there, the read step is new.)"""
    from pyexchangeserver.eas.commands.base import EasContext
    from pyexchangeserver.eas.commands.meetingresponse import handle_meeting_response
    from pyexchangeserver.eas.query import EasQuery
    from pyexchangeserver.eas.transport import get_or_create_device

    item = _invite(env)
    tree = _eas_request(env, [{"response": 1, "item": item, "comment": (PLAIN, 1)}])
    with session_scope(env.factory) as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        query = EasQuery("MeetingResponse", "phone-1", "TestClient", protocol_version="14.1")
        ctx = EasContext(session, user, get_or_create_device(session, user, query), query, tree)
        answer = handle_meeting_response(ctx)
    assert answer is not None
    assert answer.find("Result") is not None
    assert _replies(env) == []
    from pyexchangeserver.eas.commands import meetingresponse
    from pyexchangeserver.eas.commands.base import ReadContext

    with env.read_factory() as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        assert meetingresponse._read_step(ReadContext(session, user, None, query, tree)) is None


async def test_an_eas_handler_called_without_a_preparation_does_all_three_phases_itself(
    env: sc.Env,
) -> None:
    """The handler called as a test calls it (no transport, so nothing was prepared): the REPLY is
    composed in the caller's transaction with the same answer and the same rows. One code path.
    (Passes on ae00a0f: it was always so.)"""
    from pyexchangeserver.eas.commands.base import EasContext
    from pyexchangeserver.eas.commands.meetingresponse import handle_meeting_response
    from pyexchangeserver.eas.query import EasQuery
    from pyexchangeserver.eas.transport import get_or_create_device

    item = _invite(env)
    tree = _eas_request(env, [{"response": 1, "item": item, "comment": (PLAIN, 1)}])
    with lock_probe() as probe, session_scope(env.factory) as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        query = EasQuery("MeetingResponse", "phone-1", "TestClient", protocol_version="16.1")
        ctx = EasContext(session, user, get_or_create_device(session, user, query), query, tree)
        assert ctx.prepared is None
        answer = handle_meeting_response(ctx)
    assert answer is not None and len(probe.transactions) == 1
    (row,) = _replies(env)
    assert "COMMENT:Running ten minutes late" in _comment_line(bytes(row.mime_blob))


async def test_the_budget_of_replies_prepared_together_leaves_the_rest_to_the_transaction(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command may hold a hundred Requests with a text each, and every prepared REPLY stands in
    memory until the commit: the first is always prepared, a later one only while their texts stay
    within ``PREPARED_TOGETHER_BYTES``. With a budget of a thousand bytes, two Requests with
    comments of 700 characters: the first is composed before the transaction, the second is left to
    it -- which, an answer that files no copy, records it and has it composed after the commit
    (inside the transaction before it) -- and both REPLYs are as they were. (Fails on
    ae00a0f: no such budget.)"""
    from pyexchangeserver.eas.commands import meetingresponse

    monkeypatch.setattr(meetingresponse, "PREPARED_TOGETHER_BYTES", 1000)
    first = _invite(env, uid="m25-a", summary="First")
    second = _invite(env, uid="m25-b", summary="Second")
    with lock_probe() as probe, composing(monkeypatch, probe) as seen:
        results = await _eas(
            env,
            [
                {"response": 1, "item": first, "comment": ("a" * 700, 1)},
                {"response": 2, "item": second, "comment": ("b" * 700, 1)},
            ],
        )
    assert [r["Status"] for r in results] == ["1", "1"]
    assert seen == [("Accepted: First", False), ("Tentative: Second", False)]
    assert len(_replies(env)) == 2


async def test_the_budget_of_an_ews_request_leaves_the_rest_to_the_transaction(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same for CreateItem: the first answer's REPLY is prepared, the second's is left to the
    transaction, which (SendOnly files no copy) records it and has it composed after the commit,
    where it was composed in the transaction before. (Fails on ae00a0f: no such
    budget.)"""
    from pyexchangeserver.ews.operations import createitem

    monkeypatch.setattr(createitem, "PREPARED_TOGETHER_BYTES", 1000)
    first = _invite(env, uid="m25-a", summary="First")
    second = _invite(env, uid="m25-b", summary="Second")
    xml = _create(
        "SendOnly",
        _ews_answer("AcceptItem", _ews_id(first), comment=("a" * 700, "Text")),
        _ews_answer("TentativelyAcceptItem", _ews_id(second), comment=("b" * 700, "Text")),
    )
    with lock_probe() as probe, composing(monkeypatch, probe) as seen:
        codes = await _ews(env, xml)
    assert codes == ["NoError", "NoError"]
    assert seen == [("Accepted: First", False), ("Tentative: Second", False)]


def _slots(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, count: int) -> None:
    """Large messages from 30 KB, ``count`` slots, and the keeper's lines in the log."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", count)
    caplog.set_level(logging.INFO, logger=submission.logger.name)


def _waiting(caplog: pytest.LogCaptureFixture) -> bool:
    return any("waits for a large-send slot" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("via", ["eas", "ews"])
async def test_a_large_reply_waits_for_its_slot_outside_any_write_transaction(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, via: str
) -> None:
    """The slot is taken before the transaction opens, sized from the text of the answer. While a
    large REPLY waits for one, a second client's request and a direct write go through: it holds no
    write lock while it waits (inside the transaction it went ahead WITHOUT a slot: nothing may
    wait there). (Fails on ae00a0f: it composed inside the transaction and never waited.)"""
    from pyexchangeserver.ews.client import EwsClient

    _slots(monkeypatch, caplog, 1)
    item = _invite(env)
    held = submission.large_message_slot(31_000)  # the one slot, held by someone else
    held.__enter__()
    try:
        waiting = asyncio.create_task(_answer(env, via, item, _long(40_000)))
        await _until(lambda: _waiting(caplog), "the large REPLY to wait for the slot")
        assert env.client is not None
        other = EwsClient(env.client, username=BOB, password=sc.PASSWORD)
        # (a write that could not get the write lock within the 5 s busy timeout raises here)
        await asyncio.gather(other.get_folder("inbox"), asyncio.to_thread(_direct_write, env))
        assert not waiting.done()
    finally:
        held.__exit__(None, None, None)
    assert await waiting == "ok"
    assert not _says(caplog, "found no free large-send slot"), "it waited: it did not go without"
    line = _says(caplog, "waits for a large-send slot")[0]
    assert not any(a in line for a in (ALICE, CAROL, "Design review")), "size only"


@pytest.mark.parametrize("via", ["eas", "ews"])
async def test_a_large_reply_holds_its_slot_through_the_commit(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, via: str
) -> None:
    """With one slot, an answer that is in its commit still holds it: the next large REPLY waits for
    it, and gets in when the commit is over. (Fails on ae00a0f: it held none.)"""
    from pyexchangeserver import meetinganswers

    _slots(monkeypatch, caplog, 1)
    committing, resume = threading.Event(), threading.Event()
    original = meetinganswers.enqueue_reply

    def when_told(*args: Any, **kwargs: Any) -> Any:
        committing.set()
        assert resume.wait(30), "the test never let the commit go"
        return original(*args, **kwargs)

    monkeypatch.setattr(meetinganswers, "enqueue_reply", when_told)
    composed: list[str] = []
    original_build = meetings.build_meeting_email

    def note(**kwargs: Any) -> bytes:
        composed.append(kwargs["subject"])
        return original_build(**kwargs)

    monkeypatch.setattr(meetings, "build_meeting_email", note)
    first_item = _invite(env, uid="m25-a", summary="First")
    second_item = _invite(env, uid="m25-b", summary="Second", to=BOB)
    first = asyncio.create_task(_answer(env, via, first_item, _long(40_000)))
    await _until(committing.is_set, "the first answer to be in its commit")
    second = asyncio.create_task(_answer(env, via, second_item, _long(40_000), user=BOB))
    try:
        await _until(lambda: _waiting(caplog), "the second answer to wait for the slot")
        assert composed == ["Accepted: First"], (
            "the second began its work beside the first's commit"
        )
    finally:
        resume.set()
    assert await first == "ok" and await second == "ok"
    assert sorted(composed) == ["Accepted: First", "Accepted: Second"]


@pytest.mark.parametrize("via", ["eas", "ews"])
async def test_an_answer_that_fails_in_its_commit_gives_its_slot_back(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, via: str
) -> None:
    """The slot is let go when the request ends, whatever way it ends: with one slot, the answer
    after a failed one is not left waiting for it. (Passes on ae00a0f, which took no slot for the
    answer to leave behind: it pins that the slot taken now is given back.)"""
    from pyexchangeserver import meetinganswers

    _slots(monkeypatch, caplog, 1)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 5.0)
    original = meetinganswers.enqueue_reply
    calls: list[int] = []

    def fail_the_first(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the commit failed (a test)")
        return original(*args, **kwargs)

    monkeypatch.setattr(meetinganswers, "enqueue_reply", fail_the_first)
    item = _invite(env)
    # (the server answers 500; the EAS client raises for it, the EWS helper asserts a 200)
    with pytest.raises((EasClientError, AssertionError)):
        await _answer(env, via, item, _long(40_000))
    assert _replies(env) == []
    again = _invite(env, uid="m25-again", summary="Again")
    assert await _answer(env, via, again, _long(40_000)) == "ok"
    # (the keeper says so when a send has to wait for a slot: by the log and not by the clock, which
    # a loaded box makes late whatever the send does)
    assert not _waiting(caplog), "it waited for a slot that was not given back"
    assert len(_replies(env)) == 1


# --------------------------------------------------------------------------- #
# 4. What a client and an organizer see: the digests
# --------------------------------------------------------------------------- #
#
# Each shape is run in a fresh world over HTTP, and what it stored and sent is boiled down to a dump
# that does not depend on the clock, the ids or the order the rows were made in
# (``one_reading_scenarios.dump_world``) and digested. The digests are those of ae00a0f.
#
# ``PYX_GOLDEN_DIR=<dir>`` records instead of asserting: each scenario's dump is written to
# ``<dir>/<path>--<shape>.json`` and its digest appended to ``<dir>/golden.txt``. Run on a ``git
# archive`` of ae00a0f with this file copied into its ``tests/`` and
# ``PYTHONPATH=<archive>/src:<archive>/tests`` it is how ``GOLDEN_MEETING`` was made; run on any
# version, it gives the dumps to compare when a digest differs.

GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")

Runner = Callable[[sc.Env], Awaitable[list[str]]]

PLAIN = "Running ten minutes late; start without me, please.\nCafé ☃ — thanks! (see c:\\notes)\n"
#: A comment whose line ends are CRLF, CR and LF, as three different clients write them.
MIXED_ENDS = "one\r\ntwo\rthree\nfour"
HTML = (
    "<html><head><style>p{color:red}</style></head><body><p>Be there <b>soon</b> &amp; "
    "<a href='https://x.example/m'>the map</a></p><script>alert(1)</script></body></html>"
)


def _statuses(results: list[dict[str, str]]) -> str:
    return ",".join(f"{r.get('Status')}/{r.get('CalendarId', '-')}" for r in results)


async def _eas_accept_with_a_plain_comment_to_a_remote_organizer(env: sc.Env) -> list[str]:
    request = _invite(env)
    return [_statuses(await _eas(env, [{"response": 1, "item": request, "comment": (PLAIN, 1)}]))]


async def _eas_tentative_with_an_html_comment_to_a_remote_organizer(env: sc.Env) -> list[str]:
    request = _invite(env)
    return [_statuses(await _eas(env, [{"response": 2, "item": request, "comment": (HTML, 2)}]))]


async def _eas_decline_with_a_comment_to_a_local_organizer(env: sc.Env) -> list[str]:
    request = _invite(env, organizer=(BOB, "Bob"))
    return [_statuses(await _eas(env, [{"response": 3, "item": request, "comment": (PLAIN, 1)}]))]


async def _eas_accept_with_no_comment(env: sc.Env) -> list[str]:
    request = _invite(env)
    return [_statuses(await _eas(env, [{"response": 1, "item": request, "send_response": True}]))]


async def _eas_accept_with_a_comment_when_no_response_was_requested(env: sc.Env) -> list[str]:
    request = _invite(env, response_requested=False)
    return [_statuses(await _eas(env, [{"response": 1, "item": request, "comment": (PLAIN, 1)}]))]


async def _eas_accept_with_a_long_comment(env: sc.Env) -> list[str]:
    request = _invite(env)
    long = ("Line of a long note, with an accent: é.\n" * 6000) + "\n\n\nthe end   "
    return [_statuses(await _eas(env, [{"response": 1, "item": request, "comment": (long, 1)}]))]


async def _eas_a_blank_comment(env: sc.Env) -> list[str]:
    request = _invite(env)
    return [_statuses(await _eas(env, [{"response": 1, "item": request, "comment": ("  \n ", 1)}]))]


async def _eas_a_comment_of_an_unknown_body_type(env: sc.Env) -> list[str]:
    request = _invite(env)
    return [_statuses(await _eas(env, [{"response": 1, "item": request, "comment": ("rtf", 3)}]))]


async def _eas_a_comment_with_every_line_end(env: sc.Env) -> list[str]:
    request = _invite(env)
    answers = [{"response": 1, "item": request, "comment": (MIXED_ENDS, 1)}]
    return [_statuses(await _eas(env, answers))]


async def _eas_a_request_answered_again_after_it_was_retired(env: sc.Env) -> list[str]:
    request = _invite(env)
    first = await _eas(env, [{"response": 1, "item": request, "comment": (PLAIN, 1)}])
    second = await _eas(env, [{"response": 3, "item": request, "comment": (HTML, 2)}])
    return [_statuses(first), _statuses(second)]


async def _eas_one_request_answered_twice_in_one_command(env: sc.Env) -> list[str]:
    request = _invite(env, organizer=(BOB, "Bob"))
    answers = [
        {"response": 2, "item": request, "comment": (PLAIN, 1)},
        {"response": 1, "item": request, "comment": (HTML, 2)},
    ]
    return [_statuses(await _eas(env, answers))]


async def _eas_two_requests_with_comments(env: sc.Env) -> list[str]:
    first = _invite(env, uid="m25-a", summary="First")
    second = _invite(env, uid="m25-b", summary="Second", organizer=(BOB, "Bob"))
    results = await _eas(
        env,
        [
            {"response": 1, "item": first, "comment": (PLAIN, 1)},
            {"response": 2, "item": second, "comment": (HTML, 2)},
        ],
    )
    return [_statuses(results)]


async def _eas_one_request_with_a_comment_that_names_nothing_and_one_that_does(
    env: sc.Env,
) -> list[str]:
    request = _invite(env)

    class Missing:
        mid = 999_999

    results = await _eas(
        env,
        [
            {"response": 1, "item": Missing(), "comment": (PLAIN, 1)},
            {"response": 3, "item": request, "comment": (PLAIN, 1)},
        ],
    )
    return [_statuses(results)]


async def _eas_one_occurrence_with_a_comment(env: sc.Env) -> list[str]:
    _invite(env, uid="m25-w", rrule="FREQ=WEEKLY;BYDAY=MO")
    _request, series = _ids(env, "m25-w")
    assert series is not None
    results = await _eas(
        env,
        [
            {
                "response": 3,
                "item": series,
                "folder": "Calendar",
                "instance_id": THIRD,
                "comment": (PLAIN, 1),
            }
        ],
    )
    return [_statuses(results)]


async def _eas_the_series_then_one_occurrence_with_comments(env: sc.Env) -> list[str]:
    request = _invite(env, uid="m25-w", rrule="FREQ=WEEKLY;BYDAY=MO", organizer=(BOB, "Bob"))
    first = await _eas(env, [{"response": 2, "item": request, "comment": (HTML, 2)}])
    _request, series = _ids(env, "m25-w")
    assert series is not None
    second = await _eas(
        env,
        [
            {
                "response": 1,
                "item": series,
                "folder": "Calendar",
                "instance_id": THIRD,
                "comment": (PLAIN, 1),
            }
        ],
    )
    return [_statuses(first), _statuses(second)]


async def _eas_an_occurrence_of_a_meeting_that_does_not_repeat(env: sc.Env) -> list[str]:
    _invite(env, uid="m25-one")
    _request, copy = _ids(env, "m25-one")
    assert copy is not None
    results = await _eas(
        env,
        [
            {
                "response": 1,
                "item": copy,
                "folder": "Calendar",
                "instance_id": THIRD,
                "comment": (PLAIN, 1),
            }
        ],
    )
    return [_statuses(results)]


async def _eas_answered_from_the_alias(env: sc.Env) -> list[str]:
    request = _invite(env, to=sc.ALICE_ALIAS)
    return [_statuses(await _eas(env, [{"response": 1, "item": request, "comment": (PLAIN, 1)}]))]


def _ews_item(request: Item) -> str:
    return _ews_id(request)


async def _ews_accept_with_a_plain_comment_and_a_copy(env: sc.Env) -> list[str]:
    request = _invite(env)
    xml = _create(
        "SendAndSaveCopy", _ews_answer("AcceptItem", _ews_item(request), comment=(PLAIN, "Text"))
    )
    return [",".join(await _ews(env, xml))]


async def _ews_tentative_with_an_html_comment_sent_only(env: sc.Env) -> list[str]:
    request = _invite(env)
    xml = _create(
        "SendOnly",
        _ews_answer("TentativelyAcceptItem", _ews_item(request), comment=(HTML, "HTML")),
    )
    return [",".join(await _ews(env, xml))]


async def _ews_decline_saved_as_a_draft(env: sc.Env) -> list[str]:
    request = _invite(env)
    xml = _create(
        "SaveOnly", _ews_answer("DeclineItem", _ews_item(request), comment=(PLAIN, "Text"))
    )
    return [",".join(await _ews(env, xml))]


async def _ews_accept_with_a_comment_to_a_local_organizer(env: sc.Env) -> list[str]:
    request = _invite(env, organizer=(BOB, "Bob"))
    xml = _create(
        "SendAndSaveCopy", _ews_answer("AcceptItem", _ews_item(request), comment=(PLAIN, "Text"))
    )
    return [",".join(await _ews(env, xml))]


async def _ews_decline_to_a_local_organizer_saved_only(env: sc.Env) -> list[str]:
    request = _invite(env, organizer=(BOB, "Bob"))
    xml = _create(
        "SaveOnly", _ews_answer("DeclineItem", _ews_item(request), comment=(HTML, "HTML"))
    )
    return [",".join(await _ews(env, xml))]


async def _ews_accept_saved_in_sent_items_as_a_draft(env: sc.Env) -> list[str]:
    request = _invite(env)
    saved = '<m:SavedItemFolderId><t:DistinguishedFolderId Id="sentitems"/></m:SavedItemFolderId>'
    xml = _create(
        "SaveOnly",
        _ews_answer("AcceptItem", _ews_item(request), comment=(PLAIN, "Text")),
        saved=saved,
    )
    return [",".join(await _ews(env, xml))]


async def _ews_accept_with_a_comment_and_a_new_time(env: sc.Env) -> list[str]:
    request = _invite(env)
    xml = _create(
        "SendAndSaveCopy",
        _ews_answer(
            "TentativelyAcceptItem",
            _ews_item(request),
            comment=(PLAIN, "Text"),
            proposed=("2026-07-20T10:00:00Z", "2026-07-20T11:00:00Z"),
        ),
    )
    return [",".join(await _ews(env, xml))]


async def _ews_accept_with_no_comment(env: sc.Env) -> list[str]:
    request = _invite(env)
    xml = _create("SendAndSaveCopy", _ews_answer("AcceptItem", _ews_item(request)))
    return [",".join(await _ews(env, xml))]


async def _ews_accept_with_a_comment_when_no_response_was_requested(env: sc.Env) -> list[str]:
    request = _invite(env, response_requested=False)
    xml = _create(
        "SendAndSaveCopy", _ews_answer("AcceptItem", _ews_item(request), comment=(PLAIN, "Text"))
    )
    return [",".join(await _ews(env, xml))]


async def _ews_send_only_when_no_response_was_requested(env: sc.Env) -> list[str]:
    request = _invite(env, response_requested=False)
    xml = _create(
        "SendOnly", _ews_answer("DeclineItem", _ews_item(request), comment=(PLAIN, "Text"))
    )
    return [",".join(await _ews(env, xml))]


async def _ews_a_blank_comment(env: sc.Env) -> list[str]:
    request = _invite(env)
    xml = _create(
        "SendAndSaveCopy", _ews_answer("AcceptItem", _ews_item(request), comment=("  \n ", "Text"))
    )
    return [",".join(await _ews(env, xml))]


async def _ews_a_comment_with_every_line_end(env: sc.Env) -> list[str]:
    request = _invite(env)
    xml = _create(
        "SendAndSaveCopy",
        _ews_answer("AcceptItem", _ews_item(request), comment=(MIXED_ENDS, "Text")),
    )
    return [",".join(await _ews(env, xml))]


async def _ews_one_invitation_answered_twice_in_one_request(env: sc.Env) -> list[str]:
    request = _invite(env, organizer=(BOB, "Bob"))
    xml = _create(
        "SendAndSaveCopy",
        _ews_answer("TentativelyAcceptItem", _ews_item(request), comment=(PLAIN, "Text")),
        _ews_answer("DeclineItem", _ews_item(request), comment=(HTML, "HTML")),
    )
    return [",".join(await _ews(env, xml))]


async def _ews_a_long_comment(env: sc.Env) -> list[str]:
    request = _invite(env)
    long = ("Line of a long note, with an accent: é.\n" * 6000) + "\n\n\nthe end   "
    xml = _create(
        "SendAndSaveCopy", _ews_answer("DeclineItem", _ews_item(request), comment=(long, "Text"))
    )
    return [",".join(await _ews(env, xml))]


async def _ews_two_answers_with_comments(env: sc.Env) -> list[str]:
    first = _invite(env, uid="m25-a", summary="First")
    second = _invite(env, uid="m25-b", summary="Second", organizer=(BOB, "Bob"))
    xml = _create(
        "SendAndSaveCopy",
        _ews_answer("AcceptItem", _ews_item(first), comment=(PLAIN, "Text")),
        _ews_answer("DeclineItem", _ews_item(second), comment=(HTML, "HTML")),
    )
    return [",".join(await _ews(env, xml))]


async def _ews_an_answer_that_names_a_note_and_one_that_names_a_meeting(env: sc.Env) -> list[str]:
    request = _invite(env)
    note = sc.store(env, sc.SOURCES_219["a plain note"](), SpecialFolder.INBOX)
    note_id = _ews_id(note)
    xml = _create(
        "SendAndSaveCopy",
        _ews_answer("AcceptItem", note_id, comment=(PLAIN, "Text")),
        _ews_answer("AcceptItem", "not-an-id", comment=(PLAIN, "Text")),
        _ews_answer("AcceptItem", _ews_item(request), comment=(PLAIN, "Text")),
    )
    return [",".join(await _ews(env, xml))]


async def _ews_one_occurrence_with_a_comment(env: sc.Env) -> list[str]:
    _invite(env, uid="m25-w", rrule="FREQ=WEEKLY;BYDAY=MO")
    _request, series = _ids(env, "m25-w")
    assert series is not None
    xml = _create(
        "SendAndSaveCopy",
        _ews_answer("AcceptItem", _occurrence_id(series), comment=(PLAIN, "Text")),
    )
    return [",".join(await _ews(env, xml))]


async def _ews_a_declined_occurrence_to_a_local_organizer(env: sc.Env) -> list[str]:
    _invite(env, uid="m25-w", rrule="FREQ=WEEKLY;BYDAY=MO", organizer=(BOB, "Bob"))
    _request, series = _ids(env, "m25-w")
    assert series is not None
    xml = _create(
        "SendAndSaveCopy",
        _ews_answer("DeclineItem", _occurrence_id(series), comment=(HTML, "HTML")),
    )
    return [",".join(await _ews(env, xml))]


async def _ews_answered_from_the_alias(env: sc.Env) -> list[str]:
    request = _invite(env, to=sc.ALICE_ALIAS)
    xml = _create(
        "SendAndSaveCopy", _ews_answer("AcceptItem", _ews_item(request), comment=(PLAIN, "Text"))
    )
    return [",".join(await _ews(env, xml))]


async def _ews_a_response_without_a_disposition(env: sc.Env) -> list[str]:
    request = _invite(env)
    xml = _create(None, _ews_answer("AcceptItem", _ews_item(request), comment=(PLAIN, "Text")))
    return [",".join(await _ews(env, xml))]


SCENARIOS_MEETING: dict[str, dict[str, Runner]] = {
    "eas_meeting_25": {
        "accept with a plain comment to a remote organizer": (
            _eas_accept_with_a_plain_comment_to_a_remote_organizer
        ),
        "tentative with an html comment to a remote organizer": (
            _eas_tentative_with_an_html_comment_to_a_remote_organizer
        ),
        "decline with a comment to a local organizer": (
            _eas_decline_with_a_comment_to_a_local_organizer
        ),
        "accept with no comment": _eas_accept_with_no_comment,
        "accept with a comment when no response was requested": (
            _eas_accept_with_a_comment_when_no_response_was_requested
        ),
        "accept with a long comment": _eas_accept_with_a_long_comment,
        "a blank comment": _eas_a_blank_comment,
        "a comment of an unknown body type": _eas_a_comment_of_an_unknown_body_type,
        "a comment with every line end": _eas_a_comment_with_every_line_end,
        "a request answered again after it was retired": (
            _eas_a_request_answered_again_after_it_was_retired
        ),
        "one request answered twice in one command": (
            _eas_one_request_answered_twice_in_one_command
        ),
        "two requests with comments": _eas_two_requests_with_comments,
        "one request that names nothing and one that does": (
            _eas_one_request_with_a_comment_that_names_nothing_and_one_that_does
        ),
        "one occurrence with a comment": _eas_one_occurrence_with_a_comment,
        "the series then one occurrence with comments": (
            _eas_the_series_then_one_occurrence_with_comments
        ),
        "an occurrence of a meeting that does not repeat": (
            _eas_an_occurrence_of_a_meeting_that_does_not_repeat
        ),
        "answered from the alias": _eas_answered_from_the_alias,
    },
    "ews_meeting_25": {
        "accept with a plain comment and a copy": _ews_accept_with_a_plain_comment_and_a_copy,
        "tentative with an html comment sent only": _ews_tentative_with_an_html_comment_sent_only,
        "decline saved as a draft": _ews_decline_saved_as_a_draft,
        "accept with a comment to a local organizer": (
            _ews_accept_with_a_comment_to_a_local_organizer
        ),
        "decline to a local organizer saved only": _ews_decline_to_a_local_organizer_saved_only,
        "accept saved in Sent Items as a draft": _ews_accept_saved_in_sent_items_as_a_draft,
        "accept with a comment and a new time": _ews_accept_with_a_comment_and_a_new_time,
        "accept with no comment": _ews_accept_with_no_comment,
        "accept with a comment when no response was requested": (
            _ews_accept_with_a_comment_when_no_response_was_requested
        ),
        "send only when no response was requested": _ews_send_only_when_no_response_was_requested,
        "a blank comment": _ews_a_blank_comment,
        "a comment with every line end": _ews_a_comment_with_every_line_end,
        "one invitation answered twice in one request": (
            _ews_one_invitation_answered_twice_in_one_request
        ),
        "a long comment": _ews_a_long_comment,
        "two answers with comments": _ews_two_answers_with_comments,
        "an answer that names a note, a bad id and a meeting": (
            _ews_an_answer_that_names_a_note_and_one_that_names_a_meeting
        ),
        "one occurrence with a comment": _ews_one_occurrence_with_a_comment,
        "a declined occurrence to a local organizer": (
            _ews_a_declined_occurrence_to_a_local_organizer
        ),
        "answered from the alias": _ews_answered_from_the_alias,
        "a response without a disposition": _ews_a_response_without_a_disposition,
    },
}

CASES_MEETING = [(path, shape) for path, shapes in SCENARIOS_MEETING.items() for shape in shapes]


async def run_case_meeting(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """One scenario in a fresh world: its answers, the refusals logged, and the dump."""
    _pin_the_clock_of_imip(monkeypatch)
    with sc.scenario_world(tmp_path, monkeypatch) as (environment, logs):
        try:
            await sc.with_servers(environment)
            answers = await SCENARIOS_MEETING[path][shape](environment)
        finally:
            if environment.client is not None:
                await environment.client.close()
        await asyncio.sleep(0)
        return {"answers": answers, "logs": sorted(logs), **sc.dump_world(environment.factory)}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


#: (path, shape) -> the digest of the dump of the code before the item (ae00a0f), recorded twice.
GOLDEN_MEETING: dict[tuple[str, str], str] = {
    ("eas_meeting_25", "a blank comment"): "8b945fd6e95cdd7520cb07fc",
    ("eas_meeting_25", "a comment of an unknown body type"): "8b945fd6e95cdd7520cb07fc",
    ("eas_meeting_25", "a comment with every line end"): "da82b607ff62c107426a2dfd",
    ("eas_meeting_25", "a request answered again after it was retired"): "266b21a58cdeaec9133f439a",
    ("eas_meeting_25", "accept with a comment when no response was requested"): (
        "ac933da4101d627048e7daf9"
    ),
    ("eas_meeting_25", "accept with a long comment"): "ad179cc84105471919f8a27c",
    ("eas_meeting_25", "accept with a plain comment to a remote organizer"): (
        "7bf7c8c199d8c4f7c6185327"
    ),
    ("eas_meeting_25", "accept with no comment"): "8b945fd6e95cdd7520cb07fc",
    ("eas_meeting_25", "an occurrence of a meeting that does not repeat"): (
        "690cc1ea3c311a3afefd4269"
    ),
    ("eas_meeting_25", "answered from the alias"): "9a4cbca2c4bd1f3fadabfa64",
    ("eas_meeting_25", "decline with a comment to a local organizer"): "73f9fe701e2250e629c952e8",
    ("eas_meeting_25", "one occurrence with a comment"): "229c49ebca3a13218eaae95d",
    ("eas_meeting_25", "one request answered twice in one command"): "9a92f4e4ab07a00df90935e7",
    ("eas_meeting_25", "one request that names nothing and one that does"): (
        "159ecf4b8340f94a477df815"
    ),
    ("eas_meeting_25", "tentative with an html comment to a remote organizer"): (
        "8b929579fdce1756926d21a3"
    ),
    ("eas_meeting_25", "the series then one occurrence with comments"): "167a298850b9174de1bf8a3c",
    ("eas_meeting_25", "two requests with comments"): "e82d26b889ee96eea7e8ea43",
    ("ews_meeting_25", "a blank comment"): "058d9160792c707477f46fc7",
    ("ews_meeting_25", "a comment with every line end"): "0d9453040b1192135ea9d295",
    ("ews_meeting_25", "a declined occurrence to a local organizer"): "c15b6b52f2c7e89d8d7f762f",
    ("ews_meeting_25", "a long comment"): "e033f1db813bea0f649a1ef3",
    ("ews_meeting_25", "a response without a disposition"): "61b0f1de78c987f0f1f7e575",
    ("ews_meeting_25", "accept saved in Sent Items as a draft"): "4bb84ad25950c183a6aa0363",
    ("ews_meeting_25", "accept with a comment and a new time"): "7aa848a005c5a592c0f9b9d2",
    ("ews_meeting_25", "accept with a comment to a local organizer"): "d1a8bd1e369db93b63b7a442",
    ("ews_meeting_25", "accept with a comment when no response was requested"): (
        "aef73e7f26accc7ac3f22f3f"
    ),
    ("ews_meeting_25", "accept with a plain comment and a copy"): "17d390158849782808264cdd",
    ("ews_meeting_25", "accept with no comment"): "058d9160792c707477f46fc7",
    ("ews_meeting_25", "an answer that names a note, a bad id and a meeting"): (
        "b46d13a32c5890b916f5aa26"
    ),
    ("ews_meeting_25", "answered from the alias"): "56a7c520d0cafea61054b3f7",
    ("ews_meeting_25", "decline saved as a draft"): "eb54c6ffde56f4862702aa88",
    ("ews_meeting_25", "decline to a local organizer saved only"): "7e856bfd89f15a3ce9c74d24",
    ("ews_meeting_25", "one invitation answered twice in one request"): "05e343f8180f4a31de81c80b",
    ("ews_meeting_25", "one occurrence with a comment"): "0bab1ff86e5b9f3cc815b5cd",
    ("ews_meeting_25", "send only when no response was requested"): "768970c79c2d14c994b1aa23",
    ("ews_meeting_25", "tentative with an html comment sent only"): "e20a85a9073ec049db93d135",
    ("ews_meeting_25", "two answers with comments"): "6fac8c191b3a3978b786f1f8",
}


@pytest.mark.parametrize(
    ("path", "shape"), CASES_MEETING, ids=[f"{path}: {shape}" for path, shape in CASES_MEETING]
)
async def test_what_is_stored_and_sent_is_what_the_code_before_stored_and_sent(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every scenario of ``SCENARIOS_MEETING``: the REPLY queued or delivered, the rows of every
    copy (item, recipients, attachments, properties), the answers the client got and the refusals
    logged, digested. The digests are those of the code before the item. (Passes on ae00a0f, where
    they were recorded: it is the code after that is held to them, and it fails on the first byte,
    row or answer that differs.)"""
    result = await run_case_meeting(path, shape, tmp_path, monkeypatch)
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
    assert GOLDEN_MEETING, "the digests of the code before the item have not been recorded"
    assert digest == GOLDEN_MEETING[(path, shape)], f"{path} / {shape}: {digest}"


def test_every_scenario_has_its_digest_and_every_digest_its_scenario() -> None:
    """A shape added without being recorded on the code before the item fails here, and so does a
    digest whose scenario is gone. (Passes on ae00a0f: the table is complete there too.)"""
    assert set(GOLDEN_MEETING) == set(CASES_MEETING)
