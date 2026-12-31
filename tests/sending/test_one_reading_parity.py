"""What a client or a sender sees is the code before the one reading's again.

The independent review of the one reading compared it with the code before it (c7ece7f) over
tens of thousands of messages and found the rows and the wire bytes equal, bar nine places (D1 to
D9) where the reading answered otherwise than c7ece7f's delivery, its door or its web Send had.
This module pins each of them, with c7ece7f's own answer as the oracle: ``before_prepare_delivery``
is c7ece7f's ``prepare_delivery`` verbatim (built of the functions that still read the bytes as
received), and the door's oracle is the check that is still there (``HeaderLimits.check``), which
this item leaves as it was.

* D1, D2, D4: a message whose header words had to be defanged (a word that decodes to a line break,
  NUL or another control character) has its iMIP answers, its automatic-mail guard and its TNEF
  entity read from the bytes as received, as c7ece7f's delivery read them, and not from the tree of
  the defanged words (``prepare_delivery``, a delivery, the SMTP inbound handler).
* D5, D3b: the parts limit refuses everything c7ece7f refused, with c7ece7f's error; a boundary
  only the readers of the server find is still counted (D3a, judged); a
  Content-Type compat32 cannot read is accepted as the readers read it (D6). The common path (every
  shape of the GOLDEN scenarios, 8 MiB of photos) is one parse and never makes the old check.
* D7: no skeleton is kept of a draft whose header words were defanged, and the web's send then
  writes the bytes ``finalize_for_send`` wrote.
* D9: a copy whose header block holds a line the parser pushes back into the body is read in full.
* the runs of base64 lines are on with this interpreter, and a change of the standard library's
  private internals turns them off, once, at import.

Names the item adds are used where they are needed (never at import), so that each test fails by
itself on the code before it.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import random
import subprocess
import sys
import textwrap
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest

import one_reading_scenarios as sc
import tnef_builder as tb
from pyexchangeserver.content import tnef
from pyexchangeserver.content.headerguard import (
    DEFAULT_POLICY,
    HeaderLimits,
    MessageLimitError,
    check_mime_structure,
    parse_bytes,
)
from pyexchangeserver.content.imip import _is_automatic, read_calendar
from pyexchangeserver.content.mime import (
    HEADER_BREAKS,
    HEADER_CONTROLS,
    TNEF_CONTENT_TYPES,
    ParsedAttachment,
    parse_message,
)
from pyexchangeserver.delivery import (
    PreparedDelivery,
    ReceivedNote,
    build_tnef_expansion,
    deliver,
    prepare_delivery,
    store_delivery,
)
from pyexchangeserver.oof import _suppresses_auto_reply
from pyexchangeserver.store import session_scope

CRLF = b"\r\n"
KIB = 1 << 10
MIB = 1 << 20


# --------------------------------------------------------------------------- #
# The oracle: c7ece7f's prepare_delivery
# --------------------------------------------------------------------------- #


def c7ece7f_top_level_tnef(raw: bytes) -> ParsedAttachment | None:
    """``tnef.top_level_tnef`` as it was at c7ece7f, verbatim: a look at the first 64 KiB of the
    bytes as received for a literal ``tnef`` or ``winmail.dat``, then a parse of
    them. A later change altered that function (it is the reading's now: D1b); the oracle of this
    file keeps the old one, so that it stays c7ece7f's."""
    head_ = raw[:65536].lower()
    if not (b"tnef" in head_ or b"winmail.dat" in head_):
        return None
    message = parse_bytes(raw, DEFAULT_POLICY)
    if message.is_multipart() or message.get_content_maintype() == "text":
        return None
    name = message.get_filename() or "attachment"
    if message.get_content_type() not in TNEF_CONTENT_TYPES and name.lower() != "winmail.dat":
        return None
    payload = message.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return None
    return ParsedAttachment(name, message.get_content_type(), None, False, payload)


def before_prepare_delivery(raw_mime: bytes) -> PreparedDelivery:
    """``delivery.prepare_delivery`` as it was at c7ece7f, verbatim: the parse of the message, the
    iMIP answers read from the bytes as received (``read_calendar``), the received note with the
    TNEF entity found in the bytes as received (``unwrapped_copy`` with c7ece7f's
    ``top_level_tnef``), and OOF's loop guard. All of it is built of the functions that still read
    ``raw_mime`` itself, but the TNEF finder, which that change touched (above)."""
    parsed = parse_message(raw_mime)
    calendar = read_calendar(raw_mime)
    reading, outcome = tnef.unwrapped_copy(parsed, raw_mime, top_of=c7ece7f_top_level_tnef)
    note = None
    if outcome.unwrapped or outcome.opaque:
        expansion = build_tnef_expansion(raw_mime, outcome, reading) if outcome.unwrapped else None
        note = ReceivedNote(reading, outcome, expansion)
    suppresses: bool | None
    try:
        suppresses = _suppresses_auto_reply(raw_mime, calendar.method)
    except Exception:  # noqa: BLE001 - as c7ece7f's
        suppresses = None
    return PreparedDelivery(
        raw=raw_mime,
        parsed=parsed,
        request=calendar.request,
        cancellation=calendar.cancellation,
        counter=calendar.counter,
        reply=calendar.reply,
        suppresses_auto_reply=suppresses,
        received_note=note,
    )


def before_inbound_prepare(raw_mime: bytes, *, reading: Any = None, fallback: Any = None) -> Any:
    """:func:`before_prepare_delivery` where the SMTP handler asks for a reading it may share."""
    del reading, fallback
    return before_prepare_delivery(raw_mime)


# --------------------------------------------------------------------------- #
# D1, D2, D4: the messages whose header words had to be defanged
# --------------------------------------------------------------------------- #

HEAD = (
    b"From: alice@example.com\r\nTo: bob@example.com\r\nSubject: s\r\n"
    b"Message-ID: <defang-1@example.com>\r\nDate: Wed, 14 Oct 2026 10:00:00 +0000\r\n"
    b"MIME-Version: 1.0\r\n"
)
CALENDAR = (
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//review//EN\r\nMETHOD:REQUEST\r\n"
    b"BEGIN:VEVENT\r\nUID:u1@example.com\r\nDTSTAMP:20260101T100000Z\r\nDTSTART:20260110T100000Z\r\n"
    b"DTEND:20260110T110000Z\r\nSUMMARY:Review\r\nORGANIZER:mailto:alice@example.com\r\n"
    b"ATTENDEE:mailto:bob@example.com\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
)


def b64lines(data: bytes, width: int = 76) -> bytes:
    text = base64.b64encode(data)
    return CRLF.join(text[at : at + width] for at in range(0, len(text), width)) + CRLF


def one_tnef_entity(
    *,
    subject: str = "tnef",
    content_type: str = "application/octet-stream",
    disposition: str | None,
    stream: bytes,
) -> bytes:
    """A message that is nothing but one entity: base64, CRLF, ``stream`` as its body."""
    head = HEAD.replace(b"Subject: s", f"Subject: {subject}".encode())
    fields = f"Content-Type: {content_type}\r\nContent-Transfer-Encoding: base64\r\n"
    if disposition is not None:
        fields += f"Content-Disposition: {disposition}\r\n"
    return head + fields.encode() + CRLF + b64lines(stream)


#: A TNEF that is unwrapped whole (a file and a body), and one whose embedded message is not
#: extracted, so that the original part is kept beside its file.
VALID_TNEF = tb.tnef(tb.file_attachment("a.txt", b"hello" * 2000), legacy_body=b"body text\x00")
UNWRAPPED = tb.tnef(tb.file_attachment("a.txt", b"A"))
KEPT = tb.tnef(
    tb.file_attachment("a.txt", b"A"),
    tb.raw_attachment(
        tb.prop_long(tb.PR_ATTACH_METHOD, 5), tb.prop_object(tb.PR_ATTACH_DATA, b"nested")
    ),
)


def tnef_name(word: str) -> str:
    return f'attachment; filename="=?utf-8?q?{word}?="'


def auto_submitted(word: str) -> bytes:
    """A meeting request from its organizer whose ``Auto-Submitted`` is this encoded word."""
    return (
        HEAD
        + f"Auto-Submitted: =?utf-8?q?{word}?=\r\n".encode()
        + b"Content-Type: text/calendar; charset=utf-8; method=REQUEST\r\n\r\n"
        + CALENDAR
    )


def method_word(word: str) -> bytes:
    """A single-part invitation whose VCALENDAR has no METHOD line: the iMIP method is the
    ``method=`` of its Content-Type, an encoded word."""
    return (
        HEAD
        + b"Content-Type: text/calendar; charset=utf-8; "
        + f'method="=?utf-8?q?{word}?="\r\n\r\n'.encode()
        + CALENDAR.replace(b"METHOD:REQUEST\r\n", b"")
    )


#: The inputs of the review (D1a, D1b with =01/=08/=1B, D2, D4) and, as controls, the same shapes
#: whose words need no defanging.
REVIEW_INPUTS: dict[str, bytes] = {
    "D1a: a TNEF that cannot be read, its file name a word that decodes to CR LF": (
        one_tnef_entity(
            content_type="application/ms-tnef",
            disposition=tnef_name("a=0D=0Ab.dat"),
            stream=b"not tnef" * 3000,
        )
    ),
    **{
        f"D1b: a TNEF named win{word}mail.dat, 'tnef' in the Subject": one_tnef_entity(
            disposition=tnef_name(f"win={word}mail.dat"), stream=VALID_TNEF
        )
        for word in ("01", "08", "1B")
    },
    **{
        f"D2: Auto-Submitted =?utf-8?q?{word}?=": auto_submitted(word)
        for word in ("no=00", "no=01", "No=00")
    },
    **{
        f'D4: method="=?utf-8?q?{word}?=", no METHOD line': method_word(word)
        for word in ("REQ=01UEST", "CAN=08CEL", "REQ=0AUEST")
    },
}
#: What the reading is NOT to change: words that need no defanging, and a control character that
#: the answer does not depend on.
CONTROL_INPUTS: dict[str, bytes] = {
    "control: Auto-Submitted no": auto_submitted("no"),
    "control: Auto-Submitted no=0B (a VT, which strip() takes off)": auto_submitted("no=0B"),
    "control: method REQUEST": method_word("REQUEST"),
    "control: a TNEF named winmail.dat": one_tnef_entity(
        disposition=tnef_name("winmail.dat"), stream=VALID_TNEF
    ),
}

#: The shapes of a message that is one winmail.dat (the orchestrator's scratch pin test of item
#: 2-07a, generalised): every spelling of its name, a header word that decodes to a line break in
#: the name or the Subject.
LINE_BREAK_NAME = tnef_name("win=0Amail.dat")
SHAPE_DEFAULTS: dict[str, Any] = {
    "subject": "Notes",
    "content_type": "application/ms-tnef",
    "disposition": 'attachment; filename="winmail.dat"',
}
SHAPES: dict[str, dict[str, Any]] = {
    "a plain name": {},
    "the name in the type only": {
        "content_type": 'application/ms-tnef; name="winmail.dat"',
        "disposition": None,
    },
    "no name": {"disposition": None},
    "an RFC 2231 name": {"disposition": "attachment; filename*=utf-8''winmail.dat"},
    "an encoded word as the name": {"disposition": tnef_name("winmail.dat")},
    "an encoded line break in the name": {"disposition": LINE_BREAK_NAME},
    "an encoded CR LF in the name": {"disposition": tnef_name("win=0D=0Amail.dat")},
    "an encoded line break in the type's name": {
        "content_type": 'application/ms-tnef; name="=?utf-8?q?win=0Amail.dat?="',
        "disposition": None,
    },
    "an encoded line break in the subject": {"subject": "=?utf-8?q?two=0Alines?="},
    "the vnd type": {"content_type": "application/vnd.ms-tnef"},
    "an octet stream named winmail.dat": {"content_type": "application/octet-stream"},
}
SHAPE_INPUTS: dict[str, bytes] = {
    f"{shape}: {label}": one_tnef_entity(stream=stream, **{**SHAPE_DEFAULTS, **fields})
    for shape, fields in SHAPES.items()
    for label, stream in (("unwrapped", UNWRAPPED), ("kept", KEPT))
}

ALL_INPUTS: dict[str, bytes] = {**REVIEW_INPUTS, **CONTROL_INPUTS, **SHAPE_INPUTS}

#: The inputs on which the total-reading change deliberately differs from c7ece7f, in one thing: the
#: TNEF entity of a message that is nothing but one winmail.dat is the one the tree of the defanged
#: header words has, the tree ``parse_message`` is made from, and no longer a second reading of the
#: bytes as received behind a prefilter. A message that is one winmail.dat only the defang makes so
#: (D1b) is unwrapped, where c7ece7f lost it; and the name of a part left opaque (D1a) or kept
#: beside its files (the kept shapes whose name is a word that decodes to a line break) is the
#: defanged one, with no line break in it. Everything else of these messages is c7ece7f's, to the
#: byte (``test_item_2_23_changes_only_the_tnef_entity_of_these_messages``), and every other input
#: is as c7ece7f made it.
FIXED_BY_2_23 = {
    "D1a: a TNEF that cannot be read, its file name a word that decodes to CR LF",
    *(f"D1b: a TNEF named win{word}mail.dat, 'tnef' in the Subject" for word in ("01", "08", "1B")),
    "an encoded line break in the name: kept",
    "an encoded CR LF in the name: kept",
    "an encoded line break in the type's name: kept",
}
assert set(ALL_INPUTS) >= FIXED_BY_2_23


@pytest.mark.parametrize("name", list(ALL_INPUTS))
def test_prepare_delivery_prepares_a_message_as_c7ece7f_did(name: str) -> None:
    """``prepare_delivery`` of a message with header words that had to be defanged is what c7ece7f
    made of it (the parse of the defanged words, but the iMIP answers and the automatic-mail guard
    read from the bytes as received). Fails on the code before the one reading for D1a, D1b,
    D2 (no=00, no=01, No=00), D4 (REQ=01UEST) and the shapes whose name is a line break. The TNEF
    entity is not one of those answers, so the received note of the inputs in
    :data:`FIXED_BY_2_23` is set aside (the test after the next says what it is)."""
    raw = ALL_INPUTS[name]
    now, before = prepare_delivery(raw), before_prepare_delivery(raw)
    if name in FIXED_BY_2_23:
        now = dataclasses.replace(now, received_note=None)
        before = dataclasses.replace(before, received_note=None)
    assert now == before


@pytest.mark.parametrize("name", list(ALL_INPUTS))
def test_a_reading_answers_about_the_bytes_as_received(name: str) -> None:
    """The reading's answers (the iMIP method and extracts, whether the message is automatic mail)
    are what ``read_calendar`` and ``_is_automatic`` make of ``raw`` itself, which this item leaves
    as they are. D4's ``CAN=08CEL`` and ``REQ=0AUEST`` differ only in the iMIP method, which
    ``prepare_delivery`` does not keep: this is where they fail on the code before the one
    reading, with the other inputs of D1, D2, D4. The TNEF entity is c7ece7f's
    ``top_level_tnef`` of ``raw`` for every input but those in :data:`FIXED_BY_2_23`, where it is
    ``top_level_tnef`` of today's, the reading's own, which finds it. The total-reading change
    makes one thing of it for all of them: its NAME is the defanged one, the name of the tree
    every row of the message is made from (a name that holds a line break or another control
    character, which a header word decodes to, is read without it; the three ``unwrapped``
    shapes of a name with a line break are the inputs whose entity c7ece7f found with the line
    break in its name, and which reach no row)."""
    from pyexchangeserver.content.reading import MessageReading

    raw = ALL_INPUTS[name]
    reading = MessageReading.of(raw)
    assert reading.calendar() == read_calendar(raw)
    assert reading.automatic == _is_automatic(parse_bytes(raw, DEFAULT_POLICY))
    found = reading.top_tnef(raw)
    expected = tnef.top_level_tnef(raw) if name in FIXED_BY_2_23 else c7ece7f_top_level_tnef(raw)
    assert (found is None) == (expected is None)
    if name in SHAPE_INPUTS or name in FIXED_BY_2_23:
        assert expected is not None, "every shape of the pin test is one TNEF entity"
    if found is not None and expected is not None:
        defanged = HEADER_CONTROLS.sub("", HEADER_BREAKS.sub(" ", expected.name))
        assert (found.name, found.content_type, found.content_id, found.is_inline) == (
            defanged,
            expected.content_type,
            expected.content_id,
            expected.is_inline,
        )
        assert found.content == expected.content


def test_the_attachment_that_c7ece7f_lost_is_unwrapped() -> None:
    """D1b, fixed by the total reading. A message that is one octet stream named
    ``win<SOH>mail.dat`` (a word that decodes to a control character) was no TNEF to c7ece7f's
    ``top_level_tnef`` (the name is read from the bytes as received), while ``parse_message``
    reads the defanged name, ``winmail.dat``, and drops the attachment: so c7ece7f lost it, and
    so did the first one-reading code (D1b stayed lost, a known limitation then). Now the entity
    is the one the tree of the defanged words has, the one ``parse_message`` dropped: delivery
    and ``reparse-mail`` (which agree again) unwrap it, with all
    three control characters of the review."""
    from pyexchangeserver.admin.reparse import delivery_reading

    for word in ("01", "08", "1B"):
        raw = REVIEW_INPUTS[f"D1b: a TNEF named win{word}mail.dat, 'tnef' in the Subject"]
        assert c7ece7f_top_level_tnef(raw) is None, "c7ece7f did not find the entity"
        prepared = prepare_delivery(raw)
        assert prepared.parsed.attachments == []
        assert prepared.received_note is not None and prepared.received_note.outcome.unwrapped == 1
        assert [a.name for a in prepared.received_note.parsed.attachments] == ["a.txt"]
        reparsed, outcome = delivery_reading(raw)
        assert outcome.unwrapped == 1 and [a.name for a in reparsed.attachments] == ["a.txt"]


@pytest.mark.parametrize("name", sorted(FIXED_BY_2_23))
def test_item_2_23_changes_only_the_tnef_entity_of_these_messages(name: str) -> None:
    """Of the messages in :data:`FIXED_BY_2_23`, everything c7ece7f's delivery made is what it made,
    but the received note, and the note differs in the entity alone: c7ece7f's lost it (D1b, which
    is unwrapped now), or named a part that stays opaque or beside its files from the bytes as
    received (a line break, a control character in the name), where the reading names it from the
    defanged words, as it names every attachment."""
    from pyexchangeserver.content.mime import HEADER_BREAKS, HEADER_CONTROLS

    raw = ALL_INPUTS[name]
    now, before = prepare_delivery(raw), before_prepare_delivery(raw)
    assert dataclasses.replace(now, received_note=None) == dataclasses.replace(
        before, received_note=None
    )
    assert now.received_note is not None
    if name.startswith("D1b"):
        assert before.received_note is None and now.received_note.outcome.unwrapped == 1
        return
    assert before.received_note is not None

    def names(note: Any) -> list[tuple[str, bytes]]:
        return [(a.name, a.content) for a in note.parsed.attachments] + [
            (a.name, a.content) for a, _why in note.outcome.opaque
        ]

    def defanged(text: str) -> str:
        return HEADER_CONTROLS.sub("", HEADER_BREAKS.sub(" ", text))

    assert [(defanged(n), c) for n, c in names(before.received_note)] == names(now.received_note)
    assert names(before.received_note) != names(now.received_note)
    assert now.received_note.outcome.unwrapped == before.received_note.outcome.unwrapped


@pytest.mark.parametrize("shape", ["a plain name", "an encoded line break in the name"])
def test_a_kept_winmail_dat_is_stored_under_the_name_of_the_tree_every_row_is_made_from(
    shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scratch pin test, as the total reading reads it: delivered, the kept part's row has
    the name the tree of the defanged words gives it (as every attachment of the message has),
    beside the file it held. c7ece7f's ``top_level_tnef`` gave it the name of the bytes as
    received, with the line break of the word in it, where the word decodes to one: that name
    reached no client cleanly, and it is no longer stored."""
    raw = SHAPE_INPUTS[f"{shape}: kept"]
    before = c7ece7f_top_level_tnef(raw)
    assert before is not None
    with (
        sc.scenario_world(tmp_path, monkeypatch) as (env, _logs),
        session_scope(env.factory) as session,
    ):
        item = deliver(session, sc.mailbox_of(session, sc.BOB), raw)
        names = [a.name for a in sorted(item.attachments, key=lambda a: a.attach_number)]
    assert ("\n" in before.name) == (shape == "an encoded line break in the name")
    assert names == [before.name.replace("\n", " "), "a.txt"]
    assert "\n" not in names[0]


@pytest.mark.parametrize(
    "name", [n for n in ALL_INPUTS if n not in CONTROL_INPUTS and n not in FIXED_BY_2_23]
)
def test_a_delivery_of_such_a_message_stores_what_c7ece7f_stored(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows of a delivery (the item and its class, recipients, attachments, properties, and
    the calendar the meeting request makes) are the rows c7ece7f's delivery made."""
    raw = ALL_INPUTS[name]

    def stored(prepare: Callable[[bytes], PreparedDelivery], where: str) -> dict[str, Any]:
        (tmp_path / where).mkdir()
        with sc.scenario_world(tmp_path / where, monkeypatch) as (env, _logs):
            with session_scope(env.factory) as session:
                store_delivery(session, sc.mailbox_of(session, sc.BOB), prepare(raw))
            return sc.dump_world(env.factory)

    assert stored(prepare_delivery, "now") == stored(before_prepare_delivery, "before")


@pytest.mark.parametrize("name", [n for n in REVIEW_INPUTS if n not in FIXED_BY_2_23])
async def test_the_smtp_handler_delivers_such_a_message_as_c7ece7f_did(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Port 25 reads a message once at the end of DATA and carries the reading to the delivery; a
    message whose header words were defanged is read again there, and the rows are c7ece7f's. (The
    oracle is the handler with ``prepare_delivery`` as c7ece7f made it.)"""
    from pyexchangeserver.smtp import inbound

    raw = ALL_INPUTS[name]

    async def delivered(where: str, prepare: Any = None) -> dict[str, Any]:
        (tmp_path / where).mkdir()
        with sc.scenario_world(tmp_path / where, monkeypatch) as (env, _logs):
            if prepare is not None:
                monkeypatch.setattr(inbound, "prepare_delivery", prepare)
            await sc.inbound(env, raw)
            dump = sc.dump_world(env.factory)
        # (the trace headers the handler writes carry the clock: not part of what is compared)
        for item in dump["items"]:
            item.pop("mime", None)
            item.pop("size", None)
        return dump

    now = await delivered("now")
    before = await delivered("before", before_inbound_prepare)
    assert now["items"], "the message was delivered"
    assert now == before


# --------------------------------------------------------------------------- #
# D9: a copy whose header block holds a line the parser pushes back into the body
# --------------------------------------------------------------------------- #

RAW1 = b"Subject: s\nFrom a@b Mon Jan  1 00:00:00 2026\n\nbody\n"
RAW2 = b"Subject: s\nFrom c@d Tue Feb  2 00:00:00 2026\n\nbody\n"


def test_a_copy_whose_unix_from_is_the_last_header_line_is_read_in_full() -> None:
    """D9. The parser takes a ``From `` line that ends the header block "for the first line of the
    body" and puts it back in front of the body: the body of RAW1 is ``From a@b...\\nbody\\n`` and
    that of RAW2 is not the same. A reading of one is not the reading of the other."""
    from pyexchangeserver.content.reading import MessageReading

    first, fresh = MessageReading.of(RAW1), MessageReading.of(RAW2)
    assert first.parsed.body_text == "From a@b Mon Jan  1 00:00:00 2026\nbody\n"
    assert fresh.parsed.body_text == "From c@d Tue Feb  2 00:00:00 2026\nbody\n"
    assert first.reading_of(RAW2) is None
    assert prepare_delivery(RAW2, reading=first) == prepare_delivery(RAW2)
    assert prepare_delivery(RAW2, reading=first).parsed.body_text == fresh.parsed.body_text


@pytest.mark.parametrize(
    "raw",
    [
        b"Subject: s\nFrom a@b\n\nbody\n",
        b"Subject: s\nFrom a@b",
        b"Subject: s\r\nFrom a@b Mon\r\n\r\nbody\r\n",
        b"To: a@b\nFrom a@b Mon Jan  1 00:00:00 2026\r\n",
        b"Subject: s\nnot a header\n\nbody\n",
        b"Subject: s\nnot a header either",
        b"just a body, no header block\n",
    ],
    ids=[
        "LF",
        "no line end",
        "CRLF",
        "at the end",
        "a non-field line",
        "no blank line",
        "no header",
    ],
)
def test_no_reading_is_shared_where_the_parser_pushes_a_line_back(raw: bytes) -> None:
    """The same for every line the parser pushes back into the body: no copy is read from the
    reading of such a message (and none is read as such a copy), and the copy is read in full."""
    from pyexchangeserver.content.headerguard import body_offset
    from pyexchangeserver.content.reading import MessageReading

    assert body_offset(raw) is None
    first = MessageReading.of(raw)
    assert first.reading_of(raw) is None
    clean = b"Subject: s\n\nbody\n"
    assert MessageReading.of(clean).reading_of(raw) is None


def test_a_message_with_a_first_unix_from_line_is_shared_as_it_was() -> None:
    """The first line of a header block, a ``From `` line, is the message's envelope line, taken
    off: the body is what follows the blank line, and copies are read from the reading."""
    from pyexchangeserver.content.headerguard import body_offset
    from pyexchangeserver.content.reading import MessageReading

    mbox = b"From a@b Mon Jan  1 00:00:00 2026\nSubject: s\n\nbody\n"
    assert body_offset(mbox) == len(mbox) - len(b"body\n")
    again = mbox.replace(b"Subject: s", b"Subject: t")
    shared = MessageReading.of(mbox).reading_of(again)
    assert shared is not None
    assert shared.parsed == MessageReading.of(again).parsed


def real_body_start(raw: bytes) -> int | None:
    """Where the parser's body really begins: -1 when its payload is not the end of ``raw``."""
    from email.parser import BytesFeedParser
    from email.policy import Compat32

    parser = BytesFeedParser(policy=Compat32())
    parser.feed(raw)
    message: Any = parser.close()
    payload = message._payload
    if not isinstance(payload, str):
        return None
    body = payload.encode("ascii", "surrogateescape")
    if body == b"":
        return len(raw)
    return len(raw) - len(body) if raw.endswith(body) else -1


BLOCK_LINES = [
    b"Subject: hello", b"To: a@b", b"X-Long: abc", b"Content-Type: text/plain", b" continuation",
    b"\tcontinuation2", b"From a@b Mon Jan  1 00:00:00 2026", b"From: x@y", b": nothing",
    b"Sub ject: bad", b"just text", b"", b"", b"--B", b"QUJDREVGR0hJSktM", b"X:y", b"X :y",
    b"From ", b"From", b"\xe9: latin", b"Name\x00: nul", b"=", b" ",
]  # fmt: skip


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_body_offset_is_never_an_offset_that_is_not_the_parsers(seed: int) -> None:
    """The classifier of the review (random header-like blocks: field lines, continuations,
    unix-from lines, junk, blank lines, in CRLF, LF and CR): wherever ``body_offset`` gives an
    offset it is where the parser's body begins, and wherever the parser's payload is not the end
    of the bytes (it dropped the blank line after a last ``From `` line) it gives None."""
    from pyexchangeserver.content.headerguard import body_offset

    rng = random.Random(seed)
    ends = [b"\r\n", b"\n", b"\r", b"\r\n", b"\n"]
    offsets = nones = 0
    for _ in range(8000):
        raw = b"".join(
            rng.choice(BLOCK_LINES) + rng.choice(ends) for _ in range(rng.randrange(0, 9))
        )
        if rng.random() < 0.3 and raw:
            raw = raw.rstrip(b"\r\n")
        want, got = real_body_start(raw), body_offset(raw)
        if want is None:
            continue
        if got is None:
            nones += 1
            continue
        offsets += 1
        assert got == want, (raw, got, want)
    assert offsets > 1000 and nones > 1000, "the corpus has blocks on both sides"


def test_a_header_block_that_ends_in_a_blank_line_has_its_offset() -> None:
    from pyexchangeserver.content.headerguard import body_offset

    for ending in (b"\r\n", b"\n", b"\r"):
        head = b"Subject: s" + ending + b"To: a@b" + ending + ending
        assert body_offset(head + b"body") == len(head)
        assert body_offset(head) == len(head)
    assert body_offset(b"Subject: s\r\nTo: a@b") == len(b"Subject: s\r\nTo: a@b")
    assert body_offset(b"") == 0
    assert body_offset(b"\r\nbody") == 2


# --------------------------------------------------------------------------- #
# D5, D3b: the parts limit refuses everything c7ece7f refused
# --------------------------------------------------------------------------- #


def six(content_type: str, boundary: str = "XX", parts: int = 6) -> bytes:
    """A message of ``parts`` text parts whose top-level Content-Type is ``content_type``."""
    body = "".join(f"--{boundary}\r\nContent-Type: text/plain\r\n\r\nx\r\n" for _ in range(parts))
    return (
        "From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: 1.0\r\n"
        f"Content-Type: {content_type}\r\n\r\n{body}--{boundary}--\r\n"
    ).encode("latin-1")


def what_was_refused(call: Callable[[], object]) -> tuple[Any, ...] | None:
    """The limit error a call raises: its type, numbers and words (c7ece7f's, to the byte)."""
    try:
        call()
    except MessageLimitError as refused:
        return (
            type(refused),
            refused.what,
            refused.size,
            refused.limit,
            refused.args,
            str(refused),
        )
    return None


def at_the_door(raw: bytes, limits: HeaderLimits) -> tuple[Any, ...] | None:
    """What the ingress points that make the reading say (EAS SendMail, EWS CreateItem, SMTP
    DATA): the reading made with the check on the way."""
    from pyexchangeserver.content.reading import MessageReading

    return what_was_refused(partial(MessageReading.of, raw, limits=limits))


def c7ece7f_check(raw: bytes, limits: HeaderLimits) -> tuple[Any, ...] | None:
    """What c7ece7f's door said: ``HeaderLimits.check``, which this item leaves as it was."""
    return what_was_refused(partial(limits.check, raw))


#: Boundaries that compat32 reads and the readers of the server do not: an unquoted boundary with a
#: space or one of ``= / : ? ( ) , @ < > [ ] \ " '`` in it, its RFC 2231 forms. c7ece7f counted the
#: entities behind them; the one reading read the message as one entity.
COMPAT32_ONLY = {
    "= and _": ("multipart/mixed; boundary=----=_Part_1_2.3", "----=_Part_1_2.3"),
    "= and -": ("multipart/mixed; boundary=Apple-Mail=_ABC-123", "Apple-Mail=_ABC-123"),
    "a space": ("multipart/mixed; boundary=a b", "a b"),
    "a quote": ("multipart/mixed; boundary=b'q", "b'q"),
    "an RFC 2231 form with a space": ("multipart/mixed; boundary*=us-ascii''a b", "a b"),
    "a trailing space and semicolon": ("multipart/mixed; boundary=a b ; ", "a b"),
    "a slash": ("multipart/mixed; boundary=a/b", "a/b"),
    "a colon": ("multipart/mixed; boundary=a:b", "a:b"),
    "a question mark": ("multipart/mixed; boundary=a?b", "a?b"),
    "parentheses": ("multipart/mixed; boundary=a(b)c", "a(b)c"),
    "a comma": ("multipart/mixed; boundary=a,b", "a,b"),
    "an at sign": ("multipart/mixed; boundary=a@b", "a@b"),
    "angle brackets": ("multipart/mixed; boundary=a<b>c", "a<b>c"),
    "square brackets": ("multipart/mixed; boundary=a[b]c", "a[b]c"),
}  # fmt: skip


@pytest.mark.parametrize("name", list(COMPAT32_ONLY))
def test_a_boundary_only_compat32_finds_still_counts_at_the_door(name: str) -> None:
    """D3b. c7ece7f counted the entities behind such a boundary and refused a message over the
    limit; the one reading read the message as one entity and let it in. The door refuses
    it again, with c7ece7f's error. Fails on the code before the one reading."""
    content_type, boundary = COMPAT32_ONLY[name]
    raw = six(content_type, boundary)
    limits = HeaderLimits(max_parts=3)
    refused = c7ece7f_check(raw, limits)
    assert refused is not None and refused[1:4] == ("parts", 4, 3), "c7ece7f refused it"
    assert at_the_door(raw, limits) == refused
    # (and a message that is within the limit is let in)
    assert at_the_door(raw, HeaderLimits(max_parts=7)) is None


#: What the readers of the server find and compat32 does not (judged, kept): the door
#: refuses a message over the limit that way, where c7ece7f counted one entity.
READER_ONLY = {
    "a comment after the parameters": 'multipart/mixed; boundary="XX" (a comment)',
    "a comment between them": 'multipart/mixed; (c) boundary="XX"',
    "a comment in the value": "multipart/mixed; boundary=(c)XX",
    "an encoded word as the boundary": 'multipart/mixed; boundary="=?us-ascii?q?XX?="',
    "no semicolon between the parameters": 'multipart/mixed; boundary="XX" x=y',
    "a comma for the semicolon": 'multipart/mixed; boundary="XX", charset=utf-8',
    "a NUL after the boundary": 'multipart/mixed; boundary="XX"\x00',
    "a backslash in a quoted boundary": 'multipart/mixed; boundary="\\XX"',
    "a second boundary with no semicolon": 'multipart/mixed; boundary="XX" boundary="OTHER"',
}


@pytest.mark.parametrize("name", list(READER_ONLY))
def test_a_boundary_only_the_readers_find_is_still_refused_at_the_door(name: str) -> None:
    """D3a, the stricter direction, kept (judged): c7ece7f's check counted one entity, the
    readers of the server read the parts, and a message over the limit is refused at the door
    instead of stored and read cut short."""
    raw = six(READER_ONLY[name])
    limits = HeaderLimits(max_parts=3)
    assert c7ece7f_check(raw, limits) is None
    refused = at_the_door(raw, limits)
    assert refused is not None and refused[0].__name__ == "MimePartsLimitError"
    assert refused[1:4] == ("parts", 4, 3)


def test_an_encoded_word_in_the_type_counts_as_the_readers_count_it() -> None:
    """D3a, the type: ``multipart/=?us-ascii?q?digest?=`` is a digest to the readers (parts with no
    Content-Type are messages: 13 entities for 6 parts) and a plain unknown type to compat32 (7)."""
    body = "".join("--XX\r\n\r\nx\r\n" for _ in range(6)) + "--XX--\r\n"
    raw = (
        "From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: 1.0\r\n"
        f"Content-Type: multipart/=?us-ascii?q?digest?=; boundary=XX\r\n\r\n{body}"
    ).encode()
    limits = HeaderLimits(max_parts=10)
    assert c7ece7f_check(raw, limits) is None
    refused = at_the_door(raw, limits)
    assert refused is not None and refused[1:4] == ("parts", 11, 10)


def budget_message(*, nested_parts: int = 600) -> bytes:
    """40 parts with distinct 30 KB Content-Type values (they spend the 1 MiB budget of the linear
    reader), then a part that is a multipart of ``nested_parts`` parts whose Content-Type holds 600
    characters of parameters before its boundary: the reader reads it as its first 512."""
    big = [
        b"Content-Type: text/plain; x=" + b"%05d" % n + b"a" * 29990 + CRLF + CRLF + b"body"
        for n in range(40)
    ]
    inner = (
        b"".join(
            b"--IN\r\nContent-Type: text/plain\r\n\r\np%d\r\n" % n for n in range(nested_parts)
        )
        + b"--IN--\r\n"
    )
    late = b"Content-Type: multipart/mixed; x=" + b"b" * 600 + b'; boundary="IN"\r\n\r\n' + inner
    parts = [*big, late]
    return (
        b"From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
        + b"".join(b"--B\r\n" + part + CRLF for part in parts)
        + b"--B--\r\n"
    )


def beyond_the_field_cut() -> bytes:
    """A Content-Type of 40 KB whose boundary comes after 40000 characters of parameters: the
    readers keep the first 32 KB of a field (``FIELD_READ_CHARS``)."""
    parts = b"".join(b"--B\r\nContent-Type: text/plain\r\n\r\np%d\r\n" % n for n in range(30))
    return (
        b"From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: multipart/mixed; x="
        + b"b" * 40000
        + b'; boundary="B"\r\n\r\n'
        + parts
        + b"--B--\r\n"
    )


NO_FIELD_LIMITS = {"max_bytes": 0, "max_field_bytes": 0, "max_fields": 0}


@pytest.mark.parametrize(
    ("make", "limits", "words"),
    [
        (budget_message, {}, "MIME entity count of 501 exceeds the limit of 500"),
        (budget_message, {"max_parts": 50}, "MIME entity count of 51 exceeds the limit of 50"),
        (
            beyond_the_field_cut,
            {**NO_FIELD_LIMITS, "max_parts": 4},
            "MIME entity count of 5 exceeds the limit of 4",
        ),
        (beyond_the_field_cut, {}, "header field of 40047 exceeds the limit of 32768"),
    ],
    ids=[
        "linear budget, default limits",
        "linear budget, 50 entities",
        "past 32 KB, 4 entities",
        "past 32 KB, default",
    ],
)  # fmt: skip
def test_the_door_refuses_what_the_header_reading_caps_hid_from_it(
    make: Callable[[], bytes], limits: dict[str, int], words: str
) -> None:
    """D5. A boundary behind the cut of the bounded header reader (the first 32 KB of a field; the
    first 512 characters of one met after the linear reader's 1 MiB budget is spent) is one the
    reader does not find and compat32 does. c7ece7f refused these messages; the one reading let
    them in. Fails on the code before it (the last case, a header limit, was never in question:
    both refuse it)."""
    raw = make()
    lim = HeaderLimits(**limits)
    refused = c7ece7f_check(raw, lim)
    assert refused is not None and refused[5] == words
    assert at_the_door(raw, lim) == refused


def test_the_budget_message_within_the_limit_is_let_in() -> None:
    """The same message with a nested multipart that fits (30 parts) is within the limit of c7ece7f
    and let in, and read as it always was."""
    raw = budget_message(nested_parts=30)
    assert c7ece7f_check(raw, HeaderLimits()) is None
    assert at_the_door(raw, HeaderLimits()) is None
    from pyexchangeserver.content.reading import MessageReading

    assert MessageReading.of(raw, limits=HeaderLimits()).parsed == parse_message(raw)


def test_a_content_type_compat32_cannot_read_is_accepted_as_the_readers_read_it() -> None:
    """D6, kept (the orchestrator's judgement): a parameter written in both its ``x*=`` and its
    ``x*0=`` form is a bare ``TypeError`` out of the standard library to compat32. c7ece7f's door
    raised it (out of the SMTP handler); the door reads the message as the readers read
    it, and accepts it. ``HeaderLimits.check``, which three other places call, raised it until item
    2-23 (``test_kept_faults.py``): it takes that for no answer of compat32's and lets
    the readers' count decide, so it accepts the message too, and refuses it past the limit as the
    door does. The old check itself (``check_mime_structure``), the oracle of this file, still
    raises."""
    from pyexchangeserver.content.reading import MessageReading

    raw = six('multipart/mixed; boundary="XX"; x*=y; x*0=z')
    with pytest.raises(TypeError, match="not supported between instances"):
        check_mime_structure(raw, 500, HeaderLimits())
    HeaderLimits().check(raw)
    assert what_was_refused(partial(HeaderLimits(max_parts=3).check, raw)) == at_the_door(
        raw, HeaderLimits(max_parts=3)
    )
    assert at_the_door(raw, HeaderLimits()) is None
    assert MessageReading.of(raw, limits=HeaderLimits()).parsed == parse_message(raw)


# -- the old check is made only where the two readers can disagree ---------------------------------


@pytest.fixture
def old_checks(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The sizes of the messages ``check_mime_structure`` (compat32, a parse of its own) runs on."""
    from pyexchangeserver.content import headerguard

    sizes: list[int] = []
    real = headerguard.check_mime_structure

    def counting(raw: bytes, *args: Any, **kwargs: Any) -> None:
        sizes.append(len(raw))
        real(raw, *args, **kwargs)

    monkeypatch.setattr(headerguard, "check_mime_structure", counting)
    return sizes


def read_for_the_door(raw: bytes, limits: HeaderLimits | None = None) -> None:
    from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
    from pyexchangeserver.content.reading import MessageReading

    with contextlib.suppress(MessageLimitError):
        MessageReading.of(raw, limits=limits or DEFAULT_LIMITS)


def test_the_old_check_is_never_run_on_the_shapes_of_the_golden_scenarios(
    old_checks: list[int],
) -> None:
    """The common path: a note, photos, HTML with inline images, a calendar invitation, a
    winmail.dat, bare LF and lone CR line ends, long folded headers, 8-bit headers, a message at
    the entity limit and one past it, a part header past its limit. Each is read once, checked on
    the way, and compat32 is not asked. The one exception is by design: a message whose header
    words had to be defanged is checked as it was received (``limits.check`` of its own bytes, as
    c7ece7f checked it), and the one of the corpus holds no entity to count: nothing is parsed."""
    for name, make in sc.SHAPES.items():
        old_checks.clear()
        read_for_the_door(make())
        expected = 1 if name == "a word that decodes to a line break" else 0
        assert len(old_checks) == expected, name


def test_eight_mib_of_photos_is_one_parse_and_never_the_old_check(old_checks: list[int]) -> None:
    """The same at 8 MiB: one whole-message parse (``assert_whole_parses``), and compat32 not
    asked."""
    from write_lock_probe import lock_probe

    raw = sc.photos(count=9, each=int(8 * MIB / 9 * 3 / 4))
    assert len(raw) > 8 * MIB
    with lock_probe() as probe:
        read_for_the_door(raw)
    probe.assert_whole_parses(1)
    assert old_checks == []


#: Content-Types both readers read alike: the spellings of the review's grammar that they agree on,
#: and what real mail writes (with the boundary the parts are cut at).
READ_ALIKE = {
    "plain": ('multipart/mixed; boundary="XX"', "XX"),
    "upper case": ('MULTIPART/Mixed; Boundary="XX"', "XX"),
    "folded": ('multipart/mixed;\r\n boundary="XX"', "XX"),
    "unquoted": ("multipart/mixed; boundary=XX", "XX"),
    "spaces around the equal sign": ('multipart/mixed ; boundary = "XX"', "XX"),
    "an RFC 2231 boundary": ("multipart/mixed; boundary*=us-ascii''XX", "XX"),
    "an RFC 2231 boundary in two parts": ("multipart/mixed; boundary*0=X; boundary*1=X", "XX"),
    "a quoted boundary with = and _": (
        'multipart/alternative; boundary="----=_Part_123_456.789"; charset=utf-8',
        "----=_Part_123_456.789",
    ),
    "a related type and its start": (
        'multipart/related; type="text/html"; boundary="b1_abcdef"; start="<root@x>"',
        "b1_abcdef",
    ),
    "a report": (
        'multipart/report; report-type=delivery-status; boundary="9jxsPFA5p3P2qPhR"',
        "9jxsPFA5p3P2qPhR",
    ),
    "a signed message": (
        'multipart/signed; micalg=pgp-sha256; protocol="application/pgp-signature"; boundary="s"',
        "s",
    ),
    "an Apple Mail boundary": (
        'multipart/mixed; boundary="Apple-Mail=_ABC-123"',
        "Apple-Mail=_ABC-123",
    ),
}


@pytest.mark.parametrize("name", list(READ_ALIKE))
def test_the_usual_spellings_of_a_content_type_are_read_once(
    name: str, old_checks: list[int]
) -> None:
    """A Content-Type both readers read alike is read once, and compat32 is not asked."""
    content_type, boundary = READ_ALIKE[name]
    read_for_the_door(six(content_type, boundary))
    assert old_checks == []


def two_content_types() -> bytes:
    return six("multipart/mixed; boundary=XX").replace(
        b"Content-Type: multipart/mixed; boundary=XX\r\n",
        b"Content-Type: multipart/mixed; boundary=XX\r\nContent-Type: text/plain\r\n",
    )


#: Where the two readers can disagree: (the message, the limits it is read at).
CAN_DISAGREE: dict[str, tuple[Callable[[], bytes], dict[str, int]]] = {
    "a boundary only compat32 finds": (lambda: six("multipart/mixed; boundary=a b", "a b"), {}),
    "a boundary only the readers find": (
        lambda: six(READER_ONLY["a comment after the parameters"]),
        {},
    ),
    "compat32 cannot read it": (lambda: six('multipart/mixed; boundary="XX"; x*=y; x*0=z'), {}),
    "a multipart type of more than 1 KiB": (
        lambda: six("multipart/mixed; x=" + "b" * 2000 + '; boundary="XX"'),
        {},
    ),
    "a field cut at 32 KB": (beyond_the_field_cut, {**NO_FIELD_LIMITS, "max_parts": 4}),
    # (two Content-Type fields were here up to a later change: every reader asks the entity for its
    # first field, so a second is no doubt and the old check is not run for it:
    # ``test_text_shapes.py``, ``test_a_second_content_type_is_no_doubt...``)
    "the linear budget spent": (budget_message, {}),
}


@pytest.mark.parametrize("name", list(CAN_DISAGREE))
def test_the_old_check_is_run_where_the_two_readers_can_disagree(
    name: str, old_checks: list[int]
) -> None:
    """(a) a Content-Type cut by the bounded reader, (b) a Content-Type that compat32 reads as
    another type or boundary than the reader does, or that it cannot read: compat32's check is
    made, once more. (Two of them in one entity were a case up to a later change: see there.)"""
    make, limits = CAN_DISAGREE[name]
    read_for_the_door(make(), HeaderLimits(**limits))
    assert len(old_checks) == 1, name


def test_compat32_is_asked_for_a_long_multipart_boundary_once_and_not_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Asking compat32 for the boundary of a long type field is quadratic in the field (30 KB of
    semicolons: 0.2 s), and c7ece7f's check paid it for every multipart entity of a message. The
    door asks for those once, by the check it makes then, and not a second time for its own
    comparison of the readers' answers: the cost of a hostile message is c7ece7f's, not twice it."""
    from email.message import Message
    from email.policy import Compat32

    nests = 6
    parts = b"".join(
        b"--OUT\r\nContent-Type: multipart/mixed; x=" + b";" * 1500 + b'; boundary="N%d"\r\n\r\n'
        b"--N%d\r\nContent-Type: text/plain\r\n\r\nx\r\n--N%d--\r\n" % (n, n, n)
        for n in range(nests)
    )
    raw = (
        b'From: a@example.com\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="OUT"'
        b"\r\n\r\n" + parts + b"--OUT--\r\n"
    )
    real = Message.get_boundary
    asked: list[int] = []

    def counting(self: Message, failobj: Any = None) -> Any:
        value = str(self.get("content-type", ""))
        if isinstance(self.policy, Compat32) and len(value) > 1024:
            asked.append(len(value))
        return real(self, failobj)

    monkeypatch.setattr(Message, "get_boundary", counting)
    read_for_the_door(raw)
    assert len(asked) == nests, "once for each long field, by the check"


def test_where_the_old_check_gives_no_answer_the_readers_answer_stands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If compat32's check raises anything but a limit error (the ``TypeError`` of D6 is one), the
    readers' answer stands, whichever it is: a refusal by their count, or the message let in."""
    from pyexchangeserver.content import headerguard

    def gives_up(raw: bytes, *args: Any, **kwargs: Any) -> None:
        raise ValueError("compat32 gave up")

    monkeypatch.setattr(headerguard, "check_mime_structure", gives_up)
    raw = six(READER_ONLY["a comment after the parameters"])
    refused = at_the_door(raw, HeaderLimits(max_parts=3))
    assert refused is not None and refused[1:4] == ("parts", 4, 3)
    assert at_the_door(raw, HeaderLimits(max_parts=7)) is None
    assert headerguard._refused_before(raw, HeaderLimits()) is None


# -- the grammar fuzz of the review, at the door --------------------------------------------------

FUZZ_BOUNDARIES = [
    *("XX", "a b", "x;y", "AAAA", "b'q", 'q"q', "=?us-ascii?q?XX?=", "XX ", " XX", "a,b"),
    *("a(b)", "a\\b", "a=b", "é", "XX\x00", "a/b", "a:b", "a;b"),
]
FUZZ_TYPES = [
    *("multipart/mixed", "MULTIPART/Mixed", "multipart/alternative", "multipart/digest"),
    *("multipart/related", "multipart/signed", "multipart/report", "multipart/x-foo"),
    *("multipart/mixed (c)", "(c)multipart/mixed", "multipart / mixed", "multipart/ mixed"),
    *("multipart/=?us-ascii?q?mixed?=", "message/rfc822", "message/delivery-status"),
    *("text/plain", "multipart", "multipart/", '"multipart/mixed"'),
]


def quoted(rng: random.Random, value: str) -> str:
    kind = rng.randrange(9)
    if kind == 0:
        return value
    if kind == 1:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if kind == 2:
        return '"' + value + '"'
    if kind == 3:
        return "'" + value + "'"
    if kind == 4:
        return '"' + value
    if kind == 5:
        return value + '"'
    if kind == 6:
        return "(c)" + value
    if kind == 7:
        return value + "(c)"
    return '"\\' + value + '"'


def random_content_type(rng: random.Random) -> tuple[str, str]:
    """A Content-Type value of the review's grammar fuzz and the boundary the message is cut at."""
    boundary = rng.choice(FUZZ_BOUNDARIES)
    parameters: list[str] = []
    for _ in range(rng.randrange(0, 4)):
        kind = rng.randrange(8)
        if kind == 0:
            parameters.append("charset=" + rng.choice(["utf-8", "us-ascii", '"utf-8"', "(c)x"]))
        elif kind == 1:
            parameters.append("name=" + rng.choice(["a.b", '"a;b"', "=?utf-8?q?a?=", '"x']))
        elif kind == 2:
            star = rng.choice(["", "*", "*0", "*0*"])
            parameters.append(f"x{star}=" + rng.choice(["y", '"y z"', ""]))
        elif kind == 3:
            parameters.append("boundary=" + quoted(rng, "OTHER"))
        elif kind == 4:
            parameters.append("(comment)")
        elif kind == 5:
            parameters.append(rng.choice(["", " ", ";"]))
        else:
            attribute = rng.choice(["micalg", "type", "protocol"])
            parameters.append(attribute + "=" + rng.choice(["sha1", '"text/html"']))
    name = rng.choice(
        ["boundary", "BOUNDARY", "Boundary", "boundary*", "boundary*0", "boundary*0*", "boundary *"]
    )
    if name.endswith("*"):
        value = rng.choice([f"us-ascii''{boundary}", f"utf-8''{boundary}", quoted(rng, boundary)])
    else:
        value = quoted(rng, boundary)
    spelled = f"{name}{rng.choice(['=', '=', '=', ' = ', ' ='])}{value}"
    if name == "boundary*0" and rng.random() < 0.5:
        spelled += f"; boundary*1={rng.choice(['x', chr(34) + 'y' + chr(34)])}"
    parameters.insert(rng.randrange(len(parameters) + 1), spelled)
    joiners = [
        rng.choice(["; ", ";", " ; ", ";\r\n ", ";\r\n\t", ", ", " ", ";;", "; ;"])
        for _ in parameters
    ]
    text = rng.choice(FUZZ_TYPES) + "".join(j + p for j, p in zip(joiners, parameters, strict=True))
    if rng.random() < 0.1:
        text += rng.choice(["", ";", " ;", " (end)", "\x00", "\x0b", "; "])
    return text, boundary


def entity_count(raw: bytes, *, compat32: bool) -> int | str:
    """How many entities a reader's tree has: compat32's (what c7ece7f's check counted) or the
    readers' own (what the door counts)."""
    from email.message import Message
    from email.parser import BytesFeedParser
    from email.policy import Compat32

    from pyexchangeserver.content import headerguard

    if compat32:
        counter = headerguard._EntityCounter(Message, 10**9)
        parser = BytesFeedParser(policy=Compat32(message_factory=counter))
    else:
        counter = headerguard._EntityCounter(headerguard.DecodedMessage, 10**9)
        parser = BytesFeedParser(
            policy=headerguard._for_one_parse(headerguard.DEFAULT_POLICY, counter)
        )
    try:
        for start in range(0, len(raw), 65536):
            parser.feed(raw[start : start + 65536])
        parser.close()
    except RecursionError:
        return -1
    except Exception as failure:  # noqa: BLE001
        return "raised " + type(failure).__name__
    return counter.count


@pytest.mark.parametrize("nested", [False, True], ids=["top level", "nested"])
def test_the_door_refuses_everything_c7ece7f_refused_over_a_grammar_of_content_types(
    nested: bool,
) -> None:
    """The review's Content-Type grammar fuzz, at four entity limits: wherever c7ece7f's check
    refuses a message the door refuses it with the same error (type, words, size, limit); where
    c7ece7f's check accepts it the door accepts it too, bar the readers' own count (D3a: compat32
    counts no more than the limit and the readers count more); where c7ece7f's check raises a bare
    TypeError the door decides (D6). Nothing else. (On the code before the one reading, 96 of the
    2800 pairs at the top level and 141 of the 2800 nested were a message c7ece7f refused and
    the door let in, or refused otherwise.)"""
    from pyexchangeserver.content.headerguard import parse_checked

    rng = random.Random(2 if nested else 1)
    seen = {"same": 0, "D3a": 0, "D6": 0}
    wrong: list[str] = []
    for _ in range(700):
        content_type, boundary = random_content_type(rng)
        raw = six(content_type, boundary)
        if nested:
            inner = six(content_type, boundary).split(b"\r\n\r\n", 1)[1]
            raw = (
                b"From: a@example.com\r\nMIME-Version: 1.0\r\n"
                b'Content-Type: multipart/mixed; boundary="OUT"\r\n\r\n'
                b"--OUT\r\nContent-Type: text/plain\r\n\r\nfirst\r\n--OUT\r\nContent-Type: "
                + content_type.encode("latin-1", "replace")
                + b"\r\n\r\n"
                + inner
                + b"\r\n--OUT--\r\n"
            )
        for max_parts in (3, 5, 7, 500):
            limits = HeaderLimits(max_parts=max_parts)
            try:
                old: tuple[Any, ...] | None = c7ece7f_check(raw, limits)
                old_failed = None
            except Exception as failure:  # noqa: BLE001 - D6
                old, old_failed = None, failure
            new = what_was_refused(partial(parse_checked, raw, limits))
            if old_failed is not None:
                assert isinstance(old_failed, TypeError)
                seen["D6"] += 1
            elif new == old:
                seen["same"] += 1
            elif old is None and new is not None and new[1] == "parts":
                compat32, readers = (
                    entity_count(raw, compat32=True),
                    entity_count(raw, compat32=False),
                )
                if (
                    isinstance(compat32, int)
                    and isinstance(readers, int)
                    and compat32 <= max_parts < readers
                ):
                    seen["D3a"] += 1
                else:
                    wrong.append(f"{max_parts} {content_type!r}: {old} / {new}")
            else:
                wrong.append(f"{max_parts} {content_type!r}: {old} / {new}")
    assert not wrong, f"{len(wrong)} pairs differ otherwise; first: {wrong[:3]}"
    assert seen["same"] > 1000 and seen["D3a"] > 20, seen


# --------------------------------------------------------------------------- #
# What a reading does once, and what it does not do twice
# --------------------------------------------------------------------------- #


def test_a_reading_defangs_its_message_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The read that defangs a message records that it did (``TreeReading.defanged``); the
    reading's answers (the iMIP extracts, the automatic-mail guard, the TNEF entity) do not defang
    again to find out."""
    from pyexchangeserver.content import mime
    from pyexchangeserver.content.reading import MessageReading

    calls: list[int] = []
    real = mime.defang_headers

    def counting(raw: bytes) -> bytes:
        calls.append(len(raw))
        return real(raw)

    monkeypatch.setattr(mime, "defang_headers", counting)
    for name, raw in {**REVIEW_INPUTS, **CONTROL_INPUTS}.items():
        calls.clear()
        reading = MessageReading.of(raw)
        reading.calendar()
        assert isinstance(reading.automatic, bool)
        reading.top_tnef(raw)
        assert len(calls) == 1, name


def test_a_message_the_defang_does_not_change_is_read_once() -> None:
    """On a message whose header words need no defanging nothing changes and no parse is added: one
    whole parse for the reading and its answers. One that is defanged is read for the answers
    about the bytes as received: its own tree, the check of the bytes as received (compat32, as
    c7ece7f checked them) and the lean tree of ``read_calendar``: three, where c7ece7f read it
    six times."""
    from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
    from pyexchangeserver.content.reading import MessageReading
    from write_lock_probe import lock_probe

    raw = sc.photos(count=3, each=150_000)
    assert len(raw) > 300_000
    with lock_probe() as probe:
        reading = MessageReading.of(raw, limits=DEFAULT_LIMITS)
        reading.calendar()
        reading.top_tnef(raw)
        assert reading.reading_of(raw.replace(b"Subject: Photos", b"Subject: Other")) is not None
    probe.assert_whole_parses(1)

    defanged = raw.replace(b"Subject: Photos", b"Subject: =?utf-8?q?a=0Ab?=")
    with lock_probe() as probe:
        reading = MessageReading.of(defanged, limits=DEFAULT_LIMITS)
        reading.calendar()
    probe.assert_whole_parses(3)


# --------------------------------------------------------------------------- #
# D7: the web's Send of a draft whose header words had to be defanged
# --------------------------------------------------------------------------- #


def a_draft_with_a_defanged_word(*, note: bytes = b"=?utf-8?q?a=0Ab?=") -> bytes:
    """The review's repro3: a web draft (HTML, and a 100 KB file, so that the runs of base64 lines
    and the skeleton are in play) whose X-Note is a word that decodes to a line break."""
    return (
        b"From: Alice <alice@example.com>\r\nTo: bob@remote.example\r\nSubject: s\r\n"
        b"Message-ID: <d@x>\r\nDate: Mon, 05 Jan 2026 10:00:00 +0000\r\nMIME-Version: 1.0\r\n"
        b"X-Note: " + note + b'\r\nContent-Type: multipart/mixed; boundary="B"\r\n\r\n'
        b"--B\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>hi</p>\r\n--B\r\n"
        b"Content-Type: application/octet-stream\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + b64lines(random.Random(1).randbytes(100_000))
        + b"--B--\r\n"
    )


def test_no_skeleton_is_kept_of_a_draft_whose_header_words_were_defanged() -> None:
    """D7. The skeleton is the text the tree was parsed from, the defanged words: a web send that
    wrote the draft from it wrote ``X-Note: =?utf-8?b?YSBi?=`` where c7ece7f wrote the word as the
    draft had it. A read of a defanged message keeps none; one of any other message does."""
    from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
    from pyexchangeserver.content.reading import MessageReading

    plain = a_draft_with_a_defanged_word(note=b"fine")
    kept = MessageReading.of(plain, limits=DEFAULT_LIMITS, keep=True).take_skeleton()
    assert kept is not None, "the control draft is one that has a skeleton"
    defanged = a_draft_with_a_defanged_word()
    reading = MessageReading.of(defanged, limits=DEFAULT_LIMITS, keep=True)
    assert reading.take_skeleton() is None
    assert MessageReading.of(defanged, keep=True).take_skeleton() is None
    assert reading.parsed == parse_message(defanged)


#: (length, SHA-256 prefix) of the wire message ``finalize_for_send`` of c7ece7f made of the
#: defanged draft, as it is (``WRITTEN_WHOLE``) and after the identity gate defanged it
#: (``WRITTEN_DEFANGED``); recorded 2026-11-07 when ``one_reading_before.py`` was retired. (The
#: second is what a Send makes, and was recorded again when that began to give a draft the time it
#: is sent for its Date: the same bytes but for that field.)
WRITTEN_WHOLE = (137587, "6d21e3ddfe5119726eab0242")
WRITTEN_DEFANGED = (137586, "0d28a7ba45f0788dd689e8be")


def _sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()[:24]


def test_the_web_writes_a_draft_with_no_skeleton_as_finalize_for_send_did(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D7, the review's repro3. The web's ``finalize`` is ``finalize_from_skeleton`` when the load
    step's reading kept a skeleton and ``finalize_for_send`` when it did not; a defanged draft has
    none, and the bytes are those of c7ece7f's ``finalize_for_send``
    (the earlier code, now retired: its bytes are held as a
    length and a digest), the header word as the draft had it. Fails on the
    code before the one reading, where the skeleton of a defanged draft was of the defanged words
    and the word came out defanged (137569 bytes for 137570)."""
    from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
    from pyexchangeserver.content.reading import MessageReading
    from pyexchangeserver.web.apps.mail import drafts

    # (the generator draws the boundary of the multipart/alternative at random)
    monkeypatch.setattr(random, "randrange", lambda _n: 123456789)
    raw = a_draft_with_a_defanged_word()
    skeleton = MessageReading.of(raw, limits=DEFAULT_LIMITS, keep=True).take_skeleton()
    made = (
        drafts.finalize_for_send(raw, "<id@x>")
        if skeleton is None
        else drafts.finalize_from_skeleton(raw, "<id@x>", skeleton).wire
    )
    assert (len(made), _sha(made)) == WRITTEN_WHOLE
    expected = made
    assert b"X-Note: =?utf-8?q?a=0Ab?=" in made
    # (and without a skeleton, with the runs off, which is the web's send of a draft with none)
    from pyexchangeserver.content import headerguard

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(headerguard, "RUNS_ENABLED", False)
        assert MessageReading.of(raw, limits=DEFAULT_LIMITS, keep=True).take_skeleton() is None
        assert drafts.finalize_for_send(raw, "<id@x>") == expected


@pytest.mark.parametrize("runs", [True, False], ids=["runs on", "runs off"])
def test_the_web_send_hands_the_submission_what_it_handed_it_before(
    runs: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The web's Send, from the stored draft to the message it hands the submission, with a defanged
    draft: the identity gate defangs the bytes first (it always did, and a gated message keeps no
    skeleton), ``finalize`` makes the rest, and the bytes are c7ece7f's but for the Date. With the
    runs on or off."""
    from pyexchangeserver import outgoing
    from pyexchangeserver.content import headerguard
    from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
    from pyexchangeserver.sendidentity import read_caller_identity
    from pyexchangeserver.store import SpecialFolder
    from pyexchangeserver.web.apps.mail import drafts

    raw = a_draft_with_a_defanged_word()
    handed: list[bytes] = []
    real = drafts.prepare_submission

    def spy(raw_mime: bytes, **kwargs: Any) -> Any:
        handed.append(bytes(raw_mime))
        return real(raw_mime, **kwargs)

    monkeypatch.setattr(drafts, "prepare_submission", spy)
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        monkeypatch.setattr(headerguard, "RUNS_ENABLED", runs)
        with session_scope(env.factory) as session:
            mailbox = sc.mailbox_of(session, sc.ALICE)
            item = deliver(session, mailbox, raw, folder_role=SpecialFolder.DRAFTS, hooks=False)
            snapshot = outgoing.read_draft_for_send(
                session, item, relay_meetings=False, limits=DEFAULT_LIMITS, keep_skeleton=True
            )
            identity = read_caller_identity(session, mailbox.owner)
        assert snapshot.decision is not None and snapshot.decision.relays
        assert snapshot.decision.take_skeleton() is None
        prepared = drafts._prepare_send(snapshot, identity, "<id@x>", DEFAULT_LIMITS)
    assert prepared.refusal is None and prepared.submission is not None
    expected = prepared.submission.wire_mime
    assert (len(expected), _sha(expected)) == WRITTEN_DEFANGED, "the bytes that were recorded"
    assert handed == [expected]
    assert b"X-Note: =?utf-8?b?YSBi?=" in expected


# --------------------------------------------------------------------------- #
# The runs of base64 lines lean on the standard library's private feed parser
# --------------------------------------------------------------------------- #


def test_the_runs_are_on_with_this_interpreter() -> None:
    """An upgrade of Python that changes what the runs lean on (``BufferedSubFile.pushlines`` and
    the parser's ``_input``) turns them off, once, at import (below): this is where that is seen,
    as a failure here, and not as a message that is read the long way for ever after."""
    from pyexchangeserver.content import headerguard

    assert headerguard.RUNS_ENABLED is True, (
        f"the runs of base64 lines are off with Python {sys.version.split()[0]}: "
        "headerguard._runs_work() found the standard library's feed parser changed"
    )
    assert headerguard._runs_work() is True


CHANGES_OF_THE_STANDARD_LIBRARY = {
    "pushlines is gone": "del feedparser.BufferedSubFile.pushlines",
    "pushlines has another signature": textwrap.dedent(
        """
        def pushlines(self, lines, more):
            self._lines.extend(lines)
        feedparser.BufferedSubFile.pushlines = pushlines
        """
    ),
    "pushlines raises": textwrap.dedent(
        """
        def pushlines(self, lines):
            raise RuntimeError("changed")
        feedparser.BufferedSubFile.pushlines = pushlines
        """
    ),
    "the input object takes an argument": textwrap.dedent(
        """
        original = feedparser.BufferedSubFile.__init__
        def init(self, required):
            original(self)
        feedparser.BufferedSubFile.__init__ = init
        """
    ),
    "the parser does not read its _input": textwrap.dedent(
        """
        def read(self):
            return self.__dict__["_pinned"]
        def write(self, value):
            self.__dict__.setdefault("_pinned", value)
        feedparser.FeedParser._input = property(read, write)
        """
    ),
}


def import_headerguard_with(change: str) -> subprocess.CompletedProcess[str]:
    """``headerguard`` imported in a process of its own after ``change`` was made to the standard
    library's feed parser: it prints what its log said (warnings and up) and ``RUNS_ENABLED``."""
    code = (
        "import email.feedparser as feedparser\n"
        + change
        + "\nimport logging, sys\n"
        + "logging.basicConfig(level=30, stream=sys.stdout, format='LOG %(message)s')\n"
        + "import pyexchangeserver.content.headerguard as headerguard\n"
        + "print('RUNS', headerguard.RUNS_ENABLED)\n"
    )
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False
    )


@pytest.mark.parametrize("change", list(CHANGES_OF_THE_STANDARD_LIBRARY))
def test_a_change_in_the_standard_library_turns_the_runs_off_at_import_and_raises_nothing(
    change: str,
) -> None:
    """The change is made before ``headerguard`` is imported, in a process of its own: importing it
    still works (nothing is raised), the runs are off, and the log says why, once."""
    done = import_headerguard_with(CHANGES_OF_THE_STANDARD_LIBRARY[change])
    assert done.returncode == 0, done.stderr[-2000:]
    lines = done.stdout.strip().splitlines()
    assert lines[-1] == "RUNS False", change
    warnings = [line for line in lines if "does not take runs of base64 lines" in line]
    assert len(warnings) == (0 if change == "pushlines is gone" else 1), (change, lines)


def test_the_runs_stay_on_when_the_standard_library_is_as_it_is() -> None:
    """The control of the test above: nothing changed, the runs are on, and nothing is logged."""
    done = import_headerguard_with("")
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().splitlines() == ["RUNS True"]


# --------------------------------------------------------------------------- #
# D10: the reader raises where compat32 does not
# --------------------------------------------------------------------------- #

#: A charset name with a NUL in a parameter written the RFC 2231 way. ``codecs.lookup`` answers it
#: with a ``ValueError`` (not the ``LookupError`` that the registry's fallback lets go of), so the
#: header reader of the server raised it out of ``get_content_type()`` into the feed parser, where
#: compat32, which keeps the field as the text it is, never meets it. (It reads as an unknown
#: charset since the total reading, and nothing raises it; what the tests of this section pin
#: about the door's refusal is unchanged, and the exception itself is made by the
#: ``parse_raises`` fixture.)
D10_PARAMETER = "x*0*=u\x00s-ascii''y"
ROOT_WITH_D10 = f"multipart/mixed; boundary=XX; {D10_PARAMETER}"
PLAIN = "text/plain"
PAD = "p" * 200


def d10_message(root: str = "multipart/mixed; boundary=XX", parts: int | list[str] = 6) -> bytes:
    """A multipart whose Content-Type is ``root`` and whose parts are plain text: ``parts`` of them,
    or one for each Content-Type given."""
    types = [PLAIN] * parts if isinstance(parts, int) else parts
    body = "".join(f"--XX\r\nContent-Type: {kind}\r\n\r\nx\r\n" for kind in types)
    return (
        "From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: 1.0\r\n"
        f"Content-Type: {root}\r\n\r\n{body}--XX--\r\n"
    ).encode("latin-1")


#: The review's cases and their neighbours: the message and the limits it is read at. In each
#: c7ece7f's check refuses the message. The reader raises ``ValueError`` before that refusal can be
#: reached where an entity that carries the parameter is met first (the first four cases).
D10_CASES: dict[str, tuple[bytes, dict[str, int]]] = {
    "the root carries it, 6 parts, a limit of 3": (d10_message(ROOT_WITH_D10), {"max_parts": 3}),
    "the first part carries it, 6 parts, a limit of 3": (
        d10_message(parts=[f"{PLAIN}; {D10_PARAMETER}", *[PLAIN] * 5]),
        {"max_parts": 3},
    ),
    "the root carries it, 600 parts, the default limit": (d10_message(ROOT_WITH_D10, 600), {}),
    "a part carries it, a later part has a field over its limit": (
        d10_message(parts=[PLAIN, f"{PLAIN}; {D10_PARAMETER}", f"{PLAIN}; pad={PAD}", PLAIN]),
        {"max_field_bytes": 100},
    ),
    "a part that carries it is met after the limit was passed": (
        d10_message(parts=[*[PLAIN] * 3, f"{PLAIN}; {D10_PARAMETER}", PLAIN]),
        {"max_parts": 3},
    ),
    "the field that carries it is itself over its limit": (
        d10_message(parts=[f"{PLAIN}; {D10_PARAMETER}; pad={PAD}", PLAIN]),
        {"max_field_bytes": 100},
    ),
    "nothing carries it": (d10_message(), {"max_parts": 3}),
}


@pytest.mark.parametrize("name", list(D10_CASES))
def test_a_message_the_reader_raises_on_is_refused_as_c7ece7f_refused_it(name: str) -> None:
    """D10. Where the readers' header parser raises something that is no limit while the door
    builds its tree, the entities that compat32 counts behind it have not been met, and c7ece7f's
    check refuses the message (an entity count, a part's header): the door raises that refusal,
    with its type, words, size and limit, and not the exception (a 552/554 at the end of DATA, EAS
    Status 120, EWS ErrorMessageSizeExceeded, and not a traceback). Fails on the code of item
    2-07a for the first four cases, where the exception is raised before the refusal; the last
    three are where it never was."""
    raw, limits = D10_CASES[name]
    refusal = c7ece7f_check(raw, HeaderLimits(**limits))
    assert refusal is not None, "c7ece7f refused it"
    assert at_the_door(raw, HeaderLimits(**limits)) == refusal


def test_parse_checked_refuses_a_message_the_reader_raises_on_as_c7ece7f_refused_it() -> None:
    """The same of ``parse_checked`` itself (what the reading calls), not only of the reading.
    Fails on the pre-review code."""
    from pyexchangeserver.content.headerguard import DecodedMessage, parse_checked

    raw, limits = D10_CASES["the root carries it, 6 parts, a limit of 3"]
    refusal = c7ece7f_check(raw, HeaderLimits(**limits))
    assert refusal is not None
    call = partial(parse_checked, raw, HeaderLimits(**limits), factory=DecodedMessage)
    assert what_was_refused(call) == refusal


def test_the_old_check_is_not_made_for_a_message_the_reader_no_longer_raises_on(
    old_checks: list[int],
) -> None:
    """A charset name with a NUL in it is an unknown charset to the reader, which does
    not raise, so the parse counts every entity of the message and compat32 gives the type and the
    boundary the reader does: nothing is in doubt, and the check of compat32 is not made (it was
    made once, for the exception the reader raised; the made-once rule is pinned by
    the tests below, which make the reader raise)."""
    raw, limits = D10_CASES["the root carries it, 6 parts, a limit of 3"]
    refused = at_the_door(raw, HeaderLimits(**limits))
    assert old_checks == []
    assert refused == c7ece7f_check(raw, HeaderLimits(**limits)) and refused is not None


def test_a_message_the_reader_used_to_raise_on_that_is_within_the_limits_is_read() -> None:
    """D10, under the limit: c7ece7f's check accepts the message and the parse after it raised the
    ``ValueError`` of ``codecs.lookup`` (the door raised it, kept as c7ece7f had
    it: a known limitation), until the total reading made the reading total. The charset name
    that cannot be used is an unknown one, and the message is read as it would be read with one:
    by ``parse_message`` and by the door."""
    from pyexchangeserver.content.reading import MessageReading

    raw = d10_message(ROOT_WITH_D10)
    twin = raw.replace(b"u\x00s-ascii", b"uZs-ascii")
    assert c7ece7f_check(raw, HeaderLimits()) is None
    assert parse_message(raw) == parse_message(twin)
    assert MessageReading.of(raw, limits=HeaderLimits()).parsed == parse_message(twin)


async def test_the_smtp_handler_refuses_such_a_message_with_a_554_as_it_did(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The symptom of D10: a message over the entity limit that c7ece7f refused at the end of DATA
    (554 5.6.0) went out of the handler as an exception (aiosmtpd answers it 500 5.3.0, with a
    traceback) when its root Content-Type held the parameter. Under the limit the handler raised,
    as c7ece7f's did, until the total reading: the reading is total now, and the message is
    taken in."""
    from pyexchangeserver.content.headerguard import MIME_PARTS_REPLY

    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        over = await sc.inbound(env, d10_message(ROOT_WITH_D10, 600))
        assert over["answer"][-1] == MIME_PARTS_REPLY
        within = await sc.inbound(env, d10_message(ROOT_WITH_D10, 6))
        assert within["answer"][-1].startswith("250 ")


@pytest.mark.parametrize("intake", ["EAS SendMail", "EWS CreateItem", "SMTP 587", "SMTP 25"])
async def test_every_intake_refuses_such_a_message_as_it_refused_it(
    intake: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D10 at each way in a client's message comes: a message of 600 parts whose root Content-Type
    holds the parameter is refused as c7ece7f refused it (EAS Status 120, EWS
    ErrorMessageSizeExceeded, SMTP 554 5.6.0 on the submission ports), and not as a server error
    (an HTTP 500 for the first two, an exception out of the SMTP handler). Fails on the code of
    the pre-review code."""
    from pyexchangeserver.content.headerguard import MIME_PARTS_REPLY

    raw = d10_message(ROOT_WITH_D10, 600)
    sends: dict[str, tuple[Callable[[sc.Env], Awaitable[dict[str, Any]]], str]] = {
        "EAS SendMail": (lambda env: sc.eas_sendmail(env, raw), "status 120"),
        "EWS CreateItem": (lambda env: sc.ews_createitem(env, raw), "ErrorMessageSizeExceeded"),
        "SMTP 587": (lambda env: sc.smtp_submission(env, raw, port="587"), MIME_PARTS_REPLY),
        "SMTP 25": (lambda env: sc.smtp_submission(env, raw, port="25"), MIME_PARTS_REPLY),
    }
    send, expected = sends[intake]
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        try:
            answer = await send(env)
        finally:
            if env.client is not None:
                await env.client.close()
    assert answer["answer"] == expected


# -- what the door does with an exception its parse raises ---------------------------------------


@pytest.fixture
def parse_raises(monkeypatch: pytest.MonkeyPatch) -> Callable[[BaseException], None]:
    """Make the feed of the door's parse raise ``exception``: what the door sees of a reader that
    raises something that is no limit. (The parse of the old check, compat32's, is not touched.)"""
    from pyexchangeserver.content import headerguard

    real = headerguard._feed_in_pieces

    def arrange(exception: BaseException) -> None:
        def feed(parser: Any, raw: bytes) -> Any:
            if isinstance(parser.policy, headerguard._GuardedEmailPolicy):
                raise exception
            return real(parser, raw)

        monkeypatch.setattr(headerguard, "_feed_in_pieces", feed)

    return arrange


def test_an_exception_the_old_check_does_not_refuse_is_raised_as_it_was(
    parse_raises: Callable[[BaseException], None], old_checks: list[int]
) -> None:
    """Where the check of c7ece7f accepts the message, the exception is raised as the parse
    raised it, the very object (it is what c7ece7f's next parse raised); the check was made once.
    Fails on the pre-review code only in that the check was not made."""
    from pyexchangeserver.content.headerguard import DecodedMessage, parse_checked

    exception = ValueError("a reader that raises")
    parse_raises(exception)
    with pytest.raises(ValueError) as caught:
        parse_checked(d10_message(), HeaderLimits(), factory=DecodedMessage)
    assert caught.value is exception
    assert len(old_checks) == 1


def test_an_exception_gives_way_to_the_refusal_of_the_old_check(
    parse_raises: Callable[[BaseException], None], old_checks: list[int]
) -> None:
    """Fails on the pre-review code."""
    from pyexchangeserver.content.headerguard import DecodedMessage, parse_checked

    parse_raises(ValueError("a reader that raises"))
    raw, limits = d10_message(), HeaderLimits(max_parts=3)
    refusal = c7ece7f_check(raw, limits)
    assert refusal is not None
    old_checks.clear()
    call = partial(parse_checked, raw, limits, factory=DecodedMessage)
    assert what_was_refused(call) == refusal
    assert len(old_checks) == 1


def test_a_memory_error_is_raised_at_once_and_nothing_is_checked(
    parse_raises: Callable[[BaseException], None], old_checks: list[int]
) -> None:
    """Passes on the pre-review code, where nothing is caught; it pins that nothing is asked."""
    from pyexchangeserver.content.headerguard import DecodedMessage, parse_checked

    parse_raises(MemoryError())
    with pytest.raises(MemoryError):
        parse_checked(d10_message(), HeaderLimits(max_parts=3), factory=DecodedMessage)
    assert old_checks == []


@pytest.mark.parametrize("over_the_limit", [False, True], ids=["within", "over the limit"])
def test_a_run_that_cannot_be_given_back_still_reaches_the_fallback_of_its_caller(
    over_the_limit: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    old_checks: list[int],
) -> None:
    """A ``RunsError`` raised while the tree is built goes the way of any other exception out of
    the parse: the check of c7ece7f is asked once, and where it accepts, the error is raised to
    ``parse_checked``, which reads the message again without the runs (as it did before the item);
    where it refuses, the refusal is raised, which the read without the runs would have raised.
    Both fail on the pre-review code as to the check (it was not asked) and nothing else: they
    end where they ended."""
    from pyexchangeserver.content import headerguard
    from pyexchangeserver.content.headerguard import DecodedMessage, RunsError, parse_checked

    attachment = (
        "--XX\r\nContent-Type: application/octet-stream\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\n" + b64lines(bytes(range(256)) * 12).decode()
    )
    raw = (
        "From: a@example.com\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=XX\r\n"
        "\r\n" + attachment + "--XX\r\nContent-Type: text/plain\r\n\r\nx\r\n" * 5 + "--XX--\r\n"
    ).encode()

    def cannot(self: Any, text: str) -> str:
        raise RunsError("a run was taken twice")

    monkeypatch.setattr(headerguard, "_RUNS_MIN_BYTES", 0)
    monkeypatch.setattr(headerguard._Runs, "decode", lambda self, text: None)
    monkeypatch.setattr(headerguard._Runs, "expand", cannot)
    limits = HeaderLimits(max_parts=3 if over_the_limit else 500)
    with caplog.at_level("WARNING", logger=headerguard.logger.name):
        if over_the_limit:
            refusal = c7ece7f_check(raw, limits)
            assert refusal is not None
            old_checks.clear()
            call = partial(parse_checked, raw, limits, factory=DecodedMessage)
            assert what_was_refused(call) == refusal
            assert len(old_checks) == 1
        else:
            tree = parse_checked(raw, limits, factory=DecodedMessage)
            assert [part.get_content_type() for part in tree.iter_parts()][0] == (
                "application/octet-stream"
            )
            assert "could not be given back" in caplog.text
            assert len(old_checks) == 1


# --------------------------------------------------------------------------- #
# The premises of the argument of _ShapeCounter
# --------------------------------------------------------------------------- #

#: The source lines of a header field as the feed parser hands them to ``header_source_parse``.
SOURCE_LINES: dict[str, list[str]] = {
    "one line": ["Content-Type: text/plain\r\n"],
    "folded, CRLF": ["Content-Type: multipart/mixed;\r\n", " boundary=XX\r\n"],
    "folded, LF": ["Content-Type: multipart/mixed;\n", "\tboundary=XX\n"],
    "folded, CR": ["Content-Type: multipart/mixed;\r", " boundary=XX\r"],
    "folded, line ends mixed": [
        "Content-Type: multipart/mixed;\r\n",
        " x=y;\n",
        "\t boundary=XX\r",
    ],
    "no line end": ["Content-Type: text/plain"],
    "no value": ["Content-Type:\r\n"],
    "blanks for a value": ["Content-Type:  \t \r\n"],
    "a tab after the colon": ["Content-Type:\ttext/plain\r\n"],
    "colons in the value": ["Content-Type: a:b:c; d=e:f\r\n"],
    "a NUL in the value": ["Content-Type: multipart/mixed; boundary=a\x00b\r\n"],
    "a NUL in the name": ["Con\x00tent-Type: text/plain\r\n"],
    "8-bit bytes (the surrogates the parser makes of them)": ["Subject: caf\udce9 \udcff\r\n"],
    "a value that looks like a unix-from line": ["Subject: From a@b Mon Jan  1 2026\r\n"],
    "over 32 KiB": ["Content-Type: multipart/mixed; x=" + "a" * 40_000 + "\r\n"],
    "over 32 KiB, folded": [
        "Content-Type: multipart/mixed;\r\n",
        *[" x=" + "a" * 999 + ";\r\n"] * 40,
    ],
}


@pytest.mark.parametrize("name", list(SOURCE_LINES))
def test_compat32_and_the_readers_policy_store_a_field_alike(name: str) -> None:
    """The first premise of the induction in ``_ShapeCounter``: both policies give the same name
    and value to the same source lines of a field, on this interpreter. (``header_source_parse`` is
    a function of its own in each; it is the same text.) The policies of the readers only cut the
    value at ``FIELD_READ_CHARS``, and a Content-Type of that length is one the guard does not
    compare (``unsure``)."""
    from email.policy import Compat32, EmailPolicy

    from pyexchangeserver.content.headerguard import (
        DEFAULT_POLICY,
        FIELD_READ_CHARS,
        GUARDED_POLICY,
    )

    lines = SOURCE_LINES[name]
    stored = Compat32().header_source_parse(lines)
    assert EmailPolicy().header_source_parse(lines) == stored
    cut = (stored[0], stored[1][:FIELD_READ_CHARS])
    assert DEFAULT_POLICY.header_source_parse(lines) == cut
    assert GUARDED_POLICY.header_source_parse(lines) == cut


SOURCE_MESSAGES = [
    b"From a@b Mon Jan  1 00:00:00 2026\r\nSubject: s\r\nContent-Type: multipart/mixed;\r\n"
    b" boundary=XX\r\nX-Nul: a\x00b\r\nX-Latin: caf\xe9\r\nX-Fold: a\n b\n\tc\r\n\r\n"
    b"--XX\r\nContent-Type: message/rfc822\r\n\r\nSubject: inner\rX-Cr: 1\r\n\r\nbody\r\n"
    b"--XX\r\nContent-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; x\r\n\r\n"
    b"Final-Recipient: rfc822; y\r\nAction: failed\r\n\r\n--XX--\r\n",
    b"Content-Type: multipart/mixed; boundary=B\n\n--B\nContent-Type: text/plain\n\nx\n--B--\n",
    b"X: only a header",
]


def test_the_feed_parser_hands_both_policies_the_same_lines() -> None:
    """The other half of the first premise: the lines a field is made of are the feed parser's,
    whichever policy it is given (line ends of every kind, folds, a NUL, 8-bit bytes, a unix-from
    line, an embedded message, a delivery status), read in pieces of 7 bytes so that the parser
    meets a line end at every place."""
    from email.parser import BytesFeedParser
    from email.policy import Compat32, EmailPolicy

    handed: dict[str, list[list[str]]] = {"compat32": [], "readers": []}

    class Compat32Spy(Compat32):
        def header_source_parse(self, sourcelines: list[str]) -> tuple[str, str]:
            handed["compat32"].append(list(sourcelines))
            return super().header_source_parse(sourcelines)

    class ReadersSpy(EmailPolicy):
        def header_source_parse(self, sourcelines: list[str]) -> tuple[str, str]:
            handed["readers"].append(list(sourcelines))
            return super().header_source_parse(sourcelines)

    for raw in SOURCE_MESSAGES:
        for policy, kind in ((Compat32Spy(), "compat32"), (ReadersSpy(), "readers")):
            parser = BytesFeedParser(policy=policy)
            for start in range(0, len(raw), 7):
                parser.feed(raw[start : start + 7])
            parser.close()
            handed[kind].append([])  # (where one parse ends)
    assert handed["compat32"] == handed["readers"]
    assert sum(map(len, handed["compat32"])) > 12


def test_a_header_read_again_after_the_memo_is_full_may_be_read_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second premise: the answer the guard asks of an entity at the end of its header block is
    the answer the parser took its decisions from only because the registry remembers what it read
    (``_MEMO_ENTRIES``). A value it had no room to remember is read afresh, under the budgets as
    they are then, and the linear reader that takes over when the stdlib's budget is spent does not
    read a type as the stdlib's reader does: ``multipart/=?us-ascii?q?digest?=`` is a digest to the
    first and none to the second. (The guard marks such a parse: see below.) Passes on the
    pre-review code: it is the hazard, not the fix."""
    from pyexchangeserver.content import headerguard

    def types(memo_entries: int) -> list[str]:
        monkeypatch.setattr(headerguard, "_MEMO_ENTRIES", memo_entries)
        registry = headerguard.BoundedHeaderRegistry(budget=130)
        policy = headerguard.DEFAULT_POLICY.clone(header_factory=registry)
        entity = headerguard.DecodedMessage(policy=policy)
        entity.set_raw("Content-Type", "multipart/=?us-ascii?q?digest?=; boundary=XX")
        return [entity.get_content_type() for _ in range(4)]

    assert types(4096) == ["multipart/digest"] * 4
    forgotten = types(0)
    assert forgotten[0] == "multipart/digest"
    assert forgotten[-1] == "multipart/=?us-ascii?q?digest?="


def test_the_registry_says_when_it_had_no_room_for_a_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails on the pre-review code (the registry has no ``forgot``)."""
    from pyexchangeserver.content import headerguard

    monkeypatch.setattr(headerguard, "_MEMO_ENTRIES", 3)
    registry = headerguard.BoundedHeaderRegistry(budget=headerguard.STDLIB_READ_BUDGET)
    assert registry.forgot is False
    for number in range(3):
        registry("Content-Type", f"text/plain; name=n{number}")
    registry("Content-Type", "text/plain; name=n0")  # (remembered: no news)
    assert registry.forgot is False
    registry("Content-Type", "text/plain; name=n3")
    assert registry.forgot is True
    # (a registry with no budget of its own has no memo and nothing to forget)
    shared = headerguard.BoundedHeaderRegistry()
    for number in range(8):
        shared("Content-Type", f"text/plain; name=n{number}")
    assert shared.forgot is False


def parts_with_distinct_types(count: int) -> bytes:
    body = "".join(
        f"--XX\r\nContent-Type: text/plain; name=n{n}\r\n\r\nx\r\n" for n in range(count)
    )
    return (
        "From: a@example.com\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=XX\r\n"
        f"\r\n{body}--XX--\r\n"
    ).encode()


def test_a_parse_that_could_not_remember_every_header_is_checked_as_it_was(
    monkeypatch: pytest.MonkeyPatch, old_checks: list[int]
) -> None:
    """If the registry's memo ran out of room during the parse, what the guard asks an entity at
    the end of its header block is not shown to be what the parser asked, so the message is checked
    as it was, once, whatever else the two readers agree on. Fails on the pre-review code,
    which trusted the memo."""
    from pyexchangeserver.content import headerguard

    raw = parts_with_distinct_types(8)
    monkeypatch.setattr(headerguard, "_MEMO_ENTRIES", 4)
    read_for_the_door(raw)
    assert len(old_checks) == 1
    old_checks.clear()
    monkeypatch.setattr(headerguard, "_MEMO_ENTRIES", 4096)
    read_for_the_door(raw)
    assert old_checks == []


def worst_case_for_the_memo(entities: int) -> bytes:
    """``entities`` entities (a root, then groups of a multipart with two leaves) each with a
    Content-Type of its own and a transfer encoding of its own: the most header values the parse of
    that many entities asks the registry for (a multipart's encoding is read by the parser, a
    leaf's as it is finished)."""
    groups = (entities - 1) // 3
    body = "".join(
        f'--XX\r\nContent-Type: multipart/alternative; boundary="G{g}"\r\n'
        f"Content-Transfer-Encoding: x-g{g}\r\n\r\n"
        + "".join(
            f"--G{g}\r\nContent-Type: text/plain; name=p{g}_{leaf}\r\n"
            f"Content-Transfer-Encoding: x-p{g}_{leaf}\r\n\r\nx\r\n"
            for leaf in range(2)
        )
        + f"--G{g}--\r\n"
        for g in range(groups)
    )
    body += "".join(
        f"--XX\r\nContent-Type: text/plain; name=e{n}\r\nContent-Transfer-Encoding: x-e{n}\r\n"
        "\r\nx\r\n"
        for n in range((entities - 1) % 3)
    )
    return (
        "From: a@example.com\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=XX\r\n"
        f"\r\n{body}--XX--\r\n"
    ).encode()


def test_the_largest_parse_of_the_door_leaves_room_in_the_memo(
    monkeypatch: pytest.MonkeyPatch, old_checks: list[int]
) -> None:
    """At the shipped constants the parse of the most entities the door takes
    (``DEFAULT_MAX_MIME_PARTS``) asks the registry for two header values for each (its
    Content-Type and its transfer encoding): about a quarter of the memo, and it is asserted that
    it never needs more than half. A larger ``DEFAULT_MAX_MIME_PARTS`` would make every large
    message forget a header and be checked twice (the flag keeps the answer right; this keeps the
    common path at one parse). Passes on the pre-review code: it is the premise at the shipped
    constants."""
    from pyexchangeserver.content import headerguard
    from pyexchangeserver.content.reading import MessageReading

    registries: list[Any] = []
    sizes: list[int] = []
    real_for_one_parse = headerguard._for_one_parse
    real_finish = headerguard._ShapeCounter.finish

    def for_one_parse(policy: Any, counter: Any) -> Any:
        made = real_for_one_parse(policy, counter)
        registries.append(made.header_factory)
        return made

    def finish(self: Any) -> None:
        sizes.append(len(registries[-1]._memo))  # (the end of the checked parse)
        real_finish(self)

    monkeypatch.setattr(headerguard, "_for_one_parse", for_one_parse)
    monkeypatch.setattr(headerguard._ShapeCounter, "finish", finish)
    entities = headerguard.DEFAULT_MAX_MIME_PARTS
    MessageReading.of(worst_case_for_the_memo(entities), limits=HeaderLimits())
    assert sizes, "the parse of the door is the guarded one"
    assert entities <= sizes[0] <= 2 * entities
    assert 2 * sizes[0] <= headerguard._MEMO_ENTRIES
    assert old_checks == []
