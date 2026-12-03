"""set5-01: a malformed RFC 2047 encoded word never fails a message.

B16 (``defang_headers``) decodes every encoded word of a header block to find the ones that stand
for a CR / LF / NUL. It decoded with ``email.header.decode_header`` and caught three exception
types; a word such as ``Subject: =?utf-8?b?A?=`` raises ``email.errors.HeaderParseError`` (not a
``ValueError``), so ``parse_message`` -- inbound SMTP delivery, EWS ``CreateItem`` MimeContent,
the send-identity gate, ``submit`` and EAS SendMail / SmartReply / SmartForward -- started to raise
where main parsed the message. The decoder is now the one the standard library's header parser
uses (so a word it reads as a CR is a word this sees as one), and a word that cannot be decoded is
left exactly as it came.

The contract these tests pin:

* ``defang_headers`` never raises, whatever the word, and returns the SAME bytes when no word
  decodes to a CR / LF / NUL;
* ``parse_message`` parses what it parsed before B16 (the header values equal the standard
  library's own reading of the same bytes) and never lets a CR / LF / NUL from a header through;
* the inbound SMTP path and an EWS send accept a message with such a header (no HTTP 500).

The one place this goes past main: an address header that is only an encoded word with no text
(``To: =?utf-8?q??=``) is an ``IndexError`` inside the standard library's header parser, and main's
``parse_message`` raised it. It now reads as a header that names nobody.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from email import message_from_bytes
from email.policy import default as default_policy
from email.utils import getaddresses
from pathlib import Path

import aiosmtplib
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.content.mime import ParsedMessage, defang_headers, parse_message
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

OWNER = "alice@example.com"
TO = "bob@remote.example"
REPLY_TO = "reply@remote.example"
BREAKS = re.compile(r"[\r\n\x00]")


@dataclass(frozen=True)
class Word:
    """One hostile header word and what is expected of it."""

    name: str
    text: bytes
    #: True when the standard library's header parser reads it as text holding a CR / LF / NUL
    #: (so ``defang_headers`` must rewrite it); False when it must be left untouched.
    breaks: bool


WORDS = [
    # --- malformed base64 ---------------------------------------------------------------------
    Word("b64-one-char", b"=?utf-8?b?A?=", False),
    Word("b64-five-chars", b"=?utf-8?b?SGkgQ?=", False),
    Word("b64-padding-in-the-middle", b"=?utf-8?b?SG=k?=", False),
    Word("b64-data-after-padding", b"=?utf-8?b?SGk=SGk=?=", False),
    Word("b64-too-much-padding", b"=?utf-8?b?SGk=====?=", False),
    Word("b64-all-padding", b"=?utf-8?b?====?=", False),
    Word("b64-stray-char", b"=?utf-8?b?SGk*?=", False),
    Word("b64-not-base64-chars", b"=?utf-8?b?!!!!?=", False),
    Word("b64-high-byte", b"=?utf-8?b?\xff?=", False),
    Word("b64-empty", b"=?utf-8?b??=", False),
    # --- malformed Q --------------------------------------------------------------------------
    Word("q-bad-hex", b"=?utf-8?q?=ZZ?=", False),
    Word("q-truncated-escape", b"=?utf-8?q?abc=4?=", False),
    Word("q-empty", b"=?utf-8?q??=", False),
    # --- charsets nothing can use -------------------------------------------------------------
    Word("charset-unknown-b", b"=?x-unknown?b?SGk=?=", False),
    Word("charset-unknown-q", b"=?x-unknown?q?Hi?=", False),
    Word("charset-not-text", b"=?base64?b?SGk=?=", False),
    Word("charset-undefined", b"=?undefined?b?SGk=?=", False),
    Word("charset-idna", b"=?idna?b?SGk=?=", False),
    Word("charset-with-nul", b"=?utf\x00-8?b?SGk=?=", False),
    Word("charset-language-tag", b"=?utf-8*en?b?A?=", False),
    # --- the case of the type letter ----------------------------------------------------------
    Word("upper-B", b"=?UTF-8?B?A?=", False),
    Word("upper-Q", b"=?UTF-8?Q?=ZZ?=", False),
    Word("upper-B-fine", b"=?UTF-8?B?SGk=?=", False),
    # --- adjacent words -----------------------------------------------------------------------
    Word("adjacent-malformed", b"=?utf-8?b?A?= =?utf-8?b?SGk=?= =?utf-8?q?=ZZ?=", False),
    Word("adjacent-no-space", b"=?utf-8?b?A?==?utf-8?b?SGk=?=", False),
    # --- a word that DOES decode to a break, in every shape -----------------------------------
    Word("break-q", b"=?utf-8?q?Bob=0D=0ABcc=3A_x?=", True),
    Word("break-b", b"=?utf-8?b?Qm9iDQpCY2M6IHg=?=", True),
    Word("break-unpadded-b", b"=?utf-8?b?DQo?=", True),
    Word("break-b-with-stray-char", b"=?utf-8?b?DQ*?=", True),
    Word("break-b-with-stray-char-2", b"=?utf-8?b?D!Q=?=", True),
    Word("break-nul-b", b"=?utf-8?b?AB?=", True),
    Word("break-nul-stray-chars", b"=?utf-8?b?A!B*?=", True),
    Word("break-nul-bad-padding", b"=?utf-8?b?SGkgQQ=A?=", True),
    Word("break-unknown-charset", b"=?x-unknown?q?a=0D=0Ab?=", True),
    Word("break-lone-surrogate", b"=?utf-7?q?+2AA-=0D=0A?=", True),
    Word("break-8bit-byte", b"=?utf-8?q?\xc3\xa9=0D=0A?=", True),
    Word("break-then-malformed", b"=?utf-8?q?a=0D=0Ab?= =?utf-8?b?A?=", True),
    Word("malformed-then-break", b"=?utf-8?b?A?= =?utf-8?q?=0D=0A?=", True),
    Word("break-between-malformed", b"=?utf-8?b?A?= =?utf-8?b?DQo=?= =?utf-8?q?=ZZ?=", True),
    # --- a break behind a charset the parser refuses: the parser leaves the word as text ------
    Word("undefined-charset-with-break", b"=?undefined?q?a=0D=0Ab?=", False),
]
HEADERS = ["Subject", "From", "To", "Reply-To"]


def _message(header: str, word: bytes) -> bytes:
    """A message with ``word`` as the whole Subject, or as the display name of an address."""
    values = {
        "Subject": b"hello",
        "From": OWNER.encode(),
        "To": TO.encode(),
        "Reply-To": REPLY_TO.encode(),
    }
    if header == "Subject":
        values[header] = word
    else:
        values[header] = word + b" <" + values[header] + b">"
    lines = [b"%s: %s" % (name.encode(), value) for name, value in values.items()]
    lines += [
        b"Date: Mon, 13 Jul 2026 09:00:00 +0000",
        b"Message-ID: <set5-01@example.com>",
        b"MIME-Version: 1.0",
        b"Content-Type: text/plain; charset=utf-8",
    ]
    return b"\r\n".join(lines) + b"\r\n\r\nbody\r\n"


def _fields(parsed: ParsedMessage) -> list[str]:
    """Every header-derived string of a parse."""
    out = [parsed.subject]
    people = [parsed.sender, parsed.actual_sender, *parsed.to, *parsed.cc, *parsed.bcc]
    for person in [*people, *parsed.reply_to]:
        if person is not None:
            out += [person.name, person.address]
    return out


def _stdlib_reading(raw: bytes, header: str) -> str | list[tuple[str, str]] | None:
    """What main's ``parse_message`` took from ``header``: the standard library's own reading of the
    bytes as they are (``None`` where the library itself raises)."""
    message = message_from_bytes(raw, policy=default_policy)
    try:
        if header == "Subject":
            return str(message["subject"] or "")
        values = [str(v) for v in message.get_all(header, [])]
        return [(name, addr) for name, addr in getaddresses(values) if addr]
    except (ValueError, IndexError):
        return None


def _case_id(case: tuple[str, Word]) -> str:
    return f"{case[0]}-{case[1].name}"


CASES = [(header, word) for header in HEADERS for word in WORDS]


# --------------------------------------------------------------------------- #
# defang_headers never raises, and touches nothing it does not have to
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("case", CASES, ids=_case_id)
def test_defang_never_raises_and_leaves_what_is_fine_as_it_was(case: tuple[str, Word]) -> None:
    header, word = case
    raw = _message(header, word.text)
    fixed = defang_headers(raw)
    assert isinstance(fixed, bytes)
    if word.breaks:
        assert fixed != raw
        assert fixed.endswith(b"\r\n\r\nbody\r\n")  # the body is never read
    else:
        assert fixed is raw  # the very same bytes: a signature over them survives


@pytest.mark.parametrize("case", [c for c in CASES if c[1].breaks], ids=_case_id)
def test_defang_neutralises_every_word_that_does_decode_to_a_break(
    case: tuple[str, Word],
) -> None:
    header, word = case
    fixed = defang_headers(_message(header, word.text))
    # What the standard library now reads from the header holds no CR / LF / NUL ...
    reading = _stdlib_reading(fixed, header)
    if isinstance(reading, str):
        assert not BREAKS.search(reading)
    elif reading is not None:
        assert not any(BREAKS.search(name + addr) for name, addr in reading)
    # ... and it reads the same header block under the SMTP policy used by the send gates.
    assert b"\r\nBcc:" not in fixed
    assert fixed.count(b"\r\n\r\n") == 1, "the header block did not grow a blank line"


@pytest.mark.parametrize("word", WORDS, ids=lambda w: w.name)
def test_defang_of_a_bare_word_header_block(word: Word) -> None:
    """No body, no blank line, no trailing newline: just the word."""
    assert isinstance(defang_headers(b"Subject: " + word.text), bytes)
    assert isinstance(defang_headers(word.text), bytes)


def test_defang_of_hostile_inputs_that_are_not_even_words() -> None:
    for raw in (
        b"",
        b"=?",
        b"?=",
        b"=?=?=?=?",
        b"Subject: =?utf-8?b?",
        b"Subject: =?utf-8?b??",
        b"Subject: =?\xff\xfe?b?SGk=?=\r\n\r\n",
        b"Subject: =?utf-8?b?\xff?=\r\n\r\n",
        b"Subject: =?utf-8?z?SGk=?=\r\n\r\n",
        b"\x00\x00\x00=?utf-8?b?A?=\x00",
    ):
        assert defang_headers(raw) == raw


def test_a_nul_in_the_charset_name_is_not_a_crash() -> None:
    """The charset name is the one part of the word the codec registry rejects with a ValueError."""
    raw = _message("Subject", b"=?utf\x00-8?q?a=0D=0Ab?=")
    assert defang_headers(raw) is raw


# --------------------------------------------------------------------------- #
# an over-long header: still no raise, still no time bomb
# --------------------------------------------------------------------------- #


def _long_headers(words: int) -> list[tuple[str, bytes]]:
    return [
        ("many-malformed-words", b"Subject: " + b"=?utf-8?b?A?= " * words),
        ("many-breaks", b"Subject: " + b"=?utf-8?q?a=0D=0Ab?= " * words),
        ("one-huge-word", b"Subject: =?utf-8?b?" + b"A" * 400_000 + b"?="),
        ("one-huge-malformed-word", b"Subject: =?utf-8?b?" + b"A" * 400_001 + b"?="),
        ("one-huge-break-word", b"Subject: =?utf-8?b?" + b"DQo=" * 100_000 + b"?="),
        ("unterminated-words", b"Subject: " + b"=?utf-8?b?AAAA" * words),
        ("question-marks", b"Subject: " + b"=?" * 200_000),
        ("huge-charset", b"Subject: =?" + b"x" * 300_000 + b"?q?abc?="),
    ]


@pytest.mark.parametrize("case", _long_headers(40_000), ids=lambda c: c[0])
def test_defang_of_an_over_long_header_is_fast_and_never_raises(case: tuple[str, bytes]) -> None:
    """The scan is linear: tens of thousands of words, or one word of hundreds of kilobytes."""
    _, header = case
    started = time.monotonic()
    fixed = defang_headers(header + b"\r\nFrom: a@b.example\r\n\r\nbody\r\n")
    assert time.monotonic() - started < 10, "the scan must not take quadratic time"
    assert isinstance(fixed, bytes)


@pytest.mark.parametrize("case", _long_headers(3_000), ids=lambda c: c[0])
def test_parse_message_of_an_over_long_header(case: tuple[str, bytes]) -> None:
    """(The standard library's own header parser is not linear in the number of words, so the
    word count stays modest here.)"""
    _, header = case
    raw = header + b"\r\nFrom: a@b.example\r\n\r\nbody\r\n"
    parsed = parse_message(raw)
    assert parsed.size == len(raw)
    assert parsed.sender is not None and parsed.sender.address == "a@b.example"
    assert not any(BREAKS.search(field) for field in _fields(parsed))


# --------------------------------------------------------------------------- #
# parse_message: parses, and parses as before B16
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("case", CASES, ids=_case_id)
def test_parse_message_parses_it_as_main_did(case: tuple[str, Word]) -> None:
    header, word = case
    raw = _message(header, word.text)
    parsed = parse_message(raw)

    assert parsed.size == len(raw)
    assert parsed.body_text == "body\r\n" or parsed.body_text == "body\n"
    assert parsed.internet_message_id == "<set5-01@example.com>"
    if not BREAKS.search(word.text.decode("latin-1")):  # (a NUL typed in the word is its own text)
        assert not any(BREAKS.search(f) for f in _fields(parsed)), "no break from a header"

    if word.breaks or not word.text.isascii():
        return  # the break contract is covered above; main read 8-bit headers a second way
    reading = _stdlib_reading(raw, header)
    if header == "Subject":
        assert parsed.subject == (reading if reading is not None else "")
        return
    people = {"From": [parsed.sender], "To": parsed.to, "Reply-To": parsed.reply_to}[header]
    got = [(p.name, p.address) for p in people if p is not None]
    # The standard library's own reading -- exactly what main took. Where the library itself
    # refuses the header (an encoded word with no text: an IndexError in its parser), the header
    # names nobody.
    assert got == (reading if isinstance(reading, list) else [])


def test_parse_message_reads_the_other_headers_next_to_a_malformed_subject() -> None:
    parsed = parse_message(_message("Subject", b"=?utf-8?b?A?="))
    assert parsed.sender is not None and parsed.sender.address == OWNER
    assert [p.address for p in parsed.to] == [TO]
    assert [p.address for p in parsed.reply_to] == [REPLY_TO]
    assert parsed.subject == "A"  # the library's lenient reading: what main answered


@pytest.mark.parametrize("header", ["From", "To", "Reply-To"])
def test_parse_message_an_address_header_that_is_only_an_empty_word_names_nobody(
    header: str,
) -> None:
    """Main raised IndexError (inside the standard library's header parser) here."""
    raw = b"%s: =?utf-8?q??=\r\nSubject: hello\r\n\r\nbody\r\n" % header.encode()
    parsed = parse_message(raw)
    assert parsed.subject == "hello"
    assert parsed.body_text is not None and parsed.body_text.strip() == "body"
    people = {"From": [parsed.sender], "To": parsed.to, "Reply-To": parsed.reply_to}[header]
    assert [p for p in people if p is not None] == []


def test_parse_message_a_break_beside_a_malformed_word_is_one_space() -> None:
    parsed = parse_message(_message("Subject", b"=?utf-8?q?a=0D=0Ab?= =?utf-8?b?A?="))
    assert not BREAKS.search(parsed.subject)
    assert parsed.subject.startswith("a b")
    parsed = parse_message(_message("From", b"=?utf-8?b?DQ*?="))  # a CR behind a stray character
    assert parsed.sender is not None
    assert not BREAKS.search(parsed.sender.name) and parsed.sender.address == OWNER


# --------------------------------------------------------------------------- #
# end to end: inbound SMTP delivery
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def mx(tmp_path: Path) -> AsyncIterator[tuple[sessionmaker[Session], int]]:
    """A real inbound (MX) SMTP listener on a loopback port, over a fresh database."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'mx.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw", display_name="Alice Example")
    handler = InboundHandler(factory, bus=NotificationBus())
    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(handler, None), host="127.0.0.1", port=0
    )
    try:
        yield factory, server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()


def _inbox_items(factory: sessionmaker[Session]) -> list[tuple[str, list[str]]]:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.INBOX.value
            )
        )
        assert inbox is not None
        return [
            (i.subject or "", [r.display_name or "" for r in i.recipients])
            for i in session.scalars(select(Item).where(Item.folder_id == inbox.id))
        ]


@pytest.mark.parametrize(
    "word",
    [
        b"=?utf-8?b?A?=",
        b"=?utf-8?b?DQ*?=",
        b"=?x-unknown?b?SGk=?=",
        b"=?utf-8?q?=ZZ?= =?utf-8?b?A?=",
    ],
    ids=["one-char-b64", "cr-behind-stray-char", "unknown-charset", "adjacent"],
)
async def test_inbound_smtp_delivers_a_message_with_a_malformed_encoded_word(
    mx: tuple[sessionmaker[Session], int], word: bytes
) -> None:
    factory, port = mx
    raw = (
        b"From: " + word + b" <sender@remote.example>\r\n"
        b"To: " + word + b" <alice@example.com>\r\n"
        b"Reply-To: " + word + b" <sender@remote.example>\r\n"
        b"Subject: " + word + b"\r\n"
        b"Date: Mon, 13 Jul 2026 09:00:00 +0000\r\n"
        b"Message-ID: <set5-01-smtp@remote.example>\r\n"
        b"MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nbody\r\n"
    )
    async with aiosmtplib.SMTP(hostname="127.0.0.1", port=port) as client:
        await client.ehlo()
        errors, response = await client.sendmail("sender@remote.example", [OWNER], raw)
    assert errors == {}, "every recipient was accepted"
    assert response, "and the message was (a 4xx / 5xx would have raised)"

    ((subject, names),) = _inbox_items(factory)
    assert not BREAKS.search(subject)
    assert not any(BREAKS.search(name) for name in names)
    if word == b"=?utf-8?b?A?=":
        assert subject == "A"  # the library's lenient reading, as on main


# --------------------------------------------------------------------------- #
# end to end: an EWS send (CreateItem MimeContent, SendAndSaveCopy)
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[tuple[sessionmaker[Session], TestClient]]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("subject", "expected_subject"),
    [
        (b"=?utf-8?b?A?=", "A"),
        (b"=?utf-8?b?DQ*?=", None),  # a CR behind a stray character: one space
        (b"=?x-unknown?b?SGk=?=", "Hi"),
        (b"=?utf-8?q?=ZZ?= =?utf-8?b?A?=", None),
    ],
    ids=["one-char-b64", "cr-behind-stray-char", "unknown-charset", "adjacent"],
)
async def test_ews_send_and_save_copy_with_a_malformed_subject_word(
    ews: tuple[sessionmaker[Session], TestClient], subject: bytes, expected_subject: str | None
) -> None:
    factory, client = ews
    raw = _message("Subject", subject)
    created = await EwsClient(client, username=OWNER, password="pw").create_item(
        "SendAndSaveCopy", mime=raw, saved_folder="sentitems"
    )
    (message,) = created
    assert message.get("ResponseClass") == "Success", "not a SOAP fault / HTTP 500"

    with session_scope(factory) as session:
        row = session.scalar(select(OutboundMessage))
        assert row is not None, "the message was sent"
        assert json.loads(row.envelope_to) == [TO]
        relayed = bytes(row.mime_blob)
        copies = session.scalars(select(Item).where(Item.message_class == "IPM.Note")).all()
        assert [c.subject for c in copies], "and a copy was saved"
        assert not any(BREAKS.search(c.subject or "") for c in copies)
        if expected_subject is not None:
            assert {c.subject for c in copies} == {expected_subject}
    assert not BREAKS.search(str(message_from_bytes(relayed, policy=default_policy)["Subject"]))
    assert [n.lower() for n in message_from_bytes(relayed)].count("subject") == 1
    if expected_subject == "A":
        assert subject in relayed  # a word that is merely malformed goes out exactly as it came
