"""The header guard, second pass -- the linear reader must read what main's parser reads.

The bounded reader of ``content/headerguard.py`` replaces the standard library's header parser for a
value over 512 characters (and after a message's read budget). The rule these tests pin: for any
input main's parser handles in time the reader gives main's result, and it may differ only where
main raises or is pathologically slow -- and then it fails SAFE: never an identity taken for the
caller's, never a recipient or attachment silently lost, never a CR / LF / NUL in an output header,
never an exception into delivery.

Each test fails on ``4c82feb`` (the first pass); the cases come from an independent verification of
that commit against main on public mail corpora and on hand-built hostile headers.
"""

from __future__ import annotations

import base64
import re
import time
from contextlib import contextmanager
from email import message_from_bytes
from email import policy as stdlib_policy
from email.message import EmailMessage
from email.utils import getaddresses
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content import headerguard
from pyexchangeserver.content.headerguard import (
    DEFAULT_MAX_MIME_PARTS,
    DEFAULT_POLICY,
    SMTP_POLICY,
    HeaderLimits,
    MimePartsLimitError,
    parse_bytes,
)
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.access import AccessContext
from pyexchangeserver.ews.sendmime import enforce_send_identity as ews_enforce
from pyexchangeserver.smtp.submission import enforce_send_identity as smtp_enforce
from pyexchangeserver.store import (
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)

# The timings below are CPU time of the calling thread; see conftest.gc_quiet.
pytestmark = pytest.mark.usefixtures("gc_quiet")

ALICE = "alice@example.com"
VICTIM = "victim@y.test"
BOUND = 2.0


@contextmanager
def stdlib_only() -> Any:
    """main's reading: the standard library's parser for every header, whatever its length."""
    with (
        patch.object(headerguard, "LINEAR_READ_CHARS", 10**9),
        patch.object(headerguard, "STDLIB_READ_BUDGET", 10**9),
    ):
        yield


def addresses_of(raw: bytes, field: str) -> list[str]:
    parsed = parse_message(raw)
    found = {
        "to": parsed.to,
        "cc": parsed.cc,
        "bcc": parsed.bcc,
        "reply_to": parsed.reply_to,
        "from": [parsed.sender] if parsed.sender else [],
    }[field]
    return [a.address for a in found]


def msg(*headers: bytes, body: bytes = b"body\r\n") -> bytes:
    return b"\r\n".join(headers) + b"\r\n\r\n" + body


PAD = ", ".join(f"u{i}@x.test" for i in range(60))  # 60 addresses: over 512 characters


# --------------------------------------------------------------------------- #
# 1. An identity gate never takes a header it cannot read for the caller's
# --------------------------------------------------------------------------- #

PADDING = " " * 600
FORGED_SENDERS = [
    f"Sender: v@y.test <{VICTIM}>{PADDING}",
    f"Sender: {VICTIM};{PADDING}",
    f"Sender: <{VICTIM}>junk.test{PADDING}",
    f"Sender: {VICTIM},{PADDING}",
    f"Sender: {VICTIM}{PADDING}",
    f"Sender: =?utf-8?q?victim=40y.test?={PADDING}",
    "Sender: v@y.test <victim@y.test>",
    "Sender: <victim@y.test>junk.test",
    "Sender: victim@y.test;",
    f"Sender: ({PADDING}{VICTIM}",
]


