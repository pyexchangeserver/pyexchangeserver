"""No message makes a door raise anything but a limit refusal.

``test_kept_faults.py`` removed three classes of bare exception. These were left, all
older than it, with the independent review's repros (among them two finds in the linear address
reader and the uuencode amplification). Each has one reading, written once in the parse layer,
the same at every door:

1. **D11 / F6: an embedded message whose inner header holds a VT, FF, FS, GS or RS** (a raw byte
   the parser reads as text) made the standard library's header writer raise ``HeaderWriteError``:
   ``EmailPolicy._fold`` cuts the stored text with ``str.splitlines()``, which also cuts at those,
   and joins the lines with the line end. The embedded message is written out as the attachment of
   the message that holds it, so ``parse_message``, ``MessageReading.of`` and every door raised.
   Read as what it says: the character is written as the space it reads as everywhere else a field
   holds a line break (``defang_headers``, ``header_safe``). Refusing would bounce inbound mail
   (any sender on port 25 chooses it) and leave a client's send in the Outbox for ever.
2. **F5: a multipart with no boundary and a raw 8-bit byte in an embedded message** made the
   generator raise ``UnicodeEncodeError``: it writes the text of such a multipart with
   ``get_payload()``, which turns each raw byte into U+FFFD. The text is written as the bytes it
   was. (Port 25 answered ``500 Error: (UnicodeEncodeError) ...``: a permanent failure, the sending
   server bounces the message.)
3. **F4: EAS Sync Add of a Type 4 draft** answered HTTP 500 for the same two faults, in
   ``_mime_draft``'s own ``message.as_bytes()``: the one writer is shared (every parse of the
   server builds ``headerguard._WritableMessage``).
4. **The opaque single-part TNEF** gets its attachment row, as a multipart's has: a client must be
   able to see the file.
5. **F9a:** a ``text/*`` entity named winmail.dat that is no TNEF is offered to the unwrapper and
   stays opaque: it is now a row, like any named part of a text type. **F9b:**
   ``tnef.top_level_tnef(raw)`` no longer raises for a D11 message (the reading does not).
6. **The linear address reader:** ``groups`` as the stdlib's address header has it (an EWS client
   that names a From of more than 512 characters met an ``AttributeError``, an HTTP 500), and the
   addresses built from the pair (``Address(display_name, local, domain)``), not by parsing the
   spec again (quadratic in one address).
7. **The uuencode amplification:** a decode that passes ``max(UU_DECODED_FLOOR_BYTES, the size of
   the text)`` is refused as any text the decode cannot read: the leaf is the text itself.

Each test says whether it fails on 0f20aeb (the code before the item).
"""

from __future__ import annotations

import asyncio
import binascii
import random
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

import one_reading_scenarios as sc
from pyexchangeserver.content import headerguard, tnef
from pyexchangeserver.content.headerguard import (
    DEFAULT_POLICY,
    HeaderLimitError,
    HeaderLimits,
    MessageLimitError,
    parse_bytes,
)
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.content.reading import MessageReading
from pyexchangeserver.store import Folder, Item, SpecialFolder, session_scope
from sending.test_kept_faults import (
    ACCEPTED,
    ALICE,
    BOB,
    DOORS,
    REPORT_ROW,
    head,
    kept,
    rows_of,
    tried,
)

VT, FF = "\x0b", "\x0c"

# --------------------------------------------------------------------------- #
# The repros of the review, as messages every door can take
# --------------------------------------------------------------------------- #

#: The review's repros, each after a header block with a From, a To and the ids.
REPROS: dict[str, bytes] = {
    "F6: an embedded header that holds a VT (RFC 2231 sections)": (
        b"Content-Type: message/rfc822\r\n\r\nFrom: in@example.com\r\n"
        b"Content-Type: multipart/mixed; boundary=B;\r\n"
        b' x*0="wi"; x*1="n"; x*2="\x0bmail.dat"\r\n\r\n'
        b"--B\r\nContent-Type: text/plain\r\n\r\nx\r\n--B--\r\n"
    ),
    "F6: an embedded header that holds a FF": (
        b"Content-Type: message/rfc822\r\n\r\nFrom: in@example.com\r\n"
        b"Subject: a\x0cb\r\nContent-Type: text/plain\r\n\r\nx\r\n"
    ),
    "F5: the review's minimal message": (
        b"Content-Type:message/\r\n\r\nContent-Type:multipart/\r\n\xe9"
    ),
    "F5: a forwarded multipart with no boundary and an 8-bit body": (
        b"Content-Type: message/rfc822\r\n\r\nContent-Type: multipart/mixed\r\n\r\ncaf\xe9\r\n"
    ),
    "F4: a boundary with a NUL charset, and an 8-bit header in the part": (
        b"Content-Type: multipart/related; boundary*0*=utf-8\x00''; boundary*1=\"B\"\r\n"
        b"--B\r\nPrecedence: \xc3\xa9"
    ),
    "F4: a multipart with no boundary and 8-bit text": b"Content-Type:multipart/\r\n\xac",
    "F4: a header whose value begins with a VT": b"r:\x0b>",
    "get_body: a multipart/related with no boundary": (
        b"Content-Type: multipart/related\r\n\r\nplain text, no boundary\r\n"
    ),
    "F4: a Subject of raw 8-bit bytes beside encoded words the refold cannot encode": (
        b'Subject: a\tb \xe9 =?iso-8859-1?q?caf=E9?= =?utf-8?q?a=0D=0A\r\n  B?= "quoted" \xe9\r\n'
        b"\r\nbody\r\n"
    ),
    "F4: a long Content-Type whose RFC 2231 value decodes to a CR LF": (
        b"Content-Type: multipart/alternative;\r\n"
        b" method*=utf-16''%FF%FEw%00i%00n%00%0D%00%0A%00m%00a%00i%00l%00.%00d%00a%00t%00"
        b"\r\n\r\nplain body\r\n"
    ),
}


def framed(body: bytes, n: int = 1) -> bytes:
    """``body`` after a header block that has everything a door asks of a message."""
    return head("Fault 23b", n).encode() + body


FRAMED = {name: framed(body) for name, body in REPROS.items()}

#: The review's repro of F6 as it gave it: a header block without Date and Message-ID, and the
#: bare repro of F5.
HEAD2 = b"From: a@example.com\r\nTo: b@example.com\r\nSubject: s\r\nMIME-Version: 1.0\r\n" + next(
    iter(REPROS.values())
)
BARE_F5 = b"Content-Type:message/\r\n\r\nContent-Type:multipart/\r\n\xe9"

MAILBOX: Any = SimpleNamespace(owner=SimpleNamespace(primary_address=ALICE, addresses=[]))


def attachment_bytes(raw: bytes) -> list[bytes]:
    return [a.content for a in parse_message(raw).attachments]


# --------------------------------------------------------------------------- #
# 1-3. The readers
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("raw", [HEAD2, BARE_F5, *FRAMED.values()], ids=lambda r: repr(r[-18:]))
def test_the_readers_raise_nothing(raw: bytes) -> None:
    """FAILS on 0f20aeb for the F6 and F5 messages (HeaderWriteError and UnicodeEncodeError out of
    ``parse_message``, ``MessageReading.of`` and ``top_level_tnef``, which parses the whole
    message); passes for the F4 ones, whose fault is the draft's own write."""
    assert parse_message(raw) is not None
    assert MessageReading.of(raw).parsed is not None
    assert tnef.top_level_tnef(raw) is None
    HeaderLimits().check(raw)


