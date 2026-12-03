"""The header-parse cost cap (``content/headerguard.py``).

What is pinned here:

* the header limits (Exchange's: 256 KB block, 32 KB per field) and the config that carries them;
* the bounded reader: on every WELL-FORMED header it reads exactly what the standard library's
  parser reads (property tests with the linear reader forced on for short values), and on every
  pathological shape inside the limits a whole ``parse_message`` takes a fraction of a second --
  the shapes that took seconds to minutes before (a 64 KB ``=?utf-8?b?AAAA`` x N subject,
  a 64 KB address list, a run of dots, semicolons, quotes ...);
* a header the stdlib cannot read at all (``Message-ID: <<<``, two groups in one ``To``, a
  thousand nested comments) no longer raises out of ``parse_message``;
* the MIME structure bound (entity count, nesting depth);
* no module of ``src`` reaches the unbounded stdlib policies.

The refusals at each ingress point (SMTP DATA, EWS, EAS) are in
``tests/mail/test_header_limits_ingress.py``.
"""

from __future__ import annotations

import base64
import email.base64mime
import email.quoprimime
import re
import threading
import time
from collections.abc import Callable
from email import message_from_bytes, message_from_string
from email import policy as stdlib_policy
from email.utils import getaddresses
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from pyexchangeserver.config import Config
from pyexchangeserver.content import headerguard
from pyexchangeserver.content.headerguard import (
    DEFAULT_MAX_HEADER_BYTES,
    DEFAULT_MAX_HEADER_FIELD_BYTES,
    DEFAULT_MAX_HEADER_FIELDS,
    DEFAULT_POLICY,
    SMTP_POLICY,
    HeaderLimitError,
    HeaderLimits,
    check_header_limits,
    decode_unstructured,
    header_block_end,
    parse_bytes,
    parse_header_text,
    split_parameters,
)
from pyexchangeserver.content.mime import parse_message

# The timings below are CPU time of the calling thread; see conftest.gc_quiet.
pytestmark = pytest.mark.usefixtures("gc_quiet")

# A generous bound: the shapes below ran for 2 to 90+ seconds before the cap; the cap makes them
# a fraction of a second. 2 s leaves room for a slow CI box without hiding a regression. Every
# timing in these header-guard files is the CPU time of the calling thread (``time.thread_time()``):
# the parse runs in that thread with no I/O, so CPU time is the cost the bound is about, and a box
# busy with other processes cannot push it over (wall time did: 5.7 s against 2.0 s under load),
# and ``gc_quiet`` keeps a full collection of the suite's whole heap -- seconds of CPU, landing in
# whichever test allocates next -- out of the measurement.
BOUND = 2.0
# The structure of a message (hundreds of entities, thousands nested) costs what the stdlib's feed
# parser costs: 0.3 s alone but 5 s once, inside a full-suite process -- a runaway detector only.
STRUCTURE_BOUND = 15.0

FIELD = DEFAULT_MAX_HEADER_FIELD_BYTES - 200  # one header field just under the per-field limit


def _msg(*headers: bytes, body: bytes = b"body\r\n") -> bytes:
    return b"\r\n".join(headers) + b"\r\n\r\n" + body


def _fold(name: bytes, value: bytes, width: int = 900) -> bytes:
    """``name: value`` folded at no more than ``width`` bytes per line (SMTP lines are at most
    1000), breaking inside the text where it has no white space -- only for shapes whose meaning
    survives a fold (a fold is white space)."""
    lines = [value[i : i + width] for i in range(0, len(value), width)]
    return name + b": " + b"\r\n ".join(lines)


# --------------------------------------------------------------------------- #
# The limits
# --------------------------------------------------------------------------- #


def test_exchange_defaults() -> None:
    # MaxHeaderSize 256 KB (Receive connector, Exchange 2016/2019/SE and Exchange Online) and
    # 32 KB for one header (Exchange Online limits); the field count is this server's own.
    assert DEFAULT_MAX_HEADER_BYTES == 256 * 1024
    assert DEFAULT_MAX_HEADER_FIELD_BYTES == 32 * 1024
    assert DEFAULT_MAX_HEADER_FIELDS == 1024
    assert HeaderLimits(262144, 32768, 1024) == headerguard.DEFAULT_LIMITS
    assert headerguard.HEADER_SIZE_REPLY.startswith("552 5.3.4 ")


def test_block_over_the_limit_is_refused() -> None:
    raw = b"Subject: x\r\n" + b"X-Pad: " + b"a" * 800 + b"\r\n"
    raw = raw * 4 + b"\r\nbody"
    limits = HeaderLimits(max_bytes=2000)
    limits.check(raw[:1500] + b"\r\n\r\nbody")  # a small block passes
    with pytest.raises(HeaderLimitError) as caught:
        limits.check(raw)
    assert caught.value.what == "block"
    assert caught.value.limit == 2000
    assert "block" in str(caught.value)


def test_a_field_over_the_limit_is_refused_however_it_is_folded() -> None:
    one_line = b"Subject: " + b"a" * 40_000 + b"\r\n\r\nbody"
    folded = b"Subject: x" + b"\r\n  y" * 15_000 + b"\r\n\r\nbody"  # 60 KB in 15 000 lines
    for raw in (one_line, folded):
        with pytest.raises(HeaderLimitError) as caught:
            check_header_limits(raw)
        assert caught.value.what == "field"
    # many fields, none of them large, are under the byte limit: only the count limit stops them
    ok = b"".join(b"X-%d: v\r\n" % i for i in range(500)) + b"\r\nbody"
    check_header_limits(ok)


def test_too_many_fields_are_refused() -> None:
    raw = b"X-A: b\r\n" * (DEFAULT_MAX_HEADER_FIELDS + 1) + b"\r\nbody"
    with pytest.raises(HeaderLimitError) as caught:
        check_header_limits(raw)
    assert caught.value.what == "fields"
    check_header_limits(b"X-A: b\r\n" * DEFAULT_MAX_HEADER_FIELDS + b"\r\nbody")


def test_the_limits_are_exact_and_the_body_does_not_count() -> None:
    field = b"X-F: " + b"a" * (32 * 1024 - 5)  # name and value: exactly 32 KB
    check_header_limits(field + b"\r\n\r\n" + b"b" * 5_000_000)
    with pytest.raises(HeaderLimitError):
        check_header_limits(field + b"a\r\n\r\nbody")
    # a body of any size behind a small header is not looked at (a 5 MB body took microseconds)
    started = time.thread_time()
    check_header_limits(b"Subject: s\r\n\r\n" + b"b" * 5_000_000)
    assert time.thread_time() - started < 0.1


def test_no_blank_line_means_the_whole_message_is_the_header_block() -> None:
    # No blank line anywhere: the whole input is a header block -- and past 256 KB it is refused
    # without scanning more than the limit.
    raw = b"X-A: " + b"a" * 100 + b"\r\n"
    huge = raw * 4000
    with pytest.raises(HeaderLimitError) as caught:
        check_header_limits(huge)
    assert caught.value.what == "block"
    assert header_block_end(b"Subject: s\r\n\r\nbody") == len(b"Subject: s")
    assert header_block_end(b"\r\nbody") == 0
    assert header_block_end(b"A: b\rC: d\r\rbody") == len(b"A: b\rC: d")  # bare CR line ends
    assert header_block_end(b"A: b\n\nbody") == 4


def test_limits_can_be_switched_off_with_zero() -> None:
    raw = b"X-A: " + b"a" * 400_000 + b"\r\n\r\nbody"
    HeaderLimits(0, 0, 0).check(raw)
    with pytest.raises(HeaderLimitError):
        HeaderLimits(0, 1000, 0).check(raw)