@pytest.fixture
def world(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'fidelity.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice")
        create_user(session, VICTIM, "pw", display_name="Victim")
    return factory


def _sent_headers(out: bytes) -> dict[str, list[str]]:
    message = message_from_bytes(out, policy=stdlib_policy.default)
    found: dict[str, list[str]] = {}
    for key in message:
        found.setdefault(key.lower(), []).append(str(message[key]))
    return found


@pytest.mark.parametrize("sender", FORGED_SENDERS)
def test_a_forged_sender_is_dropped_on_smtp_submission_however_it_is_spelt(
    world: sessionmaker[Session], sender: str
) -> None:
    raw = f"From: {ALICE}\r\n{sender}\r\nTo: z@z.test\r\n\r\nbody\r\n".encode()
    with session_scope(world) as session:
        caller = user_by_address(session, ALICE)
        assert caller is not None
        out = smtp_enforce(session, caller, raw)
    assert "sender" not in _sent_headers(out), sender[:40]


@pytest.mark.parametrize("sender", FORGED_SENDERS)
def test_a_forged_sender_is_dropped_on_ews_send_however_it_is_spelt(
    world: sessionmaker[Session], sender: str
) -> None:
    raw = f"From: {ALICE}\r\n{sender}\r\nTo: z@z.test\r\n\r\nbody\r\n".encode()
    with session_scope(world) as session:
        caller = user_by_address(session, ALICE)
        assert caller is not None and caller.mailbox is not None
        access = AccessContext(
            principal=caller,
            principal_mailbox=caller.mailbox,
            effective_mailbox=caller.mailbox,
            session=session,
        )
        out = ews_enforce(access, raw)
    assert "sender" not in _sent_headers(out), sender[:40]


def test_a_from_the_reader_cannot_vouch_for_is_replaced_not_kept(
    world: sessionmaker[Session],
) -> None:
    """``From`` is read cleanly or not at all: a long one with junk after the caller's address, or
    the caller's address beside a second, unreadable ``From``, never passes for the caller's."""
    cases = [
        f"From: <{ALICE}>junk.test{PADDING}\r\nTo: z@z.test",
        f"From: {ALICE}{PADDING}\r\nFrom: =?utf-8?q?victim=40y.test?=;{PADDING}\r\nTo: z@z.test",
        f"From: {ALICE}; {VICTIM}{PADDING}\r\nTo: z@z.test",
        # (read one way the junk is the caller's address, read the other it is someone else's)
        f'From: "{ALICE}"x{PADDING}\r\nTo: z@z.test',
        f"From: <{ALICE}>,{VICTIM}[@{PADDING}\r\nTo: z@z.test",
        f'From: "{ALICE}"=?utf-8?q?victim=40y.test?={PADDING}\r\nTo: z@z.test',
    ]
    for header_block in cases:
        raw = f"{header_block}\r\n\r\nbody\r\n".encode()
        with session_scope(world) as session:
            caller = user_by_address(session, ALICE)
            assert caller is not None
            out = smtp_enforce(session, caller, raw)
        headers = _sent_headers(out)
        assert headers["from"] == [ALICE], header_block[:50]
        assert "victim" not in out.decode(), header_block[:50]


UNCLEAN_LISTS = [
    '"a@b.c"x',
    "<a@b.c>,v@y.test[@x",
    '"a@b.c"=?utf-8?q?victim=40y.test?=',
    "a@b.c <v@y.test>",
    "a@b.c v@y.test",
    "<a@b.c>junk.test",
    "a@b.c;",
    "a@b.c,",
    "g: a@b.c;",
    "a@b.c (c) x",
    "=?utf-8?q?a=40b=2Ec?=",
]
CLEAN_LISTS = [
    "a@b.c",
    "<a@b.c>",
    "Name <a@b.c>",
    '"Doe, John" <a@b.c>, Other Person <d@e.f>',
    "=?utf-8?q?Jos=C3=A9?= <a@b.c>",
    '"=?utf-8?q?Jos=C3=A9?=" <a@b.c> (a comment)',
    "J. Q. Public <a.b+c@d-e.example>",
]


@pytest.mark.parametrize("value", UNCLEAN_LISTS)
def test_a_list_the_two_readers_read_differently_is_not_clean(value: str) -> None:
    """The identity gates rest on :func:`address_header_is_clean`: only a plain ``addr-spec`` or
    ``[phrase] <addr-spec>`` per element, never junk the stdlib parser and ``getaddresses`` read
    to two different addresses."""
    assert headerguard.read_addresses(value)[1] is False


@pytest.mark.parametrize("value", CLEAN_LISTS)
def test_a_plain_address_list_is_clean(value: str) -> None:
    pairs, clean = headerguard.read_addresses(value)
    assert clean is True and pairs


def test_a_readable_caller_sender_and_from_still_pass_untouched(
    world: sessionmaker[Session],
) -> None:
    raw = f"From: Alice <{ALICE}>\r\nTo: z@z.test\r\n\r\nbody\r\n".encode()
    with session_scope(world) as session:
        caller = user_by_address(session, ALICE)
        assert caller is not None
        assert smtp_enforce(session, caller, raw) == raw


# --------------------------------------------------------------------------- #
# 2. A long address header loses no recipient main reads
# --------------------------------------------------------------------------- #

# (the list is the prefix; each is one element the stdlib's own parser reads leniently)
LENIENT_ELEMENTS = {
    "junk after the angle": "<j@x.test>junk.test",
    "a trailing comma": "j@x.test,",
    "a semicolon for a comma": "j@x.test;",
    "an address beside an angle address": "j@x.test <k@x.test>",
    "a stray parenthesis": "j@x.test)",
    "two adjacent angle addresses": "<j@x.test><k@x.test>",
    "an angle address and a word": "Name <j@x.test> extra",
    "quoted display name, junk": '"Doe, J" <j@x.test> more',
    "a bare name": "Deal Shopper",
    "angle with junk inside": "<j@x.test evil@x.test>",
    "an empty element": "j@x.test,, ",
}


@pytest.mark.parametrize("name", sorted(LENIENT_ELEMENTS))
def test_a_long_to_keeps_every_address_main_reads(name: str) -> None:
    element = LENIENT_ELEMENTS[name]
    for field in ("To", "Cc", "Bcc", "Reply-To"):
        value = f"{PAD}, {element}, last@x.test"
        raw = msg(b"From: a@b.c", f"{field}: {value}".encode())
        assert len(value) > headerguard.LINEAR_READ_CHARS
        key = field.lower().replace("-", "_")
        with stdlib_only():
            main = addresses_of(raw, key)
        assert len(main) >= 60, (name, main)
        assert addresses_of(raw, key) == main, (name, field)


def test_sixty_one_addresses_are_sixty_one_recipient_rows(tmp_path: Path) -> None:
    """The reported shape: main stored 61 recipient rows and the first pass 1 (the one strict
    ``getaddresses`` refusal emptied the whole list), so a send went to nobody."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'rows.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        raw = msg(b"From: a@x.test", f"To: {PAD}, <z@x.test>junk.test".encode())
        item = deliver(session, mailbox, raw)
        assert len(item.recipients) == 61 + 1  # the sender row and 61 recipients


def test_an_address_of_main_the_reader_may_not_read_is_never_an_extra_recipient() -> None:
    """``a@x.test Bcc: evil@x.test`` (a header injection, unfolded): main reads the first address;
    the second is not made a recipient by being after a ``Bcc:``."""
    value = f"{PAD}, ok5@remote.example Bcc: spy@evil.example"
    raw = msg(b"From: a@b.c", f"To: {value}".encode())
    with stdlib_only():
        main = addresses_of(raw, "to")
    got = addresses_of(raw, "to")
    assert "spy@evil.example" not in got and got == main


def test_lone_surrogates_in_a_long_address_header_are_replaced() -> None:
    """``To: Caf\\x81 Name <k@x.test>, ...``: the name held a lone surrogate, and delivery failed
    with a UnicodeEncodeError (the inbound sender saw a temporary failure for ever)."""
    raw = b"From: a@x.test\r\nTo: Caf\x81 \x20Name <k@x.test>, " + PAD.encode() + b"\r\n\r\nb\r\n"
    parsed = parse_message(raw)
    name = parsed.to[0].name
    assert name == "Caf� Name"
    name.encode("utf-8")  # (raised UnicodeEncodeError)


def test_a_long_address_header_with_raw_8bit_bytes_is_delivered(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'surr.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        raw = (
            b"From: a@x.test\r\nTo: Caf\x81 \x20Name <k@x.test>, " + PAD.encode() + b"\r\n\r\nb\r\n"
        )
        item = deliver(session, mailbox, raw)  # (raised UnicodeEncodeError)
        assert any(r.display_name == "Caf� Name" for r in item.recipients)


# --------------------------------------------------------------------------- #
# 3. Folding never lets a line break, a NUL or an over-long token out
# --------------------------------------------------------------------------- #


def _as_bytes(**headers: str) -> bytes:
    message = EmailMessage(policy=SMTP_POLICY)
    message.set_content("the body")
    for name, value in headers.items():
        message[name.replace("_", "-")] = value
    return message.as_bytes()


def test_a_trailing_line_break_does_not_end_the_header_block_early() -> None:
    out = _as_bytes(Subject="word " * 110 + "\r\n", X_After="kept")
    head, _, body = out.partition(b"\r\n\r\n")
    assert b"\r\n\r\n" not in head and body.endswith(b"the body\r\n")
    headers = _sent_headers(out)
    assert headers["x-after"] == ["kept"]  # (a header after it did not turn into body)
    assert " ".join(headers["subject"][0].split()) == " ".join(("word " * 110).split())


@pytest.mark.parametrize("ending", ["\r\n", "\n", "\r"])
def test_no_line_break_or_nul_of_a_long_value_reaches_the_wire(ending: str) -> None:
    for value in ("word " * 110 + ending, "a\x00b " * 200, ("x" * 40 + "\x00 ") * 30):
        out = _as_bytes(Subject=value, X_Test=value)
        head = out.partition(b"\r\n\r\n")[0]
        assert b"\x00" not in head
        assert not re.search(rb"(?<!\r)\n|\r(?!\n)", head)


def test_a_word_too_long_for_a_line_is_cut_into_encoded_words() -> None:
    for header, value in (
        ("X-Test", "A" * 1500),
        ("X-Test", "word " + "B" * 1500 + " tail"),
        ("Subject", "S" * 1500),
    ):
        out = _as_bytes(**{header.replace("-", "_"): value})
        head = out.partition(b"\r\n\r\n")[0]
        assert max(len(line) for line in head.split(b"\r\n")) <= 78
        back = _sent_headers(out)[header.lower()][0]
        assert back.replace(" ", "") == value.replace(" ", "")  # (the words join up again)


def test_non_ascii_text_in_a_structured_value_is_folded_by_structure() -> None:
    """``"Müller, Hans" <hans@x.test>`` was encoded across its quotes and the address corrupted;
    the display NAME is what gets encoded."""
    for name in ("Müller, Hans", "José García", "田中 太郎"):
        out = _as_bytes(To=f'"{name}" <hans@x.test>, {PAD}')
        parsed = getaddresses([_sent_headers(out)["to"][0]])
        assert len(parsed) == 61
        assert parsed[0] == (name, "hans@x.test")
    out = _as_bytes(
        Content_Disposition='attachment; filename="résumé ' + "x" * 520 + '.pdf"',
    )
    message = message_from_bytes(out, policy=stdlib_policy.default)
    assert message.get_filename() == "résumé " + "x" * 520 + ".pdf"


# --------------------------------------------------------------------------- #
# 4. RFC 2047 inside a quoted string, RFC 2231 split anywhere
# --------------------------------------------------------------------------- #


def test_an_encoded_word_in_a_quoted_display_name_is_decoded() -> None:
    raw = msg(
        b"From: a@b.c",
        b'To: "=?iso-8859-1?Q?Karen_N=ED?=" <k@x.test>, ' + PAD.encode(),
    )
    with stdlib_only():
        main = parse_message(raw).to[0]
    got = parse_message(raw).to[0]
    assert main.name == "Karen Ní" and got == main


def test_an_encoded_word_in_a_quoted_parameter_value_is_decoded() -> None:
    word = base64.b64encode("R\u00e9sum\u00e9 \u4e2d\u6587".encode()).decode()
    for header in ("Content-Disposition", "Content-Type"):
        param = "filename" if header == "Content-Disposition" else "name"
        for tail in ("", "; x=" + "y" * 600, "; x=" + ";".join(["z"] * 300)):
            value = f'attachment; {param}="=?utf-8?B?{word}?= x.pdf"{tail}'
            raw = msg(f"{header}: {value}".encode(), b"From: a@b.c")
            with stdlib_only():
                main = parse_bytes(raw, DEFAULT_POLICY).get_param(param, header=header.lower())
            got = parse_bytes(raw, DEFAULT_POLICY).get_param(param, header=header.lower())
            assert got == main and got is not None
            assert "R\u00e9sum\u00e9" in str(got)


def _filename_of(raw: bytes) -> str | None:
    return parse_bytes(raw, DEFAULT_POLICY).get_filename()


@settings(max_examples=300, deadline=None)
@given(
    st.text(
        alphabet=st.characters(blacklist_categories=("Cs", "Cc", "Zl", "Zp")),
        min_size=1,
        max_size=40,
    ),
    st.lists(st.integers(min_value=1, max_value=12), min_size=1, max_size=8),
    st.booleans(),
)
def test_an_rfc2231_name_split_anywhere_reads_as_main_reads_it(
    name: str, cuts: list[int], starred_tail: bool
) -> None:
    """Segments cut INSIDE a ``%XX`` escape or a UTF-8 sequence (what a mailer that splits the
    encoded string by length does) read exactly as the stdlib reads them."""
    encoded = quote(name + ".pdf", safe="")
    segments, position = [], 0
    for cut in cuts:
        segments.append(encoded[position : position + cut])
        position += cut
    segments.append(encoded[position:])
    segments = [seg for seg in segments if seg]
    parts = [f"filename*0*=utf-8''{segments[0]}"] + [
        f"filename*{i}{'*' if starred_tail else ''}={seg}" for i, seg in enumerate(segments[1:], 1)
    ]
    for pad in (False, True):
        value = "attachment; " + "; ".join(parts) + ("; x=" + "y" * 600 if pad else "")
        raw = msg(f"Content-Disposition: {value}".encode(), b"From: a@b.c")
        with stdlib_only():
            main = _filename_of(raw)
        assert _filename_of(raw) == main
        if pad:  # (the padded form is over the threshold: the linear reader read it)
            assert len(value) > headerguard.LINEAR_READ_CHARS


PARAMETER_SHAPES = [
    "attachment; filename*0=a; filename*1=b; filename*2=c",
    "attachment; filename*0*=utf-8''a%20; filename*1*=b",
    "attachment; filename*1=b; filename*0=a",  # out of order
    "attachment; filename*0=a; filename*2=c",  # a gap
    "attachment; filename*1=b",  # no first section
    "attachment; filename=a; filename=b",  # a duplicate
    "attachment; filename*0=a; filename*0=b",
    "attachment; filename*=utf-8''%E4%B8; filename*0=x",
    "attachment; filename*=us-ascii'en'hello%20world",
    "attachment; filename*='en'hello",
    "attachment; filename*=utf-8''a; filename=\"b\"",
    "attachment; filename=\"b\"; filename*=utf-8''a",
    "attachment; filename*0*=utf-8''%E4%B8%AD; filename*1*=%E6%96%87",
    "attachment; filename*0*=utf-8''%E4%B8; filename*1*=%AD%E6%96%87",  # cut inside a character
    "attachment; filename*0*=iso-8859-1''caf%E9; filename*1*=%20x",
    'attachment; filename*0="a"; filename*1*=%20b',
    "attachment; filename*0*=\"utf-8''a%20b\"",  # a quoted extended value
    "attachment; filename*0*=utf-8''a; filename*1=\"b c\"",
    "attachment (comment); filename=x (c)",
    'attachment; filename="a(b"; size=1',
    "attachment; FILENAME*0=a; Filename*1=b",
    "attachment; filename*00=a; filename*01=b",
    "attachment; filename*0=a; filename*1*=%41; filename*2=c",
    "attachment; filename*9999999999999999999999=a",
    "attachment; =x; filename=y",
    "attachment; filename; size=1",  # a name with no value
    "attachment; filename junk; size=1",  # ... and one with junk after it is dropped
    "attachment; filename*; size=1",
    "attachment; filename*0; size=1",
    "attachment; filename==x; size=1",
    "attachment; filename*0*=bad''x; filename*1=y",
    "attachment; filename*=utf-8''%ZZ",
    "attachment; filename*=unknown-cs''abc",
    "attachment; filename*0*=utf-8''a; filename*0=b",
    "attachment; filename*0=a;filename*1=b;",
    'attachment; filename="=?utf-8?B?5Lit?= =?utf-8?B?5paH?="',  # two encoded words, quoted
    'attachment; filename="a\\"b"',
    'attachment; filename="unterminated',
    "attachment; filename*=utf-8''a b",
    "attachment; filename=abc<def",
]


@pytest.mark.parametrize("shape", PARAMETER_SHAPES)
def test_a_parameter_shape_reads_as_main_reads_it(shape: str) -> None:
    """``Content-Disposition`` parameters, well-formed and not, at the reader's threshold and far
    over it: ``get_filename`` / ``get_param`` / ``get_content_disposition`` are the stdlib's."""
    for pad in ("", "; zz=" + "y" * 600):
        raw = msg(f"Content-Disposition: {shape}{pad}".encode())

        def read(raw: bytes = raw) -> tuple[Any, ...]:
            message = parse_bytes(raw, DEFAULT_POLICY)
            return (
                message.get_filename(),
                message.get_content_disposition(),
                message.get_param("filename", header="content-disposition"),
            )

        with stdlib_only():
            main = read()
        assert read() == main, (shape, pad[:4])
        with patch.object(headerguard, "LINEAR_READ_CHARS", -1):  # (every value linear)
            assert read() == main, (shape, "forced")


def test_the_reported_split_inside_a_percent_escape() -> None:
    raw = msg(
        b"Content-Disposition: attachment; filename*0*=utf-8''my%20file%2",
        b" filename*1*=0name%E4%B8%AD%E6; filename*2*=%96%87.pdf; x=" + b"y" * 600,
    )
    with stdlib_only():
        main = _filename_of(raw)
    assert _filename_of(raw) == main
    assert main is not None and main.startswith("my file")


_NAME_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cs", "Cc", "Zl", "Zp"), max_codepoint=0x3000),
    min_size=1,
    max_size=12,
)


