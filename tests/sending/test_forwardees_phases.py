"""EAS SmartForward's Forwardees form is a send like the others.

The 16.x form carries no MIME: the server composes the message from the Forwardees and the Body (the
comment), attaches the appointment as ``invite.ics`` and files a Sent copy. It was the last EAS send
made inside the request's write transaction, and it converted its Body there, before the cap on the
comment (1 MiB) was looked at: a Body is a text of the size of the request (up to the
64 MiB it may carry), and converting it cost 21 x its size in memory for a text of short lines (60
MiB of ``ab\\n``: 1,284 MiB; 60 MiB of newlines: 960 MiB, for an empty comment), about 1.1 s of
CPU a MiB for HTML dense in tags (66 s for 60 MiB, the write lock held) and 16 x for
``<li>a</li>``. The item does two things, from the root cause:

* **The phases.** READ (the appointment and its occurrence worked out as an ``invite.ics``, the
  caller's identity, the ClientId), COMPUTE with no session in a large-message slot sized from the
  request (the Body's conversion, the cap, the message, the identity gate, ``prepare_submission``),
  COMMIT (the re-checks of ``_commit``, then ``commit_submission``). Every Status is answered as it
  was, in the order it was: 103, 104, 105, 106, 146, 150 (the Source), 178, 179, 119, 118, then 120
  (the cap), then 166 after the send.
* **The conversions, lean.** ``plain_text`` and ``html_to_text`` make no object per line, per piece
  of text or per stray ``<`` that lives longer than a window of 64 Ki characters
  (``content/textconv.py``: ``TextTidy``, ``_Rope``, ``_feed_pieces``), and give the same text to
  the character for every input (this file held them to the code of 0fcfdd7, kept verbatim in
  ``conversions_before.py`` until 2026-11-07: now recorded digests of today's output, and
  the sameness of the output under every window the conversion can be cut in). And the Body is
  read only as far as it takes to tell that the comment is over the cap
  (``meetings.plain_text_within``): what has been written when the cap is passed is the start of
  the comment, so the answer, 120, is never wrong; and a Body of tens of MiB costs what a comment
  at the cap does.

The tests, in the order of the brief: the phases (a lock probe: nothing of the conversion or the
composition runs with a write transaction open); the re-checks inside the commit; every Status and
its order; the conversions' identity (a corpus, the repository's own text and HTML, an exhaustive
sweep of short texts, property tests over code points, and the fallback); the peaks, with the gates'
measure (``test_gates.measure``); and the bytes sent and stored, against the code before
(the digests of 2-21 and GOLDEN19 are held to their own tests; ``GOLDEN24`` adds shapes that put the
conversions in the message). Each test says whether it fails on 0fcfdd7. Names the item adds are
used where they are needed (never at import), so that each test fails by itself on the code before
it.

``PYX_FORWARDEES_MIB=60`` runs the peak tests on bodies of 60 MiB (the report's size; the default,
16, is the same shapes a quarter as long, and the multiples do not depend on it).
"""

from __future__ import annotations

import asyncio
import dataclasses
import gc
import hashlib
import itertools
import json
import logging
import os
import re
import threading
import time
import tracemalloc
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import select

import one_reading_scenarios as sc
from pyexchangeserver import meetings
from pyexchangeserver.content import textconv
from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.commands import sendmail
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.meetings import plain_text
from pyexchangeserver.smtp import submission
from pyexchangeserver.store import (
    Device,
    Item,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    UserAddress,
    add_alias,
    session_scope,
    update_item,
)
from sending.test_eas import (
    ALICE,
    BOB,
    CAROL,
    World,
    _add_appointment,
    _checked_out,
    _header,
    _items,
    _mailbox,
    _outbound,
    _phone,
    _status,
    _until,
    _user,
    after_the_first_preparation,
    no_database,
)
from sending.test_eas import world as world  # noqa: F401
from sending.test_gates import measure
from sending.test_gates import rig_for as rig_for  # noqa: F401
from sending.test_gates import rig_for_2_07 as rig_for_2_07  # noqa: F401
from sending.test_one_reading import MIB, Rig
from sending.test_one_reading import _cheap_passwords as _cheap_passwords  # noqa: F401
from sending.test_one_reading import _eas_request as eas_request
from sending.test_slots import HeldSlots, _waits
from sending.test_slots import slots as slots  # noqa: F401
from write_lock_probe import lock_probe, slow_first_large_parse

#: The owner's number (2026-10-30: "Cap at 1 MiB"), written out here and not read from the code.
CAP = 1024 * 1024

#: The logger whose warning the refusal writes.
LOGGER = "pyexchangeserver.eas.commands.sendmail"

big_body = pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")

#: How long the bodies of the peak tests are, in MiB.
BODY_MIB = int(os.environ.get("PYX_FORWARDEES_MIB", "16"))

TESTS = Path(__file__).resolve().parents[1]
REPO = TESTS.parent


# --------------------------------------------------------------------------- #
# The texts
# --------------------------------------------------------------------------- #

#: The 29 code points ``str.strip`` takes off and ``re``'s ``\s`` matches (a test below checks it
#: over all of Unicode): the controls of ASCII, the space, NEL, the no-break and the typographic
#: spaces, the line and paragraph separators.
WHITE_CODE_POINTS = (
    *range(0x09, 0x0E),
    *range(0x1C, 0x21),
    0x85,
    0xA0,
    0x1680,
    *range(0x2000, 0x200B),
    0x2028,
    0x2029,
    0x202F,
    0x205F,
    0x3000,
)
WHITE = [chr(code) for code in WHITE_CODE_POINTS]

PROSE = "The quick brown fox jumps over the lazy dog and runs away from the farm.\n"