def test_config_reads_the_limits_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "MAX_HEADER_BYTES",
        "MAX_HEADER_FIELD_BYTES",
        "MAX_HEADER_FIELDS",
        "MAX_MIME_PARTS",
    ):
        monkeypatch.delenv("PYEXCHANGE_" + name, raising=False)
    defaults = Config.from_env()
    assert defaults.header_limits == HeaderLimits(262144, 32768, 1024)
    assert defaults.header_limits.max_parts == headerguard.DEFAULT_MAX_MIME_PARTS == 500
    assert defaults.header_limits_invalid == ()

    monkeypatch.setenv("PYEXCHANGE_MAX_HEADER_BYTES", "65536")
    monkeypatch.setenv("PYEXCHANGE_MAX_HEADER_FIELD_BYTES", "4096")
    monkeypatch.setenv("PYEXCHANGE_MAX_HEADER_FIELDS", "100")
    tuned = Config.from_env()
    assert tuned.header_limits == HeaderLimits(65536, 4096, 100)
    monkeypatch.setenv("PYEXCHANGE_MAX_MIME_PARTS", "50")
    assert Config.from_env().header_limits == HeaderLimits(65536, 4096, 100, 50)
    monkeypatch.delenv("PYEXCHANGE_MAX_MIME_PARTS")

    monkeypatch.setenv("PYEXCHANGE_MAX_HEADER_BYTES", "lots")
    monkeypatch.setenv("PYEXCHANGE_MAX_HEADER_FIELDS", "-3")
    bad = Config.from_env()
    assert bad.header_limits == HeaderLimits(262144, 4096, 1024)  # a bad value is the default
    assert bad.header_limits_invalid == ("MAX_HEADER_BYTES", "MAX_HEADER_FIELDS")
    monkeypatch.setenv("PYEXCHANGE_MAX_MIME_PARTS", "many")
    assert Config.from_env().header_limits.max_parts == 500
    assert "MAX_MIME_PARTS" in Config.from_env().header_limits_invalid


# --------------------------------------------------------------------------- #
# The reader reads what the standard library reads -- generated, well-formed headers
# --------------------------------------------------------------------------- #

_ATEXT = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#$%&*+-/^_{|}~"
_atom = st.text(alphabet=_ATEXT, min_size=1, max_size=8)
_unicode_text = st.text(
    alphabet=st.characters(
        blacklist_categories=("Cs", "Cc", "Zl", "Zp"), blacklist_characters="￾￿"
    ),
    min_size=1,
    max_size=12,
).filter(lambda s: s.strip() == s and s)


def _encoded_word(text: str, kind: str) -> str:
    data = text.encode("utf-8")
    if kind == "b":
        return email.base64mime.header_encode(data, charset="utf-8")
    return email.quoprimime.header_encode(data, charset="utf-8")


_word = st.one_of(
    _atom,
    st.builds(_encoded_word, _unicode_text, st.sampled_from(["b", "q"])),
)
_spaces = st.sampled_from([" ", "  ", "\t", " \t"])


@st.composite
def _unstructured(draw: Callable[[Any], Any]) -> str:
    words = draw(st.lists(_word, min_size=1, max_size=10))
    out = words[0]
    for word in words[1:]:
        out += draw(_spaces) + word
    return out


def _stdlib_header(name: str, value: str) -> Any:
    return stdlib_policy.default.header_factory(name, value)


def _linear_header(name: str, value: str) -> Any:
    with patch.object(headerguard, "LINEAR_READ_CHARS", 0):
        return DEFAULT_POLICY.header_factory(name, value)


@settings(max_examples=300, deadline=None)
@example(value="=?utf-8?b?MCAgMA==?=")  # two spaces inside a decoded word are kept in free text
@example(value="=?utf-8?q?a=09=09b=C2=A0=C2=A0c?= =?utf-8?q?_x?=")  # tabs and no-break spaces too
@example(value="=?utf-8?q?x?= \xa0=?utf-8?q?y?=")  # a gap is a blank and ALL white space after it
@example(value="=?utf-8?q?x?=\t\xa0 =?utf-8?q?y?=")  # ... so a word follows it, and it is dropped
@example(value="a \u2003=?utf-8?q?b?= =?utf-8?q?c?= d")
@given(_unstructured())
def test_unstructured_text_reads_the_same(value: str) -> None:
    for name in ("Subject", "Comments", "X-Anything", "References", "In-Reply-To"):
        assert str(_linear_header(name, value)) == str(_stdlib_header(name, value)), value
    assert decode_unstructured(value) == str(_stdlib_header("Subject", value))


def test_unstructured_known_cases() -> None:
    cases = [
        "plain text",
        "=?utf-8?b?5L2g5aW9?= =?utf-8?q?_world?= tail",  # white space between two words is dropped
        "=?utf-8?q?a?= =?utf-8?q?b?= x =?utf-8?q?c?=",
        "=?iso-8859-1?q?caf=E9?= au lait",
        "x=?utf-8?q?mid?=y",  # a word inside an atom
        "=?utf-8?q?a?=  =?utf-8?q?b?=",
        "no encoded words here  at all",
        "=?utf-8?b?!!!?= bad base64 stays",  # the decoder refuses it
        "=?unknown-charset-xyz?q?abc?= text",
    ]
    for value in cases:
        assert decode_unstructured(value) == str(_stdlib_header("Subject", value)), value


_domain = st.builds(
    lambda a, b: f"{a}.{b}",
    st.text("abcdefghijklmnop", min_size=1, max_size=6),
    st.sampled_from(["com", "org", "example"]),
)
_local = st.builds(
    lambda parts: ".".join(parts),
    st.lists(
        st.text("abcdefghijklmnopqrstuvwxyz0123456789_-+", min_size=1, max_size=6),
        min_size=1,
        max_size=3,
    ),
)
_addr = st.builds(lambda a, b: f"{a}@{b}", _local, _domain)
_phrase = st.lists(
    st.one_of(_atom.filter(lambda a: a not in {"."}), st.sampled_from(["Q.", "Jr."])),
    min_size=1,
    max_size=3,
).map(" ".join)
_quoted = (
    st.text(alphabet=list("abcXYZ ,;:<>@.()[]") + ['"', "\\"], min_size=1, max_size=10)
    .filter(lambda s: s.strip() == s)
    .map(lambda s: s.replace("\\", "\\\\").replace('"', '\\"'))
)


@st.composite
def _mailbox(draw: Callable[[Any], Any]) -> str:
    addr = draw(_addr)
    form = draw(
        st.sampled_from(["bare", "angle", "phrase", "quoted", "encoded", "comment", "angle-only"])
    )
    if form == "bare":
        return addr
    if form == "angle-only":
        return f"<{addr}>"
    if form == "angle":
        return f"{draw(_phrase)} <{addr}>"
    if form == "phrase":
        return f"{draw(_phrase)} <{addr}>"
    if form == "quoted":
        return f'"{draw(_quoted)}" <{addr}>'
    if form == "encoded":
        word = _encoded_word(draw(_unicode_text), draw(st.sampled_from(["b", "q"])))
        return f"{word} <{addr}>"
    return f"{addr} (a comment)"