@settings(max_examples=200, deadline=None)
@given(
    st.lists(
        st.tuples(_NAME_TEXT, st.sampled_from(["plain", "quoted", "word", "quoted-word"])),
        min_size=1,
        max_size=6,
    )
)
def test_display_names_in_every_spelling_read_as_main_reads_them(
    entries: list[tuple[str, str]],
) -> None:
    """A display name as a bare phrase, a quoted string, an encoded word or an encoded word INSIDE a
    quoted string (a decoded comma or quote must not split an address) in a list long enough for
    the linear reader."""
    parts = []
    for index, (name, spelling) in enumerate(entries):
        word = "=?utf-8?b?" + base64.b64encode(name.encode()).decode() + "?="
        quoted = '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
        phrase = {
            "plain": " ".join(re.sub(r"[^A-Za-z0-9 ]", "", name).split()) or "x",
            "quoted": quoted,
            "word": word,
        }.get(spelling, f'"{word}"')
        parts.append(f"{phrase} <n{index}@x.test>")
    raw = msg(b"From: a@b.c", ("To: " + ", ".join(parts) + ", " + PAD).encode())
    with stdlib_only():
        main = [(a.name, a.address) for a in parse_message(raw).to]
    assert [(a.name, a.address) for a in parse_message(raw).to] == main