def repeat(unit: str, n: int) -> str:
    """Exactly ``n`` characters of ``unit`` over and over."""
    return (unit * (n // len(unit) + 1))[:n]


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8", "surrogatepass"))


@contextmanager
def windows(window: int, **more: int) -> Iterator[None]:
    """The conversions' windows and thresholds made small, so that a short text is cut in many
    places: ``_WINDOW`` of the whitespace passes and any other module constant named in ``more``
    (``_FEED``, ``_ESCAPE_WINDOW``, ``_CHUNK``, ``_STAGED_PIECES``)."""
    new = {"_WINDOW": window, **more}
    saved = {name: getattr(textconv, name) for name in new}
    for name, value in new.items():
        setattr(textconv, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(textconv, name, value)


# --------------------------------------------------------------------------- #
# A phone, an appointment, and the form
# --------------------------------------------------------------------------- #


@dataclass
class Appointment:
    """An appointment of Alice's, added by her phone: the folder and ServerId a forward names."""

    world: World
    fid: str
    mid: str


async def an_appointment(world: World) -> Appointment:
    fid, mid = await _add_appointment(world)
    return Appointment(world, fid, str(mid))


def form_request(
    appointment: Appointment,
    comment: str | None,
    *,
    kind: str = "1",
    client_id: str = "fw-1",
    change: Callable[[Element], None] | None = None,
) -> Element:
    request = sc.forwardees_request(appointment.fid, appointment.mid, client_id, comment, kind=kind)
    if change is not None:
        change(request)
    return request


async def forward(
    appointment: Appointment,
    comment: str | None,
    *,
    kind: str = "1",
    client_id: str = "fw-1",
    device: str = "phone-1",
    change: Callable[[Element], None] | None = None,
) -> Element | None:
    """A SmartForward in the Forwardees form of the appointment, to Carol, with ``comment`` as the
    Body of ``kind``. The decoded answer (None: the empty 200 of a send)."""
    request = form_request(appointment, comment, kind=kind, client_id=client_id, change=change)
    return await _phone(appointment.world, device).send("SmartForward", request)


def sent_text(world: World) -> str:
    """The text of the one message queued to send, as its recipient reads it."""
    import email
    from email import policy

    (row,) = _outbound(world)
    message: Any = email.message_from_bytes(row.mime_blob, policy=policy.default)
    body = message.get_body(preferencelist=("plain",))
    assert body is not None
    return body.get_content().replace("\r\n", "\n").strip()


def direct_write(world: World) -> str:
    """Another writer: a row added by a thread of its own, which needs the write lock. It is an
    address of Bob's: a change of Alice's own would make a prepared send prepare again."""
    with session_scope(world.factory) as session:
        session.add(UserAddress(user_id=_user(session, BOB).id, address="robert@example.com"))
    return "written"


def html_with_words(n: int) -> str:
    """HTML whose text is ``n`` characters of words."""
    return (
        "<html><body><p>" + repeat("lorem ipsum dolor sit amet ", n).rstrip() + "</p></body></html>"
    )


# --------------------------------------------------------------------------- #
# 1. The phases
# --------------------------------------------------------------------------- #


@big_body
async def test_the_body_is_converted_and_the_message_composed_with_no_write_transaction_open(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Type 2 Body of 300 KiB, forwarded to Carol with a Sent copy: under the lock probe, the HTML
    parser (the conversion), ``set_content`` (the composition), and every large parse and
    serialization (the message made ready and read for its copy) run on threads that hold no write
    transaction; the request opens one write transaction, for the rows. (Fails on 0fcfdd7: the form
    did all of it inside the transaction.)"""
    appointment = await an_appointment(world)
    seen: dict[str, list[bool]] = {"converting": [], "composing": []}
    parser_feed = HTMLParser.feed
    from email.message import EmailMessage

    set_content = EmailMessage.set_content

    with lock_probe(threshold=100_000) as probe:

        def converting(self: HTMLParser, data: str) -> None:
            seen["converting"].append(probe.write_transaction_open())
            return parser_feed(self, data)

        def composing(self: EmailMessage, *args: Any, **kwargs: Any) -> Any:
            seen["composing"].append(probe.write_transaction_open())
            return set_content(self, *args, **kwargs)

        monkeypatch.setattr(HTMLParser, "feed", converting)
        monkeypatch.setattr(EmailMessage, "set_content", composing)
        assert await forward(appointment, html_with_words(300_000), kind="2") is None

    assert seen["converting"], "the Body was converted"
    assert seen["composing"], "the message was composed"
    assert not any(seen["converting"]), "the Body was converted inside a write transaction"
    assert not any(seen["composing"]), "the message was composed inside a write transaction"
    probe.assert_nothing_inside_lock()
    assert probe.operations, "the probe saw the large operations (it is not blind)"
    assert len(probe.transactions) == 1, [t.site for t in probe.transactions]
    assert sent_text(world).startswith("lorem ipsum")


@big_body
async def test_no_connection_is_held_while_the_forwardees_message_is_prepared(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read session is closed before the work starts and the write transaction is not yet open:
    while the message is made ready (``_prepare_for_transmission``) neither engine has a connection
    checked out. (Fails on 0fcfdd7: the write engine had one.)"""
    appointment = await an_appointment(world)
    original = submission._prepare_for_transmission
    checked_out: list[tuple[int, int]] = []

    def look(raw: bytes, sender_domain: str, **kwargs: Any) -> Any:
        checked_out.append((_checked_out(world.engine), _checked_out(world.read_engine)))
        return original(raw, sender_domain, **kwargs)

    monkeypatch.setattr(submission, "_prepare_for_transmission", look)
    assert await forward(appointment, "Please come along.\n") is None
    assert checked_out == [(0, 0)], "(write engine, read engine)"


async def test_the_compute_step_of_the_form_needs_no_database(world: World) -> None:
    """The facts are plain data: with the read-only session closed, the message is composed and made
    ready with no session and no connection to be had, from the very text the request carried (the
    Body is not copied into the facts). (Fails on 0fcfdd7: no such steps.)"""
    from pyexchangeserver.eas.commands import ReadContext
    from pyexchangeserver.eas.commands.sendmail import (
        _compute_form,
        _FormFacts,
        _FormPrepared,
        _read,
    )
    from pyexchangeserver.eas.query import EasQuery

    appointment = await an_appointment(world)
    comment = "Please come along, café.\n"
    request = form_request(appointment, comment)
    query = EasQuery(command="SmartForward", device_id="phone-1", device_type="Phone")
    with world.read_factory() as session:
        facts = _read(
            ReadContext(session, _user(session, ALICE), None, query, request), "SmartForward"
        )
    assert isinstance(facts, _FormFacts)
    data = request.find("Body")
    assert data is not None
    text = data.find("Data")
    assert text is not None and facts.body is text.text, "the Body is the request's own string"

    with no_database(), ExitStack() as held:
        prepared = _compute_form(facts, held)

    assert isinstance(prepared, _FormPrepared) and prepared.status is None
    assert prepared.submission is not None
    assert prepared.submission.sender == ALICE
    assert prepared.submission.envelope_recipients == (CAROL,)
    assert prepared.submission.wire_reading is not None, "the Sent copy is always read in advance"
    assert b"BEGIN:VCALENDAR" in prepared.submission.wire_mime


async def test_a_forwardees_request_takes_the_write_lock_once(world: World) -> None:
    """The sign-in check of the request and the look-up the form is prepared from are reads: the
    request's one write transaction is the one that stores the message. (Passes on 0fcfdd7: it was
    all one transaction.)"""
    appointment = await an_appointment(world)
    with lock_probe() as probe:
        assert await forward(appointment, "Please come along.\n") is None
    assert len(probe.transactions) == 1, [t.site for t in probe.transactions]


@big_body
async def test_other_writers_are_not_held_up_by_a_slow_conversion(world: World) -> None:
    """The first piece of a Type 2 Body the HTML parser is given makes it sleep 2 s. While it does,
    another writer's write goes through at once (no writer waits over 1 s, against the busy timeout
    of 5 s). Before the item the sleep was inside the write transaction. (Fails on 0fcfdd7: the
    other writer waited 2 s for the lock the conversion held.)"""
    appointment = await an_appointment(world)
    original = HTMLParser.feed
    sleeping = threading.Event()
    done = {"slept": False}

    def slow(self: HTMLParser, data: str) -> None:
        if not done["slept"] and len(data) > 1000:
            done["slept"] = True
            sleeping.set()
            time.sleep(2.0)
        return original(self, data)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(HTMLParser, "feed", slow)
        sending = asyncio.create_task(forward(appointment, html_with_words(40_000), kind="2"))
        await _until(sleeping.is_set, "the conversion to start")
        began = time.monotonic()
        written = await asyncio.to_thread(direct_write, world)
        waited = time.monotonic() - began
        still_converting = not sending.done()
        answer = await sending

    assert written == "written"
    assert still_converting, "the write was made while the conversion was still going on"
    assert waited < 1.0, f"another writer waited {waited:.1f} s"
    assert answer is None


@big_body
async def test_other_writers_are_not_held_up_by_the_reading_of_the_message(world: World) -> None:
    """The first large parse (the message read for its Sent copy) sleeps 2 s; another writer's
    write goes through at once. (Fails on 0fcfdd7: the parse was inside the transaction.)"""
    appointment = await an_appointment(world)
    with slow_first_large_parse(2.0) as slow:
        sending = asyncio.create_task(forward(appointment, repeat(PROSE, 400_000)))
        await _until(lambda: slow.fired, "the large parse to start")
        began = time.monotonic()
        written = await asyncio.to_thread(direct_write, world)
        waited = time.monotonic() - began
        still_reading = not sending.done()
        answer = await sending
    assert written == "written" and still_reading and answer is None
    assert waited < 1.0, f"another writer waited {waited:.1f} s"


@big_body
async def test_a_body_dense_in_tags_holds_no_lock_for_the_seconds_it_takes(world: World) -> None:
    """3 MiB of ``<b></b>``: no text at all, so it is read to the end (about 3 s of CPU, a second a
    MiB), and sent with an empty comment. The longest write transaction of the request is the
    commit's: under a second. (Fails on 0fcfdd7: the write lock was held for the 3 s.)"""
    appointment = await an_appointment(world)
    with lock_probe() as probe:
        assert await forward(appointment, "<b></b>" * (3 * MIB // 7), kind="2") is None
    assert [t.held for t in probe.transactions if t.held > 1.0] == []
    assert sent_text(world) == ""


# --------------------------------------------------------------------------- #
# 2. The large-message slot
# --------------------------------------------------------------------------- #


@big_body
async def test_a_large_body_waits_for_its_slot_outside_any_write_transaction(
    world: World, slots: None, caplog: pytest.LogCaptureFixture
) -> None:
    """With both slots taken by others, a Forwardees request whose Body is over the (lowered)
    threshold waits for a slot in its worker, with no write transaction begun and another writer
    not held up, takes the first that comes free, and is sent. (Fails on 0fcfdd7: the form never
    waited; it went ahead without a slot, inside the transaction.)"""
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    appointment = await an_appointment(world)
    comment = repeat(PROSE, 40_000)
    with HeldSlots(2) as held, lock_probe() as probe:
        sending = asyncio.create_task(forward(appointment, comment))
        await _until(lambda: bool(_waits(caplog)), "the large Body to wait for a slot", 8)
        assert not sending.done()
        assert probe.transactions == [], "the form began a write transaction while it waited"
        began = time.monotonic()
        await asyncio.to_thread(direct_write, world)
        assert time.monotonic() - began < 3.0, "another writer was held up by the waiting form"
        held.release(0)
        assert await asyncio.wait_for(sending, 30) is None
    assert sent_text(world) == comment.strip()
    assert any("got a large-send slot after" in line for line in _waits_and_gets(caplog))


def _waits_and_gets(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == submission.logger.name]


@big_body
async def test_a_body_under_the_threshold_takes_no_slot(
    world: World, slots: None, caplog: pytest.LogCaptureFixture
) -> None:
    """The slot is sized from the request: a Body of a few KB is sent at once with every slot
    taken. (Passes on 0fcfdd7.)"""
    caplog.set_level(logging.INFO, logger=submission.logger.name)
    appointment = await an_appointment(world)
    with HeldSlots(2):
        answer = await asyncio.wait_for(forward(appointment, "Please come along.\n"), 10)
    assert answer is None and _waits(caplog) == []


@big_body
async def test_no_more_than_two_large_bodies_are_converted_at_once(
    world: World, slots: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four phones send a large Body at once, and every conversion is held where it is until the
    test lets it go: two get in (the slots there are), the other two wait for a slot, outside the
    conversion and outside any write transaction, for as long as the test looks (a second), and
    when the two are let go all four are sent. (Fails on 0fcfdd7: no such step.)"""
    appointment = await an_appointment(world)
    inside = {"now": 0, "most": 0, "entries": 0}
    guard = threading.Lock()
    gate = threading.Event()
    original = sendmail.plain_text_within

    def held_until_the_gate(*args: Any, **kwargs: Any) -> Any:
        with guard:
            inside["now"] += 1
            inside["entries"] += 1
            inside["most"] = max(inside["most"], inside["now"])
        try:
            assert gate.wait(60), "the test never let the conversions go"
            return original(*args, **kwargs)
        finally:
            with guard:
                inside["now"] -= 1

    monkeypatch.setattr(sendmail, "plain_text_within", held_until_the_gate)
    comment = repeat(PROSE, 40_000)
    sending = asyncio.gather(
        *(
            forward(appointment, comment, client_id=f"fw-{n}", device=f"phone-{n}")
            for n in range(1, 5)
        )
    )
    try:
        await _until(lambda: inside["now"] == 2, "two conversions to be inside")
        with lock_probe() as probe:
            await asyncio.sleep(1.0)  # (long enough for a third to get in, were it let)
        assert inside["entries"] == 2 and inside["now"] == 2
        assert probe.transactions == [], "a request waiting for its slot holds no transaction"
    finally:
        gate.set()
    answers = await sending
    assert answers == [None] * 4
    assert inside["most"] == 2 and inside["entries"] == 4
    assert len(_outbound(world)) == 4


@big_body
async def test_the_slot_is_given_back_whatever_the_form_answers(
    world: World, slots: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large Body that is sent, one that is refused over the cap, one whose appointment cannot be
    written (HTTP 500) and a retry (118) each leave no slot held. (Passes on 0fcfdd7, where the
    form took no slot at all: it holds the slot the form takes now to being given back on every
    way out.)"""
    appointment = await an_appointment(world)
    monkeypatch.setattr(sendmail, "FORWARDEES_COMMENT_MAX_BYTES", 50_000)
    assert await forward(appointment, repeat(PROSE, 40_000), client_id="a") is None
    assert _status(await forward(appointment, repeat(PROSE, 60_000), client_id="b")) == "120"
    assert _status(await forward(appointment, repeat(PROSE, 40_000), client_id="a")) == "118"

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("the appointment cannot be written as iCalendar (injected by the test)")

    monkeypatch.setattr(sendmail, "calendar_item_ics", broken)
    with pytest.raises(EasClientError):
        await forward(appointment, repeat(PROSE, 40_000), client_id="c")
    assert submission._keeper._held == 0


# --------------------------------------------------------------------------- #
# 3. The re-checks inside the commit
# --------------------------------------------------------------------------- #


async def test_an_appointment_changed_between_the_phases_is_forwarded_as_it_is_at_the_commit(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The appointment is renamed after the form is prepared and before it commits: what goes out
    is the forward of the appointment as it stands at the commit, the journal says the work was done
    again inside the transaction and why, and nothing else is different. (Fails on 0fcfdd7: nothing
    was prepared before the transaction to find changed.)"""
    caplog.set_level(logging.INFO, logger=LOGGER)
    appointment = await an_appointment(world)

    def rename() -> None:
        with session_scope(world.factory) as session:
            item = session.scalar(select(Item).where(Item.mid == int(appointment.mid)))
            assert item is not None
            update_item(session, item, subject="Planning (moved)")

    with after_the_first_preparation(monkeypatch, rename) as calls:
        assert await forward(appointment, "Please come along.\n") is None

    assert len(calls) == 2, "prepared once more, in the transaction"
    said = [r.getMessage() for r in caplog.records if "prepared again" in r.getMessage()]
    assert said == [
        "EAS SmartForward is prepared again inside its transaction: the source changed since it "
        "was read"
    ]
    (row,) = _outbound(world)
    assert _header(row.mime_blob, "Subject") == "FW: Planning (moved)"
    assert b"SUMMARY:Planning (moved)" in row.mime_blob
    (sent,) = _items(world, ALICE, SpecialFolder.SENT)
    assert sent["subject"] == "FW: Planning (moved)" and sent["mime"] == row.mime_blob


async def test_an_appointment_deleted_between_the_phases_is_told_150_and_nothing_is_sent(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Fails on 0fcfdd7: the form was not prepared before its transaction.)"""
    from pyexchangeserver.store import delete_item

    appointment = await an_appointment(world)

    def delete_it() -> None:
        with session_scope(world.factory) as session:
            item = session.scalar(select(Item).where(Item.mid == int(appointment.mid)))
            assert item is not None
            delete_item(session, item)

    with after_the_first_preparation(monkeypatch, delete_it) as calls:
        answer = await forward(appointment, "Please come along.\n")

    assert calls, "the message was prepared first"
    assert answer is not None and answer.tag == "SmartForward" and _status(answer) == "150"
    assert _outbound(world) == []
    assert _items(world, ALICE, SpecialFolder.SENT) == []


def _use_the_client_id(world: World, client_id: str) -> Callable[[], None]:
    """What another request of the same phone does between our phases: the row of a send made under
    ``client_id`` (the retry-dedupe record)."""

    def use() -> None:
        with session_scope(world.factory) as session:
            device = session.scalar(select(Device).where(Device.device_id == "phone-1"))
            assert device is not None
            session.add(
                OutboundMessage(
                    mailbox_id=_mailbox(session, ALICE).id,
                    client_id=client_id,
                    device_id=device.id,
                    envelope_from=ALICE,
                    envelope_to="[]",
                    mime_blob=b"",
                    state=OutboundState.SENT,
                )
            )

    return use


@pytest.mark.parametrize("over_the_cap", [False, True], ids=["within the cap", "over the cap"])
async def test_a_client_id_used_between_the_phases_is_told_118_even_over_the_cap(
    world: World, monkeypatch: pytest.MonkeyPatch, over_the_cap: bool
) -> None:
    """Both phases found the ClientId unused; another request of the phone sent under it between
    them. The commit checks again: 118, and no second message. A comment found over the cap is
    told 118 too, as the form always told a used ClientId before it looked at the cap.
    (Fails on 0fcfdd7: nothing was prepared before the transaction.)"""
    appointment = await an_appointment(world)
    monkeypatch.setattr(sendmail, "FORWARDEES_COMMENT_MAX_BYTES", 5_000)
    comment = repeat(PROSE, 6_000 if over_the_cap else 1_000)
    assert (utf8_len(comment) > 5_000) == over_the_cap

    with after_the_first_preparation(monkeypatch, _use_the_client_id(world, "fw-1")) as calls:
        if over_the_cap:
            # a refusal prepares nothing to hook: the hook is on the wire message, which is not made
            monkeypatch.undo()
            monkeypatch.setattr(sendmail, "FORWARDEES_COMMENT_MAX_BYTES", 5_000)
            real = sendmail._compute_form

            def then_the_other_request(*args: Any, **kwargs: Any) -> Any:
                result = real(*args, **kwargs)
                _use_the_client_id(world, "fw-1")()
                return result

            monkeypatch.setattr(sendmail, "_compute_form", then_the_other_request)
        answer = await forward(appointment, comment)

    assert _status(answer) == "118"
    assert [row.client_id for row in _outbound(world)] == ["fw-1"], "only the other request's row"
    assert _items(world, ALICE, SpecialFolder.SENT) == []
    assert over_the_cap or calls, "the message was prepared first"


async def test_a_callers_name_changed_between_the_phases_is_written_as_it_is_at_the_commit(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The From of the forward carries the owner's display name. It is renamed between the phases:
    the form is prepared again inside the transaction, as the other sends are when the caller's
    identity moved, and goes out with the name as it is now. (Fails on 0fcfdd7.)"""
    caplog.set_level(logging.INFO, logger=LOGGER)
    appointment = await an_appointment(world)

    def rename() -> None:
        with session_scope(world.factory) as session:
            _user(session, ALICE).display_name = "Alicia"

    with after_the_first_preparation(monkeypatch, rename) as calls:
        assert await forward(appointment, "Please come along.\n") is None

    assert len(calls) == 2
    assert any(
        "prepared again" in r.getMessage() and "the caller's addresses" in r.getMessage()
        for r in caplog.records
    )
    (row,) = _outbound(world)
    assert _header(row.mime_blob, "From") == f"Alicia <{ALICE}>"


async def test_an_alias_added_between_the_phases_prepares_the_form_again(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A change of the caller's addresses (an alias that came) is what the other sends prepare again
    for; the form does too, and the message is what a send made at the commit would send.
    (Fails on 0fcfdd7.)"""
    caplog.set_level(logging.INFO, logger=LOGGER)
    appointment = await an_appointment(world)

    def add() -> None:
        with session_scope(world.factory) as session:
            add_alias(session, _user(session, ALICE), "late@alias.test")

    with after_the_first_preparation(monkeypatch, add) as calls:
        assert await forward(appointment, "Please come along.\n") is None

    assert len(calls) == 2
    (row,) = _outbound(world)
    assert row.envelope_from == ALICE and _header(row.mime_blob, "From") == f"Alice <{ALICE}>"


async def test_the_form_prepared_again_answers_what_it_finds_at_the_commit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The appointment is turned into something that is no calendar item between the phases (its
    class changes): the second reading answers 179, as a request made at the commit would.
    (Fails on 0fcfdd7.)"""
    appointment = await an_appointment(world)

    def make_it_a_note() -> None:
        with session_scope(world.factory) as session:
            item = session.scalar(select(Item).where(Item.mid == int(appointment.mid)))
            assert item is not None
            update_item(session, item, message_class="IPM.Note")

    with after_the_first_preparation(monkeypatch, make_it_a_note):
        answer = await forward(appointment, "Please come along.\n")
    assert _status(answer) == "179" and _outbound(world) == []


# --------------------------------------------------------------------------- #
# 4. Every Status, and its order
# --------------------------------------------------------------------------- #

from eas import test_eas_forward as b3  # noqa: E402
from eas.test_eas_forward import eas as eas  # noqa: E402,F401


def _extras(*elements: Element) -> tuple[Element, ...]:
    return elements


CAROL_ONLY = [("", b3.CAROL)]


@dataclass(frozen=True)
class Row:
    """A request of the Forwardees form and the Status it draws. ``setup`` names what the world
    needs first: ``"recurring"`` (a weekly appointment), ``"mail"`` (the source is a mail),
    ``"sent"`` (the ClientId has been used already)."""

    status: str | None
    forwardees: list[tuple[str, str]] | None = None
    body: tuple[str, str] | None = ("1", "Please come along.")
    extras: tuple[Element, ...] = ()
    setup: str = ""
    client_id: str = "x1"
    instance_id: str | None = None
    source: str = "item"  # "item", "gone", "bad id", "long and item"


def _mime_element() -> Element:
    return Element("ComposeMail", "Mime", data=b"From: a@b\r\n\r\nx")


ROWS: dict[str, Row] = {
    "ok": Row(None, CAROL_ONLY),
    "166: another account, sent all the same": Row(
        "166", CAROL_ONLY, extras=_extras(Element("ComposeMail", "AccountId", text="elsewhere"))
    ),
    "103: a ClientId over 40 characters": Row("103", CAROL_ONLY, client_id="c" * 41),
    "104: an InstanceId of no format": Row("104", CAROL_ONLY, instance_id="tomorrow"),
    "105: a LongId with an ItemId": Row("105", CAROL_ONLY, source="long and item"),
    "106: an ItemId that is no id": Row("106", CAROL_ONLY, source="bad id"),
    "146: an occurrence of what does not recur": Row(
        "146", CAROL_ONLY, instance_id=b3.SECOND_MONDAY
    ),
    "150: an occurrence of a series that has none then": Row(
        "150", CAROL_ONLY, instance_id=b3.NOT_AN_OCCURRENCE, setup="recurring"
    ),
    "150: an item that is gone": Row("150", CAROL_ONLY, source="gone"),
    "178: SaveInSentItems": Row(
        "178", CAROL_ONLY, extras=_extras(Element("ComposeMail", "SaveInSentItems"))
    ),
    "178: ReplaceMime": Row(
        "178", CAROL_ONLY, extras=_extras(Element("ComposeMail", "ReplaceMime"))
    ),
    "178: TemplateID": Row(
        "178", CAROL_ONLY, extras=_extras(Element("RightsManagement", "TemplateID", text="t"))
    ),
    "178: a Mime": Row("178", CAROL_ONLY, extras=_extras(_mime_element())),
    "179: a source that is no calendar item": Row("179", CAROL_ONLY, setup="mail"),
    "179: a Forwardee that is no address": Row("179", [("", "not an address")]),
    "179: a Forwardees with no Forwardee": Row("179", []),
    "179: a Body of Type 4": Row("179", CAROL_ONLY, body=("4", "MIME")),
    "179: a Body of a Type that is no number": Row("179", CAROL_ONLY, body=("x", "text")),
    "119: a Body and nobody to send it to": Row("119", None),
    "118: a ClientId that was used": Row("118", CAROL_ONLY, setup="sent"),
    "120: a comment over the cap": Row("120", CAROL_ONLY, body=("1", "w" * (CAP + 1))),
    "120: an HTML comment over the cap": Row(
        "120", CAROL_ONLY, body=("2", f"<p>{'w' * (CAP + 1)}</p>")
    ),
    # the order: each of these is two or more of the above, and the earlier one is the answer
    "103 before the Source": Row("103", CAROL_ONLY, client_id="c" * 41, source="gone"),
    "146 before 178": Row(
        "146", CAROL_ONLY, instance_id=b3.SECOND_MONDAY, extras=_extras(_mime_element())
    ),
    "150 before 179": Row("150", CAROL_ONLY, source="gone", body=("4", "MIME")),
    "178 before 179": Row(
        "178", [("", "not an address")], extras=_extras(_mime_element()), setup="mail"
    ),
    "179 before 119": Row("179", None, body=("4", "MIME")),
    "119 before 118": Row("119", None, setup="sent"),
    "118 before 120": Row("118", CAROL_ONLY, body=("1", "w" * (CAP + 1)), setup="sent"),
    "179 before 120": Row("179", [("", "no")], body=("1", "w" * (CAP + 1))),
    "119 before 120": Row("119", None, body=("1", "w" * (CAP + 1))),
}


async def send_row(eas: b3.Fixture, row: Row) -> tuple[str | None, list[str | None]]:
    """The world ``row.setup`` names, then the request ``row`` describes: the Status it draws (None:
    the empty 200 of a send) and the ClientIds of everything queued to send at the end."""
    factory, client = eas
    recurring = row.setup == "recurring" or row.instance_id == b3.NOT_AN_OCCURRENCE
    if row.setup == "mail":
        fid, mid = b3._deliver_mail(factory)
    else:
        fid, mid = await b3._add_event(factory, client, "Weekly sync", recurring=recurring)
    phone = b3._phone(client)
    if row.setup == "sent":
        first = b3._smart_forward(
            folder_id=fid,
            item_id=mid,
            client_id=row.client_id,
            forwardees=CAROL_ONLY,
            body=("1", "sent before"),
        )
        assert await phone.send("SmartForward", first) is None
    item_id: str | None = {"gone": "987654", "bad id": "not-an-id"}.get(row.source, mid)
    long_id = f"{fid}:{mid}" if row.source == "long and item" else None
    request = b3._smart_forward(
        folder_id=fid,
        item_id=item_id,
        long_id=long_id,
        instance_id=row.instance_id,
        client_id=row.client_id,
        forwardees=row.forwardees,
        body=row.body,
        extras=row.extras,
    )
    answer = await phone.send("SmartForward", request)
    with session_scope(factory) as session:
        queued = [r.client_id for r in session.scalars(select(OutboundMessage))]
    return (b3._status_of(answer) if answer is not None else None), queued


@pytest.mark.parametrize("name", list(ROWS))
@big_body
async def test_every_status_of_the_form_is_answered_as_it_was_and_in_the_same_order(
    name: str, eas: b3.Fixture
) -> None:
    """The statuses of the form (and of the Source checks before it) against the requests that draw
    them, and the requests that draw two or more: the earlier is the answer, as on 0fcfdd7, where
    this passes too; a refused request queues and files nothing, an accepted one once. (Passes on
    0fcfdd7: it holds the new code to the answers and the order the old code gave.)"""
    row = ROWS[name]
    status, queued = await send_row(eas, row)
    assert status == row.status, name
    expected_queued = (1 if row.setup == "sent" else 0) + (1 if row.status in (None, "166") else 0)
    assert len(queued) == expected_queued, (name, queued)


#: The answers that are given from the request, the source and the ClientId alone: the Body is not
#: looked at for them (the first of these has the Mime of a client that is no 16.x form).
ANSWERED_WITHOUT_THE_COMMENT = [
    "178: a Mime",
    "179: a source that is no calendar item",
    "179: a Forwardee that is no address",
    "179: a Forwardees with no Forwardee",
    "119: a Body and nobody to send it to",
    "118: a ClientId that was used",
]


@pytest.mark.parametrize("name", ANSWERED_WITHOUT_THE_COMMENT)
@big_body
async def test_an_answer_that_needs_no_comment_is_given_without_converting_the_body(
    name: str, eas: b3.Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same requests with a Body of HTML a megabyte long: 178, 179, 119 and 118 are answered
    without the parser being given a character of it. (Fails on 0fcfdd7 for the Forwardees that
    cannot be read, 119 and 118: the Body was converted first, before it was known that nothing
    would be sent. Passes for 178 and for a source that is no calendar item, which were answered
    before the Body was looked at there too.)"""
    row = dataclasses.replace(ROWS[name], body=("2", "<p>" + "word " * 200_000 + "</p>"))
    fed: list[int] = []
    original = HTMLParser.feed

    def feeding(self: HTMLParser, data: str) -> None:
        fed.append(len(data))
        return original(self, data)

    monkeypatch.setattr(HTMLParser, "feed", feeding)
    status, _queued = await send_row(eas, row)
    assert status == row.status, name
    assert fed == [], f"the Body was given to the parser ({sum(fed):,} characters)"


async def test_an_appointments_ics_that_fails_is_raised_after_the_answers_that_precede_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The form worked the appointment out as an ``invite.ics`` only once its request had passed
    every answer, the cap included; the read step works it out first, so it keeps the exception
    until then. A comment over the cap is 120, a used ClientId 118, a request nobody is sent to
    119, and one that would be sent fails there (HTTP 500) with nothing stored, as it did; and the
    same when the handler does all three phases itself. (Passes on 0fcfdd7.)"""
    appointment = await an_appointment(world)
    assert await forward(appointment, "Sent before.\n", client_id="used-1") is None

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("the appointment cannot be written as iCalendar (injected by the test)")

    monkeypatch.setattr(sendmail, "calendar_item_ics", broken)
    monkeypatch.setattr(sendmail, "FORWARDEES_COMMENT_MAX_BYTES", 2_000)
    assert _status(await forward(appointment, "w" * 3_000, client_id="a")) == "120"
    assert _status(await forward(appointment, "Sent before.\n", client_id="used-1")) == "118"
    assert (
        _status(
            await forward(appointment, "Hello.\n", client_id="b", change=_without("Forwardees"))
        )
        == "119"
    )
    with pytest.raises(EasClientError) as caught:
        await forward(appointment, "Hello.\n", client_id="fails-1")
    assert caught.value.status == 500
    assert [row.client_id for row in _outbound(world)] == ["used-1"], "nothing of it is stored"
    assert len(_items(world, ALICE, SpecialFolder.SENT)) == 1

    # The same when the handler does all three phases itself (nothing was prepared for it).
    from pyexchangeserver.eas.commands import EasContext
    from pyexchangeserver.eas.query import EasQuery
    from pyexchangeserver.eas.transport import get_or_create_device

    query = EasQuery(command="SmartForward", device_id="phone-1", device_type="Phone")

    def inline(comment: str, client_id: str) -> Element | None:
        request = form_request(appointment, comment, client_id=client_id)
        with session_scope(world.factory) as session:
            user = _user(session, ALICE)
            device = get_or_create_device(session, user, query)
            return sendmail.handle_smart_forward(EasContext(session, user, device, query, request))

    assert _status(inline("w" * 3_000, "e")) == "120"
    assert _status(inline("Sent before.\n", "used-1")) == "118"
    with pytest.raises(ValueError, match="injected by the test"):
        inline("Hello.\n", "fails-2")
    assert [row.client_id for row in _outbound(world)] == ["used-1"], "and nothing more"


def _without(tag: str) -> Callable[[Element], None]:
    def drop(request: Element) -> None:
        request.children = [child for child in request.children if child.tag != tag]

    return drop


async def test_the_handler_called_alone_does_the_three_phases_itself(world: World) -> None:
    """A test, or a caller that is no transport, calls the handler with no preparation: one code
    path, all three phases on the caller's session. It answers, sends and refuses as the transport
    does. (Passes on 0fcfdd7: it was always one transaction.)"""
    from pyexchangeserver.eas.commands import EasContext
    from pyexchangeserver.eas.query import EasQuery
    from pyexchangeserver.eas.transport import get_or_create_device

    appointment = await an_appointment(world)
    query = EasQuery(command="SmartForward", device_id="phone-1", device_type="Phone")

    def inline(comment: str, client_id: str, **kw: Any) -> Element | None:
        request = form_request(appointment, comment, client_id=client_id, **kw)
        with session_scope(world.factory) as session:
            user = _user(session, ALICE)
            device = get_or_create_device(session, user, query)
            return sendmail.handle_smart_forward(EasContext(session, user, device, query, request))

    assert inline("Please come along.\n", "i-1") is None
    assert _status(inline("Please come along.\n", "i-1")) == "118"
    assert _status(inline("w" * (CAP + 1), "i-2")) == "120"
    assert _status(inline("w", "i-3", change=_without("Forwardees"))) == "119"
    assert [row.client_id for row in _outbound(world)] == ["i-1"]
    assert sent_text(world) == "Please come along."


@big_body
async def test_the_cap_is_counted_again_on_the_text_that_is_composed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap is the law, whatever counted the text on its way: should the reading that stops at
    the cap hand back a text over it, the form counts it again and answers 120 and sends nothing.
    (Fails on 0fcfdd7: no such reading to be wrong.)"""
    appointment = await an_appointment(world)
    monkeypatch.setattr(sendmail, "plain_text_within", lambda body, kind, cap: "w" * (CAP + 1))
    assert _status(await forward(appointment, "Please come along.\n")) == "120"
    assert _outbound(world) == []


@big_body
async def test_a_refusal_logs_the_size_of_the_body_and_none_of_its_words(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """One warning, by size only: the limit and the length of the Body; no address, no word of the
    comment. (Passes on 0fcfdd7 with its own words: the size it logged was the comment's.)"""
    appointment = await an_appointment(world)
    comment = repeat("Please come to the planning meeting.\n", 2 * MIB)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert _status(await forward(appointment, comment)) == "120"
    lines = [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno >= 30]
    assert len(lines) == 1, lines
    assert str(CAP) in lines[0] and str(len(comment)) in lines[0]
    for private in (CAROL, "carol", "Please", "planning", "meeting"):
        assert private not in lines[0], lines[0]


# --------------------------------------------------------------------------- #
# 5. The lean conversions give the same text for every input
# --------------------------------------------------------------------------- #


def test_white_space_is_one_set_for_strip_for_re_and_for_isspace_over_every_code_point() -> None:
    """The premise the whitespace passes stand on: ``str.strip`` / ``rstrip`` / ``lstrip``, ``re``'s
    ``\\s`` and ``isspace`` take off the same 29 characters, over all 1,114,112 code points (lone
    surrogates included). (Passes on 0fcfdd7: it is about the standard library.)"""
    space = re.compile(r"\s")
    odd = []
    found = []
    for code in range(0x110000):
        ch = chr(code)
        views = (
            ch.isspace(),
            space.fullmatch(ch) is not None,
            ("x" + ch).rstrip() == "x",
            (ch + "x").lstrip() == "x",
            ch.strip() == "",
        )
        if len(set(views)) != 1:
            odd.append((hex(code), views))
        if views[0]:
            found.append(code)
    assert odd == []
    assert found == list(WHITE_CODE_POINTS) and len(found) == 29


#: The templates a white space character is put in: before and after a line end, at the ends of the
#: text, among others of its kind, between lines that are blank, as the one character of a line.
def _templates(w: str) -> list[str]:
    return [
        w,
        w * 3,
        "a" + w,
        w + "a",
        "a" + w + "b",
        "a" + w + "\nb",
        "a\n" + w + "\nb",
        "a\n" + w + "\n" + w + "\n" + w + "\nb",
        "a" + w * 4 + "\n\n\n" + w + "b",
        w + "\n" + w + "a" + w,
        "\n\n\n\n" + w + "a",
        "a" + w + "\r\nb" + w + "\rc" + w + "\n",
        w + "\r\n" + w + "\r" + w + "\n\n\n",
        "a\n\n" + w + "\n\nb",
        "  " + w + "\n  a",
    ]


@pytest.mark.parametrize("white", WHITE, ids=lambda w: f"U+{ord(w):04X}")
def test_a_white_space_character_is_tidied_as_plain_text_always_did_in_every_place(
    white: str,
) -> None:
    """Each of the 29 characters ``str.rstrip()`` takes off, in the places a line's end can be near
    it, tidied as the text is when it is not cut (the window of 64 Ki), whatever the window the
    text is cut in. The old-code comparison (0fcfdd7) was retired 2026-11-07: the answer
    for the 29 characters together is pinned by ``test_the_white_space_templates_are_tidied_as_
    recorded``."""
    for text in _templates(white):
        want = textconv.tidy_plain(text)
        assert plain_text(text, 1) == want
        for window in (1, 2, 3, 5):
            with windows(window):
                assert textconv.tidy_plain(text) == want, (text, window)


def _digest(texts: Iterator[str]) -> str:
    """A SHA-256 over the texts, each ended by a NUL (lone surrogates kept)."""
    sha = hashlib.sha256()
    for text in texts:
        sha.update(text.encode("utf-8", "surrogatepass") + b"\0")
    return sha.hexdigest()


def test_the_white_space_templates_are_tidied_as_recorded() -> None:
    """What ``tidy_plain`` gives for every template of every white space character, recorded on
    2026-11-07 from the code that the code of 0fcfdd7 was proven equal to."""
    got = _digest(textconv.tidy_plain(t) for w in WHITE for t in _templates(w))
    assert got == "236984773cb24260ce3aac5c6d687e19e08f1905ea2026ed0e24c1b451d2f65a"


def test_every_short_text_over_an_alphabet_of_white_space_is_tidied_as_recorded() -> None:
    """All 137,257 texts of up to six characters over: a letter, a space, a tab, a line feed, a
    carriage return, an em space and a vertical tab: their answers are as recorded (2026-11-07;
    they were those of the code of 0fcfdd7), and the same in windows of one, two and three
    characters (so that every cut between two characters is made)."""
    alphabet = ["a", " ", "\t", "\n", "\r", "\U00002003", "\x0b"]
    texts = ["".join(combo) for n in range(7) for combo in itertools.product(alphabet, repeat=n)]
    assert (
        _digest(textconv.tidy_plain(t) for t in texts)
        == "42ecef3fac7c275e9e0e4729c144d55182c3b0eb7dab23d86c5df56228d0d5c3"
    )
    for window in (1, 2, 3):
        with windows(window):
            assert (
                _digest(textconv.tidy_plain(t) for t in texts)
                == "42ecef3fac7c275e9e0e4729c144d55182c3b0eb7dab23d86c5df56228d0d5c3"
            )


TEXT_CORPUS = [
    "",
    "a",
    "\n",
    "\r\n",
    " \t \n",
    "hello",
    "hello\n",
    "  hello  \n  world  \n",
    "one\r\ntwo\rthree\nfour\r\n\r\nfive  \r\r\n",
    "a\n\n\n\nb\n\n\n\n\nc",
    "\n\n\nstarts blank\n\n\n\nends blank\n\n\n",
    "trailing spaces   \nand tabs\t\t\nand both \t \t\nand form feeds\x0c\x0c\nand NEL\x85\n",
    "ideographic\U00003000\U00003000\nem\U00002003\U00002003\nnbsp\xa0\xa0\nLS\U00002028\n"
    "PS\U00002029\nz",
    "\x0cform feed first\n",
    "tab\tinside\tthe\tline\t",
    "x" * 100_000,
    "x" * 100_000 + "\n" + "y" * 100_000,
    "word " * 50_000,
    " " * 100_000 + "x" + " " * 100_000,
    "x" + " " * 100_000 + "y",
    "x" + " " * 100_000 + "\ny",
    "\n" * 100_000,
    "\r\n" * 100_000,
    "a\n" * 100_000,
    "a \n" * 100_000,
    "a\n\n\n" * 50_000,
    "é€\U0001f600\n" * 50_000,
    "\U0001f600 \n\U00002003\n" * 30_000,
    "line one\r\nline two  \r\n\r\n\r\n\r\nline three\r\n",
]


def _repository_texts() -> list[str]:
    """The repository's own prose and code, as files and again with every line end CRLF and with a
    space before every line end: real text with trailing spaces, tabs, blank runs and non-ASCII."""
    texts: list[str] = []
    for path in sorted((REPO / "docs").glob("*.md"))[:30] + sorted(
        (TESTS / "sending").glob("test_send2_0*.py")
    ):
        text = path.read_text(encoding="utf-8")
        texts += [text, text.replace("\n", "\r\n"), text.replace("\n", " \n")]
    return texts


@pytest.mark.parametrize("window", [64, 4096, 65536])
def test_a_corpus_of_texts_is_tidied_as_recorded(window: int) -> None:
    """Hand-made texts (line ends of every kind, white space of every kind, runs of 100,000 of one
    thing): the answers are as recorded (2026-11-07; they were those of 0fcfdd7). The
    repository's own files, three ways each, change with the repository, so they are held to the
    answer of the whole text (no cut), in the window of the test."""
    with windows(window):
        got = _digest(textconv.tidy_plain(t) for t in TEXT_CORPUS)
        assert got == "a647514524d0b17857d40a881a9be8632c700c50db343c3b1377de358c2ca015"
        assert _digest(plain_text(t, 1) for t in TEXT_CORPUS) == got
    for text in _repository_texts():
        whole = textconv.tidy_plain(text)
        with windows(window):
            assert textconv.tidy_plain(text) == whole, text[:60]
            assert plain_text(text, 1) == whole


def test_every_code_point_in_every_place_of_a_line_is_tidied_as_recorded() -> None:
    """The property over the code points, exhaustively: every one of the 1,114,112 in four places of
    a line, as ONE text each (3.3 to 5.6 million characters), in 64 Ki windows for two of the places
    and windows of 7 for the others (so that no code point is always at an edge). Lone surrogates
    are in it. The answers are as recorded (2026-11-07; those of the code of 0fcfdd7)."""
    chars = [chr(code) for code in range(0x110000)]
    places = {
        "ends a line": ("".join(f"x{c}\n" for c in chars), 65536),
        "starts a line": ("".join(f"\n{c}x" for c in chars), 7),
        "alone on a line": ("".join(f"a\n{c}\nb" for c in chars), 65536),
        "between two spaces": ("".join(f"a {c} b\n" for c in chars), 7),
    }
    got = {}
    for place, (text, window) in places.items():
        with windows(window):
            got[place] = _digest(iter([textconv.tidy_plain(text)]))
    assert got == CODE_POINT_DIGESTS


#: Recorded 2026-11-07, from the output of the code the code of 0fcfdd7 was proven equal to.
CODE_POINT_DIGESTS = {
    "ends a line": "b394bd431e5c1ee35e14a5e4c29fb27a47a9d655186923dbd155e270fa649361",
    "starts a line": "ed7d1b7d1415468eb6e589206f25f777615a789d8fd726b437db40aeac9af278",
    "alone on a line": "8efd0425e20f1b08d99357626bb533a900b52b2f0d64b383ebeb9eebaead1b5b",
    "between two spaces": "069f3d0f28a3c0ac3b2b46ff240b91cd3d5c12f099fa68cc79d98a76b9f0cb8b",
}

SPECIALS = WHITE + [
    "a",
    "b",
    "é",
    "€",
    "\U0001f600",
    "x",
    "\ud800",
    "\udfff",
    "\U0000feff",
    "\U0000200b",
]
ANY_TEXT = st.one_of(
    st.lists(st.sampled_from(SPECIALS), max_size=60).map("".join),
    st.text(max_size=60),
    st.lists(st.integers(0, 0x10FFFF).map(chr), max_size=30).map("".join),
)
WINDOWS = st.sampled_from([1, 2, 3, 5, 8, 65536])


@settings(
    max_examples=600, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(text=ANY_TEXT, window=WINDOWS)
def test_property_a_text_of_any_code_points_is_tidied_the_same_in_any_window(
    text: str, window: int
) -> None:
    """Hypothesis over texts made of white space of every kind, letters of every width, and code
    points drawn from all of Unicode: the answer does not depend on the window that cuts the text
    anywhere. (Retired from a comparison with the code of 0fcfdd7, 2026-11-07.)"""
    whole = textconv.tidy_plain(text)
    with windows(window):
        assert textconv.tidy_plain(text) == whole


@settings(
    max_examples=600, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(text=ANY_TEXT, window=WINDOWS, data=st.data())
def test_property_the_text_is_only_cut_when_it_is_over_and_exactly_then(
    text: str, window: int, data: st.DataObject
) -> None:
    """``max_bytes``: the answer is the tidied text when its UTF-8 length is at most the bound and
    None when it is over, for bounds drawn around the length (the length itself, one under, one
    over, and zero), in windows that cut the text anywhere. The reading stops at the first moment
    the text written is over, and that text is the start of the answer: so None is never wrong.
    (Fails on 0fcfdd7: no ``max_bytes``.)"""
    want = textconv.tidy_plain(text)
    size = utf8_len(want)
    bound = data.draw(st.sampled_from([0, 1, max(size - 1, 0), size, size + 1, 2 * size + 3]))
    with windows(window):
        got = textconv.tidy_plain(text, max_bytes=bound)
    assert got == (want if size <= bound else None)


# ---- HTML ------------------------------------------------------------------------------------

HTML_CORPUS = [
    "",
    "plain text, no markup",
    "<p>one</p><p>two</p>",
    "<p>Hello <b>all</b>,</p>\n<p>caf&#233; &amp; co &nbsp; &lt;tag&gt;</p>",
    "<html><head><title>t</title><style>p { color: red }</style></head>"
    "<body><p>text</p></body></html>",
    "<script>alert(1)</script><p>after</p><style>x{}</style>",
    "<ul><li>a</li><li>b <a href='http://x.example/'>link</a></li>"
    "<li>c<ul><li>d</li></ul></li></ul>",
    "<ol><li>one</li><li>two</li><ol><li>nested</li></ol><li>three</li></ol>",
    "<table><tr><td>a</td><td>b</td></tr><tr><td>c</td><th>d</th></tr></table>",
    "<pre>  keep   this \n   as it is  \n\n\n\nand this</pre><p>after</p>",
    "<a href='http://x.example/'>http://x.example/</a> "
    "<a href='mailto:a@b.example'>a@b.example</a>",
    "<a href='tel:+123'>call</a> <a href='javascript:x'>no</a> <a>nothing</a> <a href=''>empty</a>",
    "<a href='http://x.example/'><b>bold link</b></a>",
    "<a href='http://x.example/'>unclosed anchor and then " + "<li>a</li>" * 500,
    "<a href='http://one.example/'>one <a href='http://two.example/'>two</a> three</a>",
    "a<br>b<br/>c<hr>d<br><br><br>e",
    "<div>a</div><div></div><div>b</div>\n\n\n<div>c</div>",
    "x < y and a<b and 1<2 and <3 and < and <<",
    "&bogus; &amp &#13; &#xA; &#x2003;x&#x2003; &lt;",
    "<!-- a comment --><!doctype html><?pi?><![CDATA[x]]>text<!-- unclosed",
    "<p>\U000000ad\U0000200b\U0000feff zero width\U0000200f</p><p>\xa0\xa0nbsp</p>",
    "<p>tabs\tand\nnewlines\r\nand\r  carriage returns</p>",
    "<center>c</center><h1>h</h1><blockquote>q</blockquote><figure>f</figure><address>a</address>",
    "<details><summary>s</summary>d</details><section><article>a</article></section>",
    "<template>hidden</template><title>skipped</title><textarea>t</textarea>",
    "<head>in head<body>in body",
    "<b></b>" * 1000,
    "<b>a</b>" * 5000,
    "<li>a</li>" * 5000,
    "<p>" + "word " * 20000 + "</p>",
    "<p>" + "\n" * 5000 + "</p>",
    "< < < < " * 3000,
    "<" * 3000,
    "<<<<a>>>>" * 500,
    "text" + "<" * 70000 + "a",
]


def _generated_page() -> str:
    """A generated report page of about 700 KB: a long table of linked rows with entities, inline
    markup, comments and nested lists, the shape of a page a tool writes rather than a person."""
    rows = []
    for i in range(2600):
        status = "passed" if i % 3 else "failed &amp; retried"
        rows.append(
            f'<tr id="r{i}"><td><a href="https://example.org/case/{i}">case {i}</a></td>'
            f'<td class="s{i % 5}">{status}</td><td>{"<b>bold</b> " * (i % 4)}text &lt;{i}&gt;'
            f"{'<br>' if i % 7 == 0 else ''}</td><td><!-- note {i} -->"
            f"<ul><li>one</li><li>two <i>{i % 11}</i></li></ul></td></tr>"
        )
    head = "<!DOCTYPE html><html><head><title>Report</title><style>td{padding:2px}</style></head>"
    return (
        f"{head}<body><h1>Report</h1><p>Rows: 2600.</p><table>{''.join(rows)}</table></body></html>"
    )


def _html_files(*, with_the_big_one: bool = True) -> list[str]:
    paths = sorted((TESTS / "web" / "mail" / "fixtures" / "hostile").glob("*.html"))
    texts = [path.read_text(encoding="utf-8", errors="replace") for path in paths]
    if with_the_big_one:
        texts.append(_generated_page())  # (a generated page, hundreds of KB)
    return texts


@pytest.mark.parametrize("feed", [3, 100, 32768], ids=lambda f: f"fed {f} at a time")
def test_a_corpus_of_html_is_converted_the_same_in_any_window(feed: int) -> None:
    """Hand-made markup that reaches every rule of the converter, the 14 hostile documents of the
    web tests and (but for the pieces of 3) a generated report page of hundreds of KB,
    with links and without, to the end and to a limit, whole and in pieces of 3 and 100
    characters, to text and to plain text: the answer is that of the sizes the server runs at (the
    feed apart: a limit stops after the piece it is in).
    (The comparison with the code of 0fcfdd7 was retired 2026-11-07: the answers of the
    server's sizes are recorded in ``test_html_is_converted_as_recorded``.)"""
    for markup in HTML_CORPUS + _html_files(with_the_big_one=feed > 3):
        with windows(textconv._WINDOW, _FEED=feed):  # (a limit stops after the piece it is in)
            whole = {
                (links, limit): textconv.html_to_text(markup, links=links, limit=limit)
                for links, limit in ((True, None), (False, None), (True, 100), (False, 40))
            }
        whole_plain = plain_text(markup, 2)
        with windows(7, _FEED=feed, _ESCAPE_WINDOW=11, _CHUNK=50, _STAGED_PIECES=3):
            for (links, limit), want in whole.items():
                got = textconv.html_to_text(markup, links=links, limit=limit)
                assert got == want, markup[:80]
            assert plain_text(markup, 2) == whole_plain, markup[:80]


def test_html_is_converted_as_recorded() -> None:
    """The sizes the server runs at (32 KiB pieces, windows of 64 Ki), on the documents of the
    corpus (the fixed ones, without the generated page), to text and to plain text:
    as recorded on 2026-11-07 from the code the code of 0fcfdd7 was proven equal to."""
    fixed = HTML_CORPUS + _html_files(with_the_big_one=False)
    assert (
        _digest(textconv.html_to_text(m) for m in fixed)
        == "87b2c67b188018920263c7297ada01b5fae9a9a703f8904a84f53f3110c11db5"
    )
    assert (
        _digest(plain_text(m, 2) for m in fixed)
        == "6bf23cde8e9206d081d819d6b5ecca7fdf326935f1b469e1b0c2f84da009cb28"
    )
    assert (
        _digest(textconv.html_to_text(m, links=False, limit=40) for m in fixed)
        == "d89d1f675277e6cd6a10d93057933ac780f24405bdd26093795e34092a9feab7"
    )


#: Every tag the converter has a rule for, and a few it has none for.
OPENING_TAGS = (
    "p div br li ul ol a pre td th tr table style script head body title b i span blockquote hr h1"
    " section template caption dl dt dd center textarea x-custom"
)
CLOSING_TAGS = (
    "p div li ul ol a pre td tr table style script head body title b i span blockquote h1 section"
    " template"
)
HTML_PIECES = (
    [f"<{tag}>" for tag in OPENING_TAGS.split()]  # noqa: SIM905
    + [f"</{tag}>" for tag in CLOSING_TAGS.split()]  # noqa: SIM905
    + [
        '<a href="http://x.example/">',
        '<a href="mailto:a@b.example">',
        '<a href=" https://y.example/z ">',
        '<a href="tel:+123">',
        "<a>",
        '<a href="javascript:x">',
        "<br/>",
        "<hr/>",
        "<img src=x>",
        "<!-- c -->",
        "<!-- unclosed",
        "<!doctype html>",
        "<![CDATA[x]]>",
        "<![foo]>",
        "<?pi?>",
        "<",
        "< ",
        "<<",
        "<3",
        "&",
        "&amp;",
        "&lt;",
        "&nbsp;",
        "&#13;",
        "&#10;",
        "&#x2003;",
        "&bogus;",
        "&amp",
        "\U000000ad",
        "\U0000200b",
        "\U0000feff",
        "\xa0",
    ]
    + [
        "text",
        "word ",
        " word",
        "a",
        "b c",
        "é€",
        "\U0001f600",
        "x\ny",
        "x\r\ny",
        "  ",
        "\t",
        "\n",
        "\n\n",
        "\n\n\n",
        "\r",
        "\U00002003",
        "\x0b",
        "\x0c",
        " \n ",
        "http://x.example/",
        "mailto:a@b.example",
    ]
)
MARKUP = st.lists(st.sampled_from(HTML_PIECES), max_size=40).map("".join)


@settings(
    max_examples=500, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    markup=MARKUP,
    feed=st.sampled_from([1, 2, 3, 5, 8, 13, 32768]),
    window=st.sampled_from([1, 2, 3, 7, 65536]),
    escape=st.sampled_from([1, 2, 3, 7, 65536]),
    chunk=st.sampled_from([1, 4, 65536]),
    staged=st.sampled_from([1, 2, 5, 4096]),
    links=st.booleans(),
    limit=st.sampled_from([None, None, 1, 5, 20, 200]),
)
# A "\r\n" inside <pre> that the feed cuts in two is one line end, not two (found by this test).
@example(
    markup="<pre><p>x\r\ny", feed=1, window=1, escape=1, chunk=1, staged=1, links=False, limit=None
)
@example(
    markup="<pre>x\r<!---->\ny",
    feed=1,
    window=1,
    escape=1,
    chunk=1,
    staged=1,
    links=True,
    limit=None,
)
def test_property_html_of_any_shape_is_converted_the_same_in_any_window(
    markup: str,
    feed: int,
    window: int,
    escape: int,
    chunk: int,
    staged: int,
    links: bool,
    limit: int | None,
) -> None:
    """Hypothesis over tag soup (every tag the converter has a rule for, anchors that close, nest
    and never close, stray ``<`` and ``&``, comments, declarations, character references, white
    space of every kind), with every size the conversion cuts a document by made small and
    varied: the pieces the parser is fed, the windows, the escape windows, the chunks and the
    staging of the extractor. ``html_to_text`` and ``plain_text`` give what they give at the sizes
    the server runs at (the feed apart: a limit stops after the piece it is in), to the character.
    (Retired from a comparison with the code of 0fcfdd7,
    2026-11-07.)"""
    with windows(textconv._WINDOW, _FEED=feed):  # (a limit stops after the piece it is in)
        whole = textconv.html_to_text(markup, links=links, limit=limit)
    whole_plain = plain_text(markup, 2)
    with windows(window, _FEED=feed, _ESCAPE_WINDOW=escape, _CHUNK=chunk, _STAGED_PIECES=staged):
        assert textconv.html_to_text(markup, links=links, limit=limit) == whole
        assert plain_text(markup, 2) == whole_plain


@settings(
    max_examples=500, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    markup=MARKUP,
    feed=st.sampled_from([1, 3, 32768]),
    window=st.sampled_from([1, 3, 65536]),
    data=st.data(),
)
def test_property_plain_text_within_is_plain_text_or_none_when_it_is_over(
    markup: str, feed: int, window: int, data: st.DataObject
) -> None:
    """``plain_text_within(body, kind, bound)`` is ``plain_text`` when that is at most ``bound``
    bytes of UTF-8 and None when it is over, for both kinds of Body and bounds around the length.
    The HTML is read only as far as the text written passes the bound, which is the start of the
    plain text whatever follows: so a comment over the cap is 120 for every document, and a text
    within it is the text. (Fails on 0fcfdd7: no ``plain_text_within``.)"""
    kind = data.draw(st.sampled_from([1, 2, None]))
    want = plain_text(markup, kind)
    size = utf8_len(want)
    bound = data.draw(st.sampled_from([0, 1, max(size - 1, 0), size, size + 1, 1 << 20]))
    with windows(window, _FEED=feed, _ESCAPE_WINDOW=3, _CHUNK=4, _STAGED_PIECES=2):
        got = meetings.plain_text_within(markup, kind, bound)
    assert got == (want if size <= bound else None)


@pytest.mark.parametrize("kind", [1, 2, None, 3, 4])
def test_plain_text_within_reads_the_other_kinds_as_plain_text_does(kind: int | None) -> None:
    """RTF and MIME Bodies yield nothing, whatever the bound; no kind at all is Type 1. (Fails on
    0fcfdd7: no ``plain_text_within``.)"""
    body = "<p>Hello</p>\n  there  "
    want = {1: "<p>Hello</p>\n  there", 2: "Hello\n\nthere", None: "<p>Hello</p>\n  there"}.get(
        kind, ""
    )
    assert meetings.plain_text_within(body, kind, 1000) == want
    assert meetings.plain_text_within(body, kind, 2) == (want if utf8_len(want) <= 2 else None)


def test_a_document_of_white_space_is_not_cut_short_by_the_raw_text_it_has_written() -> None:
    """Why the reading stops on the plain text that is certain and not on ``limit``: 20,000
    ``<br>`` write 20,000 line ends, which the plain text is none of (a run of blank lines is one
    blank line, and the ends of a text are cut off), and what follows them is the comment.
    ``html_to_text(markup, limit=...)`` stops once that many characters are written, and would
    have answered nothing (here: an empty text, a send with an empty comment) for a comment of
    ``after``; and for a document whose raw text passes the cap in white space, 120 for a comment
    within it. The bound in ``plain_text_within`` is on what has been written of the plain text
    itself. (Fails on 0fcfdd7: no ``plain_text_within``.)"""
    markup = "<br>" * 20_000 + "<p>after</p>"
    assert plain_text(markup, 2) == "after"
    assert textconv.html_to_text(markup, limit=1000) == "", "a stop on the raw text is wrong"
    assert meetings.plain_text_within(markup, 2, 1000) == "after"
    assert meetings.plain_text_within(markup, 2, 5) == "after"
    assert meetings.plain_text_within(markup, 2, 4) is None
    spaced = "<p>" + "&nbsp;" * 20_000 + "</p><p>after</p>" + "<br>" * 1000
    assert meetings.plain_text_within(spaced, 2, 5) == plain_text(spaced, 2) == "after"
    assert meetings.plain_text_within(spaced, 2, 4) is None


#: The documents the parser fails on (``BOOM`` in a piece it is fed), and what they are read as, by
#: the size of the pieces: in pieces of 32 Ki the marker is in the one piece and the document is
#: read again as a plain tag strip; in pieces of 5 characters the marker is cut in two for three of
#: them, which the parser digests (recorded 2026-11-07, from the code the code of 0fcfdd7
#: was proven equal to, text and plain text alike).
_FALLBACK_1 = "<p>before</p> a < b <script>x</script><b>bold</b> BOOM <p>after &amp; &lt;</p>"
_FALLBACK_4 = "x < y " * 5 + "BOOM <style>p{}</style>" + "<br>" * 4 + "z"
FALLBACKS: dict[str, dict[int, str]] = {
    _FALLBACK_1: {
        32768: "before  a < b  bold  BOOM  after & <",
        5: "before\n\na < b bold BOOM\n\nafter & <",
    },
    "BOOM": {32768: "BOOM", 5: "BOOM"},
    "<ul><li>a</li><li>b</li></ul>BOOM": {32768: "a  b  BOOM", 5: "\u2022 a\n\u2022 b\nBOOM"},
    _FALLBACK_4: {
        32768: "x < y x < y x < y x < y x < y BOOM     z",
        5: "x < y x < y x < y x < y x < y BOOM     z",
    },
}


@pytest.mark.parametrize("feed", [5, 32768])
@pytest.mark.parametrize("window", [1, 2, 7])
def test_html_the_parser_cannot_digest_falls_back_to_a_tag_strip(
    window: int, feed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parser raises (here on a marker; in 3.12.3 nothing in the wild does): the whole document
    is read again as a plain tag strip of the markup with its stray ``<`` escaped, not what the
    parser had written when it failed, to text and to plain text, bounded and not. (Fails on
    0fcfdd7: the windows and the new names; the fallback is the same. The comparison with that code
    was retired 2026-11-07: the strips are written out.)"""
    original = HTMLParser.feed

    def feed_or_fail(self: HTMLParser, data: str) -> None:
        if "BOOM" in data:
            raise AssertionError("the parser fails (injected by the test)")
        return original(self, data)

    monkeypatch.setattr(HTMLParser, "feed", feed_or_fail)
    with windows(window, _FEED=feed, _ESCAPE_WINDOW=3):
        for markup, wants in FALLBACKS.items():
            want = wants[feed]
            assert textconv.html_to_text(markup) == want, markup
            assert plain_text(markup, 2) == want, markup
            assert meetings.plain_text_within(markup, 2, 1000) == want
            assert meetings.plain_text_within(markup, 2, 1) == (
                want if utf8_len(want) <= 1 else None
            )


def test_html_to_text_still_never_raises_and_the_limit_still_stops_early() -> None:
    """Never raises, whatever it is given; and a ``limit`` stops the parser being fed: a document of
    10 MiB read to 500 characters is read for one piece of 32 Ki characters, not all 320. (Passes
    on 0fcfdd7: nothing about ``limit`` changed; the test holds the new reading to it.)"""
    calls: list[int] = []
    original = HTMLParser.feed

    def counting(self: HTMLParser, data: str) -> None:
        calls.append(len(data))
        return original(self, data)

    markup = repeat("<p>The quick brown fox.</p>\n", 10 * MIB)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(HTMLParser, "feed", counting)
        early = textconv.html_to_text(markup, limit=500)
    # (the limit is looked at after each piece the parser is fed: the first is 32 Ki characters)
    assert 500 <= len(early) <= 32768 and calls == [32768], (len(early), calls)
    for odd in ("\x00" * 10, "<" * 5, "&" * 5, "</>" * 5, "<a href=>" * 5, "<!-->" * 5):
        assert isinstance(textconv.html_to_text(odd), str)


# ---- The reading stops where the answer is known --------------------------------------------


def test_a_body_over_the_cap_is_read_for_the_cap_and_not_for_its_length() -> None:
    """A Type 1 Body of 32 MiB is read for 1 MiB and a little (a window), and a Type 2 Body for the
    markup it takes to write that much text; the work is the cap's, not the request's. (Fails on
    0fcfdd7: no ``plain_text_within``; it read all 32 MiB.)"""
    fed: list[int] = []
    window = textconv.TextTidy._window

    def counting(self: Any, x: str) -> None:
        fed.append(len(x))
        return window(self, x)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(textconv.TextTidy, "_window", counting)
        assert meetings.plain_text_within(repeat("ab\n", 32 * MIB), 1, CAP) is None
    assert sum(fed) < CAP + 2 * 65536, sum(fed)

    parsed: list[int] = []
    original = HTMLParser.feed

    def feeding(self: HTMLParser, data: str) -> None:
        parsed.append(len(data))
        return original(self, data)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(HTMLParser, "feed", feeding)
        body = repeat("<p>The quick brown fox jumps over the lazy dog.</p>\n", 32 * MIB)
        assert meetings.plain_text_within(body, 2, CAP) is None
    assert sum(parsed) < 2 * CAP + 65536, sum(parsed)


# --------------------------------------------------------------------------- #
# The conversions' own memory
# --------------------------------------------------------------------------- #


def peak_x(convert: Callable[[], Any], size: int) -> float:
    """The most Python memory ``convert()`` held above what was held before it, in multiples of
    ``size`` (``tracemalloc``)."""
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        kept = convert()
        peak = tracemalloc.get_traced_memory()[1] - base
        del kept
    finally:
        tracemalloc.stop()
    return peak / size


#: shape -> (the Body of ``n`` characters: its Type and its Data, ``n``). The HTML that costs a
#: second of CPU a MiB is 512 KiB long (memory is counted, and counting slows the parser several
#: times); the others are long enough that the 64 Ki windows the conversion works in are a small
#: part of it.
CONVERSION_SHAPES: dict[str, tuple[Callable[[int], tuple[int, str]], int]] = {
    "text of short lines": (lambda n: (1, repeat("ab\n", n)), 4 * MIB),
    "text of newlines": (lambda n: (1, "\n" * n), 4 * MIB),
    "text of lines with a space at the end": (lambda n: (1, repeat("ab \n", n)), 4 * MIB),
    "prose": (lambda n: (1, repeat(PROSE, n)), 4 * MIB),
    "HTML of list items": (lambda n: (2, repeat("<li>a</li>", n)), MIB // 2),
    "HTML of paragraphs": (lambda n: (2, repeat("<p>" + PROSE.strip() + "</p>\n", n)), MIB),
    "HTML of stray <": (lambda n: (2, repeat("< ", n)), 2 * MIB),
    "HTML of list items after an anchor that never closes": (
        lambda n: (2, "<a href='http://x.example/'>" + repeat("<li>a</li>", n)),
        MIB // 2,
    ),
}


def kind_is_html(shape: str) -> bool:
    return shape.startswith("HTML")


@pytest.mark.parametrize("shape", list(CONVERSION_SHAPES))
def test_the_conversion_to_plain_text_holds_at_most_three_times_its_input(shape: str) -> None:
    """``plain_text`` of 4 MiB of each shape of text and 0.5 to 2 MiB of each of HTML: at most 3 x
    the Body in memory, the item's target. It was up to 26 x: a string for every line, a string
    for every piece of text the parser wrote, a string for every stray ``<``, a copy of the text
    for each pass. (Fails on 0fcfdd7, but for the prose, which it held to 2.8 x: 20.1, 16.6 and
    25.8 x for the three texts of lines, 17.0, 4.9, 10.7 and 17.0 x for the HTML of list items,
    of paragraphs, of stray ``<`` and of list items after an anchor that never closes.)"""
    make, n = CONVERSION_SHAPES[shape]
    kind, body = make(n)
    assert peak_x(lambda: plain_text(body, kind), len(body)) <= 3.0, shape


@pytest.mark.parametrize("shape", [s for s in CONVERSION_SHAPES if kind_is_html(s)])
def test_html_to_text_holds_at_most_three_times_its_input(shape: str) -> None:
    """The converter every body surface shares (20 callers: the web, EAS and EWS bodies, iMIP),
    with its default links: at most 3 x in memory on the shapes above. (Fails on 0fcfdd7 for all
    four: 17.0 x for the list items and for the anchor that never closes, 10.7 x for the stray
    ``<``, 4.9 x for the paragraphs.)"""
    make, n = CONVERSION_SHAPES[shape]
    _, body = make(n)
    assert peak_x(lambda: textconv.html_to_text(body), len(body)) <= 3.0, shape


def test_a_body_over_the_cap_holds_no_more_than_the_cap_to_find_it_out() -> None:
    """``plain_text_within`` on bodies of 16 MiB, and on one of list items that stops after the
    markup of 64 KiB of text: what it holds is the cap's worth of text and a window or two (at most
    3 x the cap), whatever the length of the Body. (Fails on 0fcfdd7: no ``plain_text_within``.)"""
    for kind, body, cap in (
        (1, repeat("ab\n", 16 * MIB), CAP),
        (1, "\n" * (16 * MIB), CAP),
        (1, repeat(PROSE, 16 * MIB), CAP),
        (2, repeat("<p>" + PROSE.strip() + "</p>\n", 16 * MIB), CAP),
        (2, repeat("<li>a</li>", 2 * MIB), 64 * 1024),
    ):
        peak = peak_x(lambda b=body, k=kind, c=cap: meetings.plain_text_within(b, k, c), 1)
        assert peak <= 3 * cap + 4 * 65536, (kind, len(body), cap, peak)


# --------------------------------------------------------------------------- #
# 6. The peaks, with the gates' measure
# --------------------------------------------------------------------------- #


#: The shapes the brief names, as ``(Type of the Body, the Data, the cap)``. The two that are dense
#: in tags are refused after the markup that writes 1 MiB of text: 8 MiB of ``<b>a</b>``, which is 8
#: s of CPU at full speed and 40 s under the memory counter, so their cap is lowered to 64 KiB here
#: (the report's run, ``PYX_FORWARDEES_MIB=60``, is at the real cap): the memory they ask for is
#: the same.
def _shapes(n: int) -> dict[str, tuple[str, str, int | None, str]]:
    return {
        "ab\\n, Type 1": ("1", repeat("ab\n", n), None, "status 120"),
        "newlines, Type 1": ("1", "\n" * n, None, "ok"),
        "ordinary prose, Type 1": ("1", repeat(PROSE, n), None, "status 120"),
        "ab\\n, Type 2": ("2", repeat("ab\n", n), None, "status 120"),
        "newlines, Type 2": ("2", "\n" * n, None, "ok"),
        "ordinary prose, Type 2": (
            "2",
            repeat("<p>" + PROSE.strip() + "</p>\n", n),
            None,
            "status 120",
        ),
        "<b>a</b>, Type 2": ("2", repeat("<b>a</b>", n), 64 * 1024, "status 120"),
        "<li>a</li>, Type 2": ("2", repeat("<li>a</li>", n), 64 * 1024, "status 120"),
        "stray <, Type 2": ("2", repeat("< ", n), None, "status 120"),
    }


SHAPE_NAMES = list(_shapes(10))

#: A refused body, or one sent with a comment of nothing: at most this many times its size.
REFUSED_X = 3.0


async def post(client: Any, url: str, wire: bytes) -> str:
    from sending.test_one_reading import EAS_HEADERS

    response = await client.post(url, data=wire, headers=EAS_HEADERS)
    assert response.status == 200
    payload = await response.read()
    if not payload:
        return "ok"
    from pyexchangeserver.eas.wbxml import decode

    status = decode(payload).find("Status")
    return f"status {status.text}" if status is not None else "?"


async def a_big_request(
    rig: Rig, kind: str, comment: str, client_id: str = "fw-big"
) -> tuple[str, bytes]:
    """A phone (after a warm-up forward) and the Forwardees request for ``comment``, encoded before
    anything is counted, as the gates build theirs."""
    client = rig.client
    assert client is not None
    env = sc.Env(rig.world.factory, rig.world.read_factory, client, [])
    phone = EasClient(client, username=ALICE, password="pw", device_id="phone-1")
    fid, mid = await sc.calendar_item(env, phone)
    warm = sc.forwardees_request(fid, mid, "fw-warm", "Come to the planning meeting.\n")
    assert await phone.send("SmartForward", warm) is None
    return eas_request(
        "SmartForward", sc.forwardees_request(fid, mid, client_id, comment, kind=kind)
    )


@pytest.mark.parametrize("shape", SHAPE_NAMES)
@big_body
async def test_a_refused_body_peaks_at_three_times_its_size_or_less(
    shape: str, rig_for: Callable[[str, int], Awaitable[Rig]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Forwardees request whose Body is ``BODY_MIB`` MiB of ``shape``, measured as the gates
    measure a send (Python's memory and SQLite's together, statement by statement, from just before
    the request is posted; the request built before the count): the most it held at once is at most
    3 x the Body. The request's own decode is 2 x (the document and the text), and the conversion is
    the cap's, whatever the length. Seven of the shapes are refused (120) and the two of newlines
    are sent with a comment of nothing, as on 0fcfdd7. (Fails on 0fcfdd7: 21.2, 18.0 and 3.7 x for
    the three of Type 1, 3.0, 3.0 and 6.0 x for ``ab\\n``, newlines and prose of Type 2, and 12.0 x
    for the stray ``<``. Not run there for the two dense in tags, which the counter slows to
    minutes; the scratch harness measured them at 16 MiB: 3.0 x for ``<b>a</b>`` and 18.9 x for
    ``<li>a</li>``, with their write locks held for 110 to 170 s at 60 MiB.)"""
    kind, body, cap, answer = _shapes(BODY_MIB * MIB)[shape]
    if cap is not None:
        monkeypatch.setattr(sendmail, "FORWARDEES_COMMENT_MAX_BYTES", cap)
    rig = await rig_for("ews_sendonly", 1)
    url, wire = await a_big_request(rig, kind, body)
    size = len(body)
    del body
    answers: list[str] = []

    async def run() -> None:
        answers.append(await post(rig.client, url, wire))

    measured = await measure(run, [rig.world.engine, rig.world.read_engine])
    assert answers == [answer], shape
    multiple = measured.at_once / size
    assert multiple <= REFUSED_X, f"{shape}: {multiple:.2f} x the Body ({measured})"


@big_body
async def test_two_refused_bodies_at_once_peak_at_three_times_each(
    rig_for: Callable[[str, int], Awaitable[Rig]],
) -> None:
    """Two phones post a Body of ``BODY_MIB`` MiB of short lines at the same moment: together at
    most 2 x 3 x a Body (each is refused after the cap's worth of text; the two conversions share
    the two slots). (Fails on 0fcfdd7: each holds the write lock for its conversion, seconds, and
    the other's write gave up at the busy timeout: HTTP 500; at 2 x 21 x the Body if it had not.)"""
    rig = await rig_for("ews_sendonly", 1)
    client = rig.client
    assert client is not None
    env = sc.Env(rig.world.factory, rig.world.read_factory, client, [])
    requests = []
    for n in (1, 2):
        phone = EasClient(client, username=ALICE, password="pw", device_id=f"phone-{n}")
        fid, mid = (
            await sc.calendar_item(env, phone) if n == 1 else (requests[0][2], requests[0][3])
        )
        warm = sc.forwardees_request(fid, mid, f"fw-warm-{n}", "Come.\n")
        assert await phone.send("SmartForward", warm) is None
        body = repeat("ab\n", BODY_MIB * MIB)
        url, wire = eas_request(
            "SmartForward", sc.forwardees_request(fid, mid, f"fw-big-{n}", body)
        )
        requests.append((url, wire, fid, mid))
        del body
    size = BODY_MIB * MIB
    answers: list[str] = []

    async def run() -> None:
        answers.extend(
            await asyncio.gather(*(post(client, url, wire) for url, wire, _fid, _mid in requests))
        )

    measured = await measure(run, [rig.world.engine, rig.world.read_engine])
    assert answers == ["status 120", "status 120"]
    assert measured.at_once <= 2 * REFUSED_X * size, f"{measured.at_once / size:.2f} x one Body"


@big_body
async def test_a_forwardees_send_at_the_cap_peaks_no_higher_than_it_did(
    rig_for: Callable[[str, int], Awaitable[Rig]],
) -> None:
    """A comment of exactly 1 MiB of lines of 37 characters, sent: against the message it stores, no
    higher than the 18 x the cap allows (16.3 x measured there). What is left over the
    3 x is the parse layer's reading of the Sent copy's text part (14 x of it, one string object
    for every line), which this test does not touch. (Passes on 0fcfdd7.)"""
    from sending.test_gates import peak_of_send
    from sending.test_untested_paths import make_forwardees_send

    rig = await rig_for("ews_sendonly", 1)
    send = await make_forwardees_send(rig, sc.comment_of_bytes(CAP))
    peak = await peak_of_send(send, rig.world)
    assert peak.message > CAP
    assert peak.multiple <= 18.0, peak.describe()


# --------------------------------------------------------------------------- #
# 7. The bytes sent and stored, against the code before
# --------------------------------------------------------------------------- #

#: The tables of digests the code before recorded, pinned so that none is edited to make a test
#: pass: ``GOLDEN21`` (edac5cb) and ``GOLDEN19``'s Forwardees rows (080f1e0), as they stand on
#: 0fcfdd7. They are asserted by their own tests (``test_forwardees_cap.py``,
#: ``test_untested_paths.py``) on this code; this holds the tables themselves. Both tables were
#: recorded again on fc2b107, on purpose: a calendar item is stored read since the read-flag fix,
#: and is_read on the IPM.Appointment rows is the only difference from the dumps of the code before.
TABLE_DIGESTS = {"GOLDEN21": "9fcd7cd8f27692bb", "GOLDEN19 / eas_forwardees": "76b008802f0b726b"}


def _table_digest(table: dict[Any, str]) -> str:
    rows = sorted(f"{key}={value}" for key, value in table.items())
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()[:16]


def test_the_digests_of_the_code_before_are_the_ones_that_were_recorded() -> None:
    """The seven digests of the cap test and the 18 Forwardees digests of the untested-paths test
    are the rows that were recorded on edac5cb and 080f1e0, and no row was added, removed or
    changed to make a test pass. (Passes on 0fcfdd7; fails on any edit of a table.)"""
    from sending.test_forwardees_cap import GOLDEN21
    from sending.test_untested_paths import GOLDEN19

    forwardees = {key: value for key, value in GOLDEN19.items() if key[0] == "eas_forwardees"}
    assert len(GOLDEN21) == 7 and len(forwardees) == 18
    assert _table_digest(GOLDEN21) == TABLE_DIGESTS["GOLDEN21"]
    assert _table_digest(forwardees) == TABLE_DIGESTS["GOLDEN19 / eas_forwardees"]


#: ``PYX_GOLDEN_DIR=<dir>`` records instead of asserting (see ``test_forwardees_cap.py``):
#: run on a ``git archive`` of 0fcfdd7 with this file, it is how ``GOLDEN24`` was made.
GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")

#: The comments of ``GOLDEN24`` by name: ``(the Body's Type, the Data)``. Each puts a rule of the
#: conversions into the message that is sent: the digest covers the wire message, the queue, the
#: Sent copy's rows and the answer.
SHAPES_24: dict[str, Callable[[], tuple[str, str]]] = {
    "an HTML list and a link": lambda: (
        "2",
        "<html><body><p>Agenda</p><ul><li>one</li><li>two <a href='http://x.example/a'>site</a>"
        "</li></ul><table><tr><td>a</td><td>b</td></tr></table></body></html>",
    ),
    "HTML of ordered lists and preformatted text": lambda: (
        "2",
        "<ol><li>one<ol><li>nested</li></ol></li><li>two</li></ol>"
        "<pre>  kept   \n  as it is\n\n\n\n</pre><p>end</p>",
    ),
    "HTML with entities, nbsp, zero width and an unclosed anchor": lambda: (
        "2",
        "<p>caf&eacute; &amp; co&nbsp;&nbsp;x \U0000200b\U000000ad</p>"
        "<a href='https://y.example/z'>link <b>bold</b>",
    ),
    "HTML with stray less-than signs and a comment": lambda: (
        "2",
        "<p>a < b and 1<2 and <3</p><!-- gone --><p>c</p>",
    ),
    "HTML of a style, a script and a head": lambda: (
        "2",
        "<html><head><title>t</title><style>p{}</style></head><body><script>x()</script>"
        "<p>seen</p></body></html>",
    ),
    "HTML long enough to be fed in several pieces": lambda: ("2", html_with_words(120_000)),
    "text with trailing spaces and tabs and blank runs": lambda: (
        "1",
        "first line   \n\t\nsecond\t \n\n\n\n\nthird  \n   \n\n\nlast line  \n\n\n",
    ),
    "text with every kind of white space": lambda: (
        "1",
        "form\x0cfeed \x0c\nNEL\x85\nem\U00002003\U00002003\nideographic\U00003000\n"
        "LS\U00002028\nPS\U00002029\nvt\x0b\nnbsp\xa0\xa0\nx",
    ),
    "text with CR LF and lone CR line ends": lambda: (
        "1",
        "one\r\ntwo\rthree\n\r\n\r\nfour   \r\r\r\nfive",
    ),
    "text of several windows with white space across their edges": lambda: (
        "1",
        ("x" * 65534 + "  \n" + "y" * 65530 + " \r\n\r\n\r\n") * 3 + "z",
    ),
    "a text of a third of a megabyte of short lines": lambda: ("1", repeat("ab \n\n\n", 350_000)),
    "a Body with no Type": lambda: ("", "No type, so text.  \n\n\n  end"),
}

#: shape -> the digest of what the code before the item (0fcfdd7) stored and sent.
GOLDEN24: dict[str, str] = {
    "an HTML list and a link": "e45daf4bb596a9079abe7e0d",
    "HTML of ordered lists and preformatted text": "90a658c13339debf5203e165",
    "HTML with entities, nbsp, zero width and an unclosed anchor": "a3706bed8f5646b838e28a50",
    "HTML with stray less-than signs and a comment": "c522db0b4cc579fed981d3bc",
    "HTML of a style, a script and a head": "863cf96636800a616c27eb58",
    "HTML long enough to be fed in several pieces": "e362daa72bd32be68fca68e4",
    "text with trailing spaces and tabs and blank runs": "a8eaeb112467d882c55e86db",
    "text with every kind of white space": "792fcedd95b2de42902e8105",
    "text with CR LF and lone CR line ends": "217de2dfa6e905c2194be615",
    "text of several windows with white space across their edges": "7e3cc3477a9c661f1d03a834",
    "a text of a third of a megabyte of short lines": "0b5bd07efc074059a18a218a",
    "a Body with no Type": "fe98841459267d6508896d9d",
}


async def run_case_24(
    shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """One shape in a fresh world: what ``test_forwardees_cap.run_case_21`` makes of a
    Forwardees forward (the answer, the warnings, everything stored and queued)."""
    kind, comment = SHAPES_24[shape]()
    monkeypatch.setattr("pyexchangeserver.meetings._now_compact", lambda: "20261015T080000Z")
    with sc.scenario_world(tmp_path, monkeypatch) as (env, logs):
        client = await sc.with_servers(env)
        try:
            phone = EasClient(client, username=sc.ALICE, password=sc.PASSWORD, device_id="phone-1")
            fid, mid = await sc.calendar_item(env, phone)
            request = sc.forwardees_request(fid, mid, "fw-1", comment, kind=kind or "1")
            if not kind:  # (no Type element at all)
                body = request.find("Body")
                assert body is not None
                body.children = [c for c in body.children if c.tag != "Type"]
            answers = [sc._status(await phone.send("SmartForward", request))]
        finally:
            await client.close()
        return {"answer": answers, "logs": sorted(logs), **sc.dump_world(env.factory)}


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in text.lower()).strip("-")


@pytest.mark.parametrize("shape", list(SHAPES_24))
@big_body
async def test_a_forward_is_stored_and_sent_as_the_code_before_stored_and_sent_it(
    shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Forwardees forward of an appointment with the comment ``shape`` names (lists, links,
    tables, preformatted text, entities, stray ``<``, a body in several pieces; white space of
    every kind, CR and LF, a text cut by the windows at its white space; no Type): the wire
    message, the queue, the rows of the Sent copy and the answer, digested. The digests are those
    of 0fcfdd7, where they were recorded. (Passes on 0fcfdd7: it is the code after that is held to
    them.)"""
    result = await run_case_24(shape, tmp_path, monkeypatch)
    assert result["answer"] == ["ok"], result["answer"]
    digest = sc.digest(result)
    if GOLDEN_DIR:
        out = Path(GOLDEN_DIR)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{_slug(shape)}.json").write_text(
            json.dumps(result, indent=1, sort_keys=True, default=str), encoding="utf-8"
        )
        with open(out / "golden24.txt", "a", encoding="utf-8") as table:
            table.write(f'    "{shape}": "{digest}",\n')
        return
    assert GOLDEN24, "the digests of the code before the item have not been recorded"
    assert digest == GOLDEN24[shape], f"{shape}: {digest}"


def test_every_shape_has_its_digest_and_every_digest_its_shape() -> None:
    """A shape added without being recorded on 0fcfdd7 fails here, and so does a digest whose shape
    is gone. (Passes on 0fcfdd7 once recorded.)"""
    assert set(GOLDEN24) == set(SHAPES_24)