@st.composite
def _address_list(draw: Callable[[Any], Any]) -> str:
    items = draw(st.lists(_mailbox(), min_size=1, max_size=6))
    if draw(st.booleans()) and len(items) > 1:
        # a group: ``Name: a, b;`` (members are listed flat by both readers)
        cut = draw(st.integers(1, len(items)))
        group = f"{draw(_atom)}: {', '.join(items[:cut])};"
        items = [group, *items[cut:]]
    return draw(st.sampled_from([", ", ","])).join(items)


def _pairs(header: Any) -> list[tuple[str, str]]:
    return getaddresses([str(header)])


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
# (found by this test on a random example: the stdlib folds the white space of a decoded word in a
# name to one space, and keeps it inside a quoted name; the linear reader kept it in both)
@example(value="=?utf-8?b?MCAgMA==?= <0@a.com>")
@example(value="=?utf-8?q?a=09=09b?= <0@a.com>")
@example(value="=?utf-8?q?a=C2=A0=C2=A0_=C2=A0b_?= <0@a.com>")
@example(value='"=?utf-8?b?MCAgMA==?=" <0@a.com>')
@example(value='"=?utf-8?q?a?= =?utf-8?q?b?=" <0@a.com>')  # (the gap between two words is dropped)
@example(value='"=?utf-8?q?a?= \xa0=?utf-8?q?b?=" <0@a.com>')
@example(
    value="x \xa0=?utf-8?q?y?= <0@a.com>"
)  # (a word may follow a gap that goes on past blanks)
@example(value="Name \u202f<0@a.com>")  # (and that gap is not a word of the name)
@example(value="=?utf-8?b?MCAgMA==?=: 0@a.com;")
@given(_address_list())
def test_address_lists_read_the_same(value: str) -> None:
    for name in ("To", "Cc", "From", "Reply-To", "Sender", "Bcc"):
        stdlib = _stdlib_header(name, value)
        linear = _linear_header(name, value)
        assert _pairs(linear) == _pairs(stdlib), (name, value)
    stdlib = _stdlib_header("To", value)
    linear = _linear_header("To", value)
    assert [(a.display_name, a.addr_spec) for a in linear.addresses] == [
        (a.display_name, a.addr_spec) for a in stdlib.addresses
    ], value


@settings(max_examples=150, deadline=None)
@example(value="caf\xe9\xa0au  lait")  # a no-break space is a letter; two spaces stay two
@given(st.lists(st.one_of(_atom, _unicode_text), min_size=1, max_size=40).map(" ".join))
def test_a_header_written_by_the_linear_reader_reads_back(value: str) -> None:
    """The way out: a header folded by the linear reader (an assigned subject, here) is ASCII on
    the wire, wrapped, and reads back to the same text through the stdlib's own parser."""
    from email.message import EmailMessage  # noqa: PLC0415

    with patch.object(headerguard, "LINEAR_READ_CHARS", 0):
        message = EmailMessage(policy=DEFAULT_POLICY)
        message["Subject"] = value
        raw = message.as_bytes(policy=SMTP_POLICY)
    assert raw.isascii()
    assert max(len(line) for line in raw.split(b"\r\n")) <= 998
    back = message_from_bytes(raw, policy=stdlib_policy.default)
    assert " ".join(str(back["subject"]).split()) == " ".join(value.split())


@settings(max_examples=100, deadline=None)
@example(value='":  :" <0@a.com>')  # (white space inside a quoted name is kept by the fold)
@example(value="=?utf-8?b?5L2g5aW9?=  =?utf-8?b?5L2g5aW9?= <a@b.c>")
@example(value="=?utf-8?b?MCAgMA==?= <0@a.com>")
@given(_address_list())
def test_an_address_list_written_by_the_linear_reader_reads_back(value: str) -> None:
    from email.message import EmailMessage  # noqa: PLC0415

    with patch.object(headerguard, "LINEAR_READ_CHARS", 0):
        message = EmailMessage(policy=DEFAULT_POLICY)
        message["To"] = value
        raw = message.as_bytes(policy=SMTP_POLICY)
    back = message_from_bytes(raw, policy=stdlib_policy.default)
    assert getaddresses([str(v) for v in back.get_all("to", [])]) == _pairs(
        _stdlib_header("To", value)
    )


def test_address_known_cases() -> None:
    cases = [
        '"Doe, John" <j@x.org>, plain@x.y',
        "=?utf-8?q?Doe=2C_John?= <j@x.org>",  # a decoded comma must not split the address
        "=?utf-8?b?5L2g5aW9?= <a@b.c>, =?utf-8?b?5L2g5aW9?= =?utf-8?q?x?= <d@e.f>",
        "Grp: g1@x.y, g2@x.y;, other@x.y",
        "a@b.c (a comment), <c@d.e>",
        "John Q. Public <jqp@example.com>",
        "undisclosed-recipients:;",
        'A <a@b.c>,B <d@e.f>,"C" <g@h.i>',
    ]
    for value in cases:
        assert _pairs(_linear_header("To", value)) == _pairs(_stdlib_header("To", value)), value


# White space in and around encoded words -- where the stdlib folds it, keeps it or drops it
#
# The stdlib reads a run of white space as ONE gap: a blank (space or tab) and every white-space
# character after it (``str.lstrip``: a no-break or an em space too). What it does with the gap
# depends on where it is: in a name outside quotes the gap in a decoded word is one space; in a
# quoted name, and in free text, it is kept as it is; between two encoded words it is dropped in
# free text and in a quoted string, and kept in a name outside quotes. A no-break space with no
# blank before it is a letter, not a gap. The linear reader has to make each of these choices alike.

_GAPS = [
    "  ",
    "   ",
    "\t",
    " \t",
    "\t ",
    "\xa0",
    " \xa0",
    "\xa0 ",
    "\xa0\xa0",
    "\u2003",
    " \u3000 ",
    "\t\u202f",
    "\u1680 \u205f",
]


def _address_views(header: Any) -> tuple[Any, Any]:
    return (
        _pairs(header),
        [(a.display_name, a.addr_spec) for a in header.addresses],
    )


def _assert_addresses_agree(value: str) -> None:
    for name in ("To", "From"):
        assert _address_views(_linear_header(name, value)) == _address_views(
            _stdlib_header(name, value)
        ), (name, value)


def _address_forms(gap: str) -> list[str]:
    inside = _encoded_word(f"a{gap}b", "b")  # decodes to a<gap>b
    leading = _encoded_word(f"{gap}a", "q")
    trailing = _encoded_word(f"a{gap}", "q")
    one, two = _encoded_word("x", "q"), _encoded_word("y", "b")
    spec = "<0@a.com>"
    return [
        f"{inside} {spec}",
        f"{leading} {spec}",
        f"{trailing} {spec}",
        f"p {inside} q {spec}",
        f'"{inside}" {spec}',
        f'"p {inside} q" {spec}',
        f"{inside}: 0@a.com;",
        f'"{inside}": 0@a.com;',
        f"{one}{gap}{two} {spec}",  # the gap between two words
        f'"{one}{gap}{two}" {spec}',
        f'"{one} {gap}{two}" {spec}',
        f"p{gap}{one} {spec}",  # a word after a gap
        f"p {gap}{one} {spec}",
        f"p {gap}{one}{gap}{two} {spec}",
        f"p{gap}q {spec}",  # no encoded word: white space in a plain name
        f"p{gap}{spec}",
        f"{gap}p {spec}",
        f'"p{gap}q" {spec}',
        f"p ({gap}comment{gap}){gap}{one} {spec}",
        f"0@a.com ({inside})",
        f"{inside} {spec}, p{gap}q {spec},{gap}{one}{gap}{spec}",
    ]