# --------------------------------------------------------------------------- #
# 5. The read budget does not change what an ordinary large multipart reads
# --------------------------------------------------------------------------- #


def _outlook_parts(count: int) -> bytes:
    out = [b"From: a@b.c\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n"]
    for i in range(count):
        name = base64.b64encode(f"Résumé-{i}.pdf".encode()).decode()
        out.append(
            f'--B\r\nContent-Type: application/pdf; name="=?utf-8?B?{name}?="\r\n'
            f'Content-Disposition: attachment; filename="=?utf-8?B?{name}?="\r\n'
            f"Content-ID: <part{i}@x>\r\nContent-Transfer-Encoding: base64\r\n\r\nQUJD\r\n".encode()
        )
    out.append(b"--B--\r\n")
    return b"".join(out)


@pytest.mark.parametrize("count", [30, 160, 300])
def test_every_part_of_a_large_multipart_reads_as_main_reads_it(count: int) -> None:
    raw = _outlook_parts(count)
    got = parse_message(raw)
    with stdlib_only():
        main = parse_message(raw)
    assert [a.name for a in got.attachments] == [f"Résumé-{i}.pdf" for i in range(count)]
    assert got == main
    with patch.object(headerguard, "LINEAR_READ_CHARS", -1):  # (even with the linear reader on)
        assert parse_message(raw) == main


