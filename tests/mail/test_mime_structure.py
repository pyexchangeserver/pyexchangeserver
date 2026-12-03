"""The ingress MIME-structure count reads only a message that can hold entities.

``check_mime_structure`` used to feed every message that had a ``\\n--`` line (a plain-text ``-- ``
signature is one) or the text ``message/`` to the standard library's feed parser: a 31 MB message
of tiny lines cost 2.2 s and +620 MB at the check. The feed parser finds an entity only inside a
message whose own ``Content-Type`` is ``multipart/*`` or ``message/*``; everything else is one
payload. So the trigger is now that, read from the top-level header block with the same
``compat32`` reading the count uses -- and the outcome is the same as reading every message.
"""

from __future__ import annotations

import random
import sys
from collections.abc import Callable
from email.message import Message
from email.parser import BytesParser
from email.policy import Compat32
from typing import Any

import pytest

from pyexchangeserver.content import headerguard
from pyexchangeserver.content.headerguard import (
    HeaderLimits,
    MessageLimitError,
    MimePartsLimitError,
    check_mime_structure,
)

HEAD = "From: a@x.test\r\nTo: b@x.test\r\nSubject: s\r\nMIME-Version: 1.0\r\n"


def _entities(raw: bytes) -> int:
    """How many entities the feed parser builds for ``raw`` (the count the check bounds)."""
    counter = headerguard._EntityCounter(Message, sys.maxsize)  # noqa: SLF001
    BytesParser(policy=Compat32(message_factory=counter)).parsebytes(raw)
    return counter.count


def _outcome(check: Callable[[], None]) -> tuple[str, str] | None:
    try:
        check()
    except MessageLimitError as exc:
        return type(exc).__name__, exc.what
    return None


