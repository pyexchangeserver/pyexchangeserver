"""The three faults kept as c7ece7f had them.

Three known faults were kept for parity with the code before. Each now has its root-cause
fix, and this module pins each one at every door (SMTP 25, authenticated or not, SMTP 587 and 465,
EAS SendMail, EWS CreateItem and the web's Send) and at every reader of a stored message the fault
reaches (the protocol handlers' reads of a stored message, reparse-mail, the DMARC collector, the
relay, the expansion of a winmail.dat), with the behaviour before and after, and with corpora and
fuzzes that show the fix changes nothing else. A docstring says whether the test fails on
ac88408 (the code before these fixes): ``FAILS on ac88408`` names a test
that pins the fix, ``Passes on ac88408`` one that pins what the fix leaves as it was.

1. **A TNEF entity dropped and not unwrapped (D1b).** ``parse_message`` takes the one attachment of
   a message that is one TNEF entity out of ``attachments`` (the entity is the message), and
   delivery stands the entity in for it (``top_level_tnef``, ``MessageReading.top_tnef``). The drop
   read the tree of the defanged header words; the stand-in read the bytes as received, behind a
   look at their first 64 KiB for a literal ``tnef`` or ``winmail.dat``, and no ``text/*`` entity
   was one: a name written as an encoded word, as RFC 2231 sections, or with a control character
   the defang loses, a ``text/plain`` named winmail.dat, were neither kept nor unwrapped. Now there
   is one predicate (``mime.is_tnef_entity``) asked of one reading (the tree ``parse_message`` is
   made from), by the drop, by the stand-in, by the unwrapping of the rows and by the expansion of
   the stored bytes.

2. **A bare TypeError or ValueError out of ``HeaderLimits.check`` (D6).** The check reads a
   multipart's ``Content-Type`` with compat32, whose legacy parameter reader is no total function
   of a header (``x*=`` with ``x*0=``: ``decode_params`` sorts ``None`` against a number;
   ``boundary*=`` with a NUL in its charset name: ``collapse_rfc2231_value``). The door accepts such
   a message as the readers read it; the four other callers answered a 500. Now ``check`` takes an
   exception of compat32 for what it is, no answer, and the readers' count decides.

3. **A bare ValueError out of the bounded registry (D10).** A NUL in an RFC 2231 charset name makes
   ``codecs.lookup`` raise ValueError, which ``_assemble`` (the registry's reader of a parameter)
   did not catch: a 500 at inbound SMTP, an unhandled exception on EAS, EWS and the web. Decided
   from the root cause: the reading is made total (choice (a) of the brief), the doors do not
   refuse. The exception is the reading's, not the message's; the project's rule since audit
   proto P2 is that a parameter the standard library cannot decode never refuses the message; and
   a refusal at four doors with four vocabularies would be a second predicate over a second
   reading (what is "a NUL in a charset name" in every header, every section and every quoting?)
   that leaves every reader of a message stored before it (the protocol handlers' reads, the DMARC
   collector, reparse, the relay) as non-total as it was. One rule in one place instead:
   ``headerguard.UNUSABLE_CHARSET``, a charset name that cannot be used is one that is not known.
   The same rule, one parameter over, covers the ``charset`` a text part declares.

Names the item adds are used where they are needed (never at import), so that each test fails by
itself on the code before it.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import collections
import dataclasses
import random
import re
from collections.abc import Callable
from email import message_from_bytes
from email import policy as stdlib_policy
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

import one_reading_scenarios as sc
import tnef_builder as tb
from legacy_store_support import to_legacy
from pyexchangeserver.content import tnef, tnefmime
from pyexchangeserver.content.headerguard import (
    DEFAULT_LIMITS,
    DEFAULT_POLICY,
    DecodedMessage,
    HeaderLimits,
    MessageLimitError,
    check_mime_structure,
    parse_bytes,
    parse_checked,
)
from pyexchangeserver.content.mime import (
    TNEF_CONTENT_TYPES,
    ParsedAttachment,
    ParsedMessage,
    defang_headers,
    parse_message,
)
from pyexchangeserver.delivery import prepare_delivery
from pyexchangeserver.store import Folder, Item, SpecialFolder, session_scope

NUL = "\x00"
CRLF = b"\r\n"
ALICE, BOB, CAROL = sc.ALICE, sc.BOB, sc.CAROL


# --------------------------------------------------------------------------- #
# What the doors are, and what each answers
# --------------------------------------------------------------------------- #

#: A door is a way a message comes in. The three SMTP ones are the two handlers of the server
#: (port 25: ``InboundHandler``, which also takes an authenticated session's mail; ports 587 and
#: 465: ``MsaHandler``, the 465 role only adds TLS from the first byte), EAS SendMail, EWS
#: CreateItem and the web's Send of a stored draft.
DOORS = (
    "SMTP 25 inbound",
    "SMTP 25 authenticated",
    "SMTP 587/465",
    "EAS SendMail",
    "EWS CreateItem",
    "web Send",
)


def b64lines(data: bytes, width: int = 76) -> bytes:
    text = base64.b64encode(data)
    return CRLF.join(text[at : at + width] for at in range(0, len(text), width)) + CRLF


HEAD = (
    "From: Alice <alice@example.com>\r\nTo: bob@example.com\r\nSubject: {subject}\r\n"
    "Message-ID: <k23-{n}@example.com>\r\nDate: Wed, 14 Oct 2026 10:00:00 +0000\r\n"
    "MIME-Version: 1.0\r\n"
)


def head(subject: str = "Notes", n: int = 1) -> str:
    return HEAD.format(subject=subject, n=n)


async def web_send_stored(env: sc.Env, raw: bytes) -> dict[str, Any]:
    """The web's Send of a draft that holds ``raw`` (a draft made over EAS or EWS as ready-made MIME
    and sent from the web): the steps of the route after its save, as ``sc.web_send`` runs them. A
    draft whose stored MIME still says what its rows say is relayed exactly as it is stored."""
    from pyexchangeserver.smtp.submission import LargeMessageSlot
    from pyexchangeserver.web.apps.mail import drafts
    from pyexchangeserver.web.apps.mail.drafts import DraftData, Person

    draft = sc.store(env, raw, SpecialFolder.DRAFTS)
    with session_scope(env.factory) as session:
        mailbox = sc.mailbox_of(session, ALICE)
        mailbox_id, user_id = mailbox.id, mailbox.owner_user_id
    data = DraftData(
        compose_id="0123456789abcdef0123456789abcdef",
        sender="",
        to=(Person("", BOB),),
        cc=(),
        bcc=(),
        subject="s",
        body=drafts.clean_body("<p>s</p>"),
    )

    def send() -> str:
        with session_scope(env.read_factory) as session:
            facts = drafts.read_send(session, mailbox_id, user_id, data, draft.mid, snapshot=False)
        slot = LargeMessageSlot()
        try:
            facts = drafts.load_send(
                env.factory, env.read_factory, mailbox_id, facts, slot, *sc.limits_argument()
            )
            if facts.outcome is not None:
                return facts.outcome.status
            prepared = drafts.prepare_web_send(facts, DEFAULT_LIMITS)
            if prepared.refusal is not None:
                return f"refused: {prepared.refusal}"
            with session_scope(env.factory) as session:
                outcome = drafts.commit_web_send(
                    session, mailbox_id, user_id, data, prepared, slot=slot
                )
            return outcome.status
        finally:
            slot.release()

    return {"answer": await asyncio.to_thread(send)}


async def through(door: str, env: sc.Env, raw: bytes) -> dict[str, Any]:
    """``raw`` sent in at ``door``: what the door answers, as ``{"answer": ...}``. A door that
    raises (the symptom of the faults) raises out of here."""
    if door == "SMTP 25 inbound":
        return await sc.inbound(env, raw)
    if door == "SMTP 25 authenticated":
        return await sc.smtp_submission(env, raw, port="25")
    if door == "SMTP 587/465":
        return await sc.smtp_submission(env, raw, port="587")
    if door == "EAS SendMail":
        return await sc.eas_sendmail(env, raw)
    if door == "EWS CreateItem":
        return await sc.ews_createitem(env, raw)
    assert door == "web Send"
    return await web_send_stored(env, raw)


async def tried(door: str, env: sc.Env, raw: bytes) -> str:
    """What a door answers, or the exception it let out, as one line: ``accepted`` is its answer
    for a message it took in (a 250, Status 1, NoError, ``sent``), ``refused: <words>`` one it
    declined with its own words, ``RAISED <type>`` a door that failed."""
    try:
        answer = (await through(door, env, raw))["answer"]
    except AssertionError as failure:  # (the EWS client asserts an HTTP 200)
        return f"RAISED AssertionError {str(failure)[:40]}"
    except Exception as failure:  # noqa: BLE001 - the symptom of the faults
        return f"RAISED {type(failure).__name__}"
    finally:
        if env.client is not None:
            await env.client.close()
    return str(answer)


#: What each door answers for a message it takes in (the last SMTP reply of the inbound handler is
#: the end of DATA; the first ones answered the recipients).
ACCEPTED = {
    "SMTP 25 inbound": "['250 OK', '250 Message accepted for delivery']",
    "SMTP 25 authenticated": "250 Message accepted for delivery",
    "SMTP 587/465": "250 Message accepted for delivery",
    "EAS SendMail": "ok",
    "EWS CreateItem": "NoError",
    "web Send": "sent",
}


def rows_of(
    env: sc.Env, address: str = BOB, role: SpecialFolder = SpecialFolder.INBOX
) -> list[tuple[str, list[tuple[str, str, int]]]]:
    """The items of ``address``'s folder ``role``: (subject, [(name, content type, size) of each
    attachment row, in order]), oldest first."""
    out = []
    with session_scope(env.factory) as session:
        mailbox = sc.mailbox_of(session, address)
        folder = session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.special_role == role.value)
        )
        assert folder is not None
        for item in session.scalars(
            select(Item).where(Item.folder_id == folder.id).order_by(Item.id)
        ):
            rows = sorted(item.attachments, key=lambda a: a.attach_number)
            out.append((item.subject, [(a.name, a.content_type, a.size) for a in rows]))
    return out


# =========================================================================== #
# 1. A TNEF entity is never dropped without being unwrapped
# =========================================================================== #

REPORT = b"%PDF-1.7 the report inside the winmail.dat"
#: A TNEF that is unwrapped whole (a file and a body), and one whose embedded message is not
#: extracted, so that the original part is kept beside its file.
STREAM = tb.tnef(tb.file_attachment("report.pdf", REPORT), legacy_body=b"the TNEF's own body\x00")
KEPT = tb.tnef(
    tb.file_attachment("report.pdf", REPORT),
    tb.raw_attachment(
        tb.prop_long(tb.PR_ATTACH_METHOD, 5), tb.prop_object(tb.PR_ATTACH_DATA, b"nested")
    ),
)
REPORT_ROW = ("report.pdf", "application/pdf", len(REPORT))
OCTET = "application/octet-stream"


def one_entity(
    content_type: str = OCTET,
    *,
    disposition: str | None = None,
    stream: bytes = STREAM,
    subject: str = "Notes",
    n: int = 1,
) -> bytes:
    """A message that is nothing but one entity: base64, CRLF, ``stream`` as its body. (The
    Subject holds no ``tnef`` and no ``winmail.dat``: the prefilter of the code before the item
    looked for them in the first 64 KiB, and a Subject that has one hides the fault.)"""
    fields = f"Content-Type: {content_type}\r\nContent-Transfer-Encoding: base64\r\n"
    if disposition is not None:
        fields += f"Content-Disposition: {disposition}\r\n"
    return (head(subject, n) + fields).encode() + CRLF + b64lines(stream)


def inside_a_multipart(
    content_type: str = OCTET,
    *,
    disposition: str | None = None,
    stream: bytes = STREAM,
    n: int = 1,
) -> bytes:
    """The same entity as the second part of a multipart/mixed, after a text part."""
    fields = f"Content-Type: {content_type}\r\nContent-Transfer-Encoding: base64\r\n"
    if disposition is not None:
        fields += f"Content-Disposition: {disposition}\r\n"
    return (
        (head("Notes", n) + 'Content-Type: multipart/mixed; boundary="KK"\r\n\r\n').encode()
        + b"--KK\r\nContent-Type: text/plain\r\n\r\nWords of the sender.\r\n"
        + b"--KK\r\n"
        + fields.encode()
        + CRLF
        + b64lines(stream)
        + b"--KK--\r\n"
    )


#: The brief's example: a single-part TNEF whose name only the defang makes ``winmail.dat``.
BRIEF = one_entity(OCTET + '; name="=?utf-8?q?win=01mail.dat?="')


# -- the spellings of a name -----------------------------------------------------------------------

#: How a file name is written, for the parameter ``attr`` (``name`` of the Content-Type or
#: ``filename`` of the Content-Disposition): the whole text of the parameter or parameters. The
#: ones that read ``winmail.dat`` come first (the encoded words, the RFC 2231 forms, every
#: control character the defang loses), then the decoys that must stay what they are.
SPELLINGS: dict[str, Callable[[str], str]] = {
    "plain, quoted": lambda a: f'{a}="winmail.dat"',
    "plain, unquoted": lambda a: f"{a}=winmail.dat",
    "upper case": lambda a: f'{a}="WINMAIL.DAT"',
    "mixed case": lambda a: f'{a}="WinMail.Dat"',
    "a q word": lambda a: f'{a}="=?utf-8?q?winmail.dat?="',
    "a b word": lambda a: f'{a}="=?utf-8?b?d2lubWFpbC5kYXQ=?="',
    "a q word, the dot escaped": lambda a: f'{a}="=?utf-8?q?winmail=2Edat?="',
    "a q word, a letter escaped": lambda a: f'{a}="=?utf-8?q?=77inmail.dat?="',
    "a latin-1 word": lambda a: f'{a}="=?iso-8859-1?q?winmail.dat?="',
    "two words": lambda a: f'{a}="=?utf-8?q?win?= =?utf-8?q?mail.dat?="',
    "RFC 2231": lambda a: f"{a}*=utf-8''winmail.dat",
    "RFC 2231, a letter escaped": lambda a: f"{a}*=us-ascii''win%6Dail.dat",
    "RFC 2231 in two sections": lambda a: f'{a}*0="win"; {a}*1="mail.dat"',
    "RFC 2231 in two escaped sections": lambda a: f"{a}*0*=utf-8''win; {a}*1*=%6Dail.dat",
    "RFC 2231, an unknown charset": lambda a: f"{a}*=bogus''winmail.dat",
    "RFC 2231, a charset with a NUL": lambda a: f"{a}*=us-ascii{NUL}''winmail.dat",
    **{
        f"a word with {name} in it": lambda a, c=code: f'{a}="=?utf-8?q?win={c}mail.dat?="'
        for name, code in (
            ("SOH", "01"),
            ("STX", "02"),
            ("BS", "08"),
            ("SO", "0E"),
            ("ESC", "1B"),
            ("RS-adjacent US", "1F"),
        )
    },
    "a word that begins with a control character": lambda a: f'{a}="=?utf-8?q?=01winmail.dat?="',
    "a word that ends with a control character": lambda a: f'{a}="=?utf-8?q?winmail.dat=08?="',
    "two words, a control character between": (
        lambda a: f'{a}="=?utf-8?q?win=01?= =?utf-8?q?mail.dat?="'
    ),
    "a line break after the name (stripped)": lambda a: f'{a}="=?utf-8?q?winmail.dat=0A?="',
    # decoys: not a winmail.dat in any reading
    "a line break inside the name": lambda a: f'{a}="=?utf-8?q?win=0Amail.dat?="',
    "a NUL inside the name": lambda a: f'{a}="=?utf-8?q?win=00mail.dat?="',
    "a DEL inside the name": lambda a: f'{a}="=?utf-8?q?win=7Fmail.dat?="',
    "winmail.dat.txt": lambda a: f'{a}="winmail.dat.txt"',
    "xwinmail.dat": lambda a: f'{a}="xwinmail.dat"',
    "a space inside": lambda a: f'{a}="win mail.dat"',
    "another name": lambda a: f'{a}="report.pdf"',
}

#: The content types an entity named so may have. The first group says nothing about TNEF (the name
#: decides); the second is a TNEF by type, whatever the name.
NAME_ONLY_TYPES = (
    OCTET,
    "text/plain",
    "text/html; charset=utf-8",
    "image/png",
    "application/x-tnef",
    "APPLICATION/PDF",
)
TNEF_TYPES = (
    "application/ms-tnef",
    "application/vnd.ms-tnef",
    "APPLICATION/MS-TNEF",
    "application/ms-tnef; charset=binary",
)


def entity_with_name(
    content_type: str, spelling: str, where: str, *, stream: bytes = STREAM, n: int = 1
) -> bytes:
    """A one-entity message whose name is spelled ``spelling``, in the Content-Type (``name``) or in
    the Content-Disposition (``filename``)."""
    if where == "type":
        return one_entity(f"{content_type}; {SPELLINGS[spelling]('name')}", stream=stream, n=n)
    return one_entity(
        content_type,
        disposition=f"attachment; {SPELLINGS[spelling]('filename')}",
        stream=stream,
        n=n,
    )


def ground_truth_is_tnef(raw: bytes) -> bool:
    """Whether the message is one TNEF entity, by the standard library's own reading of the
    defanged header words (no code of the server but the defang, whose job is what it is): its
    content type is a TNEF type, or its file name is winmail.dat, and it holds no parts."""

    def read(clean: bytes) -> bool:
        message = message_from_bytes(clean, policy=stdlib_policy.default)
        if message.is_multipart():
            return False
        name = message.get_filename() or "attachment"
        return message.get_content_type() in TNEF_CONTENT_TYPES or name.lower() == "winmail.dat"

    clean = defang_headers(raw)
    try:
        return read(clean)
    except ValueError:
        # (the standard library's own reader raises for a charset name with a NUL in it, the fault
        # of the third part: it is an unknown charset, a name read as the bytes spell it)
        block, divide, body = clean.partition(b"\r\n\r\n")
        return read(block.replace(b"\x00", b"Z") + divide + body)


# -- the oracle: ac88408's own TNEF finders, verbatim ----------------------------------------------


def old_might_be_tnef(raw: bytes) -> bool:
    head_ = raw[:65536].lower()  # a cheap look first: nearly every message is not a TNEF
    return b"tnef" in head_ or b"winmail.dat" in head_


def old_top_level_tnef(raw: bytes) -> ParsedAttachment | None:
    """``tnef.top_level_tnef`` of ac88408 (and of c7ece7f), verbatim."""
    if not old_might_be_tnef(raw):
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


def old_reading(raw: bytes) -> tuple[ParsedMessage, ParsedMessage, tnef.TnefOutcome]:
    """The reading a received note got at ac88408: ``parse_message``, then the unwrapping with the
    entity ``old_top_level_tnef`` finds (what ``MessageReading.top_tnef`` found, for a message that
    was defanged and for any other: the same function, the same tree, the same prefilter)."""
    parsed = parse_message(raw)
    reading, outcome = tnef.unwrapped_copy(parsed, raw, top_of=old_top_level_tnef)
    return parsed, reading, outcome


def new_reading(raw: bytes) -> tuple[ParsedMessage, ParsedMessage, tnef.TnefOutcome]:
    """The same, as ``prepare_delivery`` makes it."""
    prepared = prepare_delivery(raw)
    note = prepared.received_note
    if note is None:
        return prepared.parsed, prepared.parsed, tnef.TnefOutcome()
    return prepared.parsed, note.parsed, note.outcome


def old_drop(raw: bytes) -> list[ParsedAttachment]:
    """The attachments ``parse_message`` listed at ac88408, from the tree of the defanged words:
    the walk's, less the one attachment of a message that is no multipart when it is a TNEF by type
    or by name (the rule of ``_read_message`` then, verbatim)."""
    from pyexchangeserver.content import mime

    tree = parse_bytes(defang_headers(raw), DEFAULT_POLICY, factory=DecodedMessage)
    walked = mime._walk(tree, alternative=not tree.is_multipart())
    attachments = walked.attachments
    if not tree.is_multipart() and len(attachments) == 1:
        only = attachments[0]
        if only.content_type in TNEF_CONTENT_TYPES or only.name.lower() == "winmail.dat":
            return []
    return attachments


def shape(parsed: ParsedMessage) -> Any:
    """What a client is shown of a reading: everything but the clock-free noise."""
    return (
        dataclasses.replace(parsed, attachments=[], body_text=None, body_html=None),
        parsed.body_text,
        parsed.body_html,
        [
            (a.name, a.content_type, a.content_id, a.is_inline, a.content)
            for a in parsed.attachments
        ],
    )


# -- the corpus ------------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Case:
    """A message of the corpus: what it is made of, and the bytes."""

    label: str
    raw: bytes
    #: the message is one entity (else the entity is the second part of a multipart)
    single: bool
    #: how the name is written (a key of :data:`SPELLINGS`), or None; and where
    spelling: str | None
    where: str | None
    #: the TNEF holds something the unwrapping does not extract (the original part is kept)
    kept: bool


def corpus() -> list[Case]:
    """Messages of one entity, each a valid TNEF, with the names spelled every way and the content
    types of both groups, in the Content-Type and in the Content-Disposition; the same entities as
    a part of a multipart; and a TNEF that is only partly extracted. Labelled for a failure."""
    found: list[Case] = []
    n = 0

    def add(
        label: str, raw: bytes, *, single: bool, spelling: str | None, where: str | None, kept: bool
    ) -> None:
        found.append(Case(label, raw, single, spelling, where, kept))

    for spelling in SPELLINGS:
        for where in ("type", "disposition"):
            for kind in NAME_ONLY_TYPES:
                n += 1
                add(
                    f"one entity, {kind}, {where} name: {spelling}",
                    entity_with_name(kind, spelling, where, n=n),
                    single=True, spelling=spelling, where=where, kept=False,
                )  # fmt: skip
            n += 1
            add(
                f"one entity, {OCTET}, {where} name: {spelling}, a kept TNEF",
                entity_with_name(OCTET, spelling, where, stream=KEPT, n=n),
                single=True, spelling=spelling, where=where, kept=True,
            )  # fmt: skip
            n += 1
            if where == "type":
                nested_raw = inside_a_multipart(f"{OCTET}; {SPELLINGS[spelling]('name')}", n=n)
            else:
                nested_raw = inside_a_multipart(
                    OCTET, disposition=f"attachment; {SPELLINGS[spelling]('filename')}", n=n
                )
            add(
                f"in a multipart, {where} name: {spelling}",
                nested_raw,
                single=False, spelling=spelling, where=where, kept=False,
            )  # fmt: skip
    for kind in TNEF_TYPES:
        for spelling in ("plain, quoted", "a word with SOH in it", "another name"):
            for stream, kept in ((STREAM, False), (KEPT, True)):
                n += 1
                add(
                    f"one entity, {kind}, named {spelling}{', a kept TNEF' if kept else ''}",
                    entity_with_name(kind, spelling, "disposition", stream=stream, n=n),
                    single=True, spelling=None, where=None, kept=kept,
                )  # fmt: skip
        n += 1
        add(
            f"one entity, {kind}, no name",
            one_entity(kind, n=n),
            single=True, spelling=None, where=None, kept=False,
        )  # fmt: skip
        n += 1
        add(
            f"in a multipart, {kind}, no name",
            inside_a_multipart(kind, n=n),
            single=False, spelling=None, where=None, kept=False,
        )  # fmt: skip
    n += 1
    add(
        "one entity, octet-stream, no name",
        one_entity(OCTET, n=n),
        single=True, spelling=None, where=None, kept=False,
    )  # fmt: skip
    return found


CASES = corpus()
assert len({case.label for case in CASES}) == len(CASES), "the labels are unique"
#: The spelling whose charset has a NUL in its name is the third fault's (the standard library's
#: reader, and the server's before the item, raise a ValueError for it): the corpus the code before
#: the item can read, which the oracle below is run on, is the rest.
NUL_SPELLING = "RFC 2231, a charset with a NUL"
READABLE = [case for case in CASES if case.spelling != NUL_SPELLING]
CORPUS = {case.label: case.raw for case in READABLE}
SINGLE = {case.label: case.raw for case in READABLE if case.single}
NESTED = {case.label: case.raw for case in READABLE if not case.single}


def lost(parsed: ParsedMessage, outcome: tnef.TnefOutcome) -> bool:
    """A message whose one entity is neither among the attachments of its reading nor offered to the
    unwrapping (unwrapped, or left opaque): dropped, and not unwrapped."""
    return not parsed.attachments and not outcome.unwrapped and not outcome.opaque


def test_the_corpus_of_names_hits_the_fault_and_misses_it() -> None:
    """Passes on ac88408. The corpus is no vacuous one: at ac88408 it loses a good number of
    messages (every spelling but the literal one, by the prefilter or by the defang, and a
    ``text/*`` entity), it keeps others, and unwraps the rest (a TNEF by type, a literal name)."""
    losses = [label for label, raw in SINGLE.items() if lost(*old_reading(raw)[::2])]
    unwrapped = [label for label, raw in SINGLE.items() if old_reading(raw)[2].unwrapped]
    kept_as_files = [label for label, raw in SINGLE.items() if len(parse_message(raw).attachments)]
    assert len(losses) >= 150, len(losses)
    assert len(unwrapped) >= 100, len(unwrapped)
    assert len(kept_as_files) >= 50, len(kept_as_files)
    assert len(SINGLE) + len(NESTED) == len(CORPUS)
    # the losses are of every kind of reading the brief names
    assert any("q word" in label or "b word" in label for label in losses)
    assert any("RFC 2231" in label for label in losses)
    assert any("text/plain" in label for label in losses)
    assert any("SOH" in label for label in losses)
    assert any("the dot escaped" in label for label in losses)


# -- one predicate, over one reading ---------------------------------------------------------------


def source_files() -> list[Path]:
    root = Path(__file__).resolve().parents[2] / "src" / "pyexchangeserver"
    return sorted(root.rglob("*.py"))


def code_constants(path: Path) -> list[tuple[int, str]]:
    """The string constants of a module that are code (not a docstring): (line, text)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstrings.add(id(first.value))
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def test_the_tnef_predicate_is_written_once() -> None:
    """FAILS on ac88408 (the predicate is written in ``mime._read_message``, ``mime._sole_entity``,
    ``tnef.is_tnef``, ``tnef.top_level_tnef`` and ``tnefmime._is_tnef``). The words that say what a
    TNEF entity is (the name ``winmail.dat``, the two content types) are code in one function of one
    module, ``mime.is_tnef_entity``, and nowhere else in the server: a second predicate over a
    second reading is how a part is dropped by one and not found by the other."""
    found: list[tuple[str, int, str]] = []
    trees = {path: ast.parse(path.read_text(encoding="utf-8")) for path in source_files()}
    for path, tree in trees.items():
        for line, text in code_constants(path):
            lowered = text.lower()
            if lowered == "winmail.dat" or "ms-tnef" in lowered:
                found.append((path.name, line, repr(text)))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "TNEF_CONTENT_TYPES":
                found.append((path.name, node.lineno, "TNEF_CONTENT_TYPES"))
            if isinstance(node, ast.Attribute) and node.attr == "TNEF_CONTENT_TYPES":
                found.append((path.name, node.lineno, ".TNEF_CONTENT_TYPES"))
    mime_path = next(
        path for path in trees if path.name == "mime.py" and path.parent.name == "content"
    )
    allowed: list[range] = []
    for node in trees[mime_path].body:  # (the set of types, and the one function that asks)
        names = (
            {t.id for t in node.targets if isinstance(t, ast.Name)}
            if isinstance(node, ast.Assign)
            else set()
        )
        if "TNEF_CONTENT_TYPES" in names or (
            isinstance(node, ast.FunctionDef) and node.name == "is_tnef_entity"
        ):
            allowed.append(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    assert len(allowed) == 2, "mime.py has the set of types and the predicate"
    elsewhere = [
        entry
        for entry in found
        if entry[0] != "mime.py" or not any(entry[1] in lines for lines in allowed)
    ]
    assert elsewhere == [], elsewhere
    assert {entry[2] for entry in found} >= {"'winmail.dat'", "TNEF_CONTENT_TYPES"}


def test_every_place_asks_the_one_predicate(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAILS on ac88408 (there is no ``is_tnef_entity`` to ask). With the predicate replaced by one
    that knows a different name, the drop (``parse_message``), the stand-in (``top_level_tnef``,
    the reading's ``top_tnef``), the unwrapping of the rows (``tnef.is_tnef``) and the expansion of
    the stored bytes (``tnefmime``) all follow it: ``winmail.dat`` is nothing to any of them and
    ``sentinel.bin`` is a TNEF to all."""
    from pyexchangeserver.content import mime
    from pyexchangeserver.content.reading import MessageReading

    def asks(content_type: str, name: str) -> bool:
        return name == "sentinel.bin"

    for module in (mime, tnef, tnefmime):
        monkeypatch.setattr(module, "is_tnef_entity", asks)
    sentinel = one_entity(OCTET + '; name="sentinel.bin"')
    ordinary = one_entity(OCTET + '; name="winmail.dat"')
    ms_tnef = one_entity("application/ms-tnef")

    assert parse_message(sentinel).attachments == []
    assert tnef.top_level_tnef(sentinel) is not None
    top = MessageReading.of(sentinel).top_tnef(sentinel)
    assert top is not None and top.name == "sentinel.bin"
    assert tnef.is_tnef(ParsedAttachment("sentinel.bin", OCTET, None, False, b""))
    assert tnefmime._is_tnef(tnefmime._parse(sentinel, 0, len(sentinel)))
    for plain in (ordinary, ms_tnef):  # neither is a TNEF to any of them now
        assert len(parse_message(plain).attachments) == 1
        assert tnef.top_level_tnef(plain) is None
        assert MessageReading.of(plain).top_tnef(plain) is None
        assert not tnefmime._is_tnef(tnefmime._parse(plain, 0, len(plain)))
    assert not tnef.is_tnef(
        ParsedAttachment("winmail.dat", "application/ms-tnef", None, False, b"")
    )


# -- the brief's example, at every reader ------------------------------------------------


def test_the_brief_example_is_dropped_by_the_reading_and_so_found_by_every_finder() -> None:
    """FAILS on ac88408 for every finder (``parse_message`` drops the part as ``winmail.dat``, and
    ``top_level_tnef`` and the reading's ``top_tnef`` found no TNEF in a name that only the
    defang makes so). The part is the message's: dropped from the attachments, and the entity
    stands in for it, whichever way it is asked."""
    from pyexchangeserver.content.reading import MessageReading

    assert defang_headers(BRIEF) is not BRIEF, "the name is a word the defang changes"
    assert parse_message(BRIEF).attachments == []
    for entity in (
        tnef.top_level_tnef(BRIEF),
        MessageReading.of(BRIEF).top_tnef(BRIEF),
        MessageReading.of(BRIEF, shareable=False).top_tnef(BRIEF),
    ):
        assert entity is not None
        assert (entity.name, entity.content_type, entity.content) == ("winmail.dat", OCTET, STREAM)


def test_the_brief_example_is_unwrapped_by_delivery_and_by_reparse() -> None:
    """FAILS on ac88408: the part is neither kept nor unwrapped. Delivery's reading
    (``prepare_delivery``) and reparse-mail's (``delivery_reading``) both unwrap it: the file is
    the message's attachment, and the TNEF supplies the body the message lacks."""
    from pyexchangeserver.admin.reparse import delivery_reading

    prepared = prepare_delivery(BRIEF)
    assert prepared.parsed.attachments == []
    assert prepared.received_note is not None
    note = prepared.received_note
    assert note.outcome.unwrapped == 1 and note.outcome.extracted == 1 and not note.outcome.opaque
    assert [(a.name, a.content_type, a.content) for a in note.parsed.attachments] == [
        ("report.pdf", "application/pdf", REPORT)
    ]
    assert note.parsed.body_text == "the TNEF's own body"
    assert note.outcome.parts[0].top and note.outcome.body_adopted
    assert note.expansion is not None and note.expansion.value is not None

    reparsed, outcome = delivery_reading(BRIEF)
    assert outcome.unwrapped == 1 and not outcome.opaque
    assert shape(reparsed) == shape(note.parsed)


def test_the_expansion_of_the_stored_bytes_reads_the_same_part() -> None:
    """FAILS on ac88408 (``tnefmime`` read the header block as received: ``win\\x01mail.dat`` is no
    winmail.dat, ``ExpansionError``). The expansion that serves the clients which read MIME is
    planned for the entity the record is of: the message, read as ``parse_message`` reads it."""
    parts = [
        tnefmime.PartPlan(
            0, len(STREAM), [tnefmime.FileSpec("report.pdf", "application/pdf", REPORT)], top=True
        )
    ]
    expanded = tnefmime.expand_mime(BRIEF, parts, tnefmime.BodyPlan(html=False, text="the body"))
    message = message_from_bytes(expanded, policy=stdlib_policy.default)
    assert message.get_content_type() == "multipart/mixed"
    assert sorted(p.get_filename() or "" for p in message.iter_parts()) == ["", "report.pdf"]
    assert tnefmime.expanded_size(BRIEF, parts, tnefmime.BodyPlan(False, "the body")) == len(
        expanded
    )


def test_a_name_with_a_control_character_in_an_opaque_or_kept_part_is_the_defanged_name() -> None:
    """FAILS on ac88408 (the entity was read from the bytes as received: the name of the part that
    stays beside its files, and of an opaque one, held the line break or control character of the
    word). Every other name of the reading is read from the defanged words, and a name has none of
    them in it: the row of a kept part is named so."""
    kept = one_entity(
        "application/ms-tnef",
        disposition='attachment; filename="=?utf-8?q?win=0Amail.dat?="',
        stream=KEPT,
    )
    opaque = one_entity(
        "application/ms-tnef",
        disposition='attachment; filename="=?utf-8?q?a=0D=0Ab.dat?="',
        stream=b"not a tnef stream" * 100,
    )
    _parsed, reading, outcome = new_reading(kept)
    assert [a.name for a in reading.attachments] == ["win mail.dat", "report.pdf"]
    assert outcome.parts[0].kept
    _parsed, reading, outcome = new_reading(opaque)
    # (an opaque single-part TNEF keeps its row, as a multipart's does)
    assert [a.name for a in reading.attachments] == ["a b.dat"]
    assert [a.name for a, _ in outcome.opaque] == ["a b.dat"]


# -- no part is dropped without being unwrapped -------------------------------------------


@pytest.mark.parametrize("where", ["type", "disposition"])
@pytest.mark.parametrize("spelling", list(SPELLINGS))
def test_no_part_is_dropped_without_being_unwrapped(spelling: str, where: str) -> None:
    """The invariant, over the name's spellings (encoded words, RFC 2231 forms, every control
    character the defang loses, case) in the Content-Type or the Content-Disposition, and over the
    content types (the name decides for some; a TNEF type for the others, whatever the name; a
    ``text/*`` entity is one too): a message that is one TNEF entity (the standard library's reading
    of the defanged header words says so) has no attachment in its reading and is unwrapped; one
    that is not is an attachment and is not touched. A message is never both without attachment and
    without an unwrapping. FAILS on ac88408 for every spelling that reads winmail.dat once the
    header words are defanged, the plain one too (its ``text/*`` content type of the corpus: an
    entity so named is dropped and not found), and passes for the seven spellings that do not read
    winmail.dat (the controls: they are no TNEF, and an attachment of the message is kept as it
    was)."""
    cases = [c for c in CASES if c.single and c.spelling == spelling and c.where == where]
    assert len(cases) == len(NAME_ONLY_TYPES) + 1, spelling
    for case in cases:
        parsed, note, outcome = new_reading(case.raw)
        assert not lost(parsed, outcome), case.label
        if ground_truth_is_tnef(case.raw):
            assert parsed.attachments == [], case.label
            assert outcome.unwrapped == 1, case.label
            names = [a.name for a in note.attachments]
            assert names[-1] == "report.pdf" and len(names) == (2 if case.kept else 1), case.label
        else:
            assert [a.content for a in parsed.attachments] == [KEPT if case.kept else STREAM], (
                case.label
            )
            assert outcome.unwrapped == 0 and not outcome.opaque, case.label


def test_a_tnef_type_is_unwrapped_whatever_its_name_is_made_of() -> None:
    """The content-type group of the corpus: ``application/ms-tnef``, the vnd type, any case, a
    parameter after it, with a name written so or not at all: always one TNEF entity, unwrapped
    (a kept part has the defanged name). Passes on ac88408 for what it unwraps; FAILS in the name
    of the part kept beside its files."""
    cases = [c for c in CASES if c.single and c.spelling is None and "tnef" in c.label.lower()]
    assert len(cases) == len(TNEF_TYPES) * 7  # (three names, a kept TNEF each, and none)
    for case in cases:
        parsed, note, outcome = new_reading(case.raw)
        assert parsed.attachments == [] and outcome.unwrapped == 1, case.label
        names = [a.name for a in note.attachments]
        assert names[-1] == "report.pdf" and len(names) == (2 if case.kept else 1), case.label
        assert all(defanged_name(name) == name for name in names), (case.label, names)


def test_a_part_of_a_multipart_is_unwrapped_or_kept_as_it_was() -> None:
    """Passes on ac88408. Inside a multipart the TNEF is one of the attachments, whatever its name
    (the header words of a part are not defanged, by the tree or by anything else): it is unwrapped
    where its name reads winmail.dat, and kept where it does not, as before the item."""
    assert NESTED
    for label, raw in NESTED.items():
        old, new = old_reading(raw), new_reading(raw)
        assert shape(old[1]) == shape(new[1]), label
        assert old[2].unwrapped == new[2].unwrapped, label


# -- the fix changes nothing else ----------------------------------------------------------


def defanged_name(name: str) -> str:
    from pyexchangeserver.content.mime import HEADER_BREAKS, HEADER_CONTROLS

    return HEADER_CONTROLS.sub("", HEADER_BREAKS.sub(" ", name))


def test_the_drop_is_the_rule_of_ac88408_on_every_message_of_the_corpus() -> None:
    """Passes on ac88408. ``parse_message`` lists the attachments the walk of the defanged tree
    found, less the one attachment of a message that is no multipart when it is a TNEF by type or
    by name: the rule of ``_read_message`` before the item, re-written here, over the corpus."""
    assert CORPUS
    for label, raw in CORPUS.items():
        assert parse_message(raw).attachments == old_drop(raw), label


def without_what_a_tnef_supplies(note: ParsedMessage) -> ParsedMessage:
    """A reading with the files and the body a TNEF supplies set aside."""
    return dataclasses.replace(
        note, attachments=[], body_text=None, body_html=None, body_preview="", native_body_type=1
    )


def test_the_reading_of_a_received_note_differs_from_ac88408s_only_by_what_it_lost() -> None:
    """FAILS on ac88408 at its last assertion (nothing is recovered there: the oracle is its own
    finder), and FAILS on a fix that changes anything else. Over the whole corpus, the reading a
    received note gets (the files, the body, the outcome) is what ac88408 made of it, but for two
    things the item changes: a message ac88408 lost (no attachment, no unwrapping) is unwrapped,
    every other field of the reading as it was; and the name of a part kept beside its files is the
    defanged one, which is the name ``parse_message`` gives every attachment."""
    same = recovered = renamed = 0
    for label, raw in CORPUS.items():
        old_parsed, old_note, old_outcome = old_reading(raw)
        new_parsed, new_note, new_outcome = new_reading(raw)
        assert shape(old_parsed) == shape(new_parsed), label
        if shape(old_note) == shape(new_note) and old_outcome.unwrapped == new_outcome.unwrapped:
            same += 1
            continue
        if lost(old_parsed, old_outcome):
            recovered += 1
            assert new_outcome.unwrapped == 1 and ground_truth_is_tnef(raw), label
            assert without_what_a_tnef_supplies(new_note) == without_what_a_tnef_supplies(
                old_note
            ), label
            continue
        renamed += 1
        assert old_outcome.unwrapped == new_outcome.unwrapped == 1, label
        assert [defanged_name(a.name) for a in old_note.attachments] == [
            a.name for a in new_note.attachments
        ], label
        assert [a.content for a in old_note.attachments] == [
            a.content for a in new_note.attachments
        ]
    assert same > 250 and recovered >= 200 and renamed >= 3, (same, recovered, renamed)


# -- the doors -------------------------------------------------------------------------------


@pytest.mark.parametrize("door", DOORS)
async def test_a_tnef_entity_named_by_the_defang_is_unwrapped_at_every_door(
    door: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 at every door: the message is taken in (the answer is the usual one) and the
    recipient's copy has no attachment at all, the file the TNEF holds lost with the part. Now the
    recipient's Inbox holds the message with its file, and the body the TNEF supplied."""
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        answer = await tried(door, env, BRIEF)
        assert answer == ACCEPTED[door], answer
        assert rows_of(env, BOB) == [("Notes", [REPORT_ROW])]
        with session_scope(env.factory) as session:
            item = session.scalar(
                select(Item).join(Folder).where(Folder.special_role == SpecialFolder.INBOX.value)
            )
            assert item is not None and (item.body or "").strip() == "the TNEF's own body"


@pytest.mark.parametrize("door", DOORS)
async def test_the_senders_own_copy_is_not_unwrapped_and_the_wire_is_untouched(
    door: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passes on ac88408. A Sent copy is authored, not received: it keeps no row for the
    winmail.dat (nothing is unwrapped on it) before and after, and the recipient's copy holds the
    bytes that were sent."""
    if door in ("SMTP 25 inbound",):
        pytest.skip("no Sent copy: mail from outside")
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        assert await tried(door, env, BRIEF) == ACCEPTED[door]
        if door != "web Send":  # (the web's Sent copy is filed by the commit, the same way)
            sent = rows_of(env, ALICE, SpecialFolder.SENT)
            assert sent in ([], [("Notes", [])]), sent
        with session_scope(env.factory) as session:
            item = session.scalar(select(Item).join(Folder).where(Folder.special_role == "inbox"))
            stored = None if item is None else item.mime_blob
        assert stored is not None
        assert b64lines(STREAM).replace(b"\r\n", b"") in stored.replace(b"\r\n", b"")


# -- a reader of a stored message ------------------------------------------------------------


def test_reparse_mail_unwraps_a_message_that_was_stored_without_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 (the message is delivered with no file and reparse reads it the same way: it
    cannot repair what it cannot see). A message stored before the item, whose file the dropped part
    took with it, is found by ``pyexchange-admin reparse-mail`` and given its file and the record
    the clients that read MIME are served from."""
    from sqlalchemy import delete

    from pyexchangeserver.admin import reparse
    from pyexchangeserver.compose import TNEF_MARKER
    from pyexchangeserver.store import Attachment, ItemProperty

    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        stored = sc.store(env, BRIEF, SpecialFolder.INBOX, BOB)
        with session_scope(env.factory) as session:  # (the item as an earlier version stored it)
            session.execute(delete(Attachment).where(Attachment.item_id == stored.id))
            session.execute(
                delete(ItemProperty).where(
                    ItemProperty.item_id == stored.id, ItemProperty.prop_key == TNEF_MARKER
                )
            )
        with session_scope(env.factory) as session:
            item = session.get(Item, stored.id)
            assert item is not None
            snap = reparse.snapshot(item, item.folder)
            assert snap is not None
            plan = reparse.plan_message(snap)
            assert plan.skip is None, plan.skip
            assert [a.name for a in plan.adds] == ["report.pdf"]
            assert plan.tnef_record
            assert reparse.apply_plan(session, item, plan)
        assert rows_of(env, BOB) == [("Notes", [REPORT_ROW])]


def test_reparse_mails_reading_is_one_read_of_the_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAILS on ac88408 (two trees: ``parse_message``'s and ``top_level_tnef``'s own parse of the
    bytes as received). ``delivery_reading``, the reading ``reparse-mail`` repairs a stored
    message with, reads it once, as delivery does, and the TNEF entity that stands in for the
    message is that reading's own: not the answer of a second reading, which can differ."""
    from pyexchangeserver.admin.reparse import delivery_reading
    from pyexchangeserver.content import mime

    trees: list[int] = []
    real = mime.parse_bytes

    def counting(raw: bytes, *args: Any, **kwargs: Any) -> Any:
        trees.append(len(raw))
        return real(raw, *args, **kwargs)

    monkeypatch.setattr(mime, "parse_bytes", counting)
    if hasattr(tnef, "parse_bytes"):  # (the code before the item parsed the bytes again here)
        monkeypatch.setattr(tnef, "parse_bytes", counting)
    raw = one_entity(OCTET + '; name="winmail.dat"')
    _parsed, outcome = delivery_reading(raw)
    assert outcome.unwrapped == 1
    assert len(trees) == 1, trees


def test_an_entity_with_no_bytes_for_a_payload_is_still_the_message_when_it_is_a_tnef() -> None:
    """FAILS on ac88408 (no such function: the drop and the finder were two questions). The
    decoded payload of an entity is bytes for every message the parser reads, but the drop of the
    entity from the attachments and the entity the unwrapping stands in for it are one answer, and
    stay so for a payload that is none: the entity is offered with no content (the unwrapping
    refuses what is not a TNEF), where it would be dropped and not offered."""
    from pyexchangeserver.content.mime import _top_entity

    message = parse_bytes(one_entity(OCTET + '; name="winmail.dat"'), DEFAULT_POLICY)
    assert isinstance(message.get_payload(decode=True), bytes)
    message.get_payload = lambda *args, **kwargs: None
    top = _top_entity(message)
    assert top is not None and (top.name, top.content) == ("winmail.dat", b"")


def errors_of(node: Any, path: str = "") -> list[str]:
    """Every ``error`` entry of a served-bytes dump: a handler that answered an HTTP error for an
    item (the dump records it as the item's entry, so that a digest of the world holds the errors).
    The web's probe of the file after the last one, which is a 404 by design, is not one."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "error":
                found.append(f"{path}: {value}")
            found += errors_of(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found += errors_of(value, f"{path}[{index}]")
    return found


def served_entries(dump: dict[str, Any], address: str = BOB) -> dict[str, dict[str, Any]]:
    """The one inbox item of ``address`` in a served-bytes dump, by channel (``ews``, ``eas``,
    ``web``)."""
    entries = {}
    for channel in ("ews", "eas", "web"):
        (entry,) = dump[channel][address]["inbox"]
        entries[channel] = entry
    return entries


def eas_attachment_names(entry: dict[str, Any]) -> list[str]:
    """The ``DisplayName`` of each attachment an EAS Sync served for an item."""
    names: list[str] = []
    for key, value in entry["sync"]:
        if key == "AirSyncBase:Attachments":
            for _tag, fields in value:
                names += [text for tag, text in fields if tag == "AirSyncBase:DisplayName"]
    return names


async def test_every_client_is_served_the_unwrapped_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 (the message has no file for any client). Everything the protocol handlers
    serve for a stored message (``tests/support/served_bytes.py``, as a client asks): EWS GetItem
    lists the file and serves the expansion as its MIME, EAS Sync lists it, ItemOperations fetches
    it, and the
    web downloads it."""
    import served_bytes

    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        sc.store(env, BRIEF, SpecialFolder.INBOX, BOB)
        dump = await served_bytes.dump_served(env.factory, env.read_factory)
    entries = served_entries(dump)
    ews = entries["ews"]
    assert [a["Name"] for a in ews["attachments"]] == ["report.pdf"]
    assert ews["HasAttachments"] == "true"
    content_type = dict(ews["InternetMessageHeaders"])["Content-Type"]
    assert content_type.startswith("multipart/mixed"), "the MIME served is the expansion"
    assert eas_attachment_names(entries["eas"]) == ["report.pdf"]
    assert [f["status"] for f in entries["web"]["files"][:1]] == [200]
    assert errors_of(dump) == []


def test_a_client_that_reads_the_mime_is_served_the_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 (no part was unwrapped, so there is no expansion: the stored bytes, with the
    opaque part, are what macOS Mail's GetItem and an EAS Type 4 body are served). The reader of the
    stored message that serves MIME (``compose.served_mime``) gives the expansion of the stored
    bytes, with the file as an ordinary part."""
    from pyexchangeserver.compose import served_mime

    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        stored = sc.store(env, BRIEF, SpecialFolder.INBOX, BOB)
        with session_scope(env.factory) as session:
            item = session.get(Item, stored.id)
            assert item is not None
            served = served_mime(item)
            assert served is not None and served != item.mime_blob
            message = message_from_bytes(served, policy=stdlib_policy.default)
            assert message.get_content_type() == "multipart/mixed"
            files = [p for p in message.iter_parts() if p.get_filename()]
            assert [(p.get_filename(), p.get_content()) for p in files] == [("report.pdf", REPORT)]


# =========================================================================== #
# 2. HeaderLimits.check raises nothing but its own refusal
# =========================================================================== #


def six(
    content_type: str, parts: int = 6, boundary: str = "XX", subject: str = "Fault two"
) -> bytes:
    """A message of ``parts`` text parts whose top-level Content-Type is ``content_type``."""
    body = "".join(f"--{boundary}\r\nContent-Type: text/plain\r\n\r\nx\r\n" for _ in range(parts))
    return (
        head(subject, 2) + f"Content-Type: {content_type}\r\n\r\n{body}--{boundary}--\r\n"
    ).encode("utf-8", "surrogateescape")


def nested(inner_type: str, parts: int = 6) -> bytes:
    """A multipart whose second part is a multipart of ``inner_type`` with ``parts`` text parts."""
    inner = "".join("--YY\r\nContent-Type: text/plain\r\n\r\nx\r\n" for _ in range(parts))
    return (
        head("Fault two", 3)
        + 'Content-Type: multipart/mixed; boundary="XX"\r\n\r\n'
        + "--XX\r\nContent-Type: text/plain\r\n\r\nfirst\r\n"
        + f"--XX\r\nContent-Type: {inner_type}\r\n\r\n{inner}--YY--\r\n"
        + "--XX--\r\n"
    ).encode("utf-8", "surrogateescape")


#: Content-Types the standard library's legacy reader (compat32) cannot read as a whole: a bare
#: TypeError (``x*=`` with ``x*0=``: ``decode_params`` sorts None against a number) or ValueError
#: (``boundary*=`` whose charset name has a NUL: ``collapse_rfc2231_value``). The readers of the
#: server read every one of them.
UNREADABLE_TO_COMPAT32: dict[str, bytes] = {
    "a parameter written both ways": six('multipart/mixed; boundary="XX"; x*=y; x*0=z'),
    "a parameter written both ways, section 1": six('multipart/mixed; boundary="XX"; x*=y; x*1=z'),
    "the boundary written both ways": six("multipart/mixed; boundary*=us-ascii''XX; boundary*0=XX"),
    "a part written both ways": nested("multipart/mixed; boundary=YY; t*=a; t*0=b"),
    "the boundary with a NUL in its charset": six(f"multipart/mixed; boundary*={NUL}''XX"),
    "the boundary with a NUL in its charset, section 0": six(
        f"multipart/mixed; boundary*0*={NUL}''XX"
    ),
    "the boundary of a part with a NUL in its charset": nested(
        f"multipart/mixed; boundary*={NUL}''YY"
    ),
}


def what_was_refused(call: Callable[[], object]) -> tuple[Any, ...] | None:
    """The limit error a call raises: its type, numbers and words."""
    try:
        call()
    except MessageLimitError as refused:
        return (type(refused).__name__, refused.what, refused.size, refused.limit, str(refused))
    return None


def old_check(raw: bytes, limits: HeaderLimits) -> None:
    """``HeaderLimits.check`` of ac88408 (and c7ece7f), verbatim: the header block, then the
    structure counted by compat32. It raises what the standard library raises."""
    limits.check_block(raw)
    if limits.checks_structure:
        check_mime_structure(raw, limits.max_parts, limits)


def the_door(raw: bytes, limits: HeaderLimits) -> tuple[Any, ...] | None:
    """What the door itself refuses: the one reading that every door makes with the check on its way
    (``parse_checked``), whose count is the readers' and whose answer, for a message compat32 cannot
    read, is theirs."""
    return what_was_refused(partial_call(parse_checked, raw, limits, factory=DecodedMessage))


def partial_call(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Callable[[], Any]:
    return lambda: function(*args, **kwargs)


def test_the_corpus_is_what_compat32_cannot_read() -> None:
    """Passes on ac88408: each Content-Type of the corpus raises a bare exception out of the old
    check (the TypeError of ``decode_params``, or the ValueError of ``collapse_rfc2231_value``), so
    the corpus is the fault and not a stand-in for it; and it is a Content-Type that the standard
    library's other reader, the one the door counts with, reads (a name of the corpus holds the
    word ``NUL`` when the registry of ac88408 raised on it as well: the third fault)."""
    for name, raw in UNREADABLE_TO_COMPAT32.items():
        with pytest.raises((TypeError, ValueError)):
            old_check(raw, HeaderLimits())
        if "NUL" not in name:
            assert the_door(raw, HeaderLimits()) is None, name


@pytest.mark.parametrize("name", list(UNREADABLE_TO_COMPAT32))
def test_check_raises_nothing_but_its_own_refusal(name: str) -> None:
    """FAILS on ac88408 (a bare TypeError or ValueError). At the default limits the message is
    within them and the check accepts it, as the door does; past the entity limit the check refuses
    it with the error of the readers' count (the entities as the server reads them, 4 > 3), which
    is the door's own; a part header past its limit is refused as the header guard refuses it."""
    raw = UNREADABLE_TO_COMPAT32[name]
    HeaderLimits().check(raw)
    tight = HeaderLimits(max_parts=3)
    refused = what_was_refused(partial_call(tight.check, raw))
    assert refused is not None and refused[:4] == ("MimePartsLimitError", "parts", 4, 3), name
    assert refused == the_door(raw, tight)
    for limits in (HeaderLimits(max_parts=3, max_fields=2), HeaderLimits(max_bytes=40)):
        assert what_was_refused(partial_call(limits.check, raw)) == the_door(raw, limits)
    # (no limits at all: nothing is read)
    HeaderLimits(max_bytes=0, max_field_bytes=0, max_fields=0, max_parts=0).check(raw)


@pytest.mark.parametrize("max_parts", [0, 600])
def test_an_entity_limit_the_reading_cannot_keep_is_checked_by_compat32_alone(
    max_parts: int,
) -> None:
    """FAILS on ac88408 (``parse_checked``, which makes the old check first for a ``max_parts`` that
    is not within what the reading keeps, let the bare exception go). That limit is an operator's
    configuration (the reading cuts a tree short at 500 entities and does not refuse, so the
    readers' count cannot stand in for compat32's): where compat32 has no answer, the message is
    read as the readers read it and accepted; where it has one, it is the answer."""
    limits = HeaderLimits(max_parts=max_parts)
    for name, raw in UNREADABLE_TO_COMPAT32.items():
        tree = parse_checked(raw, limits, factory=DecodedMessage)
        assert tree is not None, name
        limits.check(raw)
    plain = six('multipart/mixed; boundary="XX"', parts=700)
    refused = what_was_refused(partial_call(parse_checked, plain, limits))
    assert (refused is not None) == (max_parts == 600)
    assert refused is None or refused[:4] == ("MimePartsLimitError", "parts", 601, 600)


def test_check_is_the_old_check_where_compat32_can_read() -> None:
    """Passes on ac88408. For a message compat32 reads, the answer is the old check's, to the word:
    nothing about the check changes but the messages it could not read (the grammar fuzz below runs
    it over thousands)."""
    for max_parts in (1, 3, 6, 7, 500):
        for name, raw in {
            "plain": six('multipart/mixed; boundary="XX"'),
            "an unquoted boundary": six("multipart/mixed; boundary=XX"),
            "a boundary with a space (only compat32 finds it)": six(
                "multipart/mixed; boundary=a b", boundary="a b"
            ),
            "a comment (only the readers find the boundary)": six(
                'multipart/mixed; boundary="XX" (a comment)'
            ),
            "not a multipart": six("text/plain; charset=utf-8"),
        }.items():
            limits = HeaderLimits(max_parts=max_parts)
            old = what_was_refused(partial_call(old_check, raw, limits))  # (raises: it can read)
            assert what_was_refused(partial_call(limits.check, raw)) == old, (name, max_parts)


# -- the four callers ------------------------------------------------------------------------------


async def test_refuse_oversize_headers_of_smtp_auth_answers_instead_of_raising() -> None:
    """FAILS on ac88408 (smtp/auth.py:143 caught only ``MessageLimitError``: the TypeError went out
    of the SMTP handler). A message within the limits is let in (None); one past the entity limit is
    refused with the reply the door gives (554 5.6.0)."""
    from aiosmtpd.smtp import Envelope

    from pyexchangeserver.content.headerguard import MIME_PARTS_REPLY
    from pyexchangeserver.smtp.auth import refuse_oversize_headers

    envelope = Envelope()
    envelope.mail_from = ALICE
    envelope.rcpt_tos = [BOB]
    session = sc.smtp_session()
    for name, raw in UNREADABLE_TO_COMPAT32.items():
        assert await refuse_oversize_headers(session, envelope, raw, HeaderLimits(), "x") is None
        reply = await refuse_oversize_headers(
            session, envelope, raw, HeaderLimits(max_parts=3), "x"
        )
        assert reply == MIME_PARTS_REPLY, name


def test_a_mime_draft_that_compat32_cannot_read_is_stored_as_a_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 (eas/dataclasses/email.py:1613 caught only ``MessageLimitError``: the
    TypeError went out of the Sync, an HTTP 500). The draft Add of a Type 4 body that is such a
    message is taken, as one that compat32 reads is; past the entity limit it is not (None: Status
    6)."""
    from pyexchangeserver.eas.dataclasses.email import _mime_draft
    from pyexchangeserver.eas.wbxml import Element

    def app_data(raw: bytes) -> Element:
        app = Element("AirSync", "ApplicationData")
        holder = app.add(Element("AirSyncBase", "Body"))
        holder.add(Element("AirSyncBase", "Type", text="4"))
        holder.add(Element("AirSyncBase", "Data", data=raw))
        return app

    with (
        sc.scenario_world(tmp_path, monkeypatch) as (env, _logs),
        session_scope(env.factory) as session,
    ):
        mailbox = sc.mailbox_of(session, ALICE)
        for name, raw in UNREADABLE_TO_COMPAT32.items():
            draft = _mime_draft(app_data(raw), mailbox, None, HeaderLimits())
            assert draft is not None and draft.raw, name
            assert _mime_draft(app_data(raw), mailbox, None, HeaderLimits(max_parts=3)) is None


async def test_an_eas_draft_add_and_a_sendmail_retry_answer_instead_of_a_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 twice over: the Sync Add of a Type 4 draft (the caller in
    eas/dataclasses/email.py) and the SendMail retry of a ClientId already used (the caller in
    eas/commands/sendmail.py, checked as it was and answered 118) answered HTTP 500 for a message
    compat32 cannot read. Now the draft is added (Status 1) and the retry is Status 118."""
    from pyexchangeserver.eas.client import EasClient
    from pyexchangeserver.eas.wbxml import Element

    raw = UNREADABLE_TO_COMPAT32["a parameter written both ways"]
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        client = await sc.with_servers(env)
        try:
            phone = EasClient(client, username=ALICE, password=sc.PASSWORD, device_id="phone-1")
            first = await phone.send_mail(raw, client_id="c-1", save_to_sent=True)
            assert first is None  # (an empty 200: sent)
            again = await phone.send_mail(raw, client_id="c-1", save_to_sent=True)
            assert again is not None and again.find("Status") is not None
            status = again.find("Status")
            assert status is not None and status.text == "118"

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
            app = Element("AirSync", "ApplicationData")
            holder = app.add(Element("AirSyncBase", "Body"))
            holder.add(Element("AirSyncBase", "Type", text="4"))
            holder.add(Element("AirSyncBase", "Data", data=raw))
            result = await phone.sync_add(str(drafts), key.text, "cli-1", app)
            responses = result.find("Responses")
            assert responses is not None
            add = responses.find("Add")
            assert add is not None
            add_status = add.find("Status")
            assert add_status is not None and add_status.text == "1"
        finally:
            await client.close()


# -- the doors: a message compat32 cannot read AND whose header words are defanged ---------

#: ``read_tree`` checks a message whose header words had to be defanged by ``HeaderLimits.check``
#: of the bytes as received, on every door that reads the message with the check on its way. The
#: others check as they read it (and accepted such a message already).
DEFANGED = six('multipart/mixed; boundary="XX"; x*=y; x*0=z', subject="=?utf-8?q?a=0Ab?=")


@pytest.mark.parametrize("door", DOORS)
async def test_a_message_compat32_cannot_read_is_taken_in_at_every_door(
    door: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 at every door (the TypeError: out of the SMTP handlers, HTTP 500 on EAS and
    EWS, out of the web's send). The message is taken in with the door's usual answer, and the
    recipient has it, with its subject defanged."""
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        assert await tried(door, env, DEFANGED) == ACCEPTED[door]
        assert rows_of(env, BOB) == [("a b", [])]


@pytest.mark.parametrize("door", DOORS)
async def test_the_same_message_over_the_entity_limit_is_refused_as_the_door_always_did(
    door: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 at every door: the message with header words that are defanged was checked
    by ``HeaderLimits.check`` at each of them, and its compat32 raised the TypeError instead of
    the refusal that the readers' count gives (600 parts). Now every door refuses it with its
    usual answer for a message over the limit, and stores nothing."""
    from pyexchangeserver.content.headerguard import MIME_PARTS_REPLY

    raw = six('multipart/mixed; boundary="XX"; x*=y; x*0=z', parts=600, subject="=?utf-8?q?a=0Ab?=")
    refused = {
        "SMTP 25 inbound": "['250 OK', '554 5.6.0 MIME structure exceeds the limit']",
        "SMTP 25 authenticated": MIME_PARTS_REPLY,
        "SMTP 587/465": MIME_PARTS_REPLY,
        "EAS SendMail": "status 120",
        "EWS CreateItem": "ErrorMessageSizeExceeded",
        "web Send": "refused: The message headers are too long.",
    }
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        assert await tried(door, env, raw) == refused[door]
        assert rows_of(env, BOB) == []


# -- the fix changes nothing else: a grammar of Content-Types ------------------------------

FUZZ_BOUNDARIES = ["XX", "a b", "x;y", "AAAA", "b'q", 'q"q', "=?us-ascii?q?XX?=", "XX ", "a,b"]
FUZZ_TYPES = [
    "multipart/mixed", "MULTIPART/Mixed", "multipart/alternative", "multipart/digest",
    "multipart/related", "multipart/report", "multipart/x-foo", "multipart/mixed (c)",
    "multipart/=?us-ascii?q?mixed?=", "message/rfc822", "text/plain", "multipart",
]  # fmt: skip
#: Parameters beside the boundary: ordinary ones, and the spellings compat32 cannot read.
FUZZ_PARAMETERS = [
    "charset=utf-8", "name=a.b", 'name="a;b"', "x=y", 'x="y z"', "(comment)", "",
    "x*=y", "x*0=z", "x*1=z", "x*0*=us-ascii''y", "t*=utf-8''%41", "t*0=a", "t*1=b",
    f"u*={NUL}''v", f"u*0*=zz{NUL}''v", "boundary=OTHER", 'boundary*=us-ascii\'\'XX',
]  # fmt: skip


def fuzz_type(rng: random.Random) -> tuple[str, str]:
    boundary = rng.choice(FUZZ_BOUNDARIES)
    parameters = [rng.choice(FUZZ_PARAMETERS) for _ in range(rng.randrange(0, 4))]
    spelled = rng.choice(
        [f'boundary="{boundary}"', f"boundary={boundary}", f"boundary*=us-ascii''{boundary}"]
    )
    parameters.insert(rng.randrange(len(parameters) + 1), spelled)
    joiners = [rng.choice(["; ", ";", " ; ", ";\r\n ", ", ", " "]) for _ in parameters]
    text = rng.choice(FUZZ_TYPES) + "".join(j + p for j, p in zip(joiners, parameters, strict=True))
    return text, boundary


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_check_is_the_old_check_or_the_readers_count_over_a_grammar_of_content_types(
    seed: int,
) -> None:
    """Over the Content-Types of a grammar (the spellings compat32 cannot read among them), at four
    entity limits: where the old check answers (a refusal, or none), ``check`` answers the same, to
    the word; where the old check raised a bare exception, ``check`` raises nothing but a refusal,
    and it is the door's (the readers' count) or none. FAILS on ac88408 (the bare exceptions)."""
    rng = random.Random(seed)
    seen = {"same": 0, "unreadable": 0, "refused": 0}
    for _ in range(400):
        content_type, boundary = fuzz_type(rng)
        for raw in (six(content_type, boundary=boundary), nested(content_type)):
            for max_parts in (3, 5, 7, 500):
                limits = HeaderLimits(max_parts=max_parts)
                try:
                    old: Any = what_was_refused(partial_call(old_check, raw, limits))
                except Exception:  # noqa: BLE001 - the bare exceptions
                    old = "unreadable"
                new = what_was_refused(partial_call(limits.check, raw))
                if old == "unreadable":
                    seen["unreadable"] += 1
                    assert new == the_door(raw, limits), (content_type, max_parts)
                else:
                    seen["same"] += 1
                    assert new == old, (content_type, max_parts, old, new)
                seen["refused"] += new is not None
    assert seen["unreadable"] > 20 and seen["same"] > 2000 and seen["refused"] > 300, seen


# =========================================================================== #
# 3. A charset name that cannot be used is a charset name that is not known
# =========================================================================== #

#: Charset names of an RFC 2231 parameter that no codec can be asked for: ``codecs.lookup`` answers
#: each with a ValueError (``embedded null character``), not the LookupError of an unknown name.
UNUSABLE = {
    "a NUL at the end": "us-ascii\x00",
    "a NUL alone": "\x00",
    "a NUL inside": "utf-\x008",
    "a NUL first": "\x00utf-8",
    "two NULs": "\x00\x00",
}


def unknown_twin(charset: str) -> str:
    """The same name with a letter for each NUL: as long, and known to no codec."""
    return charset.replace(NUL, "Z")


def single_part(content_type: str, extra: str = "", *, subject: str = "Fault three") -> bytes:
    return (head(subject, 4) + f"Content-Type: {content_type}\r\n{extra}\r\nbody\r\n").encode(
        "latin-1"
    )


def with_leaf(
    leaf: list[str],
    *,
    container: tuple[str, ...] = (),
    root: str = "multipart/mixed; boundary=XX",
    body: str = "x",
    subject: str = "Fault three",
) -> bytes:
    """A multipart whose one leaf has the header ``leaf`` fields (a container's own beside the
    Content-Type with ``container``)."""
    fields = "".join(f"{line}\r\n" for line in leaf)
    extra = "".join(f"{line}\r\n" for line in container)
    return (
        head(subject, 5)
        + f"Content-Type: {root}\r\n{extra}\r\n--XX\r\n{fields}\r\n{body}\r\n--XX--\r\n"
    ).encode("utf-8", "surrogateescape")


#: Where a charset name can be: every header and every spelling of an RFC 2231 parameter (the
#: ``%41`` is an "A": what the value reads as under an unknown charset, the raw name, escaped).
def three_parts(parameters: str) -> bytes:
    """Three parts under a root type with ``parameters`` for its parameters."""
    return six(f"multipart/mixed; {parameters}", parts=3, subject="Fault three")


SHAPES3: dict[str, Callable[[str], bytes]] = {
    "a root type parameter": lambda cs: three_parts(f"boundary=XX; title*={cs}'en'x%41"),
    "a root type parameter in sections": lambda cs: three_parts(
        f"boundary=XX; title*0*={cs}'en'a%41; title*1*=b"
    ),
    "a root type parameter, quoted": lambda cs: three_parts(
        f"boundary=XX; title*=\"{cs}'en'x%41\""
    ),
    "the boundary itself": lambda cs: three_parts(f"boundary*={cs}'en'XX"),
    "the boundary in sections": lambda cs: three_parts(f"boundary*0*={cs}''X; boundary*1*=X"),
    "the type of a single part": lambda cs: single_part(f"text/plain; title*={cs}'en'x%41"),
    "the type of a leaf": lambda cs: with_leaf([f"Content-Type: text/plain; name*={cs}''n%41.txt"]),
    "the disposition of a leaf": lambda cs: with_leaf(
        [
            "Content-Type: application/pdf",
            f"Content-Disposition: attachment; filename*={cs}''f%41.pdf",
        ]
    ),
    "the disposition of a container": lambda cs: with_leaf(
        ["Content-Type: text/plain"],
        container=(f"Content-Disposition: inline; filename*={cs}''f%41",),
    ),
    "the type of a nested multipart": lambda cs: with_leaf(
        [
            f"Content-Type: multipart/mixed; boundary=YY; title*={cs}''t%41",
            "",
            "--YY",
            "",
            "y",
            "--YY--",
        ]
    ),
}


@pytest.mark.parametrize("shape", list(SHAPES3))
def test_a_charset_name_that_cannot_be_used_reads_as_one_that_is_not_known(shape: str) -> None:
    """FAILS on ac88408 (a bare ValueError, ``embedded null character``, out of the reading). The
    parameter reads exactly as it does under a charset no codec has, everywhere it is read: the
    reading of the message (every field, the file names), the reading with the door's check on
    its way, and the check of the entity count (compat32's answer or the readers'): the NUL name
    makes no difference but that it is no exception."""
    from pyexchangeserver.content.reading import MessageReading

    make = SHAPES3[shape]
    for name, charset in UNUSABLE.items():
        nul, twin = make(charset), make(unknown_twin(charset))
        assert len(nul) == len(twin)
        assert parse_message(nul) == parse_message(twin), name
        assert (
            MessageReading.of(nul, limits=DEFAULT_LIMITS).parsed
            == MessageReading.of(twin, limits=DEFAULT_LIMITS).parsed
        ), name
        for limits in (HeaderLimits(), HeaderLimits(max_parts=2)):
            assert what_was_refused(partial_call(limits.check, nul)) == what_was_refused(
                partial_call(limits.check, twin)
            ), name
            assert the_door(nul, limits) == the_door(twin, limits), name


def test_the_names_a_charset_that_cannot_be_used_leaves_are_the_raw_ones() -> None:
    """FAILS on ac88408. A file name whose RFC 2231 charset has a NUL in it is the name as the bytes
    spell it (``%41`` is an A), the name an unknown charset gives, and the attachment is listed."""
    raw = SHAPES3["the disposition of a leaf"]("us-ascii\x00")
    assert [(a.name, a.content_type) for a in parse_message(raw).attachments] == [
        ("fA.pdf", "application/pdf")
    ]
    raw = SHAPES3["the type of a leaf"]("\x00")  # (a text part with a name is a file)
    assert [(a.name, a.content_type) for a in parse_message(raw).attachments] == [
        ("nA.txt", "text/plain")
    ]


def test_a_charset_name_the_codecs_refuse_is_a_name_that_is_not_known() -> None:
    """The rule, once (``UNUSABLE_CHARSET``): whatever bytes and whatever name, decoding raises
    one of the three things it names and nothing else, over every codec the standard library has,
    its aliases, and names made of what a header can hold. FAILS on ac88408 (the name does not
    exist)."""
    import encodings.aliases

    from pyexchangeserver.content.headerguard import UNUSABLE_CHARSET

    names = {*encodings.aliases.aliases, *encodings.aliases.aliases.values()}
    names |= {
        "",
        " ",
        "utf-8 ",
        "\x00",
        "utf-8\x00",
        "x" * 2000,
        "\ud800",
        "utf\udce9",
        "é",
        "日本",
    }
    names |= {
        "rot13",
        "base64",
        "hex",
        "zlib",
        "uu",
        "bz2",
        "quopri",
        "idna",
        "punycode",
        "undefined",
    }
    seen = set()
    samples = [b"", b"abc", b"\xff\xfe\x00", b"+2D3-", b"\xe3\x81", bytes(range(256))]
    for name in sorted(names):
        for data in samples:
            for errors in ("surrogateescape", "strict", "replace"):
                try:
                    data.decode(name, errors)
                except UNUSABLE_CHARSET as failure:
                    seen.add(type(failure).__name__)
    assert {"LookupError", "UnicodeDecodeError", "ValueError"} <= seen, seen


def old_assemble(parts: list[Any]) -> str:
    """``headerguard._assemble`` of ac88408, verbatim: it catches the LookupError and the
    UnicodeError of a charset, and not the ValueError of one with a NUL."""
    import urllib.parse

    from pyexchangeserver.content.headerguard import MAX_PARAMETERS

    parts = sorted(parts, key=lambda item: item.section)
    first = parts[0]
    if not first.extended and len(parts) > 1 and parts[1].section == 0:
        parts = parts[:1]
    pieces: list[str] = []
    expected = 0
    for item in parts[:MAX_PARAMETERS]:
        if item.section != expected and not item.extended:
            continue
        expected += 1
        text = item.value
        if item.extended:
            try:
                raw = urllib.parse.unquote_to_bytes(text)
            except UnicodeEncodeError:
                text = urllib.parse.unquote(text, encoding="latin-1")
            else:
                try:
                    text = raw.decode(first.charset, "surrogateescape")
                except (LookupError, UnicodeError):
                    text = raw.decode("us-ascii", "surrogateescape")
        pieces.append(text)
    return "".join(pieces)


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_the_registry_reads_every_other_parameter_as_it_did(seed: int) -> None:
    """FAILS on ac88408 at the NUL part alone (``_assemble`` raised the ValueError there; the rest
    is the oracle against itself). Over random sections of a parameter (extended or not, in order
    or not, a gap, a duplicate) with charsets that are known, unknown, undecodable and made of the
    bytes of a header, ``_assemble`` gives what the old reader (``old_assemble``, verbatim) gave;
    only the charsets with a NUL in them, which raised, are read now (as an unknown one)."""
    from pyexchangeserver.content import headerguard

    rng = random.Random(seed)
    charsets = [
        "utf-8", "us-ascii", "iso-8859-1", "utf-7", "utf-16", "rot13", "bogus", "", "x" * 300,
        "UTF-8", "windows-1252", "idna", "\udce9", "utf\udcff-8", "\x01", "a b",
    ]  # fmt: skip
    answered = raised = 0
    for _ in range(3000):
        charset = rng.choice([*charsets, *(f"{c}{NUL}" for c in charsets[:4]), NUL])
        items = []
        for number in rng.sample(range(0, 5), rng.randrange(1, 4)):
            extended = rng.random() < 0.7
            text = rng.choice(
                ["abc", "%41%42", "%E3%81%82", "%2B2D3-", "a%", "%ff%fe", "", "caf%C3%A9"]
            )
            items.append(headerguard._Item(number, extended, text, charset))
        try:
            old = old_assemble(list(items))
        except ValueError:
            raised += 1
            assert NUL in charset
            assert isinstance(headerguard._assemble(list(items)), str)
            continue
        answered += 1
        assert headerguard._assemble(list(items)) == old, (charset, items)
    assert answered > 2000 and raised > 100, (answered, raised)


# -- the readers of a message ----------------------------------------------------------------


def readers() -> dict[str, Callable[[bytes], object]]:
    """Every function of the server that reads the parameters of a message's headers, by the name it
    goes by: the reading of the message, the door's reading and check, the header block alone, the
    registry's, the iMIP reader, the TNEF finder and the planner of its expansion, reparse-mail's
    reading, the compat32 check, and what the DMARC collector and the OOF guards read with."""
    from pyexchangeserver import dmarc_reports
    from pyexchangeserver.admin.reparse import delivery_reading
    from pyexchangeserver.content import imip
    from pyexchangeserver.content.mime import parse_header_block
    from pyexchangeserver.content.reading import MessageReading

    def registry(raw: bytes) -> list[object]:
        tree = parse_bytes(raw, DEFAULT_POLICY)
        found: list[object] = []
        for part in tree.walk():
            found += [
                part.get_content_type(), part.get_boundary(), part.get_filename(),
                part.get_content_charset(), part.get_content_disposition(), part.get_params(),
                part.get_param("title"), part.get_param("name"),
            ]  # fmt: skip
        return found

    return {
        "parse_message": parse_message,
        "parse_header_block": parse_header_block,
        "MessageReading.of": MessageReading.of,
        "the door's reading, with the check": lambda raw: MessageReading.of(
            raw, limits=DEFAULT_LIMITS
        ),
        "parse_checked": lambda raw: parse_checked(raw, DEFAULT_LIMITS, factory=DecodedMessage),
        "HeaderLimits.check": DEFAULT_LIMITS.check,
        "HeaderLimits.check, a tight entity limit": HeaderLimits(max_parts=2).check,
        "the registry, every parameter read": registry,
        "the iMIP reader": imip.read_calendar,
        "the TNEF finder": tnef.top_level_tnef,
        "the planner of the expansion": lambda raw: tnefmime._parse(raw, 0, len(raw)),
        "reparse-mail's reading": delivery_reading,
        "the DMARC collector's reader": lambda raw: list(dmarc_reports.report_payloads(raw)),
    }


@pytest.mark.parametrize("reader", list(readers()))
def test_no_reader_of_a_message_raises_for_a_charset_name_that_cannot_be_used(reader: str) -> None:
    """FAILS on ac88408 for every reader of the table but the TNEF finder, whose look at the bytes
    for a literal ``tnef`` or ``winmail.dat`` answered before any header was read (the parse of a
    header raised the ValueError). Every shape of the class, every name: the reader answers (or
    refuses, with a limit)."""
    read = readers()[reader]
    raised: list[str] = []
    for shape, make in SHAPES3.items():
        for name, charset in UNUSABLE.items():
            try:
                read(make(charset))
            except MessageLimitError:
                pass  # (a refusal is an answer: the tight limit refuses the three parts)
            except Exception as failure:  # noqa: BLE001 - the fault
                raised.append(f"{shape} / {name}: {type(failure).__name__}: {str(failure)[:40]}")
    assert raised == []


def test_the_dmarc_collector_reads_a_report_whose_file_name_has_a_nul_charset() -> None:
    """FAILS on ac88408 (compat32's ``get_filename``: a bare ValueError out of the generator, which
    ends the collector's run for the whole mailbox, and anyone may mail it). The report is found,
    under the raw name."""
    from pyexchangeserver import dmarc_reports

    raw = with_leaf(
        [
            "Content-Type: application/xml",
            f"Content-Disposition: attachment; filename*=us-ascii{NUL}''r%41.xml",
        ],
        body="<feedback/>",
    )
    assert [(name, doc) for name, doc in dmarc_reports.report_payloads(raw)] == [
        ("rA.xml", b"<feedback/>")
    ]


def test_the_tnef_expansion_of_a_message_with_such_a_charset_is_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 (the message could not be delivered). A winmail.dat whose file name has a
    NUL in its charset is unwrapped like any other, and the clients that read MIME are served the
    expansion of the stored bytes (``tnefmime`` reads the same parameter)."""
    from pyexchangeserver.compose import served_mime

    raw = one_entity(OCTET, disposition=f"attachment; filename*=us-ascii{NUL}''win%6Dail.dat")
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        stored = sc.store(env, raw, SpecialFolder.INBOX, BOB)
        assert rows_of(env, BOB) == [("Notes", [REPORT_ROW])]
        with session_scope(env.factory) as session:
            item = session.get(Item, stored.id)
            assert item is not None
            served = served_mime(item)
            assert served is not None and served != item.mime_blob
            message = message_from_bytes(served, policy=stdlib_policy.default)
            assert [p.get_filename() for p in message.iter_parts() if p.get_filename()] == [
                "report.pdf"
            ]


#: A test that plants a stored message runs on a row in the blob store's form and on one in the
#: previous release's (``kept`` writes it as the current code does, and
#: ``to_legacy`` makes the database the previous release's).
FORMS = pytest.mark.parametrize("form", ["new", "legacy"])


def kept(factory: Any, item_id: int, raw: bytes, form: str) -> None:
    """The stored MIME of the item ``item_id`` replaced by ``raw``, byte for byte, as a path that
    does not read its header keeps it; for ``form`` "legacy", in the previous release's form."""
    with session_scope(factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        item.mime_blob = raw
    if form == "legacy":
        to_legacy(factory)


@FORMS
def test_reparse_mail_reads_a_stored_message_whose_header_has_such_a_charset(
    form: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 (``plan_message`` skips the message: ``cannot be parsed (ValueError)``). A
    message stored before the item, with the parameter in a header no earlier reader read, is read
    by reparse-mail like any other: its file is the one the name gives."""
    from pyexchangeserver.admin import reparse

    benign = single_part("text/plain", subject="Benign")
    stored_bytes = SHAPES3["the disposition of a leaf"]("us-ascii\x00")
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        stored = sc.store(env, benign, SpecialFolder.INBOX, BOB)
        kept(env.factory, stored.id, stored_bytes, form)  # (as an earlier version kept it)
        with session_scope(env.factory) as session:
            item = session.get(Item, stored.id)
            assert item is not None
            snap = reparse.snapshot(item, item.folder)
            assert snap is not None
            plan = reparse.plan_message(snap)
            assert plan.skip is None, plan.skip
            assert plan.parsed is not None
            assert [(a.name, a.content_type) for a in plan.parsed.attachments] == [
                ("fA.pdf", "application/pdf")
            ]


def scrubbed(node: Any) -> Any:
    """A served-bytes dump with each [length, digest] of some bytes as its length: the MIME of the
    message with the NUL in its charset name and of the one with a letter there differ in a byte,
    and nothing else may."""
    if (
        isinstance(node, list)
        and len(node) == 2
        and isinstance(node[0], int)
        and isinstance(node[1], str)
        and re.fullmatch(r"[0-9a-f]{20}", node[1])
    ):
        return node[0]
    if isinstance(node, dict):
        return {key: scrubbed(value) for key, value in node.items()}
    if isinstance(node, list):
        return [scrubbed(value) for value in node]
    return node


def what_a_client_is_told(entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The facts of a served message that do not hold the bytes of its MIME (a header's value, the
    body of a Type 4 sync): the subject, the lists, the files."""
    ews, eas, web = entries["ews"], entries["eas"], entries["web"]
    return {
        "ews": {
            key: scrubbed(ews.get(key))
            for key in (
                "Subject",
                "HasAttachments",
                "Importance",
                "Sensitivity",
                "ConversationTopic",
                "DisplayTo",
                "attachments",
                "ToRecipients",
                "From",
            )
        },  # fmt: skip
        "eas": [scrubbed(item) for item in eas["sync"] if item[0] not in ("AirSyncBase:Body",)],
        "web": scrubbed(web["files"]),
    }


@pytest.mark.no_schema_validation  # (a NUL in a served text is the point; the server strips it)
@FORMS
@pytest.mark.parametrize("shape", list(SHAPES3))
async def test_every_client_read_of_a_stored_message_with_such_a_charset_answers(
    shape: str, form: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 for the shapes with the NUL in the type of the message itself or in its
    boundary (EWS GetItem and EAS Sync and Fetch answered HTTP 500 for such a stored message), and
    passes for those with it in a header of a part, which no handler reads. Everything the handlers
    serve for a stored message (``tests/support/served_bytes.py``): no answer is an error, and what
    a client is told (the subject, the lists, the files) is what the same message tells with an
    unknown charset where the NUL is."""
    import served_bytes

    make = SHAPES3[shape]
    charset = "us-ascii\x00"
    dumps = {}
    for name, bytes_ in (("nul", make(charset)), ("unknown", make(unknown_twin(charset)))):
        (tmp_path / name).mkdir()
        with sc.scenario_world(tmp_path / name, monkeypatch) as (env, _logs):
            # (the item as a path that did not read the header, or an earlier version, kept it: its
            # rows are the reading of the unknown charset, its MIME holds the name)
            stored = sc.store(env, make(unknown_twin(charset)), SpecialFolder.INBOX, BOB)
            kept(env.factory, stored.id, bytes_, form)
            dumps[name] = await served_bytes.dump_served(env.factory, env.read_factory)
    assert errors_of(dumps["nul"]) == [], shape
    assert errors_of(dumps["unknown"]) == [], shape
    served = served_entries(dumps["nul"])
    assert served["ews"]["Subject"] == "Fault three"
    assert served["eas"]["sync"], "the item was synced"
    assert what_a_client_is_told(served) == what_a_client_is_told(served_entries(dumps["unknown"]))


async def test_the_relay_sends_a_message_with_such_a_charset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 (the message is not taken in: the ValueError of the door). The outbound
    relay sends a message submitted with the NUL in its type to its remote recipient, DKIM-signed,
    and the far end verifies the signature (the relay reads the stored message in pieces)."""
    import served_bytes

    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        assert await tried("SMTP 587/465", env, ROOT_NUL) == ACCEPTED["SMTP 587/465"]
        facts = await served_bytes.relay_wire(env.factory, env.read_factory)
    assert [(f["recipients"], f["dkim"]) for f in facts] == [([CAROL], True)]


@pytest.mark.parametrize("action", ["forward", "forwardAsAttachment", "redirect"])
@pytest.mark.parametrize(
    "shape", ["a root type parameter", "the disposition of a leaf", "the boundary itself"]
)
async def test_a_rule_sends_on_a_message_with_such_a_charset(
    action: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 (the ValueError of the door: the message is not taken in, so no rule
    runs). A rule of the recipient that forwards, forwards as an attachment or redirects the
    message sends it on, and the relay delivers one message to the rule's address (the rule reads
    the stored message again, for the copy it sends). A forward is a new message of the owner's and
    is DKIM-signed; a redirect of this mail from outside carries the sender's message byte for byte,
    so our key does not vouch for it (relay: a rule's redirect of outside mail is not DKIM-signed
    with our key)."""
    import served_bytes

    raw = SHAPES3[shape]("us-ascii\x00")
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        answer = await sc.inbound(env, raw, rule=(BOB, action, CAROL))
        assert answer["answer"][-1] == "250 Message accepted for delivery"
        facts = await served_bytes.relay_wire(env.factory, env.read_factory)
    signed = None if action == "redirect" else True
    assert [(f["recipients"], f["dkim"]) for f in facts] == [([CAROL], signed)]


# -- the doors -------------------------------------------------------------------------------

ROOT_NUL = SHAPES3["a root type parameter"]("us-ascii\x00")
BOUNDARY_NUL = SHAPES3["the boundary itself"]("\x00")
LEAF_NUL = SHAPES3["the disposition of a leaf"]("us-ascii\x00")


@pytest.mark.parametrize("message", ["ROOT_NUL", "BOUNDARY_NUL", "LEAF_NUL"])
@pytest.mark.parametrize("door", DOORS)
async def test_a_message_with_such_a_charset_is_taken_in_at_every_door(
    door: str, message: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 at every door (the ValueError: out of the SMTP handlers, HTTP 500 on EAS and
    EWS, out of the web's send). The message is taken in with the door's usual answer and filed for
    the recipient; the file the name gives is its attachment."""
    raw = {"ROOT_NUL": ROOT_NUL, "BOUNDARY_NUL": BOUNDARY_NUL, "LEAF_NUL": LEAF_NUL}[message]
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        assert await tried(door, env, raw) == ACCEPTED[door]
        expected = [("fA.pdf", "application/pdf", 1)] if message == "LEAF_NUL" else []
        assert rows_of(env, BOB) == [("Fault three", expected)]


@pytest.mark.parametrize("door", DOORS)
async def test_the_same_message_over_the_entity_limit_is_still_refused(
    door: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passes on ac88408 for the doors fixed earlier (a refusal with the NUL in the root type:
    554 5.6.0, Status 120, ErrorMessageSizeExceeded), and FAILS for the web (its second reading,
    after a refusal, raised the ValueError). Now every door refuses it, as it refused one without
    the NUL."""
    from pyexchangeserver.content.headerguard import MIME_PARTS_REPLY

    raw = six(f"multipart/mixed; boundary=XX; title*=us-ascii{NUL}'en'x", parts=600)
    refused = {
        "SMTP 25 inbound": "['250 OK', '554 5.6.0 MIME structure exceeds the limit']",
        "SMTP 25 authenticated": MIME_PARTS_REPLY,
        "SMTP 587/465": MIME_PARTS_REPLY,
        "EAS SendMail": "status 120",
        "EWS CreateItem": "ErrorMessageSizeExceeded",
        "web Send": "refused: The message headers are too long.",
    }
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        assert await tried(door, env, raw) == refused[door]
        assert rows_of(env, BOB) == []


# -- any header: a fuzz of the parameters of Content-Type and Content-Disposition -------------

FRAGMENTS = [
    ";", "; ", "=", "*", "*0", "*1", "*0*", "*1*", "'", "''", "%41", "%", "%ff", "%e3%81", '"',
    "\\", "(", ")", "(c)", ",", " ", "\t", "\r\n ", NUL, "\x01", "\x7f", "\udcff", "\udce9", "é",
    "日本",
    "us-ascii", "utf-8", "utf-7", "rot13", "bogus", "x", "y", "XX", "name", "filename", "title",
    "boundary", "charset", "=?utf-8?q?a?=", "=?utf-8?q?=00?=", "=?utf-8\x00?q?a?=", "=?x?b?AAAA?=",
    "text/plain", "multipart/mixed", "message/rfc822", "a" * 600,
]  # fmt: skip


#: The grammar of the other half of the fuzz: parameters in the forms RFC 2231 gives them (plain,
#: quoted, extended with a charset and a language, in numbered sections, a name written both
#: ways), with a charset name that no codec is asked for among the usable ones.
PARAMETER_NAMES = ["x", "title", "boundary"]
FUZZ_CHARSETS = ["us-ascii", "utf-8", "UTF-8", "us-ascii" + NUL, NUL, "x" + NUL + "y", "", "bogus"]
FUZZ_LANGUAGES = ["", "en", NUL, "en" + NUL]
FUZZ_VALUES = ["", "a", "XX", "f%41.txt", "%ff", "%e3%81", "%00", "x" + NUL, "é", "a" * 40]


def fuzz_parameter(rng: random.Random, name: str) -> str:
    """One parameter of a header, written in one of the forms of the grammar."""
    value = rng.choice(FUZZ_VALUES)
    extended = f"{rng.choice(FUZZ_CHARSETS)}'{rng.choice(FUZZ_LANGUAGES)}'{value}"
    return rng.choice(
        [
            f"{name}={value}",
            f'{name}="{value}"',
            f"{name}*={extended}",
            f"{name}*={value}",
            f"{name}*0={value}",
            f"{name}*0*={extended}",
            f"{name}*1={value}",
            f"{name}*1*={value}",
            f"{name}*2*={value}",
        ]
    )


def fuzz_fields(rng: random.Random) -> tuple[str, str, str]:
    """The Content-Type of a multipart (the root), a Content-Type and a Content-Disposition value:
    each ends with parameters, in the forms of the grammar above (a name that is written twice
    often is written in two forms) or made of fragments of what a parameter is made of:
    separators, section numbers and stars, quotes, escapes, comments, NULs, 8-bit bytes (as the
    surrogates the parser makes of them), encoded words, charset names and long runs."""

    def tail() -> str:
        if rng.random() < 0.6:
            return "; ".join(
                fuzz_parameter(rng, rng.choice(PARAMETER_NAMES)) for _ in range(rng.randrange(1, 5))
            )
        return "".join(rng.choice(FRAGMENTS) for _ in range(rng.randrange(0, 12)))

    return (
        "multipart/mixed; boundary=XX" + rng.choice(["; ", ";"]) + tail(),
        rng.choice(
            ["multipart/mixed", "multipart/mixed; boundary=XX", "text/plain", "message/rfc822"]
        )
        + rng.choice(["; ", ";", " "])
        + tail(),
        rng.choice(["attachment", "inline", "attachment; filename=f.txt"])
        + rng.choice(["; ", ";"])
        + tail(),
    )


#: A NUL in the charset position of an extended parameter (``name*=charset<NUL>'language'value``):
#: the header the registry of ac88408 raised a ValueError on.
NUL_CHARSET_PARAMETER = re.compile(r"\*\d*\*?=[^';]*\x00[^';]*'")


@pytest.mark.parametrize("seed", [1, 2])
def test_nothing_but_a_refusal_comes_out_of_a_reader_for_any_parameter(seed: int) -> None:
    """FAILS on ac88408 (the ValueError of a NUL in a charset name, the TypeError of a parameter
    written in two forms: both are in the headers of the fuzz, and the test counts them). A fuzz
    of the parameters of a Content-Type and a Content-Disposition, on the root and on a part of a
    multipart: the reading of the message, the reading with the door's check on its way, the check
    itself and the door's count all answer, or refuse with a limit; none raises. (The headers are
    read by the server's own reader; the standard library's is not asked.)"""
    from pyexchangeserver.content.reading import MessageReading

    rng = random.Random(seed)
    refused = answered = compat32_fault = nul_charset = 0
    raised: collections.Counter[str] = collections.Counter()
    for _ in range(300):
        root_type, content_type, disposition = fuzz_fields(rng)
        fields = [f"Content-Type: {content_type}", f"Content-Disposition: {disposition}"]
        raws = [
            with_leaf(fields),  # (the fields on the one leaf of a multipart)
            with_leaf(["Content-Type: text/plain"], container=tuple(fields[1:])),
            with_leaf(["Content-Type: text/plain"], root=root_type),  # (the root's own type)
            (head("Fuzz", 8) + "\r\n".join(fields) + "\r\n\r\nx\r\n").encode(
                "utf-8", "surrogateescape"
            ),  # (the fields on a single-part message)
        ]
        for raw in raws:
            # (the fuzz is no stand-in for the faults: compat32 raises out of the check of ac88408
            # for some of its headers, and a NUL stands in the charset position of others)
            try:
                old_check(raw, HeaderLimits())
            except MessageLimitError:
                pass
            except (TypeError, ValueError):
                compat32_fault += 1
            nul_charset += bool(
                NUL_CHARSET_PARAMETER.search(raw.decode("utf-8", "surrogateescape"))
            )
            for call in (
                parse_message,
                lambda raw: MessageReading.of(raw, limits=HeaderLimits(max_parts=2)),
                lambda raw: HeaderLimits().check(raw),
                lambda raw: HeaderLimits(max_parts=2).check(raw),
                lambda raw: parse_checked(raw, HeaderLimits(max_parts=2), factory=DecodedMessage),
            ):
                try:
                    call(raw)
                    answered += 1
                except MessageLimitError:
                    refused += 1
                except Exception as failure:  # noqa: BLE001 - the faults
                    raised[type(failure).__name__] += 1
    assert not raised, raised
    assert answered > 2000 and refused > 100, (answered, refused)
    assert compat32_fault >= 30 and nul_charset >= 100, (compat32_fault, nul_charset)


# -- the same rule one parameter over: the charset a text part declares ---------------------


@pytest.mark.parametrize("door", DOORS)
async def test_a_declared_charset_that_cannot_be_used_is_taken_in_at_every_door(
    door: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAILS on ac88408 at every door (``_decode_text`` raised the ValueError of a charset with a
    NUL in its name, out of the delivery of the message). The text part's charset is an unknown
    one: the message is taken in with the door's usual answer, and its body is read as UTF-8 or
    Latin-1."""
    raw = (
        head("Fault three", 6).encode()
        + b'Content-Type: text/plain; charset="utf-8\x00"\r\n'
        + b"Content-Transfer-Encoding: 8bit\r\n\r\n"
        + "café au lait\r\n".encode()
    )
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        assert await tried(door, env, raw) == ACCEPTED[door]
        with session_scope(env.factory) as session:
            body = session.scalar(
                select(Item.body)
                .join(Folder)
                .where(Folder.special_role == SpecialFolder.INBOX.value)
            )
        assert body is not None and body.startswith("café au lait")


@pytest.mark.parametrize("name", list(UNUSABLE))
def test_a_declared_charset_that_cannot_be_used_is_an_unknown_charset(name: str) -> None:
    """FAILS on ac88408 (``_decode_text`` caught the LookupError and the UnicodeDecodeError of a
    charset, and the ValueError of one with a NUL in its name, which is neither, ended the reading:
    the function says it never raises). The body of a part reads as it does under an unknown
    charset (UTF-8 if the bytes are, else Latin-1), in a part, in a single-part message, in a
    calendar part (the iMIP reader) and in a message whose raw 8-bit header is decoded with it."""
    from pyexchangeserver.content import imip

    charset = UNUSABLE[name]
    twin = unknown_twin(charset)

    def text_part(cs: str, body: bytes = "café".encode()) -> bytes:
        return (
            head("Fault three", 6).encode()
            + f'Content-Type: text/plain; charset="{cs}"\r\n'.encode("latin-1")
            + b"Content-Transfer-Encoding: 8bit\r\n\r\n"
            + body
            + b"\r\n"
        )

    nul, other = text_part(charset), text_part(twin)
    assert parse_message(nul).body_text == parse_message(other).body_text == "café\r\n"
    latin = text_part(charset, "café".encode("latin-1"))
    assert parse_message(latin).body_text == parse_message(text_part(twin, b"caf\xe9")).body_text

    calendar = (
        head("Invite", 7).encode()
        + f'Content-Type: text/calendar; method=REQUEST; charset="{charset}"\r\n\r\n'.encode(
            "latin-1"
        )
        + b"BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nEND:VCALENDAR\r\n"
    )
    assert imip.read_calendar(calendar) == imip.read_calendar(
        calendar.replace(charset.encode(), twin.encode())
    )

    eight_bit = (
        b"From: Alice <alice@example.com>\r\nTo: bob@example.com\r\nSubject: caf\xe9\r\n"
        b"Message-ID: <k23-8@example.com>\r\nDate: Wed, 14 Oct 2026 10:00:00 +0000\r\n"
        b"MIME-Version: 1.0\r\n"
        + f'Content-Type: text/plain; charset="{charset}"\r\n\r\ncaf\xe9\r\n'.encode("latin-1")
    )
    twin_bytes = eight_bit.replace(charset.encode("latin-1"), twin.encode("latin-1"))
    assert parse_message(eight_bit) == parse_message(twin_bytes)


# END OF PART 3
