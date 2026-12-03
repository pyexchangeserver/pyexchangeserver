"""A cap on the comment of EAS SmartForward's Forwardees form.

The 16.x form carries no MIME: the server composes the message from the Forwardees and the Body (the
comment), attaches the appointment, and files a Sent copy (``sendmail._forward_calendar_item``). The
comment is a text of the size of the request, and the form costs about 18 x its length in memory
(152 MiB of Python for a comment of 8 MiB, 14 x of it the parse layer's reading of the
Sent copy's text part), in the request's write transaction. Two comments of 60 MiB at once from a
signed-in device reached the service's MemoryMax. No client sends one: the comment of a forwarded
invitation is a few lines. The owner decided (2026-10-30): "Cap at 1 MiB".

* **The cap** is on the comment's UTF-8 length: ``FORWARDEES_COMMENT_MAX_BYTES`` (1 MiB). The
  comment is the plain text ``_forward_comment`` returns, after the HTML of a Type 2 Body is turned
  into text and stripped (so the CRLF line ends of a Windows client count one byte each). One byte
  over it is Status 120 (MailSubmissionFailed, as a message over the header limits is): nothing is
  composed, nothing is queued, no Sent copy is made, and one warning line names the size and
  nothing else.
* **Where it sits.** After every other answer of the form: 178 (a forbidden element), 179 (not a
  calendar item, a Forwardee or a Body that cannot be read) and 119 (nobody to send it to), which
  are about the shape of the request, and after 118 (the ClientId was used). A retry of a send that
  was made is answered 118 whatever the retry carries, as it always was: before the cap a comment of
  any size was sent, so a used ClientId may belong to a comment the cap would refuse (a send made
  before the deploy whose answer was lost), and the truthful answer to its retry is that it was
  sent, not that it failed. So the cap only changes the answer of a request that would have been
  composed and sent. (A message over the header limits is answered 120 before 118: that order is
  older, and kept.)
* **Nothing else changes** for a comment within the cap: the digests of ``GOLDEN21`` (the wire
  message, the Sent copy's rows, the queue, the answer) were recorded on edac5cb, the code before
  the item, with ``PYX_GOLDEN_DIR`` (see ``test_untested_paths.py``), and are asserted on
  the new code.
* **The peak** of a send at the cap, with the gates' measure (``test_gates.py``): 16 x the
  message for ordinary text (17 MiB) and 37 x for the dearest text there is (62 MiB), whatever the
  request: the cap bounds the form where the comment was unbounded (62 x the comment, 498 MiB for
  8 MiB of it).

What the cap does not bound is the cost of the Body BEFORE the check: the request's own decode of
the text and ``plain_text`` of it (about a second of CPU a MiB for HTML dense in tags, in the
write transaction; 16 to 21 x its size for a text of blank or short lines). This is a known
limitation.

(Item 2-24 then did what that paragraph says is needed: the form is read, computed and committed in
the three phases of the other sends, ``sendmail._read_form`` / ``_compute_form`` / ``_commit_form``
(they stand where ``_forward_calendar_item`` and ``_forward_comment`` stood), and the Body is read
only as far as the cap lets it. ``test_forwardees_phases.py`` has the tests; the answers
and the digests here are held to as they were.)

Names the item adds are used where they are needed (never at import), so that each test fails by
itself on the code before it.
"""

from __future__ import annotations

import email
import gc
import json
import logging
import os
import tracemalloc
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from email import policy as email_policy
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

import one_reading_scenarios as sc
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands import sendmail
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.meetings import plain_text
from pyexchangeserver.store import Folder, Item, OutboundMessage, SpecialFolder, session_scope
from sending.test_gates import peak_of_send
from sending.test_gates import rig_for as rig_for  # noqa: F401
from sending.test_gates import rig_for_2_07 as rig_for_2_07  # noqa: F401
from sending.test_one_reading import MIB, Rig
from sending.test_one_reading import _cheap_passwords as _cheap_passwords  # noqa: F401
from sending.test_untested_paths import make_forwardees_send

#: The owner's number (2026-10-30: "Cap at 1 MiB"), written out here and not read from the code: the
#: tests below hold the code to it.
CAP = 1024 * 1024

#: The logger whose warning the refusal writes.
LOGGER = "pyexchangeserver.eas.commands.sendmail"

#: The piece a text's size is counted in (``sendmail._UTF8_PIECE_CHARS``), in characters.
PIECE = 1 << 16