@pytest.fixture
def never_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if the full (counting) parse runs: only the header block may be read."""

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the full MIME parse ran")

    monkeypatch.setattr(headerguard, "BytesFeedParser", refuse)


# --------------------------------------------------------------------------- #
# Plain mail is not read line by line
# --------------------------------------------------------------------------- #

PLAIN = [
    pytest.param(b"hello\r\n-- \r\nJohn\r\n" + b"ab\r\n" * 1000, id="signature-delimiter"),
    pytest.param(b"see message/rfc822 and delivery-status\r\n" + b"--B\r\n" * 600, id="mentions"),
    pytest.param(b"\r\n".join(b"--B" for _ in range(900)), id="boundary-lookalikes"),
    pytest.param(b"Content-Type: message/rfc822\r\n\r\nFrom: i@x.test\r\n\r\nx\r\n", id="quoted"),
]


@pytest.mark.parametrize("body", PLAIN)
@pytest.mark.parametrize(
    "content_type",
    [
        "Content-Type: text/plain",
        "Content-Type: text/html; charset=utf-8",
        "Content-Type: application/pdf; name=a.pdf",
        'Content-Type: image/png; name="multipart.png"',
        "Content-Type: text/plain; name=message/rfc822",
        "Content-Type: multipart",  # no slash: the parser reads it as text/plain
        "",  # no Content-Type at all
    ],
)
def test_a_message_that_cannot_nest_is_not_parsed(
    never_parsed: None, content_type: str, body: bytes
) -> None:
    raw = (HEAD + (content_type + "\r\n" if content_type else "") + "\r\n").encode() + body
    check_mime_structure(raw, max_parts=3, limits=HeaderLimits())


def test_a_huge_plain_message_costs_nothing_at_the_check(never_parsed: None) -> None:
    raw = (HEAD + "Content-Type: text/plain\r\n\r\n-- \r\n").encode() + b"ab\r\n" * (8 << 20)
    check_mime_structure(raw)
    headerguard.DEFAULT_LIMITS.check(raw)


def test_a_blank_first_line_has_no_headers_and_so_no_entities(never_parsed: None) -> None:
    check_mime_structure(b"\r\n--B\r\nContent-Type: multipart/mixed\r\n\r\nx", max_parts=1)


# --------------------------------------------------------------------------- #
# What can nest is still counted, and refused over the limit
# --------------------------------------------------------------------------- #


def _multipart(count: int, *, subtype: str = "mixed", spelling: str | None = None) -> bytes:
    content_type = spelling or f'Content-Type: multipart/{subtype}; boundary="B"'
    parts = "".join(f"--B\r\nContent-Type: text/plain\r\n\r\npart {i}\r\n" for i in range(count))
    return (HEAD + content_type + "\r\n\r\n" + parts + "--B--\r\n").encode()


def test_a_multipart_over_the_limit_is_refused_and_one_under_it_is_not() -> None:
    check_mime_structure(_multipart(499))  # 500 entities with the message itself
    with pytest.raises(MimePartsLimitError) as caught:
        check_mime_structure(_multipart(500))
    assert caught.value.what == "parts"


@pytest.mark.parametrize(
    "spelling",
    [
        'CONTENT-TYPE: MULTIPART/MIXED; BOUNDARY="B"',
        'content-type:multipart/mixed;boundary="B"',
        'Content-Type: multipart/mixed;\r\n\tboundary="B"',
        'Content-Type: multipart/mixed (a comment); boundary="B"',
        'Content-Type:   multipart/mixed   ;   boundary="B"',
    ],
)
def test_every_spelling_of_multipart_is_still_counted(spelling: str) -> None:
    with pytest.raises(MimePartsLimitError):
        check_mime_structure(_multipart(600, spelling=spelling))


def test_a_message_rfc822_wrapper_is_counted() -> None:
    inner = _multipart(600)
    wrapper = (HEAD + "Content-Type: message/rfc822\r\n\r\n").encode() + inner
    with pytest.raises(MimePartsLimitError):
        check_mime_structure(wrapper)
    for subtype in ("rfc822", "partial", "delivery-status", "news"):
        raw = (HEAD + f"Content-Type: message/{subtype}\r\n\r\n").encode() + inner
        assert _entities(raw) > 1  # (the parser's own reading: any message/* nests)
        assert headerguard._holds_entities(raw)  # noqa: SLF001


def test_a_delivery_status_of_many_blocks_is_counted() -> None:
    blocks = "".join(
        f"Final-Recipient: rfc822; r{i}@x.test\r\nAction: failed\r\n\r\n" for i in range(600)
    )
    raw = (HEAD + "Content-Type: message/delivery-status\r\n\r\n" + blocks).encode()
    with pytest.raises(MimePartsLimitError):
        check_mime_structure(raw)


def test_a_digest_without_part_headers_is_counted() -> None:
    """A part of a multipart/digest with no Content-Type is a message/rfc822 (two entities)."""
    inner = "From: i@x.test\r\nSubject: m\r\n\r\nbody\r\n"
    parts = "".join("--D\r\n\r\n" + inner for _ in range(300))
    raw = (
        HEAD + 'Content-Type: multipart/digest; boundary="D"\r\n\r\n' + parts + "--D--\r\n"
    ).encode()
    with pytest.raises(MimePartsLimitError):
        check_mime_structure(raw)


def test_the_header_limits_of_a_part_are_still_enforced() -> None:
    fat = "X-Fat: " + "a" * 40_000 + "\r\n"
    raw = (
        HEAD
        + 'Content-Type: multipart/mixed; boundary="B"\r\n\r\n--B\r\n'
        + fat
        + "Content-Type: text/plain\r\n\r\nx\r\n--B--\r\n"
    ).encode()
    with pytest.raises(MessageLimitError) as caught:
        headerguard.DEFAULT_LIMITS.check(raw)
    assert caught.value.what == "field"


# --------------------------------------------------------------------------- #
# The trigger is exact: it never skips a message that has a nested entity, and the check gives the
# outcome it gave when it read every message
# --------------------------------------------------------------------------- #

CONTENT_TYPES = [
    "",
    "Content-Type: text/plain",
    "Content-Type: text/plain; charset=us-ascii",
    'Content-Type: multipart/mixed; boundary="B"',
    "Content-Type: multipart/mixed; boundary=B",
    "Content-Type: multipart/mixed",
    'Content-Type: multipart/alternative; boundary="B"',
    'Content-Type: multipart/digest; boundary="B"',
    'Content-Type: MultiPart/Related; Boundary="B"',
    'Content-Type: multipart/mixed;\r\n boundary="B"',
    'Content-Type: (c) multipart/mixed; boundary="B"',
    'Content-Type: "multipart/mixed"; boundary="B"',
    "Content-Type: message/rfc822",
    "Content-Type: Message/RFC822",
    "Content-Type: message/delivery-status",
    "Content-Type: message/partial",
    "Content-Type: message",
    "Content-Type: multipart",
    "Content-Type: application/octet-stream",
    "Content-Type: text/plain\r\nContent-Type: multipart/mixed; boundary=B",
    "Content-Type: multipart/mixed; boundary=B\r\nContent-Type: text/plain",
    "Content-Disposition: attachment; filename=multipart/mixed",
    "Content-Type:",
    "Content-Type: ;",
    "Content-Type: /",
    "Content-Type: multipart/",
    "garbage line with no colon",
]
BODY_LINES = [
    "",
    "text",
    "-- ",
    "--B",
    "--B--",
    "--B ",
    "--b",
    "--",
    "---B",
    "Content-Type: multipart/mixed; boundary=B",
    "Content-Type: message/rfc822",
    "Content-Type: text/plain",
    "From: i@x.test",
    "Subject: inner",
    " folded",
    "message/rfc822",
    "delivery-status",
    "Final-Recipient: rfc822; r@x.test",
]


def _random_message(rng: random.Random) -> bytes:
    head = "".join(
        line + "\r\n"
        for line in rng.sample(
            ["From: a@x.test", "To: b@x.test", "Subject: s", "MIME-Version: 1.0"],
            k=rng.randint(0, 4),
        )
    )
    content_type = rng.choice(CONTENT_TYPES)
    head += content_type + "\r\n" if content_type else ""
    newline = rng.choice(["\r\n", "\n", "\r"])
    body = newline.join(rng.choice(BODY_LINES) for _ in range(rng.randint(0, 40)))
    separator = "" if rng.random() < 0.05 else "\r\n"
    return (head.replace("\r\n", newline) + separator.replace("\r\n", newline) + body).encode()


def test_a_message_the_trigger_skips_has_exactly_one_entity() -> None:
    rng = random.Random(20261016)
    skipped = 0
    for _ in range(4000):
        raw = _random_message(rng)
        if not headerguard._holds_entities(raw):  # noqa: SLF001
            skipped += 1
            assert _entities(raw) == 1, raw
    assert skipped > 400  # (the corpus does exercise the skip)


@pytest.mark.parametrize("max_parts", [1, 2, 3, 6])
def test_the_outcome_is_the_one_reading_every_message_gives(
    max_parts: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    rng = random.Random(max_parts)
    corpus = [_random_message(rng) for _ in range(1500)]
    limits = HeaderLimits(max_parts=max_parts)
    narrowed = [
        _outcome(lambda raw=raw: check_mime_structure(raw, max_parts, limits)) for raw in corpus
    ]
    monkeypatch.setattr(headerguard, "_holds_entities", lambda _raw: True)
    everything = [
        _outcome(lambda raw=raw: check_mime_structure(raw, max_parts, limits)) for raw in corpus
    ]
    assert narrowed == everything
    assert any(narrowed) and not all(narrowed)  # (both outcomes occur)