def test_the_worst_case_for_a_whole_message_stays_bounded() -> None:
    """The stdlib parser reads at most ``STDLIB_READ_BUDGET`` characters of header values per
    message: a message of 400 headers of 500 hostile characters costs one budget's worth of
    stdlib parsing and the rest the linear reader."""
    hostile = b"(a(b)c)" * 71 + b" <x@y.z>"  # the stdlib's slowest 500-character shape
    assert len(hostile) <= headerguard.LINEAR_READ_CHARS
    raw = msg(
        b"From: a@b.c",
        *[b"To: " + hostile + b" <u%d@y.z>" % i for i in range(400)],
        b"Content-Type: text/plain;\r\n charset=utf-8",
    )
    started = time.thread_time()
    parsed = parse_message(raw)
    assert time.thread_time() - started < 4 * BOUND
    assert len(parsed.to) == 400


# --------------------------------------------------------------------------- #
# 6. Headers the stdlib cannot read never fail the message
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "header",
    ["Content-Transfer-Encoding", "MIME-Version", "Date", "Resent-Date"],
)
def test_a_header_the_stdlib_reads_cheaply_cannot_fail_the_message(header: str) -> None:
    raw = msg(b"From: a@b.c", f"{header}: 7bit x".encode() + b"(x" * 16000, b"To: z@z.test")
    started = time.thread_time()
    parsed = parse_message(raw)  # (RecursionError out of parse_message)
    assert time.thread_time() - started < BOUND
    assert parsed.sender is not None and [a.address for a in parsed.to] == ["z@z.test"]