big_body = pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")


# --------------------------------------------------------------------------- #
# The comments
# --------------------------------------------------------------------------- #

SENTENCE = "See you at the planning meeting."


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def lines_of_bytes(n: int, width: int = 39) -> str:
    """Exactly ``n`` bytes of ASCII lines of ``width`` characters, LF line ends, none at the end."""
    line = "x" * width + "\n"
    text = (line * (n // len(line) + 1))[:n]
    return text[:-1] + "y" if text[-1:].isspace() else text


def dearest_text(n: int) -> str:
    """Exactly ``n`` bytes of the text that costs the server the most for its size: a one-letter
    line and a blank line, over and over. The conversion leaves no longer a run of blank lines, so
    this is as many lines as there can be (two for each three bytes), and the parse layer makes a
    string object of each."""
    text = ("x\n\n" * (n // 3 + 1))[:n]
    return text[:-1] + "x" if text[-1:].isspace() else text


def windows_data(n: int) -> str:
    """The Data of a Type 1 Body as a Windows client sends it: ``lines_of_bytes(n)`` with every line
    end CRLF. The comment the server reads is the text with LF line ends, ``n`` bytes; the Data is
    longer."""
    return lines_of_bytes(n).replace("\n", "\r\n")


def spaced_words(n: int) -> str:
    """Exactly ``n`` ASCII characters of words and single spaces, that neither start nor end in a
    space: the HTML converter writes it as it reads it."""
    text = ("lorem ipsum dolor sit amet " * (n // 27 + 1))[:n]
    return text[:-1] + "x" if text[-1:] == " " else text


def html_with_text(n: int) -> str:
    """An HTML body whose text is ``spaced_words(n)``."""
    return f"<html><body><p>{spaced_words(n)}</p></body></html>"


def html_over_the_cap_with_a_short_text() -> str:
    """An HTML body longer than the cap (an inline image of 1.5 MiB and a style sheet) whose text is
    a sentence: the converter drops the image and the style, as it does for a note's body."""
    return (
        "<html><head><style>p { color: #333 }</style></head><body>"
        f"<p>{SENTENCE}</p>"
        f'<img src="data:image/png;base64,{"A" * (CAP + CAP // 2)}">'
        "</body></html>"
    )


# --------------------------------------------------------------------------- #
# A phone and what it did to the world
# --------------------------------------------------------------------------- #


@dataclass
class Phone:
    """A signed-in device of Alice's, with an appointment in her Calendar to forward."""

    env: sc.Env
    eas: EasClient
    fid: str
    mid: str


@asynccontextmanager
async def a_phone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Phone]:
    """The world of ``one_reading_scenarios`` (stamps pinned, a database of its own) served over
    EAS, and a phone that has added an appointment."""
    # (the invite a Forwardees forward carries is stamped with the moment it is made)
    monkeypatch.setattr("pyexchangeserver.meetings._now_compact", lambda: "20261015T080000Z")
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        client = await sc.with_servers(env)
        try:
            eas = EasClient(client, username=sc.ALICE, password=sc.PASSWORD, device_id="phone-1")
            fid, mid = await sc.calendar_item(env, eas)
            yield Phone(env, eas, fid, mid)
        finally:
            await client.close()


async def forward(
    phone: Phone,
    comment: str | None,
    *,
    kind: str = "1",
    client_id: str = "fw-1",
    change: Callable[[WbxmlElement], None] | None = None,
) -> WbxmlElement | None:
    """A SmartForward in the Forwardees form of the appointment, to Carol, with ``comment`` as the
    Body of ``kind``; ``change`` may alter the request. The decoded answer (None: the empty 200)."""
    request = sc.forwardees_request(phone.fid, phone.mid, client_id, comment, kind=kind)
    if change is not None:
        change(request)
    return await phone.eas.send("SmartForward", request)


def status_of(response: WbxmlElement | None) -> str:
    """``"ok"`` for the empty 200 of a send, else ``"status N"``."""
    return sc._status(response)


def counts(env: sc.Env) -> tuple[int, int]:
    """The messages queued to send, and the items in Sent Items."""
    with session_scope(env.factory) as session:
        queued = session.scalar(select(func.count()).select_from(OutboundMessage)) or 0
        copies = (
            session.scalar(
                select(func.count())
                .select_from(Item)
                .join(Folder, Item.folder_id == Folder.id)
                .where(Folder.special_role == SpecialFolder.SENT.value)
            )
            or 0
        )
    return queued, copies


def text_sent(env: sc.Env) -> str:
    """The text of the one message queued to send, as its recipient reads it."""
    with session_scope(env.factory) as session:
        rows = session.scalars(select(OutboundMessage)).all()
        assert len(rows) == 1
        raw = rows[0].mime_blob
    message: Any = email.message_from_bytes(raw, policy=email_policy.default)
    body = message.get_body(preferencelist=("plain",))
    assert body is not None
    return body.get_content().replace("\r\n", "\n").strip()


def warnings_of_the_form(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == LOGGER and record.levelno >= logging.WARNING
    ]


# --------------------------------------------------------------------------- #
# The number, and the size of a text
# --------------------------------------------------------------------------- #


def test_the_cap_is_one_mebibyte() -> None:
    """The owner's number, 1 MiB, in the unit it is counted in (bytes of UTF-8). (Fails on edac5cb:
    the name does not exist.)"""
    assert sendmail.FORWARDEES_COMMENT_MAX_BYTES == CAP


def test_the_size_of_a_text_is_counted_in_pieces_of_64_ki_characters() -> None:
    """(Fails on edac5cb: no ``_utf8_size``.) The piece the next test is built around."""
    assert sendmail._UTF8_PIECE_CHARS == PIECE


@pytest.mark.parametrize("char", ["a", "é", "€", "\U0001f600", "\ud800"], ids=lambda c: hex(ord(c)))
@pytest.mark.parametrize("length", [0, 1, PIECE - 1, PIECE, PIECE + 1, 3 * PIECE + 1])
def test_the_size_of_a_text_is_its_length_in_utf8(char: str, length: int) -> None:
    """The size is counted a piece at a time, and a piece ends between characters of the text:
    around the length of a piece, with characters of every width in it (a lone surrogate, which no
    request can carry, counts as the three bytes it is written with). (Fails on edac5cb.)"""
    text = char * length
    assert sendmail._utf8_size(text) == len(text.encode("utf-8", "surrogatepass"))


def test_a_text_of_characters_of_every_width_is_counted_across_the_pieces() -> None:
    """Characters of every width meet at the ends of the pieces. (Fails on edac5cb.)"""
    text = "a" * (PIECE - 1) + "€" + "é" * (PIECE - 1) + "\U0001f600" * 3 + "z"
    assert sendmail._utf8_size(text) == utf8_len(text)


def test_counting_the_size_of_a_text_does_not_copy_it() -> None:
    """The count is made where a text of tens of MiB is about to be refused: it encodes a piece at a
    time and holds a piece of it, not a second copy of the whole (for a text of 32 MiB that would be
    32 MiB more). (Fails on edac5cb.)"""
    text = "ab" * (16 * MIB)
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        size = sendmail._utf8_size(text)
        peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    assert size == 32 * MIB
    assert peak < MIB, f"{peak / MIB:.2f} MiB held to count the size of a text of {size / MIB} MiB"


# --------------------------------------------------------------------------- #
# The cap: one byte over, and exactly
# --------------------------------------------------------------------------- #


@big_body
async def test_one_byte_over_the_cap_is_refused_with_status_120_and_nothing_is_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A comment of 1 MiB and one byte: the answer is the ComposeMail status 120, nothing is queued,
    no Sent copy is made, and the warning is one line with the size in it, and neither Carol's
    address nor a word of the comment. (Fails on edac5cb: the form sends it.)"""
    comment = sc.comment_of_bytes(CAP + 1)
    assert utf8_len(comment) == CAP + 1
    async with a_phone(tmp_path, monkeypatch) as phone:
        assert counts(phone.env) == (0, 0)
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            response = await forward(phone, comment)
        assert response is not None and response.tag == "SmartForward"
        status = response.find("Status")
        assert status is not None and status.text == "120", status_of(response)
        assert counts(phone.env) == (0, 0)
    found = warnings_of_the_form(caplog)
    assert len(found) == 1, [record.getMessage() for record in found]
    line = found[0].getMessage()
    assert found[0].levelno == logging.WARNING
    assert str(CAP + 1) in line, line
    for private in (sc.CAROL, "carol", "Please", "planning"):
        assert private not in line, line


@big_body
async def test_a_comment_of_exactly_the_cap_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """1 MiB exactly: sent as it always was (the empty 200, the message queued to Carol with the
    comment in it whole, a Sent copy), and no warning."""
    comment = sc.comment_of_bytes(CAP)
    assert utf8_len(comment) == CAP
    async with a_phone(tmp_path, monkeypatch) as phone:
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert status_of(await forward(phone, comment)) == "ok"
        assert counts(phone.env) == (1, 1)
        assert text_sent(phone.env) == comment
    assert warnings_of_the_form(caplog) == []


@pytest.mark.parametrize(
    ("char", "width"),
    [("é", 2), ("€", 3), ("\U0001f600", 4)],
    ids=["two-byte", "three-byte", "four-byte"],
)
@pytest.mark.parametrize("over", [False, True], ids=["within", "over"])
@big_body
async def test_the_cap_is_counted_in_bytes_not_in_characters(
    char: str, width: int, over: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The most characters of one width that fit in 1 MiB are sent (the cap itself, or a byte under
    it), and one character more is refused: a count of characters would send both, since each is
    a quarter to a half of a million of them. (The over half fails on edac5cb.)"""
    comment = char * (CAP // width + (1 if over else 0))
    assert (utf8_len(comment) > CAP) == over
    assert len(comment) <= CAP // 2 + 1
    async with a_phone(tmp_path, monkeypatch) as phone:
        answer = status_of(await forward(phone, comment))
        assert answer == ("status 120" if over else "ok")
        assert counts(phone.env) == ((0, 0) if over else (1, 1))


# --------------------------------------------------------------------------- #
# The comment is what the server reads: the text of an HTML Body, and the Data of a text one
# --------------------------------------------------------------------------- #


@big_body
async def test_an_html_body_whose_text_is_over_the_cap_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap is on the text the HTML is turned into: 1 MiB and one byte of text in a paragraph is
    refused. (Fails on edac5cb.)"""
    markup = html_with_text(CAP + 1)
    assert utf8_len(plain_text(markup, 2)) == CAP + 1
    async with a_phone(tmp_path, monkeypatch) as phone:
        assert status_of(await forward(phone, markup, kind="2")) == "status 120"
        assert counts(phone.env) == (0, 0)


@big_body
async def test_an_html_body_whose_text_is_exactly_the_cap_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """... and with 1 MiB of text exactly (and the tags, longer than the cap in all), it is sent."""
    markup = html_with_text(CAP)
    assert utf8_len(plain_text(markup, 2)) == CAP and utf8_len(markup) > CAP
    async with a_phone(tmp_path, monkeypatch) as phone:
        assert status_of(await forward(phone, markup, kind="2")) == "ok"
        assert counts(phone.env) == (1, 1)
        assert text_sent(phone.env) == spaced_words(CAP)


@big_body
async def test_an_html_body_over_the_cap_whose_text_is_under_it_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request is longer than the cap because of an inline image and a style sheet, which the
    conversion drops: what is forwarded is the sentence, and the image is nowhere in the message.
    The cap is on the comment, not on the request."""
    markup = html_over_the_cap_with_a_short_text()
    assert utf8_len(markup) > CAP and plain_text(markup, 2) == SENTENCE
    async with a_phone(tmp_path, monkeypatch) as phone:
        assert status_of(await forward(phone, markup, kind="2")) == "ok"
        assert counts(phone.env) == (1, 1)
        assert text_sent(phone.env) == SENTENCE
        with session_scope(phone.env.factory) as session:
            (row,) = session.scalars(select(OutboundMessage)).all()
            assert b"AAAA" not in row.mime_blob


@pytest.mark.parametrize("over", [False, True], ids=["within", "over"])
@big_body
async def test_the_cap_is_on_the_comment_the_server_reads_not_on_the_data_it_is_sent(
    over: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A text Body written with CRLF line ends, as a Windows client writes it: the Data is 2.5 %
    longer than the comment the server reads (the line ends are one byte each), and white space at
    its end is stripped. A comment of exactly the cap is sent although its Data is over it; one
    byte more is refused."""
    n = CAP + (1 if over else 0)
    data = windows_data(n) + "  \r\n"
    assert utf8_len(data) > CAP + 1000 and utf8_len(plain_text(data, 1)) == n
    async with a_phone(tmp_path, monkeypatch) as phone:
        answer = status_of(await forward(phone, data))
        assert answer == ("status 120" if over else "ok")
        assert counts(phone.env) == ((0, 0) if over else (1, 1))


# --------------------------------------------------------------------------- #
# A refused comment is not composed
# --------------------------------------------------------------------------- #


@big_body
async def test_a_refused_comment_is_not_composed_nor_submitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing the form does once it has its answers is done for a comment over the cap: the
    identity gate does not see a message, nothing is made ready to send, nothing is stored. These
    are what cost 18 x the comment. (Fails on edac5cb.)

    Item 2-24 changed what is spied on, not what is pinned. The form's steps were
    ``calendar_item_ics``, ``enforce_send_identity`` and ``submit``, all after the cap, inside the
    write transaction; they are now ``calendar_item_ics`` (the READ phase works the appointment
    out with the session that has it, before the cap is looked at: it costs what the appointment
    costs, not the comment), ``gate_send_identity`` and ``prepare_submission`` (the COMPUTE phase,
    after the cap) and ``commit_submission`` (the COMMIT). The refused comment still reaches none of
    the last three, and a send reaches all four, in that order."""
    calls: list[str] = []

    def spying(name: str) -> Callable[..., Any]:
        real = getattr(sendmail, name)

        def spy(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return real(*args, **kwargs)

        return spy

    async with a_phone(tmp_path, monkeypatch) as phone:
        for name in (
            "calendar_item_ics",
            "gate_send_identity",
            "prepare_submission",
            "commit_submission",
        ):
            monkeypatch.setattr(sendmail, name, spying(name))
        assert status_of(await forward(phone, sc.comment_of_bytes(CAP + 1))) == "status 120"
        assert calls == ["calendar_item_ics"]
        calls.clear()
        # (and the spies see a send that is made: the proof that they would have seen this one)
        assert status_of(await forward(phone, SENTENCE, client_id="fw-2")) == "ok"
        assert calls == [
            "calendar_item_ics",
            "gate_send_identity",
            "prepare_submission",
            "commit_submission",
        ]


# --------------------------------------------------------------------------- #
# Where the check sits: after every other answer of the form
# --------------------------------------------------------------------------- #


def _add(element: WbxmlElement) -> Callable[[WbxmlElement], None]:
    def add(request: WbxmlElement) -> None:
        request.add(element)

    return add


def _without(tag: str) -> Callable[[WbxmlElement], None]:
    def drop(request: WbxmlElement) -> None:
        request.children = [child for child in request.children if child.tag != tag]

    return drop


def _unreadable_forwardee(request: WbxmlElement) -> None:
    forwardees = request.find("Forwardees")
    assert forwardees is not None
    address = forwardees.children[0].find("Email")
    assert address is not None
    address.text = "not an address"


@dataclass(frozen=True)
class OtherAnswer:
    """A request that the form answers otherwise than with the cap: its status, and how it differs
    from a forward of the appointment with a Body of Type 1."""

    status: str
    kind: str = "1"
    change: Callable[[WbxmlElement], None] | None = None
    aimed_at_a_mail: bool = False
    used_client_id: bool = False


OTHER_ANSWERS = {
    "178: SaveInSentItems": OtherAnswer(
        "178", change=_add(WbxmlElement("ComposeMail", "SaveInSentItems"))
    ),
    "178: a Mime": OtherAnswer(
        "178", change=_add(WbxmlElement("ComposeMail", "Mime", data=b"From: a@b\r\n\r\nx"))
    ),
    "179: not a calendar item": OtherAnswer("179", aimed_at_a_mail=True),
    "179: a Forwardee that cannot be read": OtherAnswer("179", change=_unreadable_forwardee),
    "179: a Body of another Type": OtherAnswer("179", kind="4"),
    "119: nobody to send it to": OtherAnswer("119", change=_without("Forwardees")),
    "118: the ClientId was used": OtherAnswer("118", used_client_id=True),
}


@pytest.mark.parametrize("case", list(OTHER_ANSWERS))
@big_body
async def test_the_cap_comes_after_the_other_answers_of_the_form(
    case: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A comment over the cap in a request the form answers otherwise gets that answer, and the cap
    is not looked at (no warning): 178, 179 and 119 are about the request's shape, and 118 is the
    retry of a send that was made, which is answered 118 whatever it carries. (Passes on edac5cb:
    these are the answers the form gave to a comment of any size; the test pins where the check
    goes.)"""
    other = OTHER_ANSWERS[case]
    async with a_phone(tmp_path, monkeypatch) as phone:
        if other.aimed_at_a_mail:
            note = sc.store(phone.env, sc.note(), SpecialFolder.INBOX)
            phone = Phone(phone.env, phone.eas, phone.fid, str(note.mid))
        if other.used_client_id:
            assert status_of(await forward(phone, SENTENCE)) == "ok"  # (the send that was made)
        before = counts(phone.env)
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            answer = status_of(
                await forward(
                    phone, sc.comment_of_bytes(CAP + 1), kind=other.kind, change=other.change
                )
            )
        assert answer == f"status {other.status}", case
        assert counts(phone.env) == before
    assert warnings_of_the_form(caplog) == []


# --------------------------------------------------------------------------- #
# Nothing else changes: what a client and a recipient see of a comment within the cap
# --------------------------------------------------------------------------- #

#: ``PYX_GOLDEN_DIR=<dir>`` records instead of asserting: each scenario's dump is written to
#: ``<dir>/<slug>.json`` and its digest appended to ``<dir>/golden.txt``. Run on edac5cb (a
#: ``git archive`` of it, this file and ``one_reading_scenarios.py`` copied in) it is how
#: ``GOLDEN21`` below was made; run on any version it gives the dumps to compare when a digest
#: differs.
GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")

#: The comments of the digests, by name: ``(the Body's Type, the Data)``, all within the cap.
SHAPES_21: dict[str, Callable[[], tuple[str, str]]] = {
    "a small comment": lambda: ("1", "Please come to the planning meeting.\n"),
    "a comment of the cap less one byte": lambda: ("1", sc.comment_of_bytes(CAP - 1)),
    "a comment of the cap": lambda: ("1", sc.comment_of_bytes(CAP)),
    "a comment of the cap in two-byte characters": lambda: ("1", "é" * (CAP // 2)),
    "a comment of the cap with CRLF line ends": lambda: ("1", windows_data(CAP)),
    "an HTML body whose text is the cap": lambda: ("2", html_with_text(CAP)),
    "an HTML body over the cap whose text is under it": lambda: (
        "2",
        html_over_the_cap_with_a_short_text(),
    ),
}

#: shape -> the digest of what the code before the item (edac5cb) stored and sent.
GOLDEN21: dict[str, str] = {
    "a small comment": "d5eb03619cc5350b8d19838b",
    "a comment of the cap less one byte": "b9f8d1a5674fc48bdd3aa124",
    "a comment of the cap": "78eed69803dc02906127f529",
    "a comment of the cap in two-byte characters": "64d43615bd274e88ac853e0a",
    "a comment of the cap with CRLF line ends": "80912acef241149da7768048",
    "an HTML body whose text is the cap": "662d3feb4a0008e8565dc51e",
    "an HTML body over the cap whose text is under it": "6c878583aa6844e7effe519a",
}


async def run_case_21(
    shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """One shape in a fresh world: what ``one_reading_scenarios.run_case_219`` makes of a Forwardees
    forward (the answer, the refusals logged, everything stored and queued)."""
    kind, comment = SHAPES_21[shape]()
    # (the invite a Forwardees forward carries is stamped with the moment it is made)
    monkeypatch.setattr("pyexchangeserver.meetings._now_compact", lambda: "20261015T080000Z")
    with sc.scenario_world(tmp_path, monkeypatch) as (env, logs):
        client = await sc.with_servers(env)
        try:
            phone = EasClient(client, username=sc.ALICE, password=sc.PASSWORD, device_id="phone-1")
            fid, mid = await sc.calendar_item(env, phone)
            request = sc.forwardees_request(fid, mid, "fw-1", comment, kind=kind)
            answers = [sc._status(await phone.send("SmartForward", request))]
        finally:
            await client.close()
        return {"answer": answers, "logs": sorted(logs), **sc.dump_world(env.factory)}


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in text.lower()).strip("-")


@pytest.mark.parametrize("shape", list(SHAPES_21))
@big_body
async def test_a_comment_within_the_cap_is_stored_and_sent_as_before(
    shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Forwardees forward of an appointment with the comment ``shape`` names (a small one; one
    just under the cap, at it, and at it in two-byte characters; one whose Data has CRLF line ends
    and is over the cap while the comment is at it; HTML whose text is at the cap, and HTML over
    the cap whose text is a sentence): the wire message, the queue, the rows of the Sent copy and
    the answer, digested. The digests are those of edac5cb, where they were recorded. (Passes on
    edac5cb: it is the code after that is held to them.)"""
    result = await run_case_21(shape, tmp_path, monkeypatch)
    assert result["answer"] == ["ok"], result["answer"]
    digest = sc.digest(result)
    if GOLDEN_DIR:
        out = Path(GOLDEN_DIR)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{_slug(shape)}.json").write_text(
            json.dumps(result, indent=1, sort_keys=True, default=str), encoding="utf-8"
        )
        with open(out / "golden.txt", "a", encoding="utf-8") as table:
            table.write(f"{shape}|{digest}\n")
        return
    assert GOLDEN21, "the digests of the code before the item have not been recorded"
    assert digest == GOLDEN21[shape], f"{shape}: {digest}"


def test_every_shape_has_its_digest_and_every_digest_its_shape() -> None:
    """A shape added without being recorded on edac5cb fails here, and so does a digest whose shape
    is gone. (Passes on edac5cb: the table is complete there too.)"""
    assert set(GOLDEN21) == set(SHAPES_21)


# --------------------------------------------------------------------------- #
# The peak of a send at the cap
# --------------------------------------------------------------------------- #

#: What a Forwardees send at the cap may hold at once, in multiples of the message it stores (the
#: gates' measure, ``test_gates.measure``: Python's allocations and SQLite's together,
#: statement by statement). Measured on this tree for a comment of exactly 1 MiB, three runs
#: each, the same to four figures, on two texts:
#:
#: * lines of 37 characters, which is what text looks like: 16.27 x a message of 1.03 MiB (16.7 MiB
#:   of Python in the phase of the outbound row's INSERT, none of SQLite's), 18.16 x with each part
#:   at its own peak. The bound is 18 x: a margin of 1.7 x (11 %).
#: * the dearest text there is (``dearest_text``): 37.26 x a message of 1.67 MiB (62.1 MiB of
#:   Python, none of SQLite's), 39.19 x with each part at its own peak. The bound is 41 x: a
#:   margin of 3.7 x (10 %).
#:
#: The 3 x gate leaves its highest path (2.84 x) 5 %. A copy of the whole message more would not
#: be seen by either bound; the test of the form at the moment it submits (2.07 x of a 2.5 x
#: bound) sees that one. The 3 x (``TARGET``) is for messages of photos, and the form is not
#: one of the gated paths (``test_gates``, "Not gated"): a text costs the parse layer's
#: line objects, one for each line. What the cap gives is a worst case that does not
#: grow with the request: 62 MiB at the cap for the dearest text (62 x the comment; the same text
#: of 8 MiB was 498 MiB before the cap, and one of 60 MiB would have passed MemoryMax by itself),
#: 17 MiB for ordinary text. Two sends of the dearest text at once come to 124 MiB, 6 % of the
#: service's MemoryMax of 2 GiB.
PEAK_BOUND_X = {"lines of 37 characters": 18.0, "the dearest text": 41.0}

#: The comments of exactly 1 MiB the peak is measured on.
PEAK_COMMENTS: dict[str, Callable[[], str]] = {
    "lines of 37 characters": lambda: sc.comment_of_bytes(CAP),
    "the dearest text": lambda: dearest_text(CAP),
}


@pytest.mark.parametrize("shape", list(PEAK_COMMENTS))
@big_body
async def test_a_forwardees_send_at_the_cap_peaks_within_its_bound(
    shape: str, rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    """A SmartForward in the Forwardees form with a comment of exactly 1 MiB, measured as the gates
    measure a send (a warm-up forward first, the request built before the count starts): the most
    Python and SQLite hold at once above what they held before it began, against the largest
    message the send stored, at most ``PEAK_BOUND_X`` x it. (Passes on edac5cb: a comment at the cap
    is sent as before; this holds the cost of that send to its bound.)"""
    rig = await rig_for("ews_sendonly", 1)
    comment = PEAK_COMMENTS[shape]()
    assert utf8_len(comment) == CAP
    send = await make_forwardees_send(rig, comment)
    peak = await peak_of_send(send, rig.world)
    assert peak.message > CAP, "the message the send stored is the comment and more"
    bound = PEAK_BOUND_X[shape]
    assert peak.multiple <= bound, f"{shape}: {peak.describe()}; the bound is {bound} x"