def test_a_header_with_a_vt_is_written_as_a_space() -> None:
    """FAILS on 0f20aeb (HeaderWriteError). The attachment of the forwarded message is the message
    as written out: the VT of the name is the space it reads as elsewhere, nothing else changes."""
    (inner,) = attachment_bytes(framed(next(iter(REPROS.values()))))
    assert b'x*2=" mail.dat"' in inner and b"\x0b" not in inner
    assert inner.startswith(b"From: in@example.com\n")


def test_a_multipart_with_no_boundary_is_written_as_it_was_received() -> None:
    """FAILS on 0f20aeb (UnicodeEncodeError). The forwarded message keeps the raw byte."""
    (inner,) = attachment_bytes(BARE_F5)
    assert inner.endswith(b"\n\xe9")
    (inner,) = attachment_bytes(
        framed(
            b"Content-Type: message/rfc822\r\n\r\nContent-Type: multipart/mixed\r\n\r\ncaf\xe9\r\n"
        )
    )
    assert inner.endswith(b"caf\xe9\r\n")


def test_get_body_of_a_multipart_related_with_no_boundary_is_no_body() -> None:
    """FAILS on 0f20aeb (AttributeError: ``get_body`` took the first character of the text for the
    root part; the web's read of a draft and ``reparse-mail`` met it). Such a multipart has no part
    to look in; a message that holds it among others is searched as it was."""
    alone = parse_bytes(
        framed(REPROS["get_body: a multipart/related with no boundary"]), DEFAULT_POLICY
    )
    assert alone.get_body(preferencelist=("html",)) is None
    inside = parse_bytes(
        framed(
            b'Content-Type: multipart/mixed; boundary="Z"\r\n\r\n--Z\r\n'
            b"Content-Type: multipart/related\r\n\r\nno boundary\r\n--Z\r\n"
            b"Content-Type: text/html\r\n\r\n<p>x</p>\r\n--Z--\r\n"
        ),
        DEFAULT_POLICY,
    )
    body = inside.get_body(preferencelist=("html",))
    assert body is not None and body.get_content_type() == "text/html"


def test_the_fix_changes_no_message_that_wrote_before() -> None:
    """Passes on 0f20aeb. A forwarded message with an ordinary header block and a multipart with
    no boundary that holds ASCII only is written out as it always was."""
    raw = framed(
        b"Content-Type: message/rfc822\r\n\r\nFrom: in@example.com\r\n"
        b"Subject: =?utf-8?q?caf=C3=A9?=\r\n"
        b"Content-Type: multipart/mixed\r\n\r\nplain text, no boundary\r\n"
    )
    (inner,) = attachment_bytes(raw)
    assert inner == (
        b"From: in@example.com\nSubject: =?utf-8?q?caf=C3=A9?=\n"
        b"Content-Type: multipart/mixed\n\nplain text, no boundary\r\n"
    )


def draft_app(raw: bytes) -> Any:
    from pyexchangeserver.eas.wbxml import Element

    app = Element("AirSync", "ApplicationData")
    holder = app.add(Element("AirSyncBase", "Body"))
    holder.add(Element("AirSyncBase", "Type", text="4"))
    holder.add(Element("AirSyncBase", "Data", data=raw))
    return app


@pytest.mark.parametrize("name", [n for n in REPROS if n.startswith("F4")])
def test_a_type_4_draft_of_such_a_message_is_a_draft(name: str) -> None:
    """FAILS on 0f20aeb (UnicodeEncodeError, HeaderWriteError: the Sync answered HTTP 500). The
    draft is the message with the things a stored draft must have."""
    from pyexchangeserver.eas.dataclasses.email import _mime_draft

    raw = REPROS[name]  # (no From: the draft's is the owner's, which writes the message out)
    draft = _mime_draft(draft_app(raw), MAILBOX, None, HeaderLimits())
    assert draft is not None and ALICE.encode() in draft.raw


async def read_and_check_answer(raw: bytes, limits: HeaderLimits) -> str:
    from aiosmtpd.smtp import Envelope
    from aiosmtpd.smtp import Session as SmtpSession

    from pyexchangeserver.smtp import auth

    session = SmtpSession(asyncio.get_running_loop())
    session.peer = ("203.0.113.9", 40000)  # ty: ignore[invalid-assignment]
    envelope = Envelope()
    envelope.mail_from = ALICE
    envelope.rcpt_tos = [BOB]
    reply, _reading = await auth.read_and_check(session, envelope, raw, limits, "x")
    return "accepted" if reply is None else f"refused {reply}"


@pytest.mark.parametrize("raw", [HEAD2, BARE_F5, *FRAMED.values()], ids=lambda r: repr(r[-18:]))
async def test_the_smtp_decision_raises_nothing(raw: bytes) -> None:
    """FAILS on 0f20aeb for the F6 and F5 messages (``read_and_check``, the decision of ports 25
    and 587 at the end of DATA: UnicodeEncodeError, HeaderWriteError)."""
    assert await read_and_check_answer(raw, HeaderLimits()) == "accepted"
    answer = await read_and_check_answer(raw, HeaderLimits(max_parts=1))
    assert answer in ("accepted", f"refused {headerguard.MIME_PARTS_REPLY}")


# --------------------------------------------------------------------------- #
# Every door
# --------------------------------------------------------------------------- #

ALL_DOORS = (*DOORS, "EAS Sync Add (Type 4)", "reparse-mail")


async def eas_sync_add(env: sc.Env, raw: bytes) -> str:
    from pyexchangeserver.eas.client import EasClient

    client = await sc.with_servers(env)
    try:
        phone = EasClient(client, username=ALICE, password=sc.PASSWORD, device_id="phone-1")
        with session_scope(env.factory) as session:
            drafts = session.scalar(
                select(Folder.fid).where(
                    Folder.mailbox_id == sc.mailbox_of(session, ALICE).id,
                    Folder.special_role == SpecialFolder.DRAFTS.value,
                )
            )
        assert drafts is not None
        key = (await phone.sync(str(drafts), "0")).find("SyncKey")
        assert key is not None and key.text
        result = await phone.sync_add(str(drafts), key.text, "cli-1", draft_app(raw))
        responses = result.find("Responses")
        assert responses is not None
        add = responses.find("Add")
        assert add is not None
        status = add.find("Status")
        assert status is not None
        return f"Status {status.text}"
    finally:
        await client.close()


def reparse_answer(env: sc.Env, raw: bytes) -> str:
    from pyexchangeserver.admin import reparse

    benign = framed(b"Content-Type: text/plain\r\n\r\nbenign\r\n", 2)
    stored = sc.store(env, benign, SpecialFolder.INBOX, BOB)
    kept(env.factory, stored.id, raw, "new")
    with session_scope(env.factory) as session:
        item = session.get(Item, stored.id)
        assert item is not None
        snap = reparse.snapshot(item, item.folder)
        assert snap is not None
        plan = reparse.plan_message(snap)
        return "readable" if plan.skip is None else f"skipped: {plan.skip}"