# --------------------------------------------------------------------------- #
# 7. MIME structure: refused at ingress, kept as far as it is read when stored
# --------------------------------------------------------------------------- #


def _many_attachments(count: int, *, nested: bool = False) -> bytes:
    out = [b"From: a@b.c\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n"]
    out.append(b"--B\r\nContent-Type: text/plain\r\n\r\nhello body\r\n")
    for i in range(count):
        out.append(
            b"--B\r\nContent-Type: application/octet-stream\r\n"
            b'Content-Disposition: attachment; filename="f%d.bin"\r\n\r\nx\r\n' % i
        )
    out.append(b"--B--\r\n")
    return b"".join(out)


def test_a_message_over_the_entity_limit_is_refused_at_ingress() -> None:
    HeaderLimits().check(_many_attachments(DEFAULT_MAX_MIME_PARTS - 5))  # under: fine
    with pytest.raises(MimePartsLimitError) as caught:
        HeaderLimits().check(_many_attachments(DEFAULT_MAX_MIME_PARTS + 50))
    assert caught.value.what == "parts"
    assert headerguard.limit_reply(caught.value).startswith("554 5.6.0 ")
    HeaderLimits(max_parts=0).check(_many_attachments(DEFAULT_MAX_MIME_PARTS + 50))  # off


