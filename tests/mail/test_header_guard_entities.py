"""The header guard, third pass -- the headers of EVERY entity, and what a damaged list keeps.

An independent re-check of the second pass found, and these tests pin:

* a version or a transfer encoding was always read by the stdlib, which is quadratic on the
  comments and the text after the token -- 32 KB of ``(a(b)c)`` took 10 s, in every part (a part's
  header is outside the 32 KB / 256 KB limits of the message's own);
* the entity pre-screen counted ``rfc822`` mentions apart from boundaries (300 embedded messages
  are 602 entities and passed), materialised every match (+289 MB for 32 MB of ``rfc822``) and ran
  on the event loop;
* a parameter past the 128th or the 16 KB was dropped, a ``filename`` or a ``boundary`` with it;
* the header block of a part or an embedded message was not limited and not truncated on read;
* one damaged element of an address list could lose its own recipient where main keeps it.

Each test here fails on ``f87d43a`` (the second pass).
"""

from __future__ import annotations

import asyncio
import threading
import time
from email.utils import getaddresses
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content import headerguard
from pyexchangeserver.content.headerguard import (
    DEFAULT_MAX_HEADER_BYTES,
    DEFAULT_MAX_HEADER_FIELD_BYTES,
    DEFAULT_MAX_MIME_PARTS,
    DEFAULT_POLICY,
    HEADER_SIZE_REPLY,
    HeaderLimitError,
    HeaderLimits,
    MimePartsLimitError,
    parse_bytes,
)
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

# The timings below are CPU time of the calling thread; see conftest.gc_quiet.
pytestmark = pytest.mark.usefixtures("gc_quiet")

BOUND = 2.0
FIELD = DEFAULT_MAX_HEADER_FIELD_BYTES - 200  # one field just under the 32 KB limit


