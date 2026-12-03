"""A draft whose header block changes is not written twice.

Two paths of a draft held more than their gate (3 x the largest message stored) because the whole
message was made twice, for a change that touches the header block alone:

* ``_recomposed_blob`` (EAS Change of a draft, and the plan of it): the composer's message was
  parsed whole, its ``Bcc`` header and importance headers set, and written out whole;
* ``_mime_draft`` (Type 4 Add and Change): the client's message was parsed whole, its ``Bcc``,
  ``From`` and importance headers set, and written out whole.

Now only the header block is read and written. ``_recomposed_blob`` hands the composer a function
of the message with a PLACEHOLDER for each file (``compose.AttachedFiles.as_bytes(rewrite=...)``);
``_mime_draft`` parses the client's message as a skeleton (the runs of base64 lines of its
attachments are tokens, ``SkeletonMessage``), changes the headers of that, and puts the lines back
into the bytes written (``runs.fill``): the machinery of the sends' rewrites.

The tests pin the BYTES against the code before the item, which is copied here (``before_*``): over
the compose corpus (``FILE_CASES``: files of every size at the edges of a line and a
piece, an empty file, ``message/rfc822`` and ``multipart/*`` attachments, inline parts, names,
HTML and plain bodies) with each importance, and over a corpus of client messages (line widths, line
ends, padding, a missing closing boundary, a preamble, an epilogue, nested multiparts, an embedded
message, no boundary, 8-bit text, a single part of base64). The memory is the gate of
``test_drafts_in_phases`` (``OVER_BEFORE`` no longer holds these four paths).
"""

from __future__ import annotations

import base64
import email.generator
import random
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from pyexchangeserver import compose
from pyexchangeserver.content.headerguard import (
    DEFAULT_LIMITS,
    DEFAULT_POLICY,
    HeaderLimits,
    MessageLimitError,
    parse_bytes,
)
from pyexchangeserver.content.mime import (
    defang_headers,
    parse_message,
    straighten_headers,
)
from pyexchangeserver.eas.dataclasses import email as eas_email
from pyexchangeserver.meetings import own_addresses
from pyexchangeserver.store import ItemProperty
from sending.test_header_blocks import LEVELS, PROBE_MESSAGES, SHAPES, written
from sending.test_lean_forwards import (
    COMPOSE_CASES,
    OWNER,
    draft,
    mailbox_view,
)
from sending.test_no_bare_raise import FRAMED, SWEEP

FIXED_BOUNDARY = "===============4242424242424242424=="


@pytest.fixture
def fixed_boundary(monkeypatch: pytest.MonkeyPatch) -> str:
    """The boundary the standard library draws at random, made the same on both sides."""
    monkeypatch.setattr(
        email.generator.Generator,
        "_make_boundary",
        classmethod(lambda cls, text=None: FIXED_BOUNDARY),
    )
    return FIXED_BOUNDARY


# --------------------------------------------------------------------------- #
# The code before the item (verbatim bodies of 9ed55eb's two functions)
# --------------------------------------------------------------------------- #


def before_recomposed_blob(mailbox: Any, item: Any) -> bytes:
    composed = compose.compose_from_store(mailbox, item)
    message = parse_bytes(composed, DEFAULT_POLICY)
    del composed
    del message["Bcc"]
    eas_email._set_importance_headers(message, eas_email.importance_of(item))
    return message.as_bytes()


def before_mime_draft(
    raw: bytes, mailbox: Any, importance: int | None, limits: HeaderLimits = DEFAULT_LIMITS
) -> tuple[bytes, list[tuple[str, str]], int] | None:
    raw = straighten_headers(raw, limits)
    try:
        limits.check(raw)
    except MessageLimitError:
        return None
    raw = defang_headers(raw)
    message = parse_bytes(raw, DEFAULT_POLICY)
    if not raw.strip() or not message.keys():
        return None
    parsed = parse_message(raw)
    declared = eas_email._header_importance(message)
    final = importance if importance is not None else (declared if declared is not None else 1)
    owns = own_addresses(mailbox)
    from_ok = parsed.sender is not None and parsed.sender.address.strip().lower() in owns
    if parsed.bcc or not from_ok or final != (declared if declared is not None else 1):
        del message["Bcc"]
        if not from_ok:
            del message["From"]
            message["From"] = mailbox.owner.primary_address
        eas_email._set_importance_headers(message, final)
        raw = message.as_bytes()
    return raw, [(a.name, a.address) for a in parsed.bcc], final