def test_nesting_deeper_than_the_parser_goes_is_refused_at_ingress() -> None:
    depth = 3000
    raw = b"From: a@b.c\r\n" + b"".join(
        b"Content-Type: multipart/mixed; boundary=B%d\r\n\r\n--B%d\r\n" % (i, i)
        for i in range(depth)
    )
    raw += b"Content-Type: text/plain\r\n\r\nx\r\n" + b"".join(
        b"--B%d--\r\n" % i for i in reversed(range(depth))
    )
    with pytest.raises(MimePartsLimitError):
        HeaderLimits().check(raw)


def test_a_boundary_heavy_text_message_is_not_refused() -> None:
    # 2000 lines that look like boundaries in a plain-text body: no more than one entity
    raw = msg(b"From: a@b.c", b"Content-Type: text/plain", body=b"\r\n".join([b"-----"] * 2000))
    HeaderLimits().check(raw)


def test_a_stored_message_over_the_limit_lists_its_first_attachments_and_no_raw_mime() -> None:
    raw = _many_attachments(600)
    parsed = parse_message(raw)
    assert (parsed.body_text or "").strip() == "hello body"
    assert len(parsed.attachments) >= DEFAULT_MAX_MIME_PARTS - 3
    assert [a.name for a in parsed.attachments[:3]] == ["f0.bin", "f1.bin", "f2.bin"]
    assert "--B" not in (parsed.body_text or "")


def test_a_message_that_is_read_again_and_again_is_reported_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw = _many_attachments(700)
    with caplog.at_level("WARNING", logger="pyexchangeserver.content.headerguard"):
        for _ in range(5):
            parse_bytes(raw)
    assert len([r for r in caplog.records if "too complex" in r.getMessage()]) == 1


# --------------------------------------------------------------------------- #
# 8. A parameter is truncated, never dropped
# --------------------------------------------------------------------------- #


def test_a_long_file_name_is_kept_truncated_not_dropped() -> None:
    long_name = "n" * 3000 + ".pdf"
    raw = msg(
        f'Content-Disposition: attachment; filename="{long_name}"; size=1'.encode(),
        b"From: a@b.c",
    )
    name = _filename_of(raw)
    assert name is not None and name.startswith("n" * 2000)
    assert len(name) <= headerguard.MAX_PARAMETER_CHARS


def test_a_file_name_with_many_semicolons_is_kept_whole() -> None:
    name = ";".join(["part"] * 40) + ".pdf"
    raw = msg(f'Content-Disposition: attachment; filename="{name}"; x={"y" * 600}'.encode())
    assert _filename_of(raw) == name