@pytest.mark.parametrize("door", ALL_DOORS)
@pytest.mark.parametrize("name", list(REPROS))
async def test_every_door_takes_the_repro_in(
    name: str, door: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on 0f20aeb for the F6 and F5 messages at the eight doors, and for the F4 ones at
    EAS Sync Add (the others read those). Every door takes the message in with its usual answer
    (a refused send stays in a client's Outbox for ever, and a refused inbound message bounces)."""
    raw = FRAMED[name]
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        if door == "EAS Sync Add (Type 4)":
            # (the message as the review had it, with no From: the draft's is the owner's, and
            # that writes the message out)
            assert await eas_sync_add(env, REPROS[name]) == "Status 1"
        elif door == "reparse-mail":
            assert reparse_answer(env, raw) == "readable"
        else:
            assert await tried(door, env, raw) == ACCEPTED[door]
            names = [(n, t) for _subject, rows in rows_of(env, BOB) for n, t, _s in rows]
            if name.startswith("F6"):  # (the forwarded message is the one file)
                assert [kind for _name, kind in names] == ["message/rfc822"]


# --------------------------------------------------------------------------- #
# The sweep: a grammar of the faults, over the readers
# --------------------------------------------------------------------------- #

BREAKS = ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x0b\x0c", " \x0b ", "\x85", "\x00", "\x01"]
EIGHT_BIT = [b"\xe9", b"\xac", b"caf\xe9", b"\xc3\xa9", b"\xff\xfe", b"\x80", b"\xe9\r\n\xe9"]
CHARSETS = ["", "; charset=utf-8", "; charset=us-ascii", "; charset=latin-1", "; charset=bogus"]


def header_line(rng: random.Random) -> bytes:
    brk = rng.choice(BREAKS)
    name = rng.choice(
        ["Subject", "X-Note", "To", "Content-Type", "Content-Disposition", "Keywords"]
    )
    pad = "word " * rng.choice([0, 0, 20, 40])
    if name == "Content-Type":
        value = rng.choice(
            [
                f'multipart/mixed; boundary=B;\r\n x*0="wi"; x*1="n"; x*2="{brk}mail.dat"',
                f'text/plain; name="a{brk}b.txt"',
                f"text/plain; charset=\"us-ascii\"; title*=us-ascii'en'a{brk}b",
                f"multipart/mixed; boundary=B; x={pad}{brk}{pad}",
                f"text/plain; title*=utf-8''{pad.strip().replace(' ', '%20')}a%0D%0Ab%0Ac",
                "multipart/alternative;\r\n method*=utf-16''%FF%FEw%00%0D%00%0A%00x%00%0A%00",
            ]
        )
    elif name == "Content-Disposition":
        value = f'attachment; filename="{pad}{brk}f.txt"'
    elif name == "To":
        value = f"{pad}a{brk}b@example.com"
    else:
        value = rng.choice(
            [
                f"{pad}a{brk}b{pad}",
                "a\udce9 =?iso-8859-1?q?caf=E9?= =?utf-8?q?a=0D=0A?= b\udce9",
                f"=?utf-8?q?a=0D=0AB?= {pad}\udcc3\udca9",
            ]
        )
    return f"{name}: {value}".encode("utf-8", "surrogateescape")


def inner_entity(rng: random.Random) -> bytes:
    kind = rng.choice(["headers", "multipart-no-boundary", "both"])
    lines = [header_line(rng) for _ in range(rng.randint(0, 3))]
    if kind != "headers":
        lines.append(b"Content-Type: multipart/mixed" + rng.choice(CHARSETS).encode())
    body = rng.choice(EIGHT_BIT) if kind != "headers" else b"x"
    return b"\r\n".join([b"From: in@example.com", *lines]) + b"\r\n\r\n" + body + b"\r\n"


def wrapped(rng: random.Random) -> bytes:
    inner = inner_entity(rng)
    shape = rng.choice(["rfc822", "part of mixed", "top level", "rfc822 in mixed", "digest"])
    if shape == "rfc822":
        return b"Content-Type: message/rfc822\r\n\r\n" + inner
    if shape == "part of mixed":
        return (
            b'Content-Type: multipart/mixed; boundary="Z"\r\n\r\n--Z\r\n'
            + inner.replace(b"\r\n\r\n", b"\r\n\r\n", 1)
            + b"--Z--\r\n"
        )
    if shape == "rfc822 in mixed":
        return (
            b'Content-Type: multipart/mixed; boundary="Z"\r\n\r\n--Z\r\n'
            b"Content-Type: message/rfc822\r\n\r\n" + inner + b"--Z--\r\n"
        )
    if shape == "digest":
        return (
            b'Content-Type: multipart/digest; boundary="Z"\r\n\r\n--Z\r\n\r\n'
            + inner
            + b"--Z--\r\n"
        )
    return inner


SWEEP = [framed(wrapped(random.Random(seed)), seed) for seed in range(400)]


def what_a_reader_does(call: Any) -> str:
    try:
        call()
    except MessageLimitError:
        return "limit"
    except Exception as exc:  # noqa: BLE001 - the symptom
        return f"RAISED {type(exc).__name__}"
    return "ok"


def readers_of(raw: bytes) -> dict[str, str]:
    from pyexchangeserver.admin.reparse import delivery_reading
    from pyexchangeserver.delivery import prepare_delivery
    from pyexchangeserver.eas.dataclasses.email import _mime_draft

    return {
        "parse_message": what_a_reader_does(lambda: parse_message(raw)),
        "MessageReading.of": what_a_reader_does(lambda: MessageReading.of(raw)),
        "top_level_tnef": what_a_reader_does(lambda: tnef.top_level_tnef(raw)),
        "check": what_a_reader_does(lambda: HeaderLimits().check(raw)),
        "delivery_reading": what_a_reader_does(lambda: delivery_reading(raw)),
        "prepare_delivery": what_a_reader_does(lambda: prepare_delivery(raw)),
        "_mime_draft": what_a_reader_does(
            lambda: _mime_draft(draft_app(raw), MAILBOX, None, HeaderLimits())
        ),
    }


def test_the_sweep_finds_no_reader_that_raises() -> None:
    """FAILS on 0f20aeb (the grammar reaches HeaderWriteError and UnicodeEncodeError at every
    reader). 400 messages of the faults' grammar -- a VT, FF, FS, GS, RS, NEL, NUL or other control
    character in a field of an embedded message or of a part, short or long enough to be refolded;
    a multipart with no boundary and a raw 8-bit body, with and without a charset -- at seven
    readers; the review's own corpora are swept by the same readers (see the report)."""
    bad = {}
    for seed, raw in enumerate(SWEEP):
        for reader, outcome in readers_of(raw).items():
            if outcome.startswith("RAISED"):
                bad.setdefault(f"{reader}: {outcome}", []).append(seed)
    assert not bad, {key: seeds[:6] for key, seeds in bad.items()}


def test_the_sweep_corpus_reaches_the_faults() -> None:
    """Passes on 0f20aeb. The grammar is no vacuous one: it builds the forwarded messages, the
    multiparts with no boundary and 8-bit text, and the breaks in a field, the shapes the two
    exceptions need (the writer's refusal of a VT, the generator's encode of U+FFFD)."""
    kinds = set()
    for raw in SWEEP:
        message = parse_bytes(raw, DEFAULT_POLICY)
        for part in message.walk():
            if part.get_content_type() == "message/rfc822":
                kinds.add("a forwarded message")
            payload = part._payload
            if (
                isinstance(payload, str)
                and part.get_content_maintype() == "multipart"
                and not payload.isascii()
            ):
                kinds.add("a multipart with no boundary and 8-bit text")
        if any(c in raw.decode("latin-1") for c in ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e")):
            kinds.add("a break in a field")
    assert kinds == {
        "a forwarded message",
        "a multipart with no boundary and 8-bit text",
        "a break in a field",
    }


# --------------------------------------------------------------------------- #
# 4-5. The opaque single-part TNEF has its row; F9
# --------------------------------------------------------------------------- #

OPAQUE_JUNK = b"not a tnef stream at all, only bytes"
OPAQUE_TNEF = (
    head("Opaque").encode()
    + b"Content-Type: application/ms-tnef; name=winmail.dat\r\n"
    + b"Content-Transfer-Encoding: base64\r\n\r\n"
    + binascii.b2a_base64(OPAQUE_JUNK)
)
TEXT_NAMED_WINMAIL = (
    head("Named").encode() + b'Content-Type: text/plain; name="winmail.dat"\r\n\r\nhello\r\n'
)


@pytest.mark.parametrize(
    ("raw", "row"),
    [
        (OPAQUE_TNEF, ("winmail.dat", "application/ms-tnef", len(OPAQUE_JUNK))),
        (TEXT_NAMED_WINMAIL, ("winmail.dat", "text/plain", len(b"hello\r\n"))),
    ],
    ids=["a TNEF that cannot be read", "a text entity named winmail.dat"],
)
def test_an_opaque_single_part_tnef_has_its_row(
    raw: bytes, row: tuple[str, str, int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on 0f20aeb (no row: ``unwrap_note_tnef`` dropped the entity again when it stayed
    opaque, which a multipart's opaque TNEF never was). A message delivered with it has the file
    as an attachment row, and the bytes it came in."""
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        sc.store(env, raw, SpecialFolder.INBOX, BOB)
        assert rows_of(env, BOB)[0][1] == [row]


async def test_every_client_is_served_the_opaque_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on 0f20aeb (the message has no file for any client). EWS GetItem lists it and
    GetAttachment gives its bytes, EAS Sync lists it, the web downloads it; the MIME served is the
    stored message."""
    import served_bytes
    from sending.test_kept_faults import eas_attachment_names, errors_of, served_entries

    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        sc.store(env, OPAQUE_TNEF, SpecialFolder.INBOX, BOB)
        dump = await served_bytes.dump_served(env.factory, env.read_factory)
    entries = served_entries(dump)
    ews = entries["ews"]
    assert [a["Name"] for a in ews["attachments"]] == ["winmail.dat"]
    assert ews["HasAttachments"] == "true"
    assert eas_attachment_names(entries["eas"]) == ["winmail.dat"]
    assert [f["status"] for f in entries["web"]["files"][:1]] == [200]
    assert errors_of(dump) == []


def test_an_unwrapped_tnef_is_unwrapped_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passes on 0f20aeb. A single-part TNEF that decodes keeps its files and no row of its own
    (``BRIEF`` of ``test_kept_faults``)."""
    from sending.test_kept_faults import BRIEF

    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        sc.store(env, BRIEF, SpecialFolder.INBOX, BOB)
        assert rows_of(env, BOB) == [("Notes", [REPORT_ROW])]


def test_top_level_tnef_is_right_for_a_message_the_reading_does_not_raise_for() -> None:
    """FAILS on 0f20aeb (HeaderWriteError: the function parses the whole message now, and the D11
    message raised where the earlier prefilter returned None). It is the default
    ``top_of`` of ``unwrap_note_tnef``: kept, and total."""
    assert tnef.top_level_tnef(HEAD2) is None
    assert tnef.top_level_tnef(OPAQUE_TNEF) is not None


# --------------------------------------------------------------------------- #
# 6. The linear address reader
# --------------------------------------------------------------------------- #

LONG_NAME = "Name " * 100  # 500 characters of a display name
LONG_FROM = f'"{LONG_NAME.strip()}" <alice@example.com>'


def test_a_requested_from_of_more_than_512_characters_is_a_mailbox() -> None:
    """FAILS on 0f20aeb (AttributeError: ``_LinearAddresses`` has no ``groups``; EWS CreateItem
    and SendItem do not catch it: HTTP 500)."""
    from pyexchangeserver.ews.access import _single_mailbox

    assert len(LONG_FROM) > headerguard.LINEAR_READ_CHARS
    assert _single_mailbox(LONG_FROM) == (LONG_NAME.strip(), "alice@example.com")


async def test_ews_createitem_with_a_from_of_more_than_512_characters_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on 0f20aeb (the request answered HTTP 500: an ``AttributeError`` out of
    ``send_identity``). A valid From with a long display name is the caller's own address: the
    message is sent, From as the client wrote it."""
    inner = (
        '<m:CreateItem MessageDisposition="SendOnly"><m:Items><t:Message>'
        '<t:Subject>A long From</t:Subject><t:Body BodyType="Text">x</t:Body>'
        f"<t:ToRecipients><t:Mailbox><t:EmailAddress>{BOB}</t:EmailAddress></t:Mailbox>"
        "</t:ToRecipients><t:From><t:Mailbox>"
        f"<t:Name>{LONG_NAME.strip()}</t:Name><t:EmailAddress>{ALICE}</t:EmailAddress>"
        "</t:Mailbox></t:From></t:Message></m:Items></m:CreateItem>"
    )
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        client = await sc.with_servers(env)
        try:
            assert await sc._ews(client, inner) == "NoError"
        finally:
            await client.close()
        assert [subject for subject, _rows in rows_of(env, BOB)] == ["A long From"]


@pytest.mark.parametrize(
    "requested",
    [
        f'"{LONG_NAME.strip()}" <a@example.com>, b@example.com',
        "g: " + ", ".join(f"u{i}@x.test" for i in range(80)) + ";",
        "A <a@example.com> junk " + "x" * 500,
        "",
    ],
    ids=["two mailboxes", "a group", "a damaged element", "empty"],
)
def test_a_requested_from_that_is_no_one_mailbox_is_refused(requested: str) -> None:
    """FAILS on 0f20aeb (AttributeError) for the first three. The request is refused as one with a
    short From is: not one plain mailbox, and not one the reader had to guess at."""
    from pyexchangeserver.ews.access import SendIdentityError, _single_mailbox

    with pytest.raises(SendIdentityError):
        _single_mailbox(requested)


def stdlib_groups(value: str) -> list[tuple[str | None, list[str]]]:
    from email.headerregistry import HeaderRegistry

    header: Any = HeaderRegistry()("To", value)
    return [(g.display_name, [a.addr_spec for a in g.addresses]) for g in header.groups]


def linear_groups(value: str) -> list[tuple[str | None, list[str]]]:
    header: Any = parse_bytes(b"To: " + value.encode() + b"\r\n\r\n", DEFAULT_POLICY)["To"]
    assert type(header).__name__.endswith("_LinearAddresses")
    return [(g.display_name, [a.addr_spec for a in g.addresses]) for g in header.groups]


LISTS = {
    "mailboxes": ", ".join(f"Person {i} <p{i}@x.test>" for i in range(30)),
    "bare": ", ".join(f"p{i}@x.test" for i in range(60)),
    "a group in the middle": ", ".join(
        [*(f"p{i}@x.test" for i in range(35)), "Team A: a@x.test, b@x.test;", "z@x.test"]
        + [f"q{i}@x.test" for i in range(20)]
    ),
    "an empty group": "undisclosed-recipients:;, " + ", ".join(f"p{i}@x.test" for i in range(50)),
    "a quoted group name": '"Team, A": a@x.test, b@x.test;, '
    + ", ".join(f"p{i}@x.test" for i in range(50)),
    "quoted locals": ", ".join(f'"a b {i}"@x.test' for i in range(40)),
    "comments": ", ".join(f"p{i}@x.test (Person {i})" for i in range(40)),
}


@pytest.mark.parametrize("name", list(LISTS))
def test_the_linear_readers_groups_are_the_stdlibs(name: str) -> None:
    """FAILS on 0f20aeb (no ``groups``). For a well-formed list of more than 512 characters the
    linear reader gives the groups the stdlib's address header gives: a group of its own for each
    mailbox, a named group with its members."""
    value = LISTS[name]
    assert len(value) > headerguard.LINEAR_READ_CHARS
    assert linear_groups(value) == stdlib_groups(value)


def test_the_linear_readers_addresses_are_not_parsed_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAILS on 0f20aeb (``Address(display_name, addr_spec=spec)`` reads the spec with the stdlib's
    parser: 25 to 31 s for a local part of 30,000 dots). No address is built from a spec, and the
    quadratic case is quick."""
    built: list[dict[str, Any]] = []
    real = headerguard.Address

    def spy(*args: Any, **kwargs: Any) -> Any:
        built.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(headerguard, "Address", spy)
    header = headerguard.BoundedHeaderRegistry()("To", LISTS["quoted locals"])
    assert len(header.addresses) == 40 and built and all("addr_spec" not in k for k in built)
    long = headerguard.BoundedHeaderRegistry()("To", "a." * 15_000 + "b@x.test (" + "c" * 600 + ")")
    started = time.monotonic()
    assert len(long.addresses) == 1
    assert time.monotonic() - started < 2.0


# --------------------------------------------------------------------------- #
# 7. The uuencode amplification
# --------------------------------------------------------------------------- #


def test_a_uuencoded_text_of_length_bytes_alone_is_the_text() -> None:
    """FAILS on 0f20aeb (60,000 lines of ``M`` were 2.7 MB of zero bytes; 40 MiB of them, 600 MiB).
    A decode past the bound is refused as any text the decode cannot read: the leaf is the text."""
    text = b"begin 644 f\r\n" + b"M\r\n" * 60_000 + b"`\r\nend\r\n"
    assert headerguard.UU_DECODED_FLOOR_BYTES == 1024 * 1024
    with pytest.raises(ValueError, match="longer than the text"):
        headerguard._uudecode(text)
    assert headerguard._uudecoded(text) == text
    leaf = (
        b"Content-Type: application/octet-stream; name=f.bin\r\n"
        b"Content-Transfer-Encoding: x-uuencode\r\n\r\n" + text
    )
    (attachment,) = parse_message(head("uu").encode() + leaf).attachments
    assert attachment.content == text
    # (a tree that is not lean decodes with the same bound: the entity of every parse is one)
    plain = parse_bytes(leaf, DEFAULT_POLICY)
    assert plain.get_payload(decode=True) == text


def test_a_true_uuencoded_text_is_decoded_to_any_size() -> None:
    """Passes on 0f20aeb. A text an encoder wrote decodes to 45/62 of itself at most, so the
    bound never meets it, below the floor or above."""
    rng = random.Random(5)
    for size in (50, 5_000, 3 * 1024 * 1024):
        data = rng.randbytes(size)
        lines = [binascii.b2a_uu(data[at : at + 45]) for at in range(0, size, 45)]
        text = b"begin 644 f\n" + b"".join(lines) + b"`\nend\n"
        assert headerguard._uudecode(text) == data


def test_the_short_padded_samples_of_the_self_test_stay_on() -> None:
    """Passes on 0f20aeb. The floor is what keeps the self-test's short samples (a line the
    encoder cut, padded by ``a2b_uu`` to its length) equal to the standard library's."""
    assert headerguard.STREAMING_UU is True
    short = b"begin 644 f\nM\nM\nend\n"
    assert headerguard._uudecode(short) == binascii.a2b_uu(b"M\n") * 2


# --------------------------------------------------------------------------- #
# 2-23c. What the web's Send of a stored draft still raised: 13 of the sweep's 335 messages
# --------------------------------------------------------------------------- #

NON_ASCII_TO = {
    "a UTF-8 address": b"To: bob@example.com, Jos\xc3\xa9 <jos\xc3\xa9@example.org>\r\n",
    "an address in Cc": b"Cc: \xc3\xbcn\xc3\xaf@localhost\r\n",
    "a bare UTF-8 address": b"To: \xe6\x97\xa5\xe6\x9c\xac@example.org\r\n",
    "raw 8-bit bytes of Latin-1 in an address": b"To: <\xfcn\xef@example.org>, bob@example.com\r\n",
    "a named address of raw bytes": b"To: Doe, J <\xfcn@example.org>\r\n",
    "a Sender and a Reply-To": (
        b"Sender: S <s\xc3\xa9@example.com>\r\nReply-To: R <r\xc3\xa9@example.com>\r\n"
    ),
    "a From": b"From: F <f\xc3\xa9@example.com>\r\n",
}
BAD_CHARSET_HTML = {
    "an unknown charset": b"text/html; charset=decoy.txt",
    "a charset with a NUL in it": b'text/html; charset="utf-8\x00"',
    "an unknown charset in the part of an alternative": None,
}


def with_to(to: bytes) -> bytes:
    """A message the web's Send takes: the review's shape of it, a header block with no From, Date
    or Message-ID (its stored MIME does not say what its rows say, so the Send writes it again
    from them) and a Bcc, and the address line given."""
    body = b"Subject: Fault 23c\r\nMIME-Version: 1.0\r\nContent-Type: text/plain\r\n\r\nHello\r\n"
    return to + b"Bcc: carol@example.com\r\n" + body


def html_with(content_type: bytes | None) -> bytes:
    if content_type is None:
        return (
            head("Fault 23c").encode() + b"Content-Type: multipart/alternative; boundary=B\r\n\r\n"
            b"--B\r\nContent-Type: text/plain\r\n\r\nHello\r\n"
            b"--B\r\nContent-Type: text/html; charset=bogus\r\n\r\n"
            b"<p>caf\xe9 Hello</p>\r\n--B--\r\n"
        )
    return (
        head("Fault 23c").encode() + b"Content-Type: " + content_type + b"\r\n\r\n<p>Hello</p>\r\n"
    )


@pytest.mark.parametrize("name", list(NON_ASCII_TO))
async def test_the_webs_send_of_a_draft_with_an_address_that_is_not_ascii(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on 2c2364f (``UnicodeEncodeError`` out of ``formataddr`` in
    ``compose.formatted_recipients``: 9 of the sweep's 335 messages). The row of such a recipient
    is written as it is, with its name: a send of a stored draft never ends in an HTTP 500."""
    raw = with_to(NON_ASCII_TO[name])
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        answer = await tried("web Send", env, raw)
    assert not answer.startswith("RAISED"), answer
    assert answer == ACCEPTED["web Send"] or answer.startswith("refused: "), answer


@pytest.mark.parametrize("name", list(BAD_CHARSET_HTML))
async def test_the_webs_send_of_a_draft_with_an_html_part_of_an_unknown_charset(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on 2c2364f (``LookupError`` out of ``html_part.get_content()``: 4 of the sweep's 335
    messages). The part is read as every other reader of the server reads one with a charset no
    codec has (``mime.part_text``), and sent."""
    raw = html_with(BAD_CHARSET_HTML[name])
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        answer = await tried("web Send", env, raw)
    assert answer == ACCEPTED["web Send"], answer


def test_a_part_of_an_unknown_charset_is_read_as_the_bodies_are() -> None:
    """FAILS on 2c2364f (no ``part_text``). A usable charset is read as ``get_content()`` reads it;
    an unusable one (unknown, or with a NUL) as ``parse_message`` reads a body: the declared
    charset, else UTF-8, else Latin-1."""
    from pyexchangeserver.content.mime import part_text

    def part(charset: str, body: bytes) -> Any:
        raw = head("t").encode() + b"Content-Type: text/html; charset=" + charset.encode()
        return parse_bytes(raw + b"\r\n\r\n" + body, DEFAULT_POLICY)

    assert part_text(part("iso-8859-1", b"caf\xe9")) == "caf\xe9"
    assert part_text(part("utf-8", b"caf\xc3\xa9")) == "caf\xe9"
    assert part_text(part("decoy.txt", b"caf\xc3\xa9")) == "caf\xe9"
    assert part_text(part("decoy.txt", b"caf\xe9")) == "caf\xe9"
    assert part_text(part('"utf-8\x00"', b"plain")) == "plain"
    one = part("decoy.txt", b"<p>x</p>")
    assert part_text(one).strip() == "<p>x</p>"


@pytest.mark.parametrize(
    ("name", "address"),
    [
        ("", "bob@example.com"),
        ("Bob", "bob@example.com"),
        ("Doe, John", "jd@example.com"),
        ('Say "hi"', "hi@example.com"),
        ("Jos\xe9", "jose@example.com"),
        ("日本", "jp@example.com"),
    ],
)
def test_format_address_is_formataddr_for_an_ascii_address(name: str, address: str) -> None:
    from email.utils import formataddr

    from pyexchangeserver.content.mime import format_address

    assert format_address(name, address) == formataddr((name, address))


@pytest.mark.parametrize("name", ["", "Bob", "Doe, John", "Jos\xe9"])
def test_format_address_keeps_an_address_that_is_not_ascii(name: str) -> None:
    """FAILS on 2c2364f (no ``format_address``; ``formataddr`` raises). The name is written as
    ``formataddr`` writes it, the address as it is."""
    from email.utils import formataddr

    from pyexchangeserver.content.mime import format_address

    address = "jos\xe9@exämple.org"
    written = format_address(name, address)
    assert written.endswith(f"<{address}>" if name else address)
    if name:
        assert written == formataddr((name, "x@x")).replace("<x@x>", f"<{address}>")


def test_every_writer_of_a_recipient_row_writes_one_that_is_not_ascii() -> None:
    """FAILS on 2c2364f for the five that built the line with ``formataddr``: the composer of a
    stored draft (rows and the originator), the iMIP guest list and organizer, the export, and
    the EWS identity of a send."""
    from pyexchangeserver import compose
    from pyexchangeserver.content import exportmime, imip
    from pyexchangeserver.store import RecipientType

    rows = [
        SimpleNamespace(
            recipient_type=RecipientType.TO, display_name="Jos\xe9", email_address="jos\xe9@x.test"
        ),
        SimpleNamespace(
            recipient_type=RecipientType.TO, display_name="", email_address="\xfcn@x.test"
        ),
    ]
    item: Any = SimpleNamespace(recipients=rows)
    assert compose.formatted_recipients(item, RecipientType.TO).endswith(", \xfcn@x.test")
    assert compose._address(item, RecipientType.TO).endswith("<jos\xe9@x.test>")
    party: Any = SimpleNamespace(name="Jos\xe9", email="jos\xe9@x.test")
    guests = imip._address_list([party])
    assert guests.endswith("<jos\xe9@x.test>")
    assert guests.startswith("=?utf-8?")  # (the name is not dropped)
    exported = exportmime.wrap_message(
        sender=("Jos\xe9", "jos\xe9@x.test"),
        recipients=[("Ann", "\xfcn@x.test")],
        subject="s",
        when=datetime(2026, 1, 1),
        message_id="<m@x>",
        text="t",
    )
    assert b"To: Ann <" in exported and exported.count(b"@x.test>") == 2


# --------------------------------------------------------------------------- #
# 2-23c. The refold's fault is a UnicodeError, nothing else is absorbed
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ["fold", "fold_binary"])
@pytest.mark.parametrize(
    "error", [HeaderLimitError("field", 9, 8), MemoryError(), RuntimeError("x")]
)
def test_the_refold_absorbs_a_unicode_error_and_nothing_else(
    name: str, error: BaseException, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on 2c2364f for all three (``except Exception`` swallowed them, and wrote the field
    as received). A limit error or a memory error leaves the policy; the fault the fallback is
    for, a ``UnicodeEncodeError`` out of the encoder, is written as received."""
    from email.policy import EmailPolicy

    def refuses(self: Any, *args: Any) -> Any:
        raise error

    monkeypatch.setattr(EmailPolicy, name, refuses)
    with pytest.raises(type(error)):
        getattr(DEFAULT_POLICY, name)("Subject", "a b")

    def cannot_encode(self: Any, *args: Any) -> Any:
        raise UnicodeEncodeError("ascii", "\xe9", 0, 1, "ordinal not in range")

    monkeypatch.setattr(EmailPolicy, name, cannot_encode)
    written = getattr(DEFAULT_POLICY, name)("Subject", "a \xe9")
    assert written in ("Subject: a \xe9\n", b"Subject: a \xc3\xa9\n")


# --------------------------------------------------------------------------- #
# 2-23c. The linear reader refuses a spec with no domain, as it did before 2-23b
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("spec", ["postmaster", "a@", "", "x.y"])
def test_the_linear_reader_refuses_a_spec_with_no_at_or_no_domain(spec: str) -> None:
    """FAILS on 2c2364f (``Address("", "postmaster", "")`` was built). The code before 2-23b read
    the spec with the stdlib's parser, which refuses these (``InvalidHeaderDefect``,
    ``IndexError``)."""
    assert headerguard._LinearAddresses._address("", spec) is None
    assert headerguard._LinearAddresses._address("N", "p@x.test") is not None
    value = ", ".join(f"p{i}@x.test" for i in range(60)) + (f", {spec}" if spec else "")
    header: Any = parse_bytes(b"To: " + value.encode() + b"\r\n\r\n", DEFAULT_POLICY)["To"]
    assert type(header).__name__.endswith("_LinearAddresses")
    assert [a.addr_spec for a in header.addresses] == [f"p{i}@x.test" for i in range(60)]


# --------------------------------------------------------------------------- #
# 2-23d. The linear reader's `clean` is the stdlib's: the answer does not depend on the length
# --------------------------------------------------------------------------- #


def single_mailbox_read(requested: str, linear_from: int) -> Any:
    """What ``_single_mailbox`` makes of ``requested`` when a value of more than ``linear_from``
    characters is read by the linear reader: ``("ok", name, addr_spec)`` or ``"refuse"``."""
    from pyexchangeserver.ews.access import SendIdentityError, _single_mailbox

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(headerguard, "LINEAR_READ_CHARS", linear_from)
        try:
            name, spec = _single_mailbox(requested)
        except SendIdentityError:
            return "refuse"
    return ("ok", name, spec)


#: Each is a mailbox the stdlib's reading refuses (``end of header inside comment``) because of a
#: comment that never closes: the linear reader drops it to the end of the value, and nothing of the
#: elements it makes says so.
UNCLOSED_COMMENT_FROMS = [
    "a@b.com (c",
    "Al <a@b.com> (c (d)",
    "a@b.com (c\\)",
    "a@b.com (c (d (e) f)",
]


@pytest.mark.parametrize("pad", [0, 5, 520, 5000], ids=lambda n: f"{n} blanks after")
@pytest.mark.parametrize("requested", UNCLOSED_COMMENT_FROMS)
def test_an_unterminated_comment_is_refused_whatever_the_length(requested: str, pad: int) -> None:
    """FAILS on aeb6a77 (read by the linear reader: forced here, and by ``_single_mailbox`` itself
    once a pad takes the value over 512 characters: ``a@b.com (c`` + 520 blanks was
    ``('', 'a@b.com')``, while the same value under 512 characters was refused). The linear
    reader's ``clean`` did not know that the stdlib records an unclosed comment as a defect. The
    answer is the same at every length."""
    from pyexchangeserver.ews.access import SendIdentityError, _single_mailbox

    value = requested + " " * pad
    with pytest.raises(SendIdentityError):
        _single_mailbox(value)
    assert single_mailbox_read(value, 0) == "refuse"
    assert single_mailbox_read(value, 10**9) == "refuse"


@pytest.mark.parametrize("pad", [0, 520])
def test_a_closed_comment_stays_a_mailbox_at_any_length(pad: int) -> None:
    """Passes before and after (the control of the test above): closed comments, nested, with an
    escape."""
    for requested, name in [
        ("a@b.com (c)", ""),
        ("a@b.com (c (d) \\) e)", ""),
        ("Al (c) <a@b.com>", "Al"),
        ("Al <a@b.com> (c) (d (e))", "Al"),
    ]:
        assert single_mailbox_read(requested + " " * pad, 512) == ("ok", name, "a@b.com")


def test_the_linear_reader_calls_a_list_with_an_unclosed_comment_unclean() -> None:
    """FAILS on aeb6a77 (``clean`` was True for all of them): the list of the reading, which an
    identity rests on (``address_header_is_clean``), is not clean with a comment left open."""
    for requested in UNCLOSED_COMMENT_FROMS:
        assert headerguard.read_addresses(requested)[1] is False, requested
    assert headerguard.read_addresses("Al (c) <a@b.com>")[1] is True


#: Pieces of a From, chosen to meet the shapes the stdlib's reading treats specially: comments (also
#: nested, escaped, unclosed), quoted strings, encoded words, groups, angle brackets, a route, an
#: 8-bit name, a period in a name, a domain literal. ``alice@example.com`` is in the list.
FROM_PIECES = [
    "alice", "a", "b.c", "@", "example.com", ".", "<", ">", "(", ")", "(c", "c)", '"',
    '"q, r"', "\\", ",", ";", ":", " ", " ", " ", "[", "]", "1.2.3.4", "=?utf-8?q?x?=",
    "=?utf-8?b?w6k=?=", "\xe9", "G:", "Name", "(a (b) c)", "\t", "x@y.z", "<a@b.c>", "Al Ice",
    "alice@example.com", "Alice <alice@example.com>", "(c", "(d (e)", "\\)", "a@b.c,",
    "<a@b.c>,", "a@[1.2.3.4]", "Name <a@b.c>", "(c) a@b.c", "a@b.c (c)", "J. Smith <j@x.test>",
]  # fmt: skip


def generated_froms(count: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    return [
        "".join(rng.choice(FROM_PIECES) for _ in range(rng.randint(1, 9))) for _ in range(count)
    ]


#: The only defects of the stdlib's reading for which the linear reader may take a mailbox the
#: stdlib refuses: both are about the DISPLAY NAME (the stdlib's own reading of the addr-spec is the
#: same), neither is a way to name another address.
NAME_ONLY_DEFECTS = {
    "Non-ASCII characters found in header token",  # a name in UTF-8 (see below)
    "period in 'phrase'",  # an unquoted period in a name: ``J. Smith <j@x.test>``
    # an encoded word in a quoted name, or run into the next token (``=?..?=<j@x.test>``): the
    # name is the same decoded; pinned clean by test_header_guard_fidelity
    "encoded word inside quoted string",
    "missing trailing whitespace after encoded-word",
    # a name that starts with a period (``..x <j@x.test>``): a defect of the phrase (the name),
    # which the stdlib of 3.12.16 reports for such a name
    "phrase does not start with word",
}


def test_the_short_and_the_linear_reading_of_a_from_agree() -> None:
    """FAILS on aeb6a77: of 4,000 generated Froms the linear reader accepted some the short path
    (the stdlib's own reading) refuses for a defect that is no name's (an unclosed comment).

    The differential: ``_single_mailbox`` with every value read by the stdlib (``LINEAR_READ_CHARS``
    out of reach) against the same with every value read by the linear reader (0), over the same
    Froms. What STILL differs, and why (the identity is the addr-spec, which is the same either
    way; the wire From is re-rendered from the parts):

    * the linear reader accepts a NAME the stdlib flags: a character that is not ASCII
      (``Jos\\xe9 <j@x.test>``: ``Non-ASCII characters found in header token``, a defect of the
      bytes ``_single_mailbox`` hands the parser -- the short path refuses a UTF-8 name, a fault
      of its own that this item leaves), a period in an unquoted name (``J. Smith``: an
      obsolete-syntax defect), an encoded word in a quoted name or run into the next token.
      ``test_header_guard_fidelity`` pins the last as clean; the others are the reader's design:
      ``clean`` is about who the address is, not how the name was written;
    * the linear reader refuses a few Froms the stdlib reads as one mailbox without a defect -- a
      trailing comma, a domain literal, a name run into a quoted string -- because it vouches for
      a list only when it is plainly ``addr-spec`` or ``[phrase] <addr-spec>``: stricter, never
      more permissive (the next test pins five);
    * when both accept, the mailbox is the same (but for an encoded word in a DOMAIN, which no
      address anyone owns has).
    """
    both = linear_only = short_only = 0
    for requested in generated_froms(4000, seed=23):
        linear = single_mailbox_read(requested, 0)
        short = single_mailbox_read(requested, 10**9)
        if linear == short:
            both += linear != "refuse"
        elif linear != "refuse" and short == "refuse":
            linear_only += 1
            header: Any = parse_bytes(
                b"From: " + requested.encode("utf-8", "replace") + b"\r\n\r\n",
                headerguard.SMTP_POLICY,
            )["From"]
            defects = {str(d) for d in header.defects}
            assert defects and defects <= NAME_ONLY_DEFECTS, (requested, defects)
        elif linear == "refuse":
            short_only += 1
        else:
            assert linear[2] == short[2] or "=?" in linear[2], (requested, linear, short)
    assert both > 80 and linear_only > 0 and short_only > 0, (both, linear_only, short_only)


@pytest.mark.parametrize(
    "requested",
    ["a@b.com,", "<a@b.com>,", 'Al Ice"q, r"<a@b.com>', "a @1.2.3.4", "a@[1.2.3.4]"],
)
def test_the_linear_reader_is_stricter_than_the_stdlib_for_these(requested: str) -> None:
    """The documented remainder of the differential above: read by the stdlib these are one
    mailbox, read by the linear reader (a value over 512 characters) they are refused. Pinned so
    that a change in either direction is a decision."""
    assert single_mailbox_read(requested, 10**9)[0] == "ok"
    assert single_mailbox_read(requested, 0) == "refuse"


# --------------------------------------------------------------------------- #
# 2-23d. The guards of the written field, each pinned by what only it does
# --------------------------------------------------------------------------- #

#: What ``str.splitlines`` takes for a line end and a field may hold: VT, FF, FS, GS, RS, NEL, LS,
#: PS.
SPLITLINES_ONLY = ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]


@pytest.mark.parametrize("char", SPLITLINES_ONLY, ids=lambda c: f"U+{ord(c):04X}")
def test_each_character_only_splitlines_cuts_at_is_written_as_one_space(char: str) -> None:
    """Passes before this item, and now fails without any one of the eight in
    ``_SPLITLINES_ONLY``: the line-end alternative of ``_STRAY_BREAK`` would write the cut as a
    space too, but not as the ONE space of a run (``a`` + 2 breaks + ``b`` was ``a  b``), nor for a
    break at the end of the field (``a`` + break was the bare ``a``). The review's mutant f02 (NEL
    out of the set) was caught by no test."""
    for policy in (DEFAULT_POLICY, headerguard.SMTP_POLICY):
        eol = policy.linesep
        assert policy.fold("Subject", f"a{char}{char}b") == f"Subject: a b{eol}"
        assert policy.fold("Subject", f"a{char}") == f"Subject: a {eol}"
        assert policy.fold("Subject", f"{char}a") == f"Subject:  a{eol}"
        assert policy.fold_binary("Subject", f"a{char}{char}b") == f"Subject: a b{eol}".encode()
        assert policy.fold_binary("Subject", f"a{char}") == f"Subject: a {eol}".encode()


def utf16_method(line_break: str) -> bytes:
    """A message whose Content-Type holds a ``method`` parameter that RFC 2231 (UTF-16) decodes to
    ``win<line_break>mail.dat``: the field the written parameter header would hold a break in."""
    encoded = "%FF%FE" + "".join(f"%{ord(c):02X}%00" for c in "win" + line_break + "mail.dat")
    return (
        b"Content-Type: multipart/alternative;\r\n method*=utf-16''"
        + encoded.encode()
        + b"\r\n\r\nx\r\n"
    )


@pytest.mark.parametrize("line_break", ["\r\n", "\n", "\r"], ids=["CR LF", "LF", "CR"])
@pytest.mark.parametrize("policy", [DEFAULT_POLICY, headerguard.SMTP_POLICY], ids=["LF", "CRLF"])
@pytest.mark.parametrize("writer", ["as_bytes", "as_string"])
def test_a_line_break_a_parameter_decoded_to_is_written_as_one_space(
    line_break: str, policy: Any, writer: str
) -> None:
    """Passes before this item; fails without the matching alternative of ``_STRAY_BREAK`` (the
    review's mutants f03: the bare LF, f04: the CR LF; the CR alone is the third). The field is a
    header class's own fold, which writes the decoded break inside the quoted string with no white
    space after it: each of the three is one space, and the written field holds no break but its
    end -- in particular no bare CR (``\\r `` passes the generator's check and is a line end to a
    reader that cuts at a lone CR). Both writers, the bytes' and the text's, are the two regexes."""
    written = getattr(parse_bytes(utf16_method(line_break), policy), writer)()
    text = written.decode() if isinstance(written, bytes) else written
    assert text.split(policy.linesep * 2)[0] == (
        'Content-Type: multipart/alternative; method="win mail.dat"'
    )


def test_a_field_the_refold_cannot_encode_is_written_one_line_per_line_it_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Passes before this item; fails without the ``splitlines`` of ``_as_received`` (the review's
    mutant f10): a field written as it was received is the lines it holds joined with the line end,
    so a break at its end is not a space, as the stored text of every other field written."""
    from email.policy import EmailPolicy

    def cannot_encode(self: Any, *args: Any) -> Any:
        raise UnicodeEncodeError("ascii", "\xe9", 0, 1, "ordinal not in range")

    monkeypatch.setattr(EmailPolicy, "fold", cannot_encode)
    monkeypatch.setattr(EmailPolicy, "fold_binary", cannot_encode)
    for stored, written in [
        ("a \xe9 b", "Subject: a \xe9 b\n"),
        ("a\r\n", "Subject: a\n"),
        ("a\n", "Subject: a\n"),
        ("a\r\nb\r\n", "Subject: a b\n"),
    ]:
        assert DEFAULT_POLICY.fold("Subject", stored) == written
        assert DEFAULT_POLICY.fold_binary("Subject", stored) == written.encode()


# --------------------------------------------------------------------------- #
# 2-23e. Three guards of the parse layer, each pinned by what only it does
# --------------------------------------------------------------------------- #

#: A list the whole reading and the element by element reading do not agree on: read as a whole it
#: has two pairs; element by element (``[<a@b.c>`` alone, ``G: a@b.c, `` alone) it has none.
DISAGREEING = "[<a@b.c>, G: a@b.c, "


def test_a_list_the_whole_and_the_element_reading_disagree_on_has_no_groups() -> None:
    """Passes before this item; fails without the sum of ``_whole_shape`` (the review's mutant a04,
    ``if False:``). The shape of the list says how many of the pairs are each group's: counts that
    do not add up to the pairs are not the list's, and a pair is a mailbox of its own then, as the
    element by element reading says of it too. (Without the check the shape was the element
    by element one, ``[(None, 0), ("G", 0)]``: two pairs, and none in the shape.)"""
    pairs, clean, shape = headerguard._read_addresses(DISAGREEING)
    assert [address for _, address in pairs] == ["a@b.c", "a@b.c"]
    assert clean is False
    assert shape == [(None, 1), (None, 1)]
    assert sum(count for _, count in shape) == len(pairs)
    # ... and a list they do agree on keeps its group
    assert headerguard._read_addresses("a@b.c, G: d@e.f;")[2] == [(None, 1), ("G", 1)]


@pytest.mark.parametrize("value", ["G: x@y.test;, a@b.test", "a@b.test, G: x@y.test;"])
def test_a_group_the_legacy_parser_raises_on_is_a_mailbox_per_pair(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passes before this item; fails without the ``return`` of the ``except`` in ``_whole_shape``
    (the review's mutant a06, ``pass``: ``count`` is the one of the element before, or unbound for
    the first). An element that the legacy parser raises on, read alone after the list was read
    whole (a parser that runs out of stack at the one more frame the element is read from), is no
    reason to raise: the groups are lost, and every pair is a mailbox. The parser is made to raise
    for the group alone, as it is meant not to."""
    real = headerguard.getaddresses

    def raises_for_the_group(values: Any, *args: Any, **kwargs: Any) -> Any:
        if [v.strip() for v in values] == ["G: x@y.test;"]:
            raise RecursionError("maximum recursion depth exceeded")
        return real(values, *args, **kwargs)

    monkeypatch.setattr(headerguard, "getaddresses", raises_for_the_group)
    pairs, _clean, shape = headerguard._read_addresses(value)
    assert len(pairs) == 2
    assert shape == [(None, 1), (None, 1)]


def test_the_text_of_a_multipart_with_no_boundary_is_written_from_its_tokens() -> None:
    """Passes before this item; fails without the ``_text_pending`` branch of
    ``_MultipartAsWritten._handle_multipart`` (the review's mutant m03, made False). A lean tree
    of a message of 64 KiB or more keeps the text of a multipart with no boundary as tokens that
    stand for runs of its lines; the generator that writes that tree (at any depth: the message a
    forward holds is one) gives the text the tokens stand for, and not the tokens. The bytes are
    those of the same message parsed as every other door parses it."""
    from pyexchangeserver.content.headerguard import DecodedMessage

    text = b"".join(b"line %05d of the text that no boundary splits\r\n" % i for i in range(1800))
    inner = b"Content-Type: multipart/mixed\r\n\r\n" + text
    for raw in [
        b"From: a@b.test\r\n" + inner,
        b"From: a@b.test\r\nContent-Type: message/rfc822\r\n\r\n" + inner,
    ]:
        assert len(raw) >= headerguard._RUNS_MIN_BYTES
        lean: Any = parse_bytes(raw, DEFAULT_POLICY, factory=DecodedMessage)
        bare = [part for part in lean.walk() if part.get_content_type() == "multipart/mixed"]
        assert [part._text_pending for part in bare] == [True], "the text is tokens"
        written = lean.as_bytes()
        assert b"\x00pyx-" not in written
        assert written == parse_bytes(raw, DEFAULT_POLICY).as_bytes()
        assert written.endswith(text)