def draft_app(raw: bytes) -> Any:
    from pyexchangeserver.eas.wbxml import Element

    app = Element("AirSync", "ApplicationData")
    holder = app.add(Element("AirSyncBase", "Body"))
    holder.add(Element("AirSyncBase", "Type", text="4"))
    holder.add(Element("AirSyncBase", "Data", data=raw))
    return app


MAILBOX: Any = SimpleNamespace(owner=SimpleNamespace(primary_address=OWNER, addresses=[]))

# --------------------------------------------------------------------------- #
# 1. _recomposed_blob: the bytes
# --------------------------------------------------------------------------- #

IMPORTANCES = [None, "Low", "Normal", "High"]


@pytest.mark.parametrize("importance", IMPORTANCES)
@pytest.mark.parametrize("case", list(COMPOSE_CASES))
def test_a_draft_recomposed_from_its_rows_is_the_bytes_of_the_code_before(
    case: str,
    importance: str | None,
    fixed_boundary: str,
) -> None:
    """Passes on 9ed55eb as well (the bytes did not change): the header block is rewritten alone
    and the bytes stored are the same, for each importance and every shape of the corpus."""
    files_of, options = COMPOSE_CASES[case]
    item = draft(files_of(), html=options.get("html", False), bcc=options.get("bcc", True))
    if importance is not None:
        item.properties.append(
            ItemProperty(prop_key=eas_email.MSG_IMPORTANCE, prop_type=31, value_text=importance)
        )
    now = eas_email._recomposed_blob(mailbox_view(), item)
    then = before_recomposed_blob(mailbox_view(), item)
    assert now == then
    assert b"Bcc:" not in now.split(b"\n\n", 1)[0]