def test_the_first_hundred_and_twenty_eight_parameters_are_kept() -> None:
    params = "; ".join(f"p{i}=v{i}" for i in range(300))
    raw = msg(f"Content-Type: text/plain; filename=keep.txt; {params}".encode(), b"From: a@b.c")
    message = parse_bytes(raw, DEFAULT_POLICY)
    assert message.get_param("filename") == "keep.txt"
    assert message.get_param("p0") == "v0" and message.get_param("p100") == "v100"


# --------------------------------------------------------------------------- #
# 9. The reader and the stdlib on a battery of well-formed AND malformed values
# --------------------------------------------------------------------------- #

ADDRESS_VALUES = [
    '"Doe, John" <j@x.test>',
    "=?utf-8?q?Doe=2C_John?= <j@x.test>",
    "=?utf-8?q?Jos=C3=A9?= =?utf-8?q?_Garc=C3=ADa?= <j@x.test>",
    '"=?utf-8?b?5Lit?=" <j@x.test>',
    "j@x.test (a comment, with comma)",
    "Team: a@x.test, b@x.test;",
    "undisclosed-recipients:;",
    "<j@x.test>junk.test",
    "j@x.test c@d.test",
    "j@x.test;",
    "victim@y.test <real@x.test>",
    '"Undisclosed Recipients"@netnoteinc.com',
    "<Undisclosed Recipients@netnoteinc.com>",
    '"a"b@x.test',
    "John Q. Public <j@x.test>",
    "<j@x.test>, ",
]


@pytest.mark.parametrize("value", ADDRESS_VALUES)
def test_an_address_value_reads_as_main_reads_it_inside_a_long_list(value: str) -> None:
    raw = msg(b"From: a@b.c", f"To: {PAD}, {value}".encode())
    with stdlib_only():
        main = [(a.name, a.address) for a in parse_message(raw).to]
    got = [(a.name, a.address) for a in parse_message(raw).to]
    assert got == main


MALFORMED_WORD_ADDRESSES = [
    "=?utf-8?q?=ZZ?=",  # the first "?=" ends the word (here after "q"), which makes it invalid
    "=?UTF-8?Q?=ZZ?=",
    "=?utf-8?b?====?=",
    "=?utf-8?q?=ZZ?= <x@y.z>",
    '"=?utf-8?q?=ZZ?=" <x@y.z>',
    "=?utf-8?b?====?= <x@y.z>",
    "=?utf-8?b?A?==?utf-8?b?SGk=?= <x@y.z>",  # two words, no space between: read in turn
    "=?utf-8?b?A?= =?utf-8?b?SGk=?= =?utf-8?q?=ZZ?= <x@y.z>",
    "=?utf-8?q?=C3=A9?= <x@y.z>",
    "=?utf-8?q?a?=@y.z",
    "n=?utf-8?q?a?=m <x@y.z>",  # inside an atom a word is plain text
]


@pytest.mark.parametrize("value", MALFORMED_WORD_ADDRESSES)
def test_an_encoded_word_main_refuses_in_an_address_stays_as_written(value: str) -> None:
    raw = msg(b"From: a@b.c", f"To: {value}".encode())
    with stdlib_only():
        main = [(a.name, a.address) for a in parse_message(raw).to]
    with patch.object(headerguard, "LINEAR_READ_CHARS", -1):  # (every value to the linear reader)
        assert [(a.name, a.address) for a in parse_message(raw).to] == main


UNSTRUCTURED_VALUES = [
    "=?utf-8?b?5L2g5aW9?= =?utf-8?q?_world?= tail",
    "=?utf-8?q?a?=\t=?utf-8?q?b?=",
    "x=?utf-8?q?mid?=y",
    "=?big5?Q?=A4=A4???==?iso-8859-1?B?YSBiIGM=?=(x)",
    "=?utf-8?q?bad=ZZ?= =?utf-8?b?!!!?= ok",
    "=?utf-16?Q?=FF=FEa=00?= =?utf-7?Q?Hello?=",
    "=?unknown-charset?q?abc?= text",
    "=?utf-8?q?=C3?==?utf-8?q?=A9?=",
]


@pytest.mark.parametrize("value", UNSTRUCTURED_VALUES)
def test_an_unstructured_value_reads_as_main_reads_it(value: str) -> None:
    with stdlib_only():
        main = str(DEFAULT_POLICY.header_factory("Subject", value))
    with patch.object(headerguard, "LINEAR_READ_CHARS", -1):  # (every value to the linear reader)
        assert str(DEFAULT_POLICY.header_factory("Subject", value)) == main