def test_address_white_space_known_cases() -> None:
    for gap in _GAPS:
        for value in _address_forms(gap):
            _assert_addresses_agree(value)


def test_address_white_space_in_a_decoded_word() -> None:
    # (the example that failed the property test: a word that decodes to "0  0")
    value = "=?utf-8?b?MCAgMA==?= <0@a.com>"
    assert _stdlib_header("To", value).addresses[0].display_name == "0 0"
    assert _linear_header("To", value).addresses[0].display_name == "0 0"
    quoted = '"=?utf-8?b?MCAgMA==?=" <0@a.com>'
    assert _stdlib_header("To", quoted).addresses[0].display_name == "0  0"
    assert _linear_header("To", quoted).addresses[0].display_name == "0  0"
    # ... and between two words, dropped in a quoted name and kept in the other
    two = "=?utf-8?q?a?=  =?utf-8?q?b?="
    assert _linear_header("To", f"{two} <0@a.com>").addresses[0].display_name == "a b"
    assert _linear_header("To", f'"{two}" <0@a.com>').addresses[0].display_name == "ab"


def _unstructured_forms(gap: str) -> list[str]:
    inside = _encoded_word(f"a{gap}b", "b")
    one, two = _encoded_word("x", "q"), _encoded_word("y", "b")
    return [
        inside,
        f"p {inside} q",
        f"{one}{gap}{two}",
        f"{one}{gap}{two}{gap}{one}",
        f"{one}{gap}p{gap}{two}",
        f"p{gap}{one}",
        f"p {gap}{one} {two}",
        f"{one} {gap}{two}",
        f"p{gap}q",
        f"{gap}p{gap}",
    ]


def test_unstructured_white_space_known_cases() -> None:
    for gap in _GAPS:
        for value in _unstructured_forms(gap):
            for name in ("Subject", "Comments", "X-Anything"):
                assert str(_linear_header(name, value)) == str(_stdlib_header(name, value)), (
                    name,
                    value,
                )
            assert decode_unstructured(value) == str(_stdlib_header("Subject", value)), value


def _assert_parameters_agree(ctype: str, disposition: str) -> None:
    """The parameters of a header block given as TEXT (``_read_params`` reads bytes, where a
    no-break space is two raw 8-bit bytes and no white space at all)."""
    text = (
        f"Content-Type: {ctype}\r\nContent-Disposition: {disposition}\r\n"
        "From: a@b.c\r\n\r\nbody\r\n"
    )

    def view(message: Any) -> dict[str, Any]:
        return {
            "filename": message.get_filename(),
            "disposition": message.get_content_disposition(),
            "params": {k: message.get_param(k) for k in ("name", "charset", "boundary")},
            "dparams": {
                k: message.get_param(k, header="content-disposition") for k in ("filename", "name")
            },
            "text": [str(message["content-type"]), str(message["content-disposition"])],
        }

    stdlib = view(message_from_string(text, policy=stdlib_policy.default))
    with patch.object(headerguard, "LINEAR_READ_CHARS", 0):
        linear = view(parse_header_text(text, DEFAULT_POLICY))
    assert linear == stdlib, (ctype, disposition)


def test_parameter_white_space_known_cases() -> None:
    for gap in _GAPS:
        inside = _encoded_word(f"a{gap}b", "b")
        one, two = _encoded_word("x", "q"), _encoded_word("y", "b")
        escaped = quote(f"a{gap}b", safe="")
        for disposition in (
            f"attachment; filename*=utf-8''{escaped}",
            f"attachment; filename*0*=utf-8''{escaped}; filename*1*={escaped}",
            f'attachment; filename="{inside}"',
            f'attachment; filename="{one}{gap}{two}"',
            f'attachment; filename="p {one} {gap}{two} q"',
            f'attachment; filename="p{gap}q"',
        ):
            _assert_parameters_agree("text/plain", disposition)
            _assert_parameters_agree(f'text/plain; name="{inside}"', disposition)


_gap = st.sampled_from(_GAPS)
_blank_gap = st.sampled_from([" ", "  ", "\t"])
_spaced_text = st.lists(
    st.one_of(st.text("ab", min_size=1, max_size=2), _gap), min_size=1, max_size=5
).map("".join)
_spaced_word = st.builds(_encoded_word, _spaced_text, st.sampled_from(["b", "q"]))


@st.composite
def _spaced_name(draw: Callable[[Any], Any]) -> str:
    """A display name with encoded words and gaps in it, quoted or not."""
    parts = [draw(st.one_of(_spaced_word, st.text("pq", min_size=1, max_size=2)))]
    for _ in range(draw(st.integers(0, 3))):
        parts.append(draw(_gap))
        parts.append(draw(st.one_of(_spaced_word, st.text("pq", min_size=1, max_size=2))))
    text = "".join(parts)
    return f'"{text}"' if draw(st.booleans()) else text


@st.composite
def _spaced_address_list(draw: Callable[[Any], Any]) -> str:
    items = []
    for _ in range(draw(st.integers(1, 3))):
        name = draw(_spaced_name())
        spec = draw(st.sampled_from(["x@y.z", "0@a.com"]))
        form = draw(st.sampled_from(["angle", "angle", "angle", "group"]))
        items.append(f"{name} <{spec}>" if form == "angle" else f"{name}: {spec};")
    return draw(st.sampled_from([", ", ","])).join(items)


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_spaced_address_list())
def test_address_white_space_reads_the_same(value: str) -> None:
    _assert_addresses_agree(value)


@st.composite
def _spaced_subject(draw: Callable[[Any], Any]) -> str:
    out = draw(st.one_of(_spaced_word, st.text("pq", min_size=1, max_size=2)))
    for _ in range(draw(st.integers(0, 4))):
        out += draw(st.one_of(_gap, _blank_gap))
        out += draw(st.one_of(_spaced_word, st.text("pq", min_size=1, max_size=2)))
    return out


@settings(max_examples=300, deadline=None)
@given(_spaced_subject())
def test_unstructured_white_space_reads_the_same(value: str) -> None:
    assert str(_linear_header("Subject", value)) == str(_stdlib_header("Subject", value)), value
    assert decode_unstructured(value) == str(_stdlib_header("Subject", value)), value


@settings(max_examples=200, deadline=None)
@given(_spaced_subject(), st.sampled_from(["quoted", "star"]))
def test_parameter_white_space_reads_the_same(text: str, how: str) -> None:
    # (a quoted value is read with its encoded words; an RFC 2231 one is percent-decoded)
    disposition = (
        f'attachment; filename="{text}"'
        if how == "quoted"
        else f"attachment; filename*=utf-8''{quote(text, safe='')}"
    )
    _assert_parameters_agree("text/plain", disposition)


def test_a_long_non_ascii_name_is_written_as_encoded_words_a_2047_reader_joins() -> None:
    """The reader's own writer cuts a non-ASCII name of over 45 bytes into encoded words joined by
    a space. RFC 2047 section 6.2 readers drop that space, so they read the name back exactly; the
    stdlib's phrase parser keeps it (as it does for its own writer's output), which is why a
    name over 45 bytes does not round-trip through the STDLIB (a known limitation)."""
    from email.header import decode_header, make_header  # noqa: PLC0415

    name = "M\u00fcller \u00e0 la carte Maschinenbau und S\u00f6hne Beratung GmbH"
    assert len(name.encode()) > 45
    wire = headerguard._address_wire([(name, "a@b.c")], utf8=False)
    assert wire.isascii()
    words, _, spec = wire.rpartition(" ")
    assert spec == "<a@b.c>"
    pieces = words.split(" ")
    assert len(pieces) > 1 and all(len(piece) <= 75 for piece in pieces)
    assert str(make_header(decode_header(words))) == name