def test_where_a_place_is_not_found_the_draft_is_recomposed_the_long_way(
    fixed_boundary: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Passes on 9ed55eb. A placeholder found twice: the message is composed the long way and
    ``rewrite`` is applied to all of it, the bytes of the code before."""
    from sending.test_lean_forwards import FILE_CASES

    item = draft(FILE_CASES["nine files"](), bcc=True)
    monkeypatch.setattr(compose.AttachedFiles, "_places", lambda self, skeleton: None)
    assert eas_email._recomposed_blob(mailbox_view(), item) == before_recomposed_blob(
        mailbox_view(), item
    )


# --------------------------------------------------------------------------- #
# 2. _mime_draft: the bytes
# --------------------------------------------------------------------------- #

BOUNDARY = "=_bound_7f3a"


def lines_of(data: bytes, width: int, eol: bytes, *, pad_last: bool = True) -> bytes:
    text = base64.b64encode(data)
    if not pad_last:
        text = text.rstrip(b"=")
    return eol.join(text[i : i + width] for i in range(0, len(text), width)) + eol


def part(
    data: bytes,
    *,
    name: str = "p.jpg",
    kind: str = "image/jpeg",
    width: int = 76,
    eol: bytes = b"\r\n",
    pad_last: bool = True,
    extra: bytes = b"",
) -> bytes:
    return (
        f'Content-Type: {kind}; name="{name}"\r\n'.encode()
        + b"Content-Transfer-Encoding: base64\r\n"
        + f'Content-Disposition: attachment; filename="{name}"\r\n'.encode()
        + b"\r\n"
        + lines_of(data, width, eol, pad_last=pad_last)
        + extra
    )


def head(
    *,
    bcc: bool = True,
    sender: str = OWNER,
    importance: str | None = None,
    content: str = f'multipart/mixed; boundary="{BOUNDARY}"',
    eol: bytes = b"\r\n",
) -> bytes:
    fields = [f"From: Alice <{sender}>", "To: Bob <bob@example.com>", "Subject: Photos"]
    if bcc:
        fields.append("Bcc: Sam <secret@remote.example>")
    if importance:
        fields.append(f"X-Priority: {importance}")
    fields += ["MIME-Version: 1.0", f"Content-Type: {content}"]
    return eol.join(f.encode() for f in fields) + eol + eol


def multipart(
    parts: list[bytes],
    *,
    close: bool = True,
    preamble: bytes = b"",
    epilogue: bytes = b"",
    eol: bytes = b"\r\n",
    padding: bytes = b"",
    boundary: str = BOUNDARY,
) -> bytes:
    out = preamble
    for one in parts:
        out += f"--{boundary}".encode() + padding + eol + one
        if not one.endswith((b"\n", b"\r")):
            out += eol
    if close:
        out += f"--{boundary}--".encode() + padding + eol
    return out + epilogue


def text_part(text: bytes, kind: str = "text/plain; charset=utf-8", cte: str = "8bit") -> bytes:
    return f"Content-Type: {kind}\r\nContent-Transfer-Encoding: {cte}\r\n\r\n".encode() + text


def blob(n: int, seed: int) -> bytes:
    return random.Random(seed).randbytes(n)


BIG = 150_000


def corpus() -> dict[str, bytes]:
    """Client messages. Each has a Bcc, a From that is not the owner's, or an importance to set."""
    found: dict[str, bytes] = {}
    body = text_part("Look at these, café.\r\n".encode())
    for width in (76, 64, 72, 60, 80, 100, 120, 998):
        found[f"photos, width {width}"] = head() + multipart(
            [body, part(blob(BIG, width), width=width), part(blob(BIG + 5, width + 1), width=width)]
        )
    found["photos, LF"] = head(eol=b"\n") + multipart(
        [body.replace(b"\r\n", b"\n"), part(blob(BIG, 1), eol=b"\n")], eol=b"\n"
    )
    found["photos, CRLF header and LF lines"] = head() + multipart(
        [body, part(blob(BIG, 2), eol=b"\n")]
    )
    found["photos, LF header and CRLF lines"] = head(eol=b"\n") + multipart(
        [body, part(blob(BIG, 3), eol=b"\r\n")]
    )
    mixed = lines_of(blob(BIG, 5), 76, b"\r\n").replace(b"\r\n", b"\n", 700)
    found["a run whose first lines end LF"] = (
        head()
        + multipart([body])[: -len(f"--{BOUNDARY}--\r\n")]
        + (
            f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        ).encode()
        + mixed
        + f"--{BOUNDARY}--\r\n".encode()
    )
    found["no padding on the last line"] = head() + multipart(
        [body, part(blob(BIG + 1, 6), pad_last=False)]
    )
    found["unpadded, odd lengths"] = head() + multipart(
        [body, part(blob(BIG + 2, 7), pad_last=False), part(blob(1, 8)), part(b"", name="e.bin")]
    )
    found["no closing boundary"] = head() + multipart([body, part(blob(BIG, 9))], close=False)
    found["a preamble and an epilogue"] = head() + multipart(
        [body, part(blob(BIG, 10))],
        preamble=b"This is a multi-part message.\r\n\r\n",
        epilogue=b"epilogue words\r\nand more\r\n",
    )
    found["a long epilogue"] = head() + multipart(
        [body, part(blob(BIG, 11))], epilogue=b"tail line\r\n" * 20000
    )
    found["transport padding"] = head() + multipart([body, part(blob(BIG, 12))], padding=b"  \t")
    found["a blank line inside the run"] = head() + multipart(
        [
            body,
            part(
                blob(BIG, 13),
                extra=b"\r\n",
            ),
            part(blob(2000, 14)),
        ]
    )
    stray = lines_of(blob(BIG, 15), 76, b"\r\n")
    cut = stray.index(b"\r\n", 40_000) + 2
    found["a stray short line in a run"] = head() + multipart(
        [
            body,
            b"Content-Type: image/jpeg\r\nContent-Transfer-Encoding: base64\r\n\r\n"
            + stray[:cut]
            + b"QUJD\r\n"
            + stray[cut:],
        ]
    )
    found["a trailing-blank-space line"] = head() + multipart(
        [
            body,
            b"Content-Type: image/jpeg\r\nContent-Transfer-Encoding: base64\r\n\r\n"
            + stray[:cut]
            + b"   \r\n"
            + stray[cut:],
        ]
    )
    found["a line that holds a non-alphabet character"] = head() + multipart(
        [
            body,
            b"Content-Type: image/jpeg\r\nContent-Transfer-Encoding: base64\r\n\r\n"
            + stray[:cut]
            + b"QUJD*REVG\r\n"
            + stray[cut:],
        ]
    )
    inner = multipart(
        [
            text_part(b"<p>hi</p>\r\n", "text/html; charset=utf-8", "7bit"),
            b"Content-Type: image/png\r\nContent-Transfer-Encoding: base64\r\n"
            b"Content-ID: <cid1>\r\n\r\n" + lines_of(blob(BIG, 16), 76, b"\r\n"),
        ],
        boundary="inner-rel",
    )
    found["related inside alternative inside mixed"] = head() + multipart(
        [
            b'Content-Type: multipart/alternative; boundary="alt"\r\n\r\n'
            + multipart(
                [
                    text_part(b"plain\r\n", "text/plain", "7bit"),
                    b'Content-Type: multipart/related; boundary="inner-rel"\r\n\r\n' + inner,
                ],
                boundary="alt",
            ),
            part(blob(BIG, 17)),
        ]
    )
    embedded = (
        b"From: x@remote.example\r\nSubject: inner\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="in"\r\n\r\n'
        + multipart([text_part(b"x\r\n"), part(blob(BIG, 18))], boundary="in")
    )
    found["an embedded message"] = head() + multipart(
        [
            body,
            b"Content-Type: message/rfc822\r\nContent-Disposition: attachment\r\n\r\n" + embedded,
        ]
    )
    found["an embedded message, base64"] = head() + multipart(
        [
            body,
            b"Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n\r\n"
            + lines_of(embedded, 76, b"\r\n"),
        ]
    )
    found["a single part of base64"] = head(content="image/jpeg") + (
        lines_of(blob(BIG, 19), 76, b"\r\n")
    )
    found["a single part of base64, LF"] = head(content="image/jpeg", eol=b"\n") + (
        lines_of(blob(BIG, 20), 76, b"\n")
    )
    found["a single part, headers alone"] = head() + b""
    found["a text body"] = head(content="text/plain; charset=utf-8") + "café\r\n".encode() * 3
    found["a large text body"] = head(content="text/plain") + b"some words go here\r\n" * 20000
    found["a text body with a form feed and a lone CR"] = (
        head(content="text/plain") + b"one\x0ctwo\rthree\r\nfour\x0bfive\r\n"
    )
    found["8-bit text and base64"] = head() + multipart(
        [text_part(b"caf\xe9 bytes\r\n"), part(blob(BIG, 21))]
    )
    found["quoted-printable text"] = head() + multipart(
        [
            text_part(
                b"caf=C3=A9 =\r\nsoft break\r\n", "text/plain; charset=utf-8", "quoted-printable"
            ),
            part(blob(BIG, 22)),
        ]
    )
    found["no boundary parameter"] = head(content="multipart/mixed") + b"just text\r\nmore\r\n"
    found["a boundary that is not in the body"] = head() + b"no parts here\r\n"
    found["a part with no headers"] = head() + multipart(
        [b"\r\nno headers\r\n", part(blob(BIG, 23))]
    )
    found["a part that starts with a blank line of LF"] = head() + multipart(
        [b"\nbody of LF\r\n", part(blob(BIG, 24))]
    )
    found["uuencode"] = head() + multipart(
        [
            body,
            b"Content-Type: application/octet-stream\r\n"
            b"Content-Transfer-Encoding: x-uuencode\r\n\r\n"
            b"begin 644 f\r\n" + b"M" + b"A" * 60 + b"\r\n" + b"end\r\n",
        ]
    )
    found["binary cte"] = head() + multipart(
        [
            body,
            b"Content-Type: application/octet-stream\r\nContent-Transfer-Encoding: binary\r\n\r\n"
            + blob(BIG, 25).replace(b"\n", b"x"),
        ]
    )
    found["a file twice the run width of lines"] = head() + multipart(
        [body, part(blob(BIG, 26)), part(blob(BIG, 26))]
    )
    found["a line over 998"] = head() + multipart(
        [
            body,
            b"Content-Type: image/jpeg\r\nContent-Transfer-Encoding: base64\r\n\r\n"
            + base64.b64encode(blob(BIG, 27))
            + b"\r\n",
        ]
    )
    found["a message that is under the size of a run"] = head() + multipart(
        [body, part(blob(3000, 28))]
    )
    found["empty body"] = head() + b""
    found["tab-folded header"] = (
        b"From: Alice <"
        + OWNER.encode()
        + b">\r\nTo: Bob <bob@example.com>,\r\n\tCarol <c@example.com>\r\n"
        b'Bcc: x@y.example\r\nSubject: s\r\nContent-Type: multipart/mixed;\r\n\tboundary="'
        + BOUNDARY.encode()
        + b'"\r\n\r\n'
        + multipart([body, part(blob(BIG, 29))])
    )
    return found


CORPUS = corpus()

#: (importance of the request, the shapes of the sender and Bcc the corpus is given)
REQUESTS = [None, 0, 1, 2]


def variants(raw: bytes) -> list[bytes]:
    """The message as is, and from someone else (the From the draft is given is the owner's)."""
    other = raw.replace(OWNER.encode(), b"carol@remote.example", 1)
    return [raw, other]


@pytest.mark.parametrize("name", list(CORPUS))
def test_a_clients_message_is_stored_as_the_code_before_stored_it(name: str) -> None:
    """Passes on 9ed55eb as well (the bytes did not change): the draft stored is the message with
    the header block changed and the rest of it as the generator wrote it, for every shape of the
    corpus, as the owner's and as someone else's, at each importance."""
    for raw in variants(CORPUS[name]):
        for importance in REQUESTS:
            then = before_mime_draft(raw, MAILBOX, importance)
            now = eas_email._mime_draft(draft_app(raw), MAILBOX, importance, DEFAULT_LIMITS)
            assert (now is None) == (then is None)
            if now is None or then is None:
                continue
            assert now.raw == then[0], f"{name}, importance {importance}"
            assert [(a.name, a.address) for a in now.parsed.bcc] == then[1]
            assert now.importance == then[2]


def test_a_message_that_needs_no_change_is_stored_as_it_was_sent() -> None:
    """Passes on 9ed55eb: nothing is written again."""
    raw = head(bcc=False) + multipart([text_part(b"x\r\n"), part(blob(BIG, 30))])
    now = eas_email._mime_draft(draft_app(raw), MAILBOX, 1, DEFAULT_LIMITS)
    assert now is not None and now.raw == raw


def test_where_the_attachments_cannot_be_put_back_the_draft_is_written_whole(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """FAILS on 9ed55eb (no warning: the message was never given runs). ``fill`` refusing (it cannot
    happen) gives the bytes of the code before, with a WARNING that names nothing."""
    from pyexchangeserver.content import headerguard

    def refuse(self: Any, written: bytes, linesep: bytes) -> bytes:
        raise headerguard.RunsError("refused")

    monkeypatch.setattr(headerguard._Runs, "fill", refuse)
    raw = CORPUS["photos, width 76"]
    now = eas_email._mime_draft(draft_app(raw), MAILBOX, None, DEFAULT_LIMITS)
    then = before_mime_draft(raw, MAILBOX, None)
    assert now is not None and then is not None
    assert now.raw == then[0]
    assert "rewritten whole" in caplog.text


def random_messages(seed: int) -> bytes:
    rng = random.Random(seed)
    eol = rng.choice([b"\r\n", b"\n"])
    parts: list[bytes] = [text_part(b"hello\r\n")]
    for number in range(rng.randint(1, 4)):
        parts.append(
            part(
                blob(rng.choice([10, 1000, 70_000, 130_000, 260_000]), seed * 7 + number),
                width=rng.choice([76, 76, 76, 64, 72, 80]),
                eol=rng.choice([eol, eol, eol, b"\r\n", b"\n"]),
                pad_last=rng.random() < 0.8,
            )
        )
    return head(eol=eol, importance=rng.choice([None, "1", "5"])) + multipart(
        parts,
        eol=eol,
        close=rng.random() < 0.9,
        preamble=rng.choice([b"", b"preamble\r\n\r\n"]),
        epilogue=rng.choice([b"", b"epilogue\r\n"]),
        padding=rng.choice([b"", b"", b" "]),
    )


@pytest.mark.parametrize("seed", range(40))
def test_random_messages_are_stored_as_the_code_before_stored_them(seed: int) -> None:
    raw = random_messages(seed)
    for importance in (None, 2):
        then = before_mime_draft(raw, MAILBOX, importance)
        now = eas_email._mime_draft(draft_app(raw), MAILBOX, importance, DEFAULT_LIMITS)
        assert then is not None and now is not None
        assert now.raw == then[0], f"seed {seed}"


# --------------------------------------------------------------------------- #
# 3. What is read and written again is the header block and what is small
# --------------------------------------------------------------------------- #


def test_a_recomposed_draft_reads_and_writes_again_the_skeleton_not_the_files(
    fixed_boundary: str,
) -> None:
    """FAILS on 9ed55eb (the whole message, 4 MiB of photos, was parsed and written again). The
    function that sets the headers is given the message with a placeholder for each file."""
    from sending.test_lean_forwards import FILE_CASES

    item = draft(FILE_CASES["3 MiB"](), bcc=True)
    seen: list[int] = []
    real = eas_email._stored_headers(eas_email.importance_of(item))

    def spy(composed: bytes) -> bytes:
        seen.append(len(composed))
        return real(composed)

    blob_ = compose.compose_rewritten_from_store(mailbox_view(), item, spy)
    assert len(blob_) > 3 << 20
    assert seen and max(seen) < 2000, seen


def test_a_clients_message_has_its_lines_put_back_not_written_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAILS on 9ed55eb (the message was parsed whole and written whole). The generator writes
    the skeleton, small, and the runs of base64 lines of the attachments are given back."""
    from pyexchangeserver.content import headerguard

    written: list[int] = []
    real = headerguard._Runs.fill

    def spy(self: Any, data: bytes, linesep: bytes) -> bytes:
        written.append(len(data))
        return real(self, data, linesep)

    monkeypatch.setattr(headerguard._Runs, "fill", spy)
    raw = CORPUS["photos, width 76"]
    now = eas_email._mime_draft(draft_app(raw), MAILBOX, None, DEFAULT_LIMITS)
    assert now is not None and len(now.raw) > 2 * BIG
    assert len(written) == 1 and written[0] < 5000, written


# --------------------------------------------------------------------------- #
# 4. The decision is made from the header block alone: the hostile comparison
# --------------------------------------------------------------------------- #

OTHER = "mallory@remote.example"
FROMS: list[bytes] = [
    b"From: Alice <alice@example.com>",
    b"From: alice@example.com",
    b"From : Alice <alice@example.com>",
    b"from:\talice@example.com",
    b"FROM:\r\n Alice\r\n <alice@example.com>",
    b"From: Mallory <mallory@remote.example>",
    b"From: mallory@remote.example, alice@example.com",
    b"From: Group: alice@example.com, mallory@remote.example;",
    b"From:",
    b"From: not an address",
    b"From: =?utf-8?q?Alice?= <alice@example.com>",
    b"From: Alice <alice@example.com\r\n Bcc: dan@remote.example>",
]
BCCS: list[bytes] = [
    b"Bcc: dan@remote.example",
    b"Bcc : dan@remote.example",
    b"BCC: Dan <dan@remote.example>, eve@remote.example",
    b"bcc:\r\n dan@remote.example",
    b"Bcc:",
    b"Bcc: undisclosed: ;",
    b"Bcc\t: dan@remote.example",
    b"Bcc: dan@remote.example,\r\n\teve@remote.example",
    b"Bcc: =?utf-8?q?D=C3=A4n?= <dan@remote.example>",
]
OTHERS: list[bytes] = [
    b"To: Bob <bob@example.com>",
    b"Subject: hello",
    b"Subject : hello",
    b"Importance: high",
    b"Importance : low",
    b"X-Priority: 1",
    b"X-MSMail-Priority: Low",
    b"X-Obs\t: 1",
    b"Content-Type: text/plain; charset=utf-8",
    b"junk",
    b" a fold with nothing to continue",
    b": nameless",
    b"X-Note: caf\xe9",
    b"MIME-Version: 1.0",
]
ENDINGS: list[bytes] = [b"\r\n", b"\n", b"\r\n", b"\r"]


def grammar_message(seed: int) -> bytes:
    """A header block that holds From and Bcc in shapes two readings of it could disagree on (a
    field twice, a fold, an obsolete line, a line that is no field before the field, no blank
    line at all, the field in the body), from a seeded grammar."""
    rng = random.Random(seed)
    eol = rng.choice(ENDINGS)
    lines = [rng.choice(OTHERS) for _ in range(rng.randint(0, 3))]
    for _ in range(rng.choice([0, 1, 1, 2])):
        lines.insert(rng.randint(0, len(lines)), rng.choice(FROMS))
    for _ in range(rng.choice([0, 1, 1, 2])):
        lines.insert(rng.randint(0, len(lines)), rng.choice(BCCS))
    block = eol.join(lines)
    if rng.random() < 0.15:
        return block  # no blank line, no body
    body = rng.choice(
        [
            b"body",
            b"",
            b"Bcc: dan@remote.example\r\nFrom: " + OWNER.encode() + b"\r\n",
            b"\xe9\xe9",
            b"--B\r\nBcc: dan@remote.example\r\n\r\nx\r\n--B--\r\n",
        ]
    )
    return block + eol * rng.choice([1, 2, 2, 2]) + body


def hostile_corpus() -> list[bytes]:
    shapes = [written(level, shape.where, shape.lines) for shape in SHAPES for level in LEVELS]
    return [
        *shapes,
        *PROBE_MESSAGES.values(),
        *SWEEP,
        *FRAMED.values(),
        *(grammar_message(seed) for seed in range(500)),
    ]


def what_a_draft_is(
    reading: Callable[[bytes, int | None], Any], raw: bytes, importance: int | None
) -> Any:
    """What a reading of a client's message gives: its bytes, its Bcc and its importance, None when
    it is refused, the type of the fault when it raises."""
    try:
        result = reading(raw, importance)
    except Exception as exc:  # noqa: BLE001 - a raise must be the same raise
        return ("raised", type(exc).__name__)
    if result is None or isinstance(result, tuple):
        return result
    return result.raw, [(a.name, a.address) for a in result.parsed.bcc], result.importance


def the_draft_now(raw: bytes, importance: int | None) -> Any:
    return eas_email._mime_draft(draft_app(raw), MAILBOX, importance, DEFAULT_LIMITS)


def the_draft_before(raw: bytes, importance: int | None) -> Any:
    return before_mime_draft(raw, MAILBOX, importance)


def hostile_differences() -> tuple[int, list[str]]:
    """How many comparisons were made, and the ones that differ."""
    owner = b"From: Alice <" + OWNER.encode() + b">\r\n"
    different: list[str] = []
    made = 0
    for number, raw in enumerate(hostile_corpus()):
        for variant in (raw, owner + raw):
            for importance in (None, 2):
                then = what_a_draft_is(the_draft_before, variant, importance)
                now = what_a_draft_is(the_draft_now, variant, importance)
                made += 1
                if then != now:
                    different.append(f"message {number} (importance {importance}): {variant!r}")
    return made, different


def test_the_decision_from_the_header_block_alone_is_the_decision_of_the_whole_message() -> None:
    """``_mime_draft`` decides what to change (the Bcc, the From, the importance) from the header
    block alone, where the code before (``before_mime_draft``) read the whole message. Over hostile
    messages -- the shapes of 2-28b at every level, its probe messages, the sweep and the framed
    repros of 2-23b, and a seeded grammar of header blocks with From and Bcc twice, folded,
    obsolete, after a line that is no field, with no blank line -- each as sent and with the
    owner's From first, at two importances, the two give the same bytes, the same Bcc and the
    same importance, and where one raises the other raises. (Fails with a ``_mime_draft`` that
    reads the Bcc from the first header line only.)"""
    made, different = hostile_differences()
    assert made > 4000, made
    assert not different, f"{len(different)} of {made} differ, first: {different[:3]}"