def _unit(unit: str, size: int = FIELD) -> str:
    return (unit * (size // len(unit) + 1))[:size]


def _message(parts: list[str], *, head: str = "") -> bytes:
    return (
        "From: a@x.test\r\nTo: b@x.test\r\nMIME-Version: 1.0\r\n"
        f"{head}Content-Type: multipart/mixed; boundary=B\r\n\r\n"
        + "".join(f"--B\r\n{part}\r\n" for part in parts)
        + "--B--\r\n"
    ).encode()


def _plain(index: int = 0) -> str:
    return f"Content-Type: text/plain\r\n\r\nhello {index}"


# --------------------------------------------------------------------------- #
# A transfer encoding or a version is read in linear time, in every part
# --------------------------------------------------------------------------- #

HOSTILE_UNITS = ["(a(b)c)", ".@", "<<", ";", "x(", "=?a?b??", '"', "\\"]


@pytest.mark.parametrize("unit", HOSTILE_UNITS)
@pytest.mark.parametrize("header", ["Content-Transfer-Encoding", "MIME-Version"])
def test_a_long_transfer_encoding_or_version_is_read_in_linear_time(header: str, unit: str) -> None:
    raw = f"From: a@x.test\r\n{header}: {_unit(unit)}\r\n\r\nbody\r\n".encode()
    HeaderLimits().check(raw)
    started = time.thread_time()
    parsed = parse_message(raw)
    assert time.thread_time() - started < BOUND, (header, unit)
    assert parsed.sender is not None


def test_a_hundred_parts_with_a_long_transfer_encoding_each_are_read_in_linear_time() -> None:
    """The headers of a part are outside the limits of the message's own: 100 parts of 32 KB each
    held a thread for 15 minutes."""
    parts = [
        f"Content-Type: application/octet-stream\r\n"
        f"Content-Transfer-Encoding: base64 {_unit('(a(b)c)', FIELD - 64)}{index:05d}\r\n\r\nAAAA"
        for index in range(100)
    ]
    started = time.thread_time()
    parsed = parse_message(_message(parts))
    assert time.thread_time() - started < 4 * BOUND
    assert len(parsed.attachments) == 100


TRANSFER_ENCODINGS = [
    "base64",
    "BASE64",
    " quoted-printable ",
    "7bit (comment (nested)) ",
    "(c)8bit",
    "x-uuencode (x",
    "=?utf-8?q?base64?=",
    "=?utf-8?q?=ZZ?=",
    "base64 extra text",
    '"base64"',
    "",
    ";",
]
VERSIONS = ["1.0", " 1 . 0 ", "(c) 1.0 (d)", "1", "1.", ".1", "x.y", "2.10", "1.0 (x", "²", "1..0"]


@pytest.mark.parametrize("value", TRANSFER_ENCODINGS)
def test_a_transfer_encoding_read_by_the_linear_reader_is_the_stdlibs(value: str) -> None:
    main = DEFAULT_POLICY.header_factory("Content-Transfer-Encoding", value)
    with patch.object(headerguard, "LINEAR_READ_CHARS", -1):
        got = DEFAULT_POLICY.header_factory("Content-Transfer-Encoding", value)
    assert "Linear" in type(got).__name__
    assert got.cte == main.cte
    known = {"base64", "7bit", "8bit", "quoted-printable", "binary", "x-uuencode"}
    assert (str(got).lower() in known) == (str(main).lower() in known)


@pytest.mark.parametrize("value", VERSIONS)
def test_a_version_read_by_the_linear_reader_is_the_stdlibs(value: str) -> None:
    main = DEFAULT_POLICY.header_factory("MIME-Version", value)
    with patch.object(headerguard, "LINEAR_READ_CHARS", -1):
        got = DEFAULT_POLICY.header_factory("MIME-Version", value)
    assert "Linear" in type(got).__name__
    assert (got.major, got.minor, got.version) == (main.major, main.minor, main.version)


def test_a_short_transfer_encoding_still_goes_to_the_stdlib() -> None:
    header = DEFAULT_POLICY.header_factory("Content-Transfer-Encoding", "quoted-printable")
    assert "Linear" not in type(header).__name__
    long = DEFAULT_POLICY.header_factory("Content-Transfer-Encoding", "7bit " + "(c)" * 40)
    assert "Linear" in type(long).__name__ and long.cte == "7bit"


def test_a_long_transfer_encoding_does_not_stop_a_part_from_being_decoded() -> None:
    body = "SGVsbG8gd29ybGQ="  # base64 of "Hello world"
    raw = _message(
        [
            "Content-Type: text/plain\r\nContent-Transfer-Encoding: base64\r\n\r\n" + body,
            f"Content-Type: application/octet-stream\r\n"
            f"Content-Transfer-Encoding: base64 {'(x)' * 100}\r\n\r\nAAAA",
        ]
    )
    parsed = parse_message(raw)
    assert (parsed.body_text or "").strip() == "Hello world"
    assert len(parsed.attachments) == 1


# --------------------------------------------------------------------------- #
# The entity count is the parser's own, and it is not computed on the loop
# --------------------------------------------------------------------------- #


def _rfc822_parts(count: int) -> bytes:
    return _message(
        [
            f"Content-Type: message/rfc822\r\n\r\nFrom: i{i}@x.test\r\nSubject: inner {i}\r\n\r\nx"
            for i in range(count)
        ]
    )


@pytest.mark.parametrize("count", [300, 490])
def test_embedded_messages_count_twice_at_ingress(count: int) -> None:
    """A ``message/rfc822`` part is two entities (the part, and the message inside it): 300 of
    them are 602, over the limit, and used to pass -- then to be cut at 249 when read."""
    with pytest.raises(MimePartsLimitError):
        HeaderLimits().check(_rfc822_parts(count))
    HeaderLimits().check(_rfc822_parts(DEFAULT_MAX_MIME_PARTS // 2 - 5))


def test_every_entity_the_reader_reads_is_one_the_ingress_counted() -> None:
    raw = _rfc822_parts(DEFAULT_MAX_MIME_PARTS // 2 - 5)
    HeaderLimits().check(raw)
    assert len(parse_message(raw).attachments) == DEFAULT_MAX_MIME_PARTS // 2 - 5


def test_a_delivery_status_with_many_blocks_is_refused_at_ingress() -> None:
    blocks = "".join(
        f"Final-Recipient: rfc822; r{i}@x.test\r\nAction: failed\r\n\r\n" for i in range(600)
    )
    raw = _message(["Content-Type: message/delivery-status\r\n\r\n" + blocks])
    with pytest.raises(MimePartsLimitError):
        HeaderLimits().check(raw)


def test_the_entity_check_reads_nothing_it_does_not_have_to() -> None:
    # no boundary line, no message/ type: one entity, the message itself
    raw = b"From: a@x.test\r\nContent-Type: text/plain\r\n\r\n" + b"rfc822 " * 600_000
    started = time.thread_time()
    HeaderLimits().check(raw)
    assert time.thread_time() - started < BOUND


@pytest.mark.parametrize("type_", ["message/rfc822", "MESSAGE/RFC822", "mEssage/Rfc822"])
def test_a_root_that_is_an_embedded_message_is_checked_in_any_case(type_: str) -> None:
    inner = "Subject: s\r\nX-Pad: " + "a" * (DEFAULT_MAX_HEADER_FIELD_BYTES + 10) + "\r\n\r\nx"
    raw = f"From: a@x.test\r\nContent-Type: {type_}\r\n\r\n{inner}".encode()
    with pytest.raises(HeaderLimitError):
        HeaderLimits().check(raw)


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'entities.db'}")
    init_schema(engine)
    made = create_session_factory(engine)
    with session_scope(made) as session:
        create_user(session, "alice@example.com", "pw")
    return made


async def test_the_smtp_check_runs_off_the_event_loop(factory: sessionmaker[Session]) -> None:
    # (the check is made as the message is read, once: the reading
    # starts with the limits of the header block, ``check_block``, and the structure is checked
    # as the parser meets it; the whole of it runs in the worker thread)
    seen: list[int] = []
    real = HeaderLimits.check_block

    def spy(self: HeaderLimits, raw: bytes) -> None:
        seen.append(threading.get_ident())
        real(self, raw)

    session = SmtpSession(asyncio.get_running_loop())
    session.peer = ("203.0.113.9", 4444)  # ty: ignore[invalid-assignment]
    session.host_name = "mx.sender.example"
    envelope = Envelope()
    envelope.mail_from = "s@sender.example"
    envelope.rcpt_tos = ["alice@example.com"]
    envelope.content = _rfc822_parts(3)
    with patch.object(HeaderLimits, "check_block", spy):
        reply = await InboundHandler(factory).handle_DATA(None, session, envelope)
    assert reply.startswith("250")
    assert seen and seen[0] != threading.get_ident()


# --------------------------------------------------------------------------- #
# The header block of every entity is limited
# --------------------------------------------------------------------------- #


def test_a_part_with_a_header_field_over_the_limit_is_refused_at_ingress() -> None:
    wide = f"Content-Type: text/plain\r\nX-Wide: {_unit('a', DEFAULT_MAX_HEADER_FIELD_BYTES + 10)}"
    with pytest.raises(HeaderLimitError) as caught:
        HeaderLimits().check(_message([_plain(), wide + "\r\n\r\nx"]))
    assert caught.value.what == "field"
    assert headerguard.limit_reply(caught.value) == HEADER_SIZE_REPLY


def test_a_part_with_a_header_block_over_the_limit_is_refused_at_ingress() -> None:
    fields = "".join(f"X-Pad-{i}: {_unit('a', 30_000)}\r\n" for i in range(10))
    assert len(fields) > DEFAULT_MAX_HEADER_BYTES
    with pytest.raises(HeaderLimitError) as caught:
        HeaderLimits().check(_message([_plain(), fields + "Content-Type: text/plain\r\n\r\nx"]))
    assert caught.value.what == "block"


def test_a_part_with_too_many_header_fields_is_refused_at_ingress() -> None:
    fields = "".join(f"X-{i}: v\r\n" for i in range(DEFAULT_MAX_MIME_PARTS * 3))
    with pytest.raises(HeaderLimitError) as caught:
        HeaderLimits().check(_message([fields + "\r\nx"]))
    assert caught.value.what == "fields"


def test_an_embedded_message_with_a_header_field_over_the_limit_is_refused_at_ingress() -> None:
    raw = _message(
        [
            "Content-Type: message/rfc822\r\n\r\nFrom: i@x.test\r\n"
            f"Subject: {_unit('=?a?b??', DEFAULT_MAX_HEADER_FIELD_BYTES + 100)}\r\n\r\nx"
        ]
    )
    with pytest.raises(HeaderLimitError):
        HeaderLimits().check(raw)


def test_parts_with_fields_just_under_the_limits_are_accepted() -> None:
    wide = f"Content-Type: text/plain\r\nX-Wide: {_unit('a', DEFAULT_MAX_HEADER_FIELD_BYTES - 100)}"
    HeaderLimits().check(_message([wide + "\r\n\r\nx", _plain(1)]))
    # ... and a body line of any length is no header: 300 KB of base64 without a blank line
    body = "A" * 76 + "\r\n"
    big = "Content-Type: application/octet-stream\r\n\r\n" + body * 4000
    HeaderLimits().check(_message([_plain(), big]))


def test_the_limits_of_a_part_can_be_set_or_switched_off() -> None:
    wide = f"Content-Type: text/plain\r\nX-Wide: {_unit('a', 5_000)}\r\n\r\nx"
    raw = _message([wide])
    HeaderLimits().check(raw)
    with pytest.raises(HeaderLimitError):
        HeaderLimits(max_field_bytes=4_000).check(raw)
    HeaderLimits(max_field_bytes=0, max_bytes=0, max_fields=0, max_parts=0).check(raw)


def test_a_field_of_a_stored_message_is_read_as_its_first_32_kb() -> None:
    """A message that got past the limits (stored before them) is read, but a field of 4 MB is read
    as the first 32 KB: the reader's cost is bounded by what is kept, not by what was sent."""
    subject = _unit("word ", 4 * 1024 * 1024)
    raw = _message(
        [f"Content-Type: message/rfc822\r\n\r\nFrom: i@x.test\r\nSubject: {subject}\r\n\r\nx"]
    )
    started = time.thread_time()
    parsed = parse_message(raw)
    assert time.thread_time() - started < BOUND
    assert parsed.attachments
    top = parse_bytes(f"From: a@x.test\r\nSubject: {subject}\r\n\r\nx".encode())
    assert len(str(top["subject"])) == headerguard.FIELD_READ_CHARS


@pytest.mark.parametrize("header", ["Content-Type", "Content-Disposition", "Content-ID"])
@pytest.mark.parametrize("unit", [";;", "<", "@", '"\\', "=?a?b?"])
def test_a_hostile_header_of_a_part_of_any_size_is_read_quickly(header: str, unit: str) -> None:
    hostile = _unit(unit, 4 * 1024 * 1024)
    raw = _message([_plain(), f"{header}: {hostile}\r\n\r\nAAAA"])
    started = time.thread_time()
    parse_message(raw)
    assert time.thread_time() - started < BOUND


def test_many_hostile_part_headers_are_read_within_the_message_wide_budget() -> None:
    """Every part has a 30 KB hostile ``Content-Type``, each different: the linear reader reads
    :data:`LINEAR_READ_BUDGET` characters of them and the rest as their first few hundred."""
    parts = [
        f"Content-Type: application/octet-stream; a={_unit('<;', 30_000)}{index:05d}\r\n\r\nAAAA"
        for index in range(100)
    ]
    started = time.thread_time()
    parse_message(_message(parts))
    assert time.thread_time() - started < 4 * BOUND


# --------------------------------------------------------------------------- #
# The parameters the server acts on are never left out
# --------------------------------------------------------------------------- #


def _attachment_name(disposition: str) -> list[str]:
    raw = _message(
        [
            _plain(),
            f"Content-Type: application/pdf\r\nContent-Disposition: {disposition}\r\n\r\nAAAA",
        ]
    )
    return [a.name for a in parse_message(raw).attachments]


def test_a_file_name_after_two_hundred_parameters_is_the_file_name() -> None:
    many = "; ".join(f"x{i}=v{i}" for i in range(200))
    assert _attachment_name(f'attachment; {many}; filename="late.txt"') == ["late.txt"]


def test_a_file_name_after_thirty_kilobytes_of_parameters_is_the_file_name() -> None:
    many = "; ".join(f"x{i}=" + "v" * 100 for i in range(300))
    assert _attachment_name(f'attachment; {many}; filename="late2.txt"') == ["late2.txt"]


def test_a_boundary_after_two_hundred_parameters_still_makes_the_message_multipart() -> None:
    many = "; ".join(f"x{i}=v{i}" for i in range(200))
    raw = (
        f"From: a@x.test\r\nContent-Type: multipart/mixed; {many}; boundary=B\r\n\r\n"
        "--B\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
        "--B\r\nContent-Type: application/pdf; name=a.pdf\r\n"
        "Content-Disposition: attachment; filename=a.pdf\r\n\r\nAAAA\r\n--B--\r\n"
    ).encode()
    parsed = parse_message(raw)
    assert len(parsed.attachments) == 1 and (parsed.body_text or "").strip() == "hi"


def test_a_charset_after_the_caps_is_still_the_charset() -> None:
    many = "; ".join(f"x{i}=v{i}" for i in range(200))
    head = f"From: a@x.test\r\nContent-Type: text/plain; {many}; charset=iso-8859-1\r\n\r\n"
    raw = head.encode() + "caf\xe9".encode("latin-1")
    assert (parse_message(raw).body_text or "").strip() == "café"


def test_only_the_parameters_that_matter_are_exempt_from_the_caps() -> None:
    many = "; ".join(f"x{i}=v{i}" for i in range(300))
    message = parse_bytes(f"Content-Type: text/plain; {many}; name=n.txt\r\n\r\nx".encode())
    assert message.get_param("name") == "n.txt"
    assert message.get_param("x0") == "v0"
    assert message.get_param("x250") is None  # past the 128th: left out, as before


# --------------------------------------------------------------------------- #
# One damaged element of a list does not cost its own recipient
# --------------------------------------------------------------------------- #

SEEDS = [
    "a@x.test, b@y.test",
    'Alice <a@x.test>, "B, C" <b@y.test>, c@z.test',
    "a@x.test, b@y.test, c@z.test, d@w.test",
]
MUTATIONS = [
    "(",
    ")",
    '"',
    "\\",
    "<",
    ">",
    ",",
    ";",
    ":",
    " ",
    "\t",
    "@",
    "[",
    "]",
    ".",
    "'",
    "=",
    "?",
    "é",
]
SEED_ADDRESSES = {"a@x.test", "b@y.test", "c@z.test", "d@w.test"}


def _main_reads(value: str) -> set[str] | None:
    try:
        with stdlib_only():
            header = DEFAULT_POLICY.header_factory("To", value)
            return {a.casefold() for _, a in getaddresses([str(header)]) if a}
    except Exception:  # noqa: BLE001 - a value the stdlib's parser raises on
        return None


def stdlib_only() -> Any:
    return patch.multiple(headerguard, LINEAR_READ_CHARS=10**9, STDLIB_READ_BUDGET=10**9)


def test_no_single_damage_to_a_list_loses_a_recipient_main_keeps() -> None:
    lost: list[tuple[str, set[str], set[str]]] = []
    for seed in SEEDS:
        for pos in range(len(seed) + 1):
            for mutation in MUTATIONS:
                value = seed[:pos] + mutation + seed[pos:]
                main = _main_reads(value)
                if main is None:
                    continue
                ours = {a.casefold() for _, a in headerguard.address_pairs(value) if a}
                missing = (main & SEED_ADDRESSES) - ours
                if missing:
                    lost.append((value, main, ours))
    assert not lost, lost[:5]


A1_PAD = ", ".join(f"u{i}@x.test" for i in range(58))


@pytest.mark.parametrize(
    ("damage", "expected"),
    [
        (A1_PAD + ", b@y.test:", "b@y.test"),
        (A1_PAD + ", b@y.test]", "b@y.test"),
        (A1_PAD + ", b@y.test[", "b@y.test"),
        (A1_PAD + ', b@y.test"', "b@y.test"),
        (A1_PAD + ", b@y.test\\", "b@y.test"),
        ("a@x.test[, " + A1_PAD, "a@x.test"),
    ],
)
def test_a_long_list_keeps_the_recipient_next_to_the_damage(damage: str, expected: str) -> None:
    raw = f"From: s@x.test\r\nTo: {damage}\r\nSubject: s\r\n\r\nb".encode()
    assert len(damage) > headerguard.LINEAR_READ_CHARS
    addresses = [a.address for a in parse_message(raw).to]
    assert expected in addresses and len(addresses) == 59
    main = _main_reads(damage)
    assert main is not None and {a.casefold() for a in addresses} == main


def test_a_plain_list_does_not_reach_for_the_stdlib() -> None:
    """The stdlib's parser is for damaged elements only: a clean list costs the legacy parser."""
    with patch.object(headerguard, "_stdlib_pairs", side_effect=AssertionError("stdlib")):
        pairs, clean = headerguard.read_addresses(
            ", ".join(f"Name {i} <u{i}@x.test>" for i in range(200))
        )
    assert len(pairs) == 200 and clean


def test_damaged_elements_spend_the_message_budget_not_more() -> None:
    value = ", ".join(f"u{i}@x.test[" for i in range(2000))  # 2000 damaged elements
    started = time.thread_time()
    pairs, clean = headerguard.read_addresses(value)
    assert time.thread_time() - started < BOUND
    assert len(pairs) == 2000 and not clean  # (all of them kept: the rest by the first mailbox)