def _param_value(draw: Callable[[Any], Any]) -> tuple[str, str]:
    key = draw(st.text("abcdefgh", min_size=1, max_size=5))
    if draw(st.booleans()):
        return key, draw(st.text("abcXYZ019._-", min_size=1, max_size=8))
    return key, '"' + draw(st.text("abc XYZ019;,._-", min_size=1, max_size=10)) + '"'


@st.composite
def _content_type(draw: Callable[[Any], Any]) -> str:
    main = draw(st.sampled_from(["text/plain", "text/html", "multipart/mixed", "application/pdf"]))
    params = []
    if main.startswith("multipart"):
        params.append('boundary="' + draw(st.text("abc012=_-", min_size=3, max_size=12)) + '"')
    if main.startswith("text"):
        params.append("charset=" + draw(st.sampled_from(["utf-8", '"utf-8"', "iso-8859-1"])))
    for _ in range(draw(st.integers(0, 3))):
        key, value = _param_value(draw)
        params.append(f"x{key}={value}")
    if draw(st.booleans()):
        params.append('name="' + draw(st.text("abc XYZ019._-", min_size=1, max_size=10)) + '"')
    return "; ".join([main, *params])


@st.composite
def _content_disposition(draw: Callable[[Any], Any]) -> str:
    kind = draw(st.sampled_from(["attachment", "inline"]))
    how = draw(st.sampled_from(["plain", "quoted", "star", "continued", "none"]))
    name = draw(_unicode_text) + draw(st.sampled_from([".txt", ".pdf"]))
    if how == "none":
        return kind
    if how == "plain":
        return f"{kind}; filename=" + draw(st.text("abc019._-", min_size=1, max_size=8))
    if how == "quoted":
        return f'{kind}; filename="{draw(st.text("abc XYZ019._-", min_size=1, max_size=10))}"'
    quoted = quote(name, safe="")
    if how == "star":
        return f"{kind}; filename*=utf-8''{quoted}"
    # RFC 2231 continuations: cut the percent-encoded text between whole %XX escapes
    units = re.findall(r"%[0-9A-F]{2}|.", quoted)
    cut = draw(st.integers(1, len(units)))
    first, rest = "".join(units[:cut]), "".join(units[cut:])
    parts = [f"filename*0*=utf-8''{first}"]
    if rest:
        parts.append(f"filename*1*={rest}")
    return f"{kind}; " + "; ".join(parts)


def _read_params(policy: Any, ctype: str, disposition: str) -> dict[str, Any]:
    raw = (
        f"Content-Type: {ctype}\r\nContent-Disposition: {disposition}\r\n"
        "From: a@b.c\r\n\r\nbody\r\n"
    ).encode()
    message = parse_bytes(raw, policy)
    keys = ["boundary", "charset", "name", "start", "xa", "xb"]
    return {
        "type": message.get_content_type(),
        "main": message.get_content_maintype(),
        "sub": message.get_content_subtype(),
        "charset": message.get_content_charset(),
        "boundary": message.get_boundary(),
        "disposition": message.get_content_disposition(),
        "filename": message.get_filename(),
        "params": {k: message.get_param(k) for k in keys},
        "dparams": {k: message.get_param(k, header="content-disposition") for k in keys},
    }


@settings(max_examples=300, deadline=None)
@example("text/plain", "attachment; filename*=utf-8''a%20%20b%C2%A0%09c")
@example("text/plain", "attachment; filename*0*=utf-8''a%20%20; filename*1*=%09%C2%A0%E2%80%83b")
@example("text/plain", 'attachment; filename="=?utf-8?b?MCAgMA==?="')
@example("text/plain", 'attachment; filename="=?utf-8?q?a?= =?utf-8?q?b?="')
@example("text/plain", 'attachment; filename="  a\t  b  "')
@example('text/plain; name="=?utf-8?q?a=09=09b?="', "inline")
@given(_content_type(), _content_disposition())
def test_mime_parameters_read_the_same(ctype: str, disposition: str) -> None:
    stdlib = _read_params(stdlib_policy.default, ctype, disposition)
    with patch.object(headerguard, "LINEAR_READ_CHARS", 0):
        linear = _read_params(DEFAULT_POLICY, ctype, disposition)
    assert linear == stdlib, (ctype, disposition)


def test_mime_parameter_known_cases() -> None:
    cases = [
        ("text/plain; charset=utf-8", "inline"),
        (
            'multipart/mixed; boundary="----=_Part_1_2"',
            "attachment; filename*0*=utf-8''a%20b; filename*1*=%E4%BD%A0.txt",
        ),
        ('text/plain; name="a;b.txt"', 'attachment; filename="quote\\"d.txt"'),
        ("application/pdf; name=x.pdf", "attachment; filename*=iso-8859-1'en'caf%E9.pdf"),
    ]
    for ctype, disposition in cases:
        stdlib = _read_params(stdlib_policy.default, ctype, disposition)
        with patch.object(headerguard, "LINEAR_READ_CHARS", 0):
            linear = _read_params(DEFAULT_POLICY, ctype, disposition)
        assert linear == stdlib, (ctype, disposition)
    head, pairs = split_parameters('text/plain; a=1; b="x;y"; c')
    # (a name with no value is kept, as the stdlib's MimeParameters keeps it)
    assert head == "text/plain" and pairs == [("a", "1"), ("b", "x;y"), ("c", "")]


def _whole_message_corpus() -> list[bytes]:
    import mime_fixtures as fx  # noqa: PLC0415

    plain = fx.HEAD + fx.text("plain", "hello")
    alternative = (
        fx.HEAD
        + 'Content-Type: multipart/alternative; boundary="b1"\r\n\r\n--b1\r\n'
        + fx.text("plain", "hello")
        + "--b1\r\n"
        + fx.text("html", "<p>hello</p>")
        + "--b1--\r\n"
    )
    mixed = (
        fx.HEAD
        + 'Content-Type: multipart/mixed; boundary="b2"\r\n\r\n--b2\r\n'
        + fx.text("plain", "see attached")
        + "--b2\r\n"
        + fx.binary("application/pdf", b"%PDF-1.4 x", name="résumé.pdf", disposition="attachment")
        + "--b2--\r\n"
    )
    encoded = (
        "From: =?utf-8?b?5L2g5aW9?= <a@b.c>\r\nTo: =?utf-8?q?Doe=2C_J?= <d@e.f>, g@h.i\r\n"
        "Subject: =?utf-8?b?5L2g5aW9?= =?utf-8?q?_x?=\r\nDate: Tue, 13 Oct 2026 10:00:00 +0000\r\n"
        "Message-ID: <m1@example.net>\r\nReferences: <a@b> <c@d>\r\nIn-Reply-To: <c@d>\r\n\r\nx\r\n"
    )
    return [m.encode() if isinstance(m, str) else m for m in (plain, alternative, mixed, encoded)]


def test_parse_message_is_identical_with_the_linear_reader_on_every_header() -> None:
    for raw in _whole_message_corpus():
        stdlib = parse_message(raw)
        with patch.object(headerguard, "LINEAR_READ_CHARS", 0):
            linear = parse_message(raw)
        assert linear == stdlib


def test_a_header_over_the_threshold_uses_the_linear_reader_and_reads_the_same() -> None:
    names = ["alice", "bob", "carol", "dave", "erin", "frank"]
    to = ", ".join(f'"{n.title()}, X" <{n}{i}@example.org>' for i, n in enumerate(names * 80))
    assert len(to) > headerguard.LINEAR_READ_CHARS
    subject = " ".join(
        f"=?utf-8?b?{base64.b64encode(f'sujet {i} é'.encode()).decode()}?=" for i in range(120)
    )
    assert len(subject) > headerguard.LINEAR_READ_CHARS
    raw = _msg(
        b"From: a@b.c",
        b"To: " + to.replace(", ", ",\r\n ").encode(),
        b"Subject: " + subject.replace(" ", "\r\n ").encode(),
        b"Message-ID: <m@x>",
    )
    long_read = parse_message(raw)
    with (
        patch.object(headerguard, "LINEAR_READ_CHARS", 10**9),
        patch.object(headerguard, "STDLIB_READ_BUDGET", 10**9),
    ):
        stdlib_read = parse_message(raw)
    assert long_read == stdlib_read
    assert len(long_read.to) == 480
    assert long_read.subject.startswith("sujet 0 ésujet 1")
    assert type(DEFAULT_POLICY.header_factory("To", to)).__name__.endswith("LinearAddresses")


# --------------------------------------------------------------------------- #
# What the standard library cannot read does not fail the message
# --------------------------------------------------------------------------- #


def test_headers_the_stdlib_raises_on_no_longer_raise() -> None:
    cases = {
        # IndexError in the stdlib's msg-id parser
        "Message-ID: <<<": lambda r: r.internet_message_id == "<<<",
        # AttributeError ('Group' object has no attribute 'local_part')
        # (two groups with no comma between: the stdlib's parser raised; every member is read)
        "To: g:a@b.c;g:a@b.c;": lambda r: [a.address for a in r.to] == ["a@b.c", "a@b.c"],
        "To: g:a@b.c;, g:d@e.f;": lambda r: [a.address for a in r.to] == ["a@b.c", "d@e.f"],
        # RecursionError: a thousand nested comments
        "To: " + "(" * 1500 + ")" * 1500 + " a@b.c": lambda r: r.to is not None,
        "Content-Type: text/plain; " + "(" * 1500: lambda r: True,
    }
    for header, check in cases.items():
        raw = _msg(b"From: x@y.z", header.encode())
        parsed = parse_message(raw)  # (before: IndexError / AttributeError / RecursionError)
        assert check(parsed), header


def test_stdlib_failures_are_read_by_the_linear_reader_on_every_policy() -> None:
    for policy in (DEFAULT_POLICY, SMTP_POLICY):
        message = parse_bytes(_msg(b"Message-ID: <<<", b"To: g:a@b.c;g:a@b.c;"), policy)
        assert str(message["message-id"]) == "<<<"
        assert getaddresses([str(v) for v in message.get_all("to")]) == [
            ("", "a@b.c"),
            ("", "a@b.c"),
        ]


# --------------------------------------------------------------------------- #
# Worst cases inside the limits take a fraction of a second
# --------------------------------------------------------------------------- #


def _unit(unit: bytes, size: int = FIELD) -> bytes:
    return unit * max(1, size // len(unit))


def _ew_spam_headers() -> list[bytes]:
    unit = _unit(b"=?utf-8?b?AAAA")
    return [
        b"Subject: " + unit,
        b"References: " + unit,
        b"In-Reply-To: " + unit,
        b"Message-ID: " + unit,
    ]


SHAPES: dict[str, Callable[[], list[bytes]]] = {
    # The measured problem: unterminated encoded-word starts, no separators (quadratic in stdlib).
    "unterminated encoded words": _ew_spam_headers,
    "unterminated words, 8-bit": lambda: [b"Subject: \xe9" + _unit(b"=?utf-8?b?AAAA")],
    "terminated words, no separators": lambda: [b"Subject: " + _unit(b"=?utf-8?b?AAAA?=")],
    "terminated words, separated": lambda: [_fold(b"Subject", _unit(b"=?utf-8?b?AAAA?= ", FIELD))],
    "words spread over many folded lines": lambda: [
        b"Subject: x" + b"\r\n =?utf-8?b?AAAA?=" * 1500
    ],
    "qmarks": lambda: [b"Subject: " + _unit(b"=?")],
    # (a decoder that scanned each token to its end at every word was quadratic here: 12 s at 64 KB)
    "encoded words with empty text": lambda: [
        b"Subject: " + _unit(b"=?a?b??"),
        b"X-Pad: " + _unit(b"=?a?b?? "),
    ],
    "an encoded word in every address header": lambda: [
        b"%b: " % name + _unit(b"=?utf-8?b?AAAA")
        for name in (b"From", b"Sender", b"To", b"Cc", b"Bcc", b"Reply-To")
    ],
    # Address lists: the stdlib costs ~60 microseconds per character on the plain, valid shape.
    "plain address lists in six headers": lambda: [
        _fold(b"%b" % name, _unit(b"a@b.c, ", FIELD))
        for name in (b"From", b"Sender", b"To", b"Cc", b"Bcc", b"Reply-To")
    ],
    "named address lists": lambda: [
        _fold(b"To", _unit(b'"Name, X" <a@b.c>, ')),
        _fold(b"Cc", _unit(b'"Name, X" <a@b.c>, ')),
    ],
    "groups": lambda: [_fold(b"To", _unit(b"g:a@b.c;")), _fold(b"Cc", _unit(b"g:;"))],
    "a run of colons": lambda: [b"To: " + b":" * FIELD],
    "a run of commas": lambda: [b"To: " + b"," * FIELD],
    "a run of semicolons": lambda: [b"To: " + b";" * FIELD],
    "a run of dots": lambda: [b"To: a" + b"." * FIELD + b"@b"],
    "a run of ats": lambda: [b"To: " + b"@" * FIELD],
    "a run of angle brackets": lambda: [b"To: " + b"<" * FIELD],
    "angle brackets and ats": lambda: [_fold(b"To", _unit(b"<a@"))],
    "domain literals": lambda: [b"To: x@" + b"[" * FIELD, _fold(b"Cc", _unit(b"x@[a],"))],
    "backslashes": lambda: [b"To: " + b"\\" * FIELD],
    "quoted pairs": lambda: [b'To: "' + _unit(b"\\a") + b'" <x@y.z>'],
    "runs of quotes": lambda: [b"To: " + _unit(b'"a'), b"Cc: " + _unit(b'"a" ')],
    "open comments": lambda: [b"To: " + b"(" * FIELD, b"Cc: " + _unit(b"(a)") + b" <x@y.z>"],
    "nested comments": lambda: [b"To: " + b"(" * (FIELD // 2) + b")" * (FIELD // 2)],
    "obsolete routes": lambda: [_fold(b"To", b"<" + _unit(b"@a,", FIELD) + b":x@y.z>")],
    "8-bit address lists": lambda: [_fold(b"To", _unit(b"\xe9a@b.c, "))],
    # Lists the strict reading refuses (read element by element): junk after a ">", bare phrases.
    "junk after the angle in a list": lambda: [_fold(b"To", _unit(b"<a@b.c>x, "))],
    "bare phrases in a list": lambda: [_fold(b"To", _unit(b"a b, "))],
    "two addresses in an element": lambda: [_fold(b"Cc", _unit(b"a@b.c d@e.f, "))],
    # (each of these was quadratic in some reader at one time: a quoted string with no end and a
    # backslash last, a colon on every group-or-route, a ">" or "<" before every colon)
    "an unterminated quote ending in a backslash": lambda: [
        b"To: " + _unit(b'"q\\'),
        b"Content-Disposition: attachment; filename=" + _unit(b'"q\\'),
    ],
    "a colon and an angle bracket, repeated": lambda: [
        b"To: " + _unit(b"q:<"),
        b"Cc: " + _unit(b":<a"),
        b"Bcc: " + _unit(b">::"),
    ],
    # RFC 2231 / parameters.
    "rfc2231 continuations": lambda: [
        b"Content-Type: text/plain; "
        + b"; ".join(b"name*%d*=aa%%20bb" % i for i in range(1400))
        + b"; charset=utf-8",
        b"Content-Disposition: attachment; "
        + b"; ".join(b"filename*%d*=aa%%20bb" % i for i in range(1400)),
    ],
    "many parameters": lambda: [
        b"Content-Type: text/plain; " + b"; ".join(b"p%d=v" % i for i in range(3000))
    ],
    "a run of semicolons in Content-Type": lambda: [
        b"Content-Type: text/plain" + b";" * FIELD,
        b"Content-Disposition: attachment" + b";" * FIELD,
    ],
    "quoted semicolons": lambda: [
        b'Content-Type: text/plain; a="' + b";" * FIELD + b'"',
        b'Content-Disposition: attachment; filename="' + b";" * FIELD,
    ],
    "runs of quoted parameters": lambda: [b"Content-Type: text/plain; " + _unit(b'a="x";')],
    "escaped quotes": lambda: [b'Content-Type: text/plain; a="' + _unit(b'\\";') + b'"'],
    "a very long boundary": lambda: [b"Content-Type: multipart/mixed; boundary=" + b"b" * FIELD],
    "comments in Content-Type": lambda: [b"Content-Type: text/plain; " + b"(" * FIELD],
    # Plain size.
    "one long word": lambda: [b"Subject: " + b"a" * FIELD, b"X-Long: " + b"a" * FIELD],
    "many short words": lambda: [_fold(b"Subject", _unit(b"word ", FIELD))],
    "control characters": lambda: [b"Subject: " + b"\x01" * FIELD, b"X-N: " + b"\x00" * FIELD],
    "white space": lambda: [b"Subject: " + b" " * FIELD + b"x"],
    "dates": lambda: [b"Date: " + _unit(b"Mon, "), b"Resent-Date: " + b"," * FIELD],
}


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_a_worst_case_inside_the_limits_parses_in_a_fraction_of_a_second(shape: str) -> None:
    headers = SHAPES[shape]()
    raw = _msg(b"From: a@example.com", *headers)
    check_header_limits(raw)  # the shape is one the limits let through
    started = time.thread_time()
    result = parse_message(raw)
    elapsed = time.thread_time() - started
    assert elapsed < BOUND, f"{shape}: {elapsed:.2f}s"
    assert isinstance(result.subject, str)


def test_the_whole_block_at_the_limit_is_bounded() -> None:
    # Eight 32 KB fields (the 256 KB block limit) of the heaviest shapes together.
    heavy = [
        _fold(b"To", _unit(b"a@b.c, ")),
        _fold(b"Cc", _unit(b'"N, X" <a@b.c>, ')),
        b"Bcc: " + b"," * FIELD,
        b"Reply-To: a" + b"." * FIELD + b"@b",
        b"Sender: " + b"@" * 2000,
        b"Subject: " + _unit(b"=?utf-8?b?AAAA"),
        b"References: " + _unit(b"=?utf-8?b?AAAA"),
        b"Content-Type: text/plain" + b";" * (FIELD // 2),
    ]
    raw = _msg(b"From: a@example.com", *heavy)
    assert header_block_end(raw) > 200_000
    check_header_limits(raw, max_bytes=DEFAULT_MAX_HEADER_BYTES)
    started = time.thread_time()
    parse_message(raw)
    assert time.thread_time() - started < BOUND * 2


def test_the_reported_shape_is_linear() -> None:
    """``Subject: `` + ``=?utf-8?b?AAAA`` x N: 5000 repeats (70 KB) took 1.17 s and 10000 (140 KB)
    4.95 s through the stdlib; the cap reads 2300 of them (the 32 KB field limit) in milliseconds
    and a 70 KB / 140 KB value (a legacy stored message the limits never saw) stays linear."""
    for repeats, bound in ((2300, 0.3), (5000, 0.5), (10000, 1.0), (40000, 3.0)):
        raw = _msg(b"From: a@b.c", b"Subject: " + b"=?utf-8?b?AAAA" * repeats)
        started = time.thread_time()
        parse_message(raw)
        assert time.thread_time() - started < bound, repeats


def test_a_long_header_value_is_a_legal_one() -> None:
    """The linear reader records no defect: ``email.contentmanager`` refuses a header that has one,
    and a long ``Content-Location`` URL (an attachment the phone adds) is a legal value."""
    from email.message import EmailMessage  # noqa: PLC0415

    url = "http://example.test/" + "a" * (headerguard.LINEAR_READ_CHARS + 200)
    assert DEFAULT_POLICY.header_factory("Subject", "x" * 2000).defects == ()
    message = EmailMessage(policy=DEFAULT_POLICY)
    message.set_content("body")
    message.add_attachment(
        b"data",
        maintype="image",
        subtype="jpeg",
        disposition="inline",
        cid="<c@phone>",
        headers=(f"Content-Location: {url}",),
    )
    part = list(message.iter_attachments())[0]
    assert str(part["content-location"]) == url
    # (written out, a free-text header with a word too long for a line is folded as encoded words,
    # exactly as the stdlib folds it; read back it is the URL again)
    back = message_from_bytes(message.as_bytes(policy=SMTP_POLICY), policy=stdlib_policy.default)
    assert str(next(back.iter_attachments())["content-location"]) == url


def test_the_stdlib_parse_really_is_the_problem() -> None:
    """The control for the timings above: with the linear reader off (an unreachably high
    threshold), the same 6000-repeat header takes visibly longer than the bounded read."""
    raw = _msg(b"From: a@b.c", b"Subject: " + b"=?utf-8?b?AAAA" * 6000)
    started = time.thread_time()
    parse_message(raw)
    bounded = time.thread_time() - started
    with (
        patch.object(headerguard, "LINEAR_READ_CHARS", 10**9),
        patch.object(headerguard, "STDLIB_READ_BUDGET", 10**9),
    ):
        started = time.thread_time()
        parse_message(raw)
        unbounded = time.thread_time() - started
    assert unbounded > 5 * bounded


def test_the_event_loop_is_not_held_by_a_worst_case_header() -> None:
    """Every ingress parses on a worker thread, and a thread only helps the loop when no single
    call holds the GIL for long -- and the stdlib's ``rfc2047_matcher`` is ONE regex call that ran
    for 2.3 s on a 70 KB subject and 10 s on a 140 KB one with the loop unable to run at all (the
    stdlib check above is the control). The worst case of the bundle -- a 140 KB subject, a 32 KB
    address list, a 32 KB run of dots -- is parsed in a thread while this thread measures how long
    it ever waits for the interpreter."""
    raw = _msg(
        b"From: a@example.com",
        b"Subject: " + b"=?utf-8?b?AAAA" * 10_000,
        _fold(b"To", _unit(b"a@b.c, ")),
        b"Cc: a" + b"." * FIELD + b"@b",
    )
    done = threading.Event()

    def work() -> None:
        parse_message(raw)
        done.set()

    worker = threading.Thread(target=work)
    worst = 0.0
    last = time.perf_counter()
    worker.start()
    while not done.is_set():
        time.sleep(0.001)
        now = time.perf_counter()
        worst = max(worst, now - last)
        last = now
    worker.join()
    assert worst < 0.5, f"the interpreter was held for {worst:.2f}s"


# --------------------------------------------------------------------------- #
# The MIME structure
# --------------------------------------------------------------------------- #


def test_a_message_of_a_thousand_parts_keeps_its_first_entities() -> None:
    head = b"From: a@b.c\r\nContent-Type: multipart/mixed; boundary=XX\r\n\r\n"
    part = b"--XX\r\nContent-Type: application/x-a; name=a.bin\r\n\r\nx\r\n"
    ok = parse_bytes(head + part * 100 + b"--XX--\r\n")
    assert len(list(ok.iter_parts())) == 100
    raw = head + part * 50_000 + b"--XX--\r\n"
    started = time.thread_time()
    big = parse_bytes(raw)
    assert time.thread_time() - started < STRUCTURE_BOUND
    # the bound stopped the parse where it was: the entities built so far stay, the headers read
    assert big.is_multipart() and str(big["from"]) == "a@b.c"
    assert len(list(big.iter_parts())) == headerguard.DEFAULT_MAX_MIME_PARTS - 1
    parsed = parse_message(raw)
    assert parsed.sender is not None and parsed.sender.address == "a@b.c"
    # ... so the attachments are LISTED, and the raw MIME is never the body
    assert len(parsed.attachments) >= headerguard.DEFAULT_MAX_MIME_PARTS - 3
    assert parsed.body_text in (None, "") and "--XX" not in (parsed.body_text or "")


def test_deep_nesting_does_not_raise() -> None:
    depth = 3000
    raw = b"From: a@b.c\r\n" + b"".join(
        b"Content-Type: multipart/mixed; boundary=B%d\r\n\r\n--B%d\r\n" % (i, i)
        for i in range(depth)
    )
    raw += b"Content-Type: text/plain\r\n\r\nx\r\n" + b"".join(
        b"--B%d--\r\n" % i for i in reversed(range(depth))
    )
    started = time.thread_time()
    parsed = parse_message(raw)  # (before: RecursionError out of parse_message)
    assert time.thread_time() - started < STRUCTURE_BOUND
    assert parsed.sender is not None
    assert parse_bytes(raw).get_content_type() == "multipart/mixed"


def test_nested_messages_are_bounded_too() -> None:
    inner = b"From: a@b.c\r\nContent-Type: message/rfc822\r\n\r\n"
    raw = inner * 2000 + b"From: a@b.c\r\n\r\nx\r\n"
    started = time.thread_time()
    parsed = parse_message(raw)
    assert time.thread_time() - started < STRUCTURE_BOUND
    assert parsed.sender is not None


# --------------------------------------------------------------------------- #
# Nothing reaches the unbounded stdlib policies
# --------------------------------------------------------------------------- #

_SRC = Path(__file__).resolve().parents[2] / "src" / "pyexchangeserver"


def test_no_module_reads_mime_with_the_unbounded_stdlib_policies() -> None:
    """Every ``message_from_bytes`` / ``EmailMessage()`` in the server takes its policy from
    ``content/headerguard.py``. A direct ``email.policy`` import, a bare ``message_from_bytes``
    (which also skips the structure bound) or an ``EmailMessage()`` with the stdlib's default
    policy would be a way round the cap."""
    offenders: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        if path.name == "headerguard.py":
            continue
        text = path.read_text(encoding="utf-8")
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        for pattern, why in (
            (
                r"\bemail\.policy\b|from email import policy|from email\.policy import",
                "email.policy",
            ),
            (r"\bmessage_from_bytes\(|\bmessage_from_string\(", "message_from_bytes/string(...)"),
            (r"\bBytesHeaderParser\(policy=|\bParser\(policy=", "a stdlib parser with a policy"),
            (r"\bEmailMessage\(\)", "EmailMessage() with the stdlib policy"),
        ):
            for match in re.finditer(pattern, code):
                line = code.count("\n", 0, match.start()) + 1
                # (a docstring may name the functions; only code counts)
                snippet = code.splitlines()[line - 1]
                if '"""' in snippet or snippet.lstrip().startswith(("*", "``")) or "``" in snippet:
                    continue
                offenders.append(f"{path.relative_to(_SRC)}:{line}: {why}")
    assert offenders == []


def _many_fields(count: int, value: Callable[[int], bytes], name: bytes = b"To") -> bytes:
    """``count`` fields of ``name``, each with a value of its own (an identical one would be read
    once: the reader remembers what it has read)."""
    return _msg(b"From: a@b.c", *[name + b": " + value(i) for i in range(count)])


def parsed_small_by_the_linear_reader(raw: bytes) -> Any:
    with patch.object(headerguard, "LINEAR_READ_CHARS", 0):
        return parse_message(raw)


def test_the_stdlib_reads_a_bounded_amount_per_message() -> None:
    """Hundreds of fields each just under the threshold would, read by the stdlib parser one by one,
    cost hundreds of times its worst case; the per-message read budget hands the rest to the linear
    reader, so the whole block is read in a fraction of a second (and a header is read once)."""

    def flat_comments(i: int) -> bytes:  # 'To: (a)(a)(a)... ' : the stdlib's worst shape
        return (b"(a)" * 150) + b" <u%d@y.z>" % i

    assert len(flat_comments(999)) <= headerguard.LINEAR_READ_CHARS
    raw = _many_fields(500, flat_comments)
    check_header_limits(raw)
    started = time.thread_time()
    parsed = parse_message(raw)
    assert time.thread_time() - started < BOUND
    assert len(parsed.to) == 500  # every field was read, none dropped
    # ... and the same fields are what the stdlib alone reads (budget off, threshold unreachable)
    small = _many_fields(20, flat_comments)
    with patch.object(headerguard, "STDLIB_READ_BUDGET", 10**9):
        assert parse_message(small) == parsed_small_by_the_linear_reader(small)


def test_the_read_budget_hands_late_headers_to_the_linear_reader() -> None:
    def value(i: int) -> bytes:  # 420 characters: under the threshold
        return b"Name <a@b.c>, " * 29 + b"N%d <c@d.e>" % i

    fields = headerguard.STDLIB_READ_BUDGET // 420 * 2
    message = parse_bytes(_many_fields(fields, value))
    kinds = [type(h).__name__ for h in message.get_all("to")]
    assert kinds[0] == "_UniqueAddressHeader" and kinds[-1].endswith("LinearAddresses")
    first = kinds.index(next(k for k in kinds if k.endswith("LinearAddresses")))
    assert (
        headerguard.STDLIB_READ_BUDGET // 420 - 3 <= first <= headerguard.STDLIB_READ_BUDGET // 420
    )
    # (the two readers say the same thing)
    pairs = [getaddresses([str(h)]) for h in message.get_all("to")]
    assert [p[:-1] for p in pairs] == [pairs[0][:-1]] * len(pairs)


def test_a_header_is_parsed_once_however_often_it_is_read() -> None:
    message = parse_bytes(_many_fields(1, lambda i: b"Name <a@b.c>, " * 30))
    first = message["to"]
    assert all(message["to"] is first for _ in range(50))
    assert message.get_all("to")[0] is first


def test_stdlib_messages_are_still_readable_by_the_bounded_policies() -> None:
    raw = _msg(b"From: a@b.c", b"Subject: =?utf-8?b?5L2g5aW9?=")
    assert str(message_from_bytes(raw, policy=DEFAULT_POLICY)["subject"]) == "你好"
    assert SMTP_POLICY.linesep == "\r\n"
