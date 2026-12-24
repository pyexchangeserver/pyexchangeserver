"""Inbound SMTP delivery (aiosmtpd handler).

Accepts mail for *local* recipients only (not an open relay), delivers each into
the recipient's Inbox (the message is read once by :func:`prepare_delivery`, before the
write transaction, and filed for each recipient by :func:`store_delivery`), and fires the
notification bus so a waiting Ping wakes. DB work runs in a thread; bus notifications run on
the loop.

A delivery holds one copy of the message beside the one aiosmtpd handed over, and not three: every
change it makes is a change to the header block (:class:`SplitMessage`), DKIM and ARC are verified
over the body in pieces (:mod:`~pyexchangeserver.smtp.instream`), the message that is stored is made
once, after the last of them, and the original is let go of then (:class:`Handoff`).
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime, getaddresses
from functools import partial
from typing import Any, overload

import authres
import dkim
import dns.exception
import dns.rdatatype
import dns.resolver
import spf
from aiosmtpd.smtp import Session as SmtpSession
from publicsuffixlist import PublicSuffixList
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..adminops import probes
from ..config import Config
from ..content.headerguard import (
    COMPAT32_POLICY,
    DEFAULT_LIMITS,
    DEFAULT_POLICY,
    LINEAR_READ_CHARS,
    parse_headers,
)
from ..content.headers import (
    AUTHRES_HEADER_LIMIT,
    AuthresBudget,
    authserv_id_claim,
    fallback_authserv_id,
    group_header_lines,
    header_block_bounds,
    header_group_name,
    normalize_authserv_id,
    split_header_lines,
    strip_header,
    strip_header_fields,
)
from ..content.mime import parse_header_block, straighten_headers_off_the_loop
from ..content.reading import MessageReading
from ..delivery import prepare_delivery, store_delivery
from ..eas.notify import Key, NotificationBus
from ..mailaddr import canonical_address, domain_a_label, split_address
from ..rspamd import RspamdClient, SpamVerdict, forward_confirmed_rdns, stamp_spam_headers
from ..slotsteps import Steps, need_slot, run_blocking, run_steps
from ..store import (
    Mailbox,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    session_scope,
    user_by_address,
)
from ..store.blobstore import Mime
from ..store.forwarders import list_forwarders
from ..store.service import folder_by_role
from .auth import (
    Handoff,
    authenticated_identity,
    log_accepted,
    read_and_check,
    sender_authorized,
    submit_as_steps,
)
from .diagnostics import SessionExceptionLogging
from .diskguard import DiskGuard
from .duplicates import Fingerprint, already_delivered
from .forwarders import envelope_matches, provider_of, provider_table, provider_vouches
from .greylist import DEFAULT_MIN_WAIT, Greylister
from .helo import FORGED_HELO_REPLY, HeloGuard, local_address
from .instream import PieceDKIM, dkim_view
from .instream import arc_verify as arc_verify_in_pieces
from .limits import SmtpGuard, guard_connection
from .srs import SrsBadHash, SrsExpired, SrsMalformed, is_srs, srs_reverse
from .submission import resolve_authserv_id

log = logging.getLogger(__name__)

# The DATA reply for a message rspamd says to `reject`. 550 5.7.1 (RFC 3463: delivery not
# authorized, message refused) is permanent, so the sending MTA bounces to its own sender; no
# detail of the verdict is given away.
SPAM_REJECT_REPLY = "550 5.7.1 Message rejected as spam"

# Bounds every individual DNS round trip issued by the inbound-auth pipeline
# (SPF/DKIM/DMARC). Post-cutover the queried domains are attacker-chosen, so
# a slow/unresponsive authoritative resolver must never hold a shared-executor
# thread open indefinitely.
DNS_LOOKUP_TIMEOUT = 5.0

# --- Untrusted-value sanitization for AR method strings + Received ----------
#
# Every value this module stamps into an Authentication-Results method string
# (RFC 8601) or the Received trace line (RFC 5321 §4.4) is attacker-influenced
# to some degree: the EHLO/HELO argument and MAIL FROM come straight off the
# wire, and the DKIM `d=`/ARC-Seal `d=`/DMARC `p=` values come from content or
# DNS records an adversary fully controls. Building those headers by directly
# interpolating such a value (as this module used to) lets it inject header
# structure — a `;` opens a new, forged Authentication-Results result clause;
# a `(`/`)` closes/opens an RFC 5322 comment early — that a downstream parser
# (including this codebase's own, via `authres`, in `_outermost_aar_dmarc_pass`
# above and `smtp/submission.py::_arc_seal`) cannot distinguish from a verdict
# WE actually vouch for. Every call site below renders through one of the two
# helpers in this section instead, so no future call site can forget to.

# Bounds any single sanitized property value's rendered length — an absurdly
# long HELO/MAIL FROM/DKIM `d=`/etc. must not be able to bloat the stored
# Authentication-Results header without limit. A few hundred characters is
# already far more than any legitimate domain/address needs (RFC 5321
# §4.5.3.1.2 caps a domain at 255 octets; addresses are smaller still).
MAX_PVALUE_LENGTH = 250

# RFC 8601 §2.2's `pvalue` grammar (via RFC 5451, which it inherits verbatim):
#
#     pvalue = [ [ local-part ] "@" ] domain-name / value
#     value  = token / quoted-string
#
# where `token`/`tspecials` are RFC 2045's (space and the RFC 2045 tspecials
# `()<>@,;:\"/[]?=` excluded). `_RFC2045_TOKEN_RE` matches that `token`
# production exactly as the `authres` dependency's own parser/serializer do
# (`authres.core.RFC2045_TOKEN_PATTERN`) — deliberately reusing the same
# character class the project's OWN AR parser already treats as safe, rather
# than inventing a second definition that could drift from it.
_RFC2045_TOKEN_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`{|}~-]+$")

# The `[ local-part ] "@" domain-name` half of `pvalue` — restricted to a
# local-part and domain built only of RFC 2045 token characters (plus the "."
# a domain name needs), so the WHOLE string is unambiguous to a downstream
# parser with no quoting required (the common case: `smtp.mailfrom=` and
# `smtp.helo=` render an address/domain this shape essentially always). A
# value with a "@" that does NOT fit this safe shape (e.g. an attacker's
# local-part containing "; dkim=pass ...") falls through to the quoted-string
# branch below like any other unsafe value — it is NOT special-cased to be
# emitted raw just because it contains "@".
_SAFE_ADDR_SPEC_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`{|}~-]+@[A-Za-z0-9.-]+$")


def _safe_pvalue(value: str) -> str:
    """Render an untrusted string as an RFC 8601 §2.2 ``pvalue`` that cannot
    be mistaken for header structure by a downstream parser.

    Already-safe input (a bare RFC 2045 ``token``, or a ``local@domain``
    address built only of token/domain-safe characters) is returned
    UNCHANGED — this is a byte-identical no-op on every ordinary
    HELO/MAIL FROM/``d=`` value, which is what the existing tests and every
    real-world header exercise.

    Anything else is rendered as an RFC 5322 ``quoted-string``: ``\\`` and
    ``"`` are backslash-escaped (the two characters that would otherwise let
    the value break out of its own quotes), and CR/LF/NUL are dropped outright
    (a ``quoted-string``'s ``qcontent`` cannot legally contain them, and
    letting one through would either fold the header somewhere unintended or
    smuggle a raw NUL into stored mail). This is exactly the shape ``authres``
    itself parses back out as a single ``pvalue`` — a quoted-string is
    terminated by its own closing ``"``, so injected ``;``/``(``/``)``
    characters inside it read as inert quoted text, never as the start of a
    new result clause or comment. Verified directly against this project's
    own ``authres`` dependency: ``authres.parse_value`` on
    ``spf=pass smtp.mailfrom="x; dkim=pass header.d=paypal.com"@evil.com``
    yields exactly one ``spf`` result and no injected ``dkim`` result.

    Bounded to :data:`MAX_PVALUE_LENGTH` before anything else, so neither the
    safety check nor the quoting can be defeated (or the header bloated) by
    an absurdly long input.
    """
    value = value[:MAX_PVALUE_LENGTH]
    if _RFC2045_TOKEN_RE.match(value) or _SAFE_ADDR_SPEC_RE.match(value):
        return value
    sanitized = re.sub(r"[\r\n\x00]", "", value)
    escaped = sanitized.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


# RFC 5321 §4.4's Received "From" clause names a "From-domain" — in this
# codebase's minimal Received line, either the FQDN a HELO/EHLO argument is
# supposed to be, or (for `peer_ip`) the literal address inside its brackets.
# Both grammars (`Domain` / address literal, RFC 5321 §4.1.2) are built only
# from letters, digits, ``.``, ``-`` and, for an address literal, ``:``/``[``/
# ``]`` — so a value containing anything OUTSIDE that character set cannot be
# a legitimate FQDN/address-literal in this position (an EHLO/HELO argument,
# per aiosmtpd's `smtp_HELO`/`smtp_EHLO`, is the verbatim command argument:
# anything but CR/LF is legal there). Bounded to RFC 5321 §4.5.3.1.2's
# 255-octet domain-name limit.
#
# `_safe_received_token` (below) treats any such value as unusable WHOLESALE,
# replacing the ENTIRE value with the literal token ``invalid`` rather than
# filtering out just the unsafe characters and keeping the rest — see that
# function's docstring for why a filtered-but-still-glued-together remainder
# is a worse outcome than an honest, unambiguous sentinel, even though both
# are equally injection-safe.
MAX_HELO_LENGTH = 255
_UNSAFE_RECEIVED_CHARS_RE = re.compile(r"[^A-Za-z0-9.\-_:\[\]]")


def _safe_received_token(value: str | None) -> str:
    """Render ``value`` (a HELO/EHLO argument or a peer IP) safe for
    :func:`_received_header`'s ``From-domain``/address-literal position.

    ``None``/empty input degrades to the literal ``unknown`` — RFC 5321's own
    placeholder for "the sender's identity could not be determined" — exactly
    matching the pre-existing ``helo or 'unknown'`` behavior. Any OTHER input
    containing so much as ONE character outside the safe set
    (:data:`_UNSAFE_RECEIVED_CHARS_RE`) is replaced WHOLESALE with the
    literal token ``invalid`` — never surgically filtered down to just its
    safe characters.

    That is a deliberate choice, not the cheaper option: a filtered result is
    a strict SUBSEQUENCE of attacker-chosen bytes, which is syntactically
    inert (no character survives that could reopen header structure) but can
    still spell something semantically MISLEADING. A crafted HELO
    ``evil.example; dkim=pass header.d=paypal.com`` filters down to
    ``evil.exampledkimpassheader.dpaypal.com`` — a string with no injection
    in it anywhere, but one that a human skimming a Received chain, or a tool
    doing substring matching over one, could easily misread as a domain
    ending in ``paypal.com`` that was never actually involved in delivering
    the message. The discarded bytes are attacker-chosen garbage with no
    forensic value to begin with (they were never a real domain to begin
    with, just something shaped to look like one once the dangerous
    characters were gone), so there is nothing worth preserving by filtering
    — replacing the whole value trades a fabricated-looking string for an
    honest ``invalid`` sentinel that cannot be mistaken for real trace
    information. ``unknown`` stays reserved for the absent/empty case
    specifically so the two situations ("no HELO presented" vs. "a HELO was
    presented but is unusable") remain distinguishable to anyone reading a
    Received chain.

    `peer_ip` gets the identical treatment even though it is sourced from the
    OS socket layer, not attacker-suppliable text the way HELO is:
    belt-and-braces, and a no-op on it either way, since a real IPv4/IPv6
    address is already built entirely from this same character set.

    Bounded to :data:`MAX_HELO_LENGTH` before the safety check, so an
    absurdly long input can neither bloat the header nor be used to probe
    around the check.

    This is a byte-identical no-op on any ordinary HELO (a plain FQDN) or IP
    address — exactly what the existing tests and real-world traffic use.
    """
    if not value:
        return "unknown"
    truncated = value[:MAX_HELO_LENGTH]
    if _UNSAFE_RECEIVED_CHARS_RE.search(truncated):
        return "invalid"
    return truncated


# --- Inbound-auth stamping primitives ------------------------
#
# Pure module-level functions, DNS-free, not yet wired into `_deliver` (that
# happens later, gated behind `PYEXCHANGE_INBOUND_AUTH`). Until then
# these are dead-code helpers: unit-testable in isolation, byte-identical
# no-op on the live delivery path.


def _authentication_results(authserv_id: str, methods: list[str]) -> str:
    """Hand-rolled RFC 8601 ``Authentication-Results`` header (no ``authres`` dep).

    An empty ``methods`` list renders the RFC 8601 "no authentication methods
    attempted" form (``; none``).
    """
    if not methods:
        return f"Authentication-Results: {authserv_id}; none"
    return f"Authentication-Results: {authserv_id}; " + "; ".join(methods)


def _received_header(helo: str | None, peer_ip: str | None, authserv_id: str, now: datetime) -> str:
    """Minimal RFC 5321 trace line.

    ``None`` inputs degrade to the literal ``unknown`` rather than raising.
    ``helo`` and ``peer_ip`` are both rendered through
    :func:`_safe_received_token` — ``helo`` in particular is the verbatim
    EHLO/HELO argument (aiosmtpd's ``smtp_HELO``/``smtp_EHLO`` assign the
    whole command argument string, which may contain spaces/``;``/``(``/``)``
    — anything but CR/LF, which the line-based command grammar excludes), so
    interpolating it raw would let a crafted HELO forge trailing header-like
    text onto this trace line. A no-op on any ordinary HELO/IP.
    """
    safe_helo = _safe_received_token(helo)
    safe_peer_ip = _safe_received_token(peer_ip)
    return (
        f"Received: from {safe_helo} ([{safe_peer_ip}]) "
        f"by {authserv_id} with ESMTP; {format_datetime(now)}"
    )


# Re-exported under its historical private name: this module used to define
# its OWN copy of the CFWS-aware authserv-id tokenizer fallback (moved to
# :mod:`pyexchangeserver.content.headers` — see that module's docstring for
# why, and :func:`_strip_own_authres`'s docstring below for what it now
# shares). Nothing in this module calls it directly any more (only
# :func:`~pyexchangeserver.content.headers.header_group_authserv_id` does,
# internally) — this binding exists purely so
# ``pyexchangeserver.smtp.inbound._fallback_authserv_id`` keeps resolving,
# unchanged, for any existing caller/test using that name.
_fallback_authserv_id = fallback_authserv_id


def _strip_own_authres(content: bytes, authserv_id: str) -> bytes:
    """Remove any pre-existing ``Authentication-Results`` header bearing OUR
    ``authserv_id`` (RFC 8601 §5 anti-spoof requirement).

    A receiver MUST strip incoming ``Authentication-Results`` headers whose
    authserv-id matches its own before adding its own — otherwise a sender
    can forge one (``Authentication-Results: <our-id>; spf=pass ...``) and
    have it survive delivery indistinguishable from our real verdict. This
    includes a sender naming our authserv-id via the OTHER half of RFC 8601
    §2.2's ``value = token / quoted-string`` grammar (``"<our-id>"``, a
    quoted-string — legal syntax, not just the unquoted-token spelling every
    RFC 8601 example happens to use) or with a single trailing ``.`` appended
    (``<our-id>.``) purely to evade an exact-string match — both normalized
    away by :func:`~pyexchangeserver.content.headers.normalize_authserv_id`
    (see its docstring for the quoted-pair handling and why the trailing-dot
    case is deliberate conservatism rather than an RFC-mandated equivalence)
    before the case-insensitive comparison below, applied to BOTH the
    candidate read off the header and our own configured ``authserv_id`` —
    an operator could configure the latter with a trailing dot too, and
    normalizing only one side would reopen exactly the gap this closes.

    ``authserv_id_claim`` (which reads a header with ``header_group_authserv_id``)
    and ``normalize_authserv_id`` (imported from
    :mod:`pyexchangeserver.content.headers`) are the SAME functions
    :func:`pyexchangeserver.smtp.submission._sanitize_arc_verdict` uses to
    decide which header's ``arc=`` token to legalize before ``dkim.arc_sign``
    sees it (RFC 8617 §4.1.3). They used to be two independently-maintained
    copies that disagreed on a comment-form authserv-id — see
    :mod:`pyexchangeserver.content.headers`'s module docstring for why that
    was a security hole, not a style nit, and why both call sites now import
    one shared implementation instead.

    BYTE-PRESERVING: this never parses+re-serializes the message (which
    would re-fold headers and can break an upstream DKIM signature the
    redirect-rule action relies on). It only deletes the exact line(s) of a
    matching header; every other byte — every other header, the separator,
    the entire body — is untouched, including original CRLF/LF choices. The
    byte-level line-splitting/grouping/boundary-finding primitives this
    builds on live in :mod:`pyexchangeserver.content.headers` (subsystem-free
    by design), shared with :mod:`pyexchangeserver.rules.engine`'s
    equivalent ``Auto-Submitted``-stamping transform on the redirect path.
    The quoting/dot normalization above never touches these bytes either —
    it runs only on the (copied) string used for comparison, never on
    anything written back out.

    A header too big to hand ``authres`` whole -- over
    :data:`~pyexchangeserver.content.headers.AUTHRES_HEADER_LIMIT`, or past the message's
    :data:`~pyexchangeserver.content.headers.AUTHRES_MESSAGE_BUDGET` -- is read for its authserv-id
    in linear time instead, never more permissively than the full read
    (:func:`~pyexchangeserver.content.headers.authserv_id_claim`): the verdict on every
    header a real sender writes is unchanged, and a hostile pile of 32 KB headers no longer holds
    the delivery worker for seconds.

    A header with a DIFFERENT authserv-id (a legitimate upstream hop, quoted
    or not) is always preserved verbatim — normalization here only ever
    makes two spellings of the SAME authserv-id compare equal, never makes
    two DIFFERENT authserv-ids compare equal — as is anything if no
    separator/header block is identifiable at all.

    Only the header block is read, and ``content`` itself comes back when there is nothing to strip
    (the common case): a message of megabytes is not copied for a strip that strips nothing, and
    one that strips something is copied once.
    """
    target = normalize_authserv_id(authserv_id.strip()).lower()

    block_end, _sep_end = header_block_bounds(content)

    lines = split_header_lines(content[:block_end])
    groups = group_header_lines(lines)

    kept: list[bytes] = []
    dropped = False
    budget = AuthresBudget()  # what authres may be handed for this message (see content.headers)
    for group in groups:
        if header_group_name(group).lower() == b"authentication-results":
            claims_ours, _in_full = authserv_id_claim(group, target, budget)
            if claims_ours:
                dropped = True
                continue  # drop: forged/pre-existing AR header for OUR authserv-id
        kept.extend(group)

    if not dropped:
        return content  # nothing to strip: the very same bytes, and the body is never touched
    # the new header block and, by a view, the separator and the body after it: one copy, made here
    return b"".join([*kept, memoryview(content)[block_end:]])


def stamp_inbound(
    content: bytes,
    *,
    authserv_id: str,
    helo: str | None,
    peer_ip: str | None,
    methods: list[str],
    now: datetime | None = None,
) -> bytes:
    """Strip any forged own-authserv-id AR header, then prepend fresh
    ``Authentication-Results`` + ``Received`` trace headers.

    RFC 8601 §5: before adding our own verdict we MUST remove any incoming
    ``Authentication-Results`` header that already claims our authserv-id —
    see :func:`_strip_own_authres`. The two new lines are then PREPENDED as
    a raw byte-prefix onto the (possibly stripped) content
    (Authentication-Results first, so it renders topmost — the ordering
    between the two is cosmetic, not load-bearing). Both steps are
    byte-preserving on everything they don't touch: no header/body
    re-serialization, so an upstream DKIM signature over the original
    headers/body survives intact.

    Invariant: the returned bytes are exactly what ``deliver()`` stores
    verbatim as ``mime_blob`` (delivery.py:736), so the auth verdict persists
    in the stored MIME for free — no schema change, no migration.
    """
    content = _strip_own_authres(content, authserv_id)
    if now is None:
        now = datetime.now(UTC)
    ar_line = _authentication_results(authserv_id, methods)
    received_line = _received_header(helo, peer_ip, authserv_id, now)
    prefix = f"{ar_line}\r\n{received_line}\r\n".encode()
    return prefix + content


def normalize_reverse_path(mail_from: str | None) -> str | None:
    """The SMTP reverse-path in ONE spelling: the null sender (``MAIL FROM:<>``) is ``""``.

    aiosmtpd hands the null reverse-path to ``handle_MAIL`` as the literal text ``<>``, which
    every consumer downstream would otherwise have to know about -- and :func:`check_spf`, which
    reads an empty sender as "no MAIL FROM, check the HELO identity" ([RFC 7208] section 2.4:
    ``postmaster@<helo>``), read ``<>`` as an address whose domain is ``<>``: a bounce was never
    checked against the host that sent it, and its DMARC alignment used a domain that is no
    domain. ``None`` stays ``None`` (nothing is known about the sender); any other value is
    returned exactly as given.

    Applied where the sender is first read for a delivery (``handle_DATA``) and again at the top
    of :meth:`InboundHandler._deliver` (which tests and other callers enter directly); it is
    idempotent. NOT done in ``handle_MAIL``: aiosmtpd refuses a second MAIL command with
    ``503 nested MAIL`` by testing the envelope's ``mail_from`` for truthiness, and an empty
    string would switch that check off for a null sender.
    """
    if mail_from is None:
        return None
    return "" if mail_from.strip() in ("", "<>") else mail_from


_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")


def stamp_return_path(content: bytes, mail_from: str | None) -> bytes:
    """Give ``content`` the ``Return-Path`` header of a message at its FINAL delivery.

    RFC 5321 section 4.4: the SMTP server that makes final delivery inserts a ``Return-Path``
    header holding the envelope reverse-path -- ``<>`` for a null sender (MAIL FROM:<>), which is
    what a bounce or any other automatic notification is sent with. It may remove the ones the
    message already carries first, and does here: whatever the sender wrote under that name is
    theirs, not the envelope's, and the loop guards that read it (:func:`pyexchangeserver.oof.
    _suppresses_auto_reply`, :func:`pyexchangeserver.rules.engine._is_auto_generated`) must be
    able to trust a ``<>`` found there.

    ``mail_from`` is the reverse-path as the SMTP session gave it: ``""`` is the null sender,
    ``None`` that nothing is known about it (no header is written then, the sender's are still
    removed). The header is PREPENDED as a raw byte prefix -- the same byte-preserving shape as
    :func:`stamp_inbound` -- so no other header or body byte moves and a DKIM signature over the
    original headers still verifies (RFC 6376 section 5.4.1: ``Return-Path`` is never signed).
    """
    content = strip_header(content, b"return-path")
    if mail_from is None:
        return content
    path = _CONTROL_CHARACTERS.sub("", mail_from).strip()
    if path.startswith("<") and path.endswith(">"):
        path = path[1:-1]
    return f"Return-Path: <{path}>\r\n".encode() + content


# --- A received message as its header block and its body -----------
#
# Every change inbound delivery makes to a message is a change to its header block: the strip of a
# forged own Authentication-Results, the strip of a sender's X-Spam-* headers, the stamps (our
# Authentication-Results and Received, rspamd's verdict, Return-Path). Each used to be a function
# of the whole message and made a copy of it: three copies lived at once beside aiosmtpd's, for a
# message that is 12 MiB of photos. A :class:`SplitMessage` holds the header block and, as a view,
# the body, which nobody changes; the functions above are applied to the header block alone
# (:meth:`SplitMessage.edit`), and the message is made once, at the end
# (:meth:`SplitMessage.compose`).

#: What is left of a message's body when it has been let go of.
_NO_BODY = memoryview(b"")


class SplitMessage:
    """A received message as its header block with the separator after it (``head``), and its body
    as a view of the bytes it came in (``body``): ``head + body`` is the message.

    ``head`` is exactly what :func:`~pyexchangeserver.content.headers.header_block` puts before
    ``rest``, so a function that changes the header block and leaves the rest (every function above
    that stamps or strips) gives the same bytes applied to ``head`` as to the message: ``edit`` runs
    it on ``head`` alone. The one thing that has to hold is that the next function would cut the
    changed message at the same place, and :meth:`edit` checks it every time (a header that is
    dropped can leave a line ending that no longer pairs with the separator: ``\\n`` and ``\\r\\n``
    are not a blank line). When it does not hold the body is taken into ``head`` and the message is
    whole from then on, as it always was: every function is then applied to the message, with the
    copy that makes (a message of such mixed line endings is rare, and no worse than it was).

    :meth:`compose` makes the message. It is the one copy, and none when nothing changed it.
    """

    __slots__ = ("body", "head", "_changed")

    def __init__(self, content: bytes) -> None:
        _block_end, sep_end = header_block_bounds(content)
        self.head: bytes = content[:sep_end]
        # (no body: ``head`` is the whole message, and holds the bytes it came in itself)
        self.body: memoryview = (
            memoryview(content)[sep_end:] if sep_end < len(content) else _NO_BODY
        )
        self._changed = False

    def __len__(self) -> int:
        return len(self.head) + len(self.body)

    def edit(self, change: Callable[[bytes], bytes]) -> None:
        """Apply ``change`` (a function of a message that changes its header block only) to the
        message. ``change`` is given the header block and the separator, and returns them changed
        (the same bytes, or equal ones, when it has nothing to change). Raises what it raises, with
        the message as it was."""
        head = change(self.head)
        if head is self.head or head == self.head:
            return
        if len(self.body) and not self._cut_here(head):
            head = b"".join([head, self.body])  # whole from now on: the one copy of the message
            self.body = _NO_BODY
        self.head = head
        self._changed = True

    def _cut_here(self, head: bytes) -> bool:
        """Whether :func:`~pyexchangeserver.content.headers.header_block` of ``head + body`` still
        cuts where ``head`` ends. A boundary is at most four bytes, so ``head`` and the first
        three bytes of the body say where the first one is."""
        probe = head + bytes(self.body[:3])
        return header_block_bounds(probe)[1] == len(head)

    def compose(self) -> bytes:
        """The message: ``head + body`` in one new ``bytes``, or the very message this was made of
        when nothing was changed."""
        if not len(self.body):
            return self.head  # the whole message: the very one it was made of, if nothing changed
        if not self._changed:
            original = self.body.obj
            assert isinstance(original, bytes)
            return original
        return b"".join([self.head, self.body])

    def release(self) -> None:
        """Let go of the message (its body is a view of the bytes it came in, which stay alive as
        long as it is held): nothing reads this again."""
        self.head = b""
        self.body = _NO_BODY


def _split_pieces(content: bytes | SplitMessage) -> tuple[bytes, bytes | memoryview]:
    """``content`` as ``(first, rest)``, the message being ``first + rest`` and the end of its
    header block inside ``first``."""
    if isinstance(content, SplitMessage):
        return content.head, content.body
    return content, b""


def _header_block_of(content: bytes | SplitMessage) -> bytes:
    """The header block of ``content`` (:func:`~pyexchangeserver.content.headers.header_block`'s
    first piece), copied out of it and nothing more."""
    first, _rest = _split_pieces(content)
    return first[: header_block_bounds(first)[0]]


# --- SPF check (RFC 7208) --------------------------------------
#
# Pure module-level function, DNS-free at import time (resolver injected), not
# yet wired into `_deliver` (a later step wires the full pipeline). Dead-code helper
# until then: unit-testable in isolation, byte-identical no-op on the live
# delivery path.

_SpfResolver = Callable[..., tuple[str, str]]


def _default_spf_resolver(i: str, s: str, h: str) -> tuple[str, str]:
    """Bounded wrapper over ``spf.check2`` — the production SPF resolver.

    Pins both the per-DNS-lookup timeout and the total-processing budget
    (``querytime``) pyspf exposes to :data:`DNS_LOOKUP_TIMEOUT`, so RFC 7208's
    up-to-10-sequential-lookup allowance on an attacker-chosen domain can never
    hold the executor thread open indefinitely.
    """
    return spf.check2(i=i, s=s, h=h, timeout=DNS_LOOKUP_TIMEOUT, querytime=DNS_LOOKUP_TIMEOUT)


def check_spf(
    peer_ip: str | None,
    mail_from: str | None,
    helo: str | None,
    *,
    resolver: _SpfResolver | None = None,
) -> tuple[str, str, str]:
    """RFC 7208 SPF check; DNS resolver injectable for tests (no live DNS).

    Returns ``(result, spf_domain, method_string)``. ``result`` is one of
    ``pass``/``fail``/``softfail``/``neutral``/``none``/``permerror``/``temperror``.
    ``spf_domain`` is the MAIL FROM domain, or the HELO domain when MAIL FROM
    is empty (the bounce case, ``MAIL FROM:<>``).

    Never raises: a resolver failure (DNS blip, malformed input) is caught and
    mapped to ``permerror``/``temperror`` rather than propagating — an auth
    check must never block delivery.

    ``mail_from``/``helo`` are rendered into the ``smtp.mailfrom=``/
    ``smtp.helo=`` identity through :func:`_safe_pvalue` — both are
    attacker-controlled (the MAIL FROM local-part happens to come back from
    aiosmtpd still quoted when it contains special characters, but that is an
    aiosmtpd implementation detail this function must not rely on; HELO is
    the raw EHLO/HELO argument with no such quoting at all) — see
    :func:`_safe_pvalue` for why quoting is sufficient. A no-op on any
    ordinary address/HELO.
    """
    if peer_ip is None:
        return ("none", "", "spf=none")

    if resolver is None:
        resolver = _default_spf_resolver

    if mail_from:
        spf_domain = mail_from.rsplit("@", 1)[-1] if "@" in mail_from else mail_from
        identity = f"smtp.mailfrom={_safe_pvalue(mail_from)}"
        if not mail_from.isascii():
            # An internationalised MAIL FROM (RFC 6531): the domain is looked up, and aligned with
            # the From domain, as its A-label; the local part goes as given.
            with contextlib.suppress(ValueError):  # (a domain with no A-label goes as written)
                mail_from = canonical_address(mail_from)
                spf_domain = mail_from.rsplit("@", 1)[-1] if "@" in mail_from else mail_from
    else:
        spf_domain = helo or ""
        identity = f"smtp.helo={_safe_pvalue(str(helo))}"

    try:
        result, _explanation = resolver(i=peer_ip, s=mail_from or "", h=helo or "")
    except spf.PermError:
        result = "permerror"
    except Exception:  # noqa: BLE001 - any resolver/DNS failure degrades, never raises
        result = "temperror"

    return (result, spf_domain, f"spf={result} {identity}")


# --- DKIM verify (RFC 6376) ------------------------------------
#
# Pure module-level function; dkimpy is already a dependency (used to *sign*
# outbound mail in smtp/outbound.py), so verify adds no new dep. DNS-free at
# import time (dnsfunc injected), not yet wired into `_deliver` (a later step
# wires the full pipeline). Dead-code helper until then: unit-testable in isolation,
# byte-identical no-op on the live delivery path.

_DkimDnsFunc = Callable[..., bytes | None]


def _new_dkim_resolver() -> dns.resolver.Resolver:
    """The resolver :func:`_default_dkim_dnsfunc` asks (the system's); a seam for tests, which
    point it at a name server of their own."""
    return dns.resolver.Resolver()


class _TemporaryDnsError(Exception):
    """A key lookup that failed TEMPORARILY (a timeout, a server that cannot answer).

    Deliberately not a ``dkim`` exception: dkimpy turns a ``DnsTimeoutError`` of its ``dnsfunc``
    into a plain ``False`` (a failed signature) inside ``verify_sig``, so
    :func:`_surface_dns_timeouts` hands it on as this, which dkimpy does not catch and the callers
    read as ``temperror``."""


def _surface_dns_timeouts(fn: _DkimDnsFunc) -> _DkimDnsFunc:
    """``fn`` for dkimpy, with a ``dkim.DnsTimeoutError`` it raises (any ``dnsfunc`` may: dkimpy's
    own raise it) made a :class:`_TemporaryDnsError`, so that it is a temporary failure and
    not a failed signature (see there)."""

    def wrapped(name: bytes, timeout: float = DNS_LOOKUP_TIMEOUT) -> bytes | None:
        try:
            return fn(name, timeout=timeout)
        except dkim.DnsTimeoutError as exc:
            raise _TemporaryDnsError(str(exc)) from exc

    return wrapped


def _default_dkim_dnsfunc(name: bytes, timeout: float = DNS_LOOKUP_TIMEOUT) -> bytes | None:
    """Bounded default ``dnsfunc`` for :func:`check_dkim`'s key-record lookup.

    Wraps a fresh ``dns.resolver.Resolver`` with an explicit ``lifetime`` pinned
    to :data:`DNS_LOOKUP_TIMEOUT`, rather than relying on dkimpy's own default
    resolver path, so a slow/unresponsive authoritative resolver for an
    attacker-chosen ``d=`` domain surfaces as ``temperror`` within the budget
    instead of holding the executor thread open indefinitely.

    Only a key that does not exist (NXDOMAIN, or a name with no TXT record) answers ``None``,
    which is a failed signature. A lookup that could not be answered (a timeout, SERVFAIL or
    REFUSED from every server, which dnspython raises as ``NoNameservers``) raises, and is a
    ``temperror``, retried once (:func:`_dkim_verdict`).
    """
    resolver = _new_dkim_resolver()
    resolver.lifetime = DNS_LOOKUP_TIMEOUT
    try:
        answer = resolver.resolve(name.decode("ascii"), "TXT", raise_on_no_answer=False)
    except dns.resolver.NXDOMAIN:
        return None
    for rrset in answer.response.answer:
        if rrset.rdtype == dns.rdatatype.TXT:
            return b"".join(rrset[0].strings)
    return None


def _dkim_domain(d: dkim.DKIM) -> str | None:
    """Decode ``DKIM.domain`` (bytes, set from the ``d=`` tag during verify)."""
    domain = d.domain
    if domain is None:
        return None
    if isinstance(domain, bytes):
        return domain.decode("utf-8", "replace")
    return domain


def check_dkim(
    content: bytes | SplitMessage, *, dnsfunc: _DkimDnsFunc | None = None
) -> tuple[str, str | None, str]:
    """RFC 6376 DKIM verify; ``dnsfunc`` injectable for tests (no live DNS).

    dkimpy reads the header block of ``content`` alone and hashes the body in pieces
    (:mod:`pyexchangeserver.smtp.instream`): the verdict, the domain, the method string and the
    ``dnsfunc`` calls are those of ``dkim.DKIM(content)``, at a fraction of its memory (it parsed
    the whole message into a list of lines and a joined body: 3.64 x the message).

    The verdict of the FIRST signature: :func:`check_dkim_signatures` (whose first entry this is)
    verifies the others too. Returns ``(result, d_domain, method_string)`` where
    ``result`` is one of ``pass``/``fail``/``none``/``permerror``/``temperror``.

    ``none`` means no ``DKIM-Signature`` header was present at all (checked via
    the public ``DKIM.present()`` API — the message-format-error hedge in the
    spec does not materialize in the installed dkimpy: an absent signature
    makes ``verify()`` return ``False`` silently rather than raise).

    Never raises: a malformed message, a tampered signature (body-hash
    mismatch raises dkimpy's ``ValidationError`` rather than returning
    ``False`` — treated as ``fail``, not an error), and any DNS/dnsfunc
    failure are all caught and degraded rather than propagating — an auth
    check must never block delivery.

    A message that cannot be READ for DKIM is ``permerror`` whatever the reason: the
    ones dkimpy names (``DKIMException``), and the ones it does not -- ``rfc822_parse`` raises an
    ``IndexError`` on a header block whose first line continues nothing (``headers[-1]`` with no
    header yet), which any sender can write. DMARC is then judged with DKIM failed, as for every
    other signature that cannot be verified; an error here must not end the whole check
    (:func:`authenticate_inbound` puts a message it could not judge in Junk).

    ``domain`` (the signature's ``d=`` tag, attacker-chosen) is rendered into
    ``header.d=`` through :func:`_safe_pvalue` — a DKIM tag value may contain
    spaces (and, per RFC 6376 §3.2's ``tag-value`` grammar, anything but
    ``;``/CR/LF outright), so interpolating it raw would let a crafted
    signature forge trailing header-like text. A no-op on any ordinary
    domain; ``str(None)`` (when no signature/domain was found) renders as the
    already-safe token ``None``, matching prior behavior byte-for-byte.
    """
    return check_dkim_signatures(content, dnsfunc=dnsfunc, limit=1)[0]


#: The most DKIM signatures of one message that are verified (in the order of the header block,
#: newest first). A message relayed through a service that signs it too (Microsoft 365 forwarding,
#: a mailing list) carries the author's signature second or later, and DMARC passes when ANY valid
#: signature aligns with the From (RFC 7489 section 4.2), so verifying only the first sent such mail
#: to Junk. Each one costs a key lookup of a ``d=``/``s=`` the sender chooses, so there is a bound;
#: they all stay inside the message's :data:`AUTH_TOTAL_DEADLINE` too.
MAX_DKIM_SIGNATURES = 5

#: The longest the DKIM stage of one message may spend on key lookups, in all its signatures. The
#: lookups are of names the sender wrote and may be answered as slowly as the lookup timeout lets
#: it, so without its own share the sender could use up the message's whole
#: :data:`AUTH_TOTAL_DEADLINE` and leave DMARC no time to read the policy of its From domain.
AUTH_DKIM_DEADLINE = 8.0


def _dkim_attempt(
    d: dkim.DKIM, idx: int, dnsfunc: _DkimDnsFunc
) -> tuple[tuple[str, str | None, str], bool]:
    """One verification of signature ``idx`` of ``d``: its verdict, and whether it ended in a
    TEMPORARY DNS failure (the key lookup raised: a timeout, or anything else the lookup can
    raise), the only kind that is worth a second attempt. Never raises."""
    d.domain = None  # (dkimpy keeps the last signature's ``d=``: not a verdict on this one)
    try:
        ok = d.verify(idx=idx, dnsfunc=_surface_dns_timeouts(dnsfunc))
    except dkim.ValidationError:
        # Signature present but invalid (e.g. tampered body/headers) — a
        # verification failure, not an error condition.
        ok = False
    except (dkim.DnsTimeoutError, _TemporaryDnsError):
        domain = _dkim_domain(d)
        return ("temperror", domain, f"dkim=temperror header.d={_safe_pvalue(str(domain))}"), True
    except dkim.DKIMException:
        domain = _dkim_domain(d)
        return ("permerror", domain, f"dkim=permerror header.d={_safe_pvalue(str(domain))}"), False
    except Exception:  # noqa: BLE001 - any dnsfunc/DNS failure degrades, never raises
        domain = _dkim_domain(d)
        return ("temperror", domain, f"dkim=temperror header.d={_safe_pvalue(str(domain))}"), True

    domain = _dkim_domain(d)
    result = "pass" if ok else "fail"
    return (result, domain, f"dkim={result} header.d={_safe_pvalue(str(domain))}"), False


def _dkim_verdict(
    d: dkim.DKIM, idx: int, dnsfunc: _DkimDnsFunc, retry_until: float | None = None
) -> tuple[str, str | None, str]:
    """The verdict of signature ``idx`` of ``d`` (see :func:`check_dkim`); never raises.

    A key lookup that fails TEMPORARILY is made once more, and the second verdict is the verdict
    (a signature whose key could not be read once is not a failed signature: a lookup that timed
    out is often answered the next time). Only when ``retry_until`` (a ``time.monotonic()``
    instant) is given and has not passed: the retry starts only where a first lookup could
    still have started, and ``dnsfunc`` is the deadline-bound one, so the DKIM stage never
    runs longer than it could without the retry. A permanent verdict (fail, permerror, a key that
    does not exist) is never repeated."""
    verdict, temporary = _dkim_attempt(d, idx, dnsfunc)
    if temporary and retry_until is not None and time.monotonic() < retry_until:
        log.info(
            "DKIM key lookup failed for signature %d (d=%s): trying once more",
            idx,
            _safe_pvalue(str(verdict[1])),
        )
        verdict, _temporary = _dkim_attempt(d, idx, dnsfunc)
    return verdict


def check_dkim_signatures(
    content: bytes | SplitMessage,
    *,
    dnsfunc: _DkimDnsFunc | None = None,
    limit: int = MAX_DKIM_SIGNATURES,
    retry_until: float | None = None,
) -> list[tuple[str, str | None, str]]:
    """The verdict of each of the first ``limit`` DKIM signatures of ``content``, in header order,
    each as :func:`check_dkim` gives it; never empty. A message that cannot be read for DKIM is one
    ``permerror``, one with no signature one ``none`` (as in :func:`check_dkim`). dkimpy parses the
    header block once and hashes the body once per canonicalisation and length. With
    ``retry_until`` (a ``time.monotonic()`` instant) a signature whose key lookup failed
    temporarily is verified once more, if that instant has not passed (:func:`_dkim_verdict`)."""
    try:
        header, segments = dkim_view(*_split_pieces(content))
        d = PieceDKIM(header, segments, timeout=DNS_LOOKUP_TIMEOUT)
    except Exception:  # noqa: BLE001 - dkimpy's own format errors and the ones it does not name
        return [("permerror", None, "dkim=permerror")]

    if not d.present():
        return [("none", None, "dkim=none")]

    resolved_dnsfunc = dnsfunc if dnsfunc is not None else _default_dkim_dnsfunc
    count = sum(1 for name, _value in d.headers if name.lower() == b"dkim-signature")
    return [
        _dkim_verdict(d, idx, resolved_dnsfunc, retry_until)
        for idx in range(min(count, max(limit, 1)))
    ]


# --- DMARC evaluation + disposition (RFC 7489) ----------------
#
# Hand-rolled TXT lookup; policy p=reject/quarantine routes disposition to
# Junk (never SMTP-reject — handle_RCPT/handle_DATA stay 250 on every verdict,
# see the pipeline's OUT-fence). `authenticate_inbound` below is the single
# orchestrator entrypoint that is wired into `_deliver`; until then this
# stays dead code: unit-testable in isolation, byte-identical no-op on the
# live delivery path.

_DmarcResolver = Callable[[str], str | None]

# Bounds the WHOLE message's SPF + DKIM + DMARC pipeline. Each individual
# DNS round trip is separately bounded by DNS_LOOKUP_TIMEOUT above; this
# bounds their sum, since post-cutover the queried domains are
# attacker-chosen and a pathological combination of slow-but-not-quite-
# timed-out lookups must not stall a shared-executor thread indefinitely.
AUTH_TOTAL_DEADLINE = 20.0
#: Inbound deliveries beyond the ones in their checks (``Config.smtp_inbound_auth_concurrency``)
#: that may wait for a turn, each holding its message in memory, and the seconds one waits: past
#: either the sender is told ``451 4.3.2`` and keeps the message.
MAX_AUTH_WAITING = 4
AUTH_WAIT = 30.0
REFUSE_AUTH_BUSY = "451 4.3.2 Busy checking other mail, try again later"


# RFC 7489 §6.6.1 ("Extract Author Domain"): a message can carry more than one
# candidate Author Domain -- either a single ``From:`` field whose value is a
# comma-separated RFC 5322 mailbox-LIST, or more than one ``From:`` header
# field outright (both are syntactically legal per RFC 5322, and different
# mail software disagrees on which "wins"). The RFC's own guidance is to
# apply the DMARC check using EACH candidate domain and take the strictest
# policy among the checks that fail. The old ``parseaddr``-based
# ``_from_domain`` instead silently kept only the FIRST parsed mailbox and,
# for anything it could not reduce to a single ``local@domain`` (which
# includes this exact multi-address case), fell through to "no domain ->
# dmarc=none -> INBOX" -- SKIPPING DMARC ENTIRELY rather than failing it, even
# under a ``p=reject`` policy. Most MUAs display only one address from a
# multi-valued From, so an attacker who appends a second, hidden address
# exploits precisely this gap.
#
# Bounded to :data:`MAX_FROM_DOMAINS` distinct domains -- a message can carry
# an arbitrarily long comma-separated address list, and each candidate domain
# potentially costs a DMARC policy discovery (two DNS lookups at most, see
# :func:`_dmarc_policy_candidates`), so this caps the attacker-controlled fan-out the same way
# :data:`MAX_ARC_SETS` caps the ARC chain length. A handful is already far
# more than any legitimate multi-address From carries in practice (the case
# itself is a rare edge case per the DMARC spec's own framing). A From of more distinct domains
# than this is not judged by its first few: it is a permerror in Junk (:func:`_author_domains`),
# because the domain a client shows may be the sixth.
MAX_FROM_DOMAINS = 5


def _from_domains(content: bytes | SplitMessage) -> list[str]:
    """Every RFC5322.From address domain in ``content`` -- lowercased,
    trailing-dot-stripped, de-duplicated, order-preserving, and bounded to
    :data:`MAX_FROM_DOMAINS` -- across EVERY ``From:`` header field present
    and every address within each field's (potentially comma-separated)
    mailbox-list. Uses :func:`email.utils.getaddresses`, which correctly
    handles a quoted display name containing a comma (``"Doe, John"
    <john@example.com>`` is one address, not two) -- a naive ``split(",")``
    would not.

    Empty when there is no parseable address at all: an absent ``From:``, a
    syntactically-valid-but-addressless value (``undisclosed-recipients:;``
    parses to a single empty-string address, filtered out here), or
    unparseable garbage. The caller (:func:`_from_domain`, and
    :func:`authenticate_inbound` via ``from_domains[1:]``) continues to treat
    an empty result as "no domain" -- unchanged, safely-degrading behavior
    from before this fix.

    Raises what reading the fields raises, and does not take an ERROR for "this
    message has no From": ``getaddresses`` is recursive and raises ``RecursionError`` on a value
    with a few hundred nested comments (1.2 KB, well inside the DATA stage's limits), a From that
    any client shows, which used to be an empty list, ``dmarc=none`` and the Inbox. A value that
    is only unparseable is no error and stays an empty list. :func:`authenticate_inbound`, the
    one caller that matters, puts a message whose From it cannot read in Junk, as for every other
    stage that fails before the verdict.

    This is the strict reader alone: the domains :func:`authenticate_
    inbound` judges are those of :func:`_author_domains`, the union of what the strict reader, the
    modern header parser and the display path name.

    Only the header block is read (:func:`~pyexchangeserver.content.headerguard.parse_headers`,
    which cuts it where the parser that read the whole message would have ended the headers):
    the fields are the whole message's, as ``compat32`` keeps a header as the text written and
    reads no charset from the body. (``content.mime.parse_header_block`` falls back to the whole
    message for a block that is neither ASCII nor UTF-8, because there the body's charset decides
    how the header is decoded; nothing here is decoded by the body's charset, and the corpus of
    ``tests/sending/test_inbound_one_copy.py`` has that case, both ways.)
    """
    first, _rest = _split_pieces(content)
    message = parse_headers(first, COMPAT32_POLICY)
    from_headers = message.get_all("From") or []
    domains: list[str] = []
    for _display_name, address in getaddresses(from_headers):
        if "@" not in address:
            continue
        domain = address.rsplit("@", 1)[-1].strip().rstrip(".").lower()
        if domain and domain not in domains:
            domains.append(domain)
            if len(domains) >= MAX_FROM_DOMAINS:
                break
    return domains


def _from_domain(content: bytes | SplitMessage) -> str | None:
    """Domain of the RFC5322.From address (lowercased); ``None`` unless there
    is EXACTLY one candidate domain -- see :func:`_from_domains` (no address
    at all, OR more than one, both return ``None`` here; the "more than one"
    case is what :func:`evaluate_dmarc`'s ``extra_from_domains`` now handles
    as a DMARC fail rather than silently vanishing into this ``None``)."""
    domains = _from_domains(content)
    return domains[0] if len(domains) == 1 else None


# --- The From that a client shows ----------------------------------
#
# DMARC judges the domain of "the RFC5322.From address" (RFC 7489 section 6.6.1), and the server
# SHOWS a From too: the sender of the item (:attr:`~pyexchangeserver.content.mime.ParsedMessage.
# sender`), which the modern header parser of ``policy.default`` reads and ``getaddresses`` takes
# the first address of, stored as the ORIG recipient row that EWS, EAS and the web all serve. The
# strict reader DMARC used (``getaddresses`` on the field as it was written) and that one do not
# read a great many fields alike, and where they differ DMARC judged another domain, or none, for a
# message whose recipients were shown somebody else as its sender:
#
# * ``ceo@victim.example>``, ``Boss <ceo@victim.example> junk``, ``ceo@victim.example;``, an
#   address written as an RFC 2047 word and ``ceo@victim.example <attacker@evil.example>`` give the
#   strict reader no address at all (it answers ``[("", "")]`` for a field it rejects): "a message
#   with no From", ``dmarc=none``, the Inbox, for a spoof of a domain that publishes ``p=reject``,
#   and the server shows ``ceo@victim.example``;
# * a NUL after the domain stays in the domain DMARC looks up (``victim.example\x00`` publishes no
#   policy), and a client that ends the address there shows ``ceo@victim.example``;
# * ``ceo@victim.example junk`` is ``victim.examplejunk`` to the strict reader and
#   ``ceo@victim.example`` to the modern one;
# * a quoted name that holds the two bytes of a Shift-JIS or GBK character whose second byte is a
#   backslash is an escaped quote to the strict reader, which reads ``attacker@evil.example`` (it
#   passes DMARC for its own domain), and one character to the display path, which decodes the
#   header block with the message's charset before it reads it and shows ``ceo@victim.example``;
# * the sixth domain of a list was never judged (:data:`MAX_FROM_DOMAINS` cut the list), a client
#   may show the second of two From fields, or the Sender of a message that has no From: the
#   family of attacks on how DMARC and a mail client read the From (Chen, Paxson and Jiang,
#   "Composition Kills: A Case Study of Email Sender Authentication", USENIX Security 2020).
#
# The root fix is that DMARC judges EVERY domain a reader names (RFC 7489 section 6.6.1: a
# multi-valued From is judged for each of its domains, the strictest policy deciding).
# :func:`_author_domains` reads the one From field the ways a client may -- the strict reader, the
# modern header parser of ``policy.default``, and the display path (the sender the server stores
# and shows, and the rest of the addresses it reads) -- and takes the union of the domains they
# name, the display path's first (the domain the clients are shown, which the stamp reports):
#
# * One domain is judged as a single From always was: a spoof of a ``p=reject`` domain is Junk
#   with ``dmarc=fail``, and mail that authenticates passes however the field is spelled. Sloppy
#   legitimate mail whose shown domain authenticates (``alice@x <alice@x>``, a ``;`` or a ``,``
#   after the address, text after the angle address, an FQDN dot) reaches the Inbox.
# * Several are judged as the multi-valued From is (``dmarc=fail`` whatever aligns, the strictest
#   policy decides): ``ceo@victim.example junk`` names ``victim.examplejunk`` and
#   ``ceo@victim.example``, the Shift-JIS shape names ``evil.example`` and ``victim.example``.
# * None is ``dmarc=none``, as for a message with no From. That is safe because the clients show
#   the display path's reading, and a reading that names no domain shows no domain to spoof:
#   ``ceo(@)victim.example`` is shown as the text ``ceo victim.example``, ``<>`` and an empty group
#   as nothing. (A name that looks like an address is the display-name class, which DMARC cannot
#   judge. What a client that reads the MIME itself shows has no evidence.)
#
# What no reading settles is a structural fault, and the message is ``dmarc=permerror`` and goes to
# Junk (:func:`evaluate_dmarc`'s ``from_fault``), whatever SPF and DKIM say, with the reason in the
# stamp and never the value: more than one From field, more than :data:`MAX_FROM_DOMAINS` domains,
# no From domain (no From field, or a From no reader names a domain of) beside a Sender or
# Resent-From -- the originator a client shows then is one nothing authenticated -- and a domain
# that is no domain name (a NUL, an empty label, a label of more than 63 octets, a domain literal,
# an encoded word). A raw UTF-8 domain is converted to its A-label and judged as that.
#
# The ARC override (:func:`_arc_override_disposition`) trusts the dmarc=pass of an operator-trusted
# sealer, which is the sealer's verdict on ITS reading of the From (off unless
# ``PYEXCHANGE_ARC_TRUSTED_SEALERS`` names one). It is not raised for a structural fault, and not
# for a union of several domains either: the sealer's one pass cannot speak for domains it did not
# read (the Shift-JIS shape is the sealer's ``evil.example`` and, to the clients, the victim's
# domain: the pass is the attacker's own). It is raised for a union of one domain, as for any
# ``dmarc=fail`` of a From that names one.

#: What the stamp says (``dmarc=permerror reason="..."``): the words of the code, never the value.
FROM_SEVERAL = "more than one From field"
FROM_ELSEWHERE = "no From domain, but a Sender or Resent-From"
FROM_BAD_DOMAIN = "From domain is not a valid domain name"
FROM_TOO_MANY = "From names too many domains"

#: The fields a client may show as the sender of a message that has no From.
_OTHER_ORIGINATORS = ("sender", "resent-from", "resent-sender")

#: A label of a domain name as the lookup takes it: letters, digits, hyphens and underscores (DNS
#: names may have the last; mail domains very rarely do), 1 to 63 octets (RFC 1035 section 2.3.4).
_DOMAIN_LABEL = re.compile(r"[a-z0-9_-]{1,63}")

try:  # IDNA 2008: the `idna` package is in the tree (aiohttp's yarl needs it)
    _IDNA: Any = importlib.import_module("idna")
except ImportError:  # pragma: no cover - the standard library's codec (IDNA 2003) then
    _IDNA = None


@dataclass(frozen=True, slots=True)
class AuthorDomains:
    """The Author Domains DMARC judges a message for, or why it cannot name them.

    ``domains`` are the distinct domains the readers name, as they are looked up, the display
    path's first; empty with ``fault`` None for a message that names none (``dmarc=none``);
    ``fault`` is one of the ``FROM_*`` reasons for a structural fault, and ``domains`` empty."""

    domains: tuple[str, ...] = ()
    fault: str | None = None


def _plain_text(text: str) -> str:
    """``text`` with the raw 8-bit bytes the parser kept as lone surrogates read as UTF-8, as the
    display path reads a header block that is valid UTF-8 (a byte that is not stays U+FFFD)."""
    if text.isascii():
        return text
    try:
        return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    except UnicodeEncodeError:  # a lone surrogate that is not an escaped byte
        return text.encode("utf-8", "replace").decode("utf-8", "replace")


def _a_label(label: str) -> str | None:
    """The A-label of a label with non-ASCII characters (IDNA 2008, else the standard library's
    codec), or None when it cannot be converted. A label of more than 63 characters is not
    converted: its A-label has more than 63 octets (``xn--`` and one digit at least for each)."""
    if len(label) > 63:
        return None
    try:
        if _IDNA is not None:
            return _IDNA.encode(label).decode("ascii")
        return label.encode("idna").decode("ascii")
    except (ValueError, IndexError):  # (``UnicodeError`` and ``idna.IDNAError`` are ValueErrors)
        return None


def _is_domain_name(domain: str) -> bool:
    """Whether ``domain`` is a name that is looked up as the name it is: 1 to 253 octets of ASCII,
    no empty label, no label of more than 63 octets, nothing but letters, digits, hyphens and
    underscores. A NUL, a bracket, a space or a byte of UTF-8 is another name to a client that ends
    the address there, resolves it or shows it than it is to the lookup."""
    return (
        0 < len(domain) <= 253
        and domain.isascii()
        and all(_DOMAIN_LABEL.fullmatch(label) for label in domain.split("."))
    )


def _domain_name(named: str) -> str | None:
    """The domain a reader named, as it is looked up: lower case, the one trailing dot of a fully
    qualified name removed (a second is an empty label), a label of raw UTF-8 converted to its
    A-label. None when what was named is no domain name (:func:`_is_domain_name`), or a label
    cannot be converted."""
    text = _plain_text(named).strip().lower().removesuffix(".")
    if not text.isascii():
        labels = [label if label.isascii() else _a_label(label) for label in text.split(".")]
        if any(label is None for label in labels):
            return None
        text = ".".join(label for label in labels if label is not None)
    return text if _is_domain_name(text) else None


def _domain_of(address: str) -> str | None:
    """What follows the last ``@`` of ``address``, as written; None when there is no ``@`` or
    nothing after it (an address with no domain names none)."""
    domain = address.rpartition("@")[2]
    return domain if "@" in address and domain.strip() else None


def _modern_names(first: bytes) -> tuple[list[str], list[str]]:
    """What the From fields of the header block ``first`` name, read by the modern header parser of
    ``policy.default`` (``Address.domain`` of each address) and by the display path
    (``getaddresses`` of the text the parser makes of each field, whose first address is
    :attr:`~pyexchangeserver.content.mime.ParsedMessage.sender`): ``(modern, display)``, the
    domains as written. Both empty when the parser raises: a field it cannot read names no
    domain.

    The addresses of a field longer than :data:`~pyexchangeserver.content.headerguard.
    LINEAR_READ_CHARS` are not asked for: the header reader that bounds the standard library's
    parser builds each ``Address`` of such a field on demand with the
    standard library's own builder, whose cost is quadratic in the length of ONE address (a local
    part of 30 000 dots held a thread for 30 seconds). No ordinary From is that long, the other
    readers name what they name of it all the same, and the only domain this reader alone has
    named is a domain literal (``ceo@[192.0.2.1]``), which is a fault below."""
    try:
        fields = parse_headers(first, DEFAULT_POLICY).get_all("From") or []
        modern = [
            address.domain
            for field in fields
            if len(str(field)) <= LINEAR_READ_CHARS
            for address in field.addresses
            if address.domain
        ]
        display = [
            domain
            for field in fields
            for _name, address in getaddresses([str(field)])
            if (domain := _domain_of(address)) is not None
        ]
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - a field the modern parser cannot read names no domain
        return [], []
    return modern, display


def _author_domains(
    content: bytes | SplitMessage, reading: MessageReading | None = None
) -> AuthorDomains:
    """The Author Domains DMARC judges ``content`` for -- every domain a reader names of the From a
    client may be shown -- or the structural fault that no reading settles (see the comment above
    for the rule and why).

    For the one From field, the union of what four readings name (the display path's first, so
    that the domain the clients are shown is judged first and is the one the stamp reports):

    * the sender the server stores and shows (``reading.parsed.sender``: the reading made at the end
      of DATA, which decodes the header block with the message's charset as the others do not;
      without one, :func:`~pyexchangeserver.content.mime.parse_header_block` of the header block);
    * the display path's reading of the rest of the field (:func:`_modern_names`);
    * the strict reader (``getaddresses`` on the field as written);
    * the modern header parser of ``policy.default`` (:func:`_modern_names`), which names a domain
      literal the others reject.

    A reader that names nothing (the strict reader answers ``[("", "")]`` for a field it rejects)
    is no fault. What no reading settles is a ``fault``, with the words the stamp gives (when more
    than one holds, the first of them met, in this order and, for the domains, in the order they
    are named):

    * no From domain, whether there is no From field or no reader names a domain of the one there
      is: nothing to judge (``dmarc=none``, the Inbox, as a message with no From has always been
      judged), unless a ``Sender``, ``Resent-From`` or ``Resent-Sender`` with a value names an
      originator in its stead -- a client shows that one (EWS ``t:Sender``, EAS
      ``email2:Sender``), and nothing authenticated it (:data:`FROM_ELSEWHERE`);
    * more than one From field: RFC 5322 section 3.6 allows one, and a client shows whichever it
      likes (:data:`FROM_SEVERAL`);
    * a domain a reader names is no domain name (:func:`_domain_name`): a NUL, an empty label, a
      label of 64 octets, a domain literal, an encoded word, raw UTF-8 that is not a valid IDNA
      label. Raw UTF-8 that is one is converted to its A-label and judged as that
      (:data:`FROM_BAD_DOMAIN`);
    * more than :data:`MAX_FROM_DOMAINS` distinct domains, the sixth of which was never judged
      (:data:`FROM_TOO_MANY`).

    No fault and no domain is a message that names none: ``dmarc=none``, as for a message with no
    From. That is safe because the clients show the display path's reading, and a reading that
    names no domain shows no domain to spoof.

    An ERROR of reading the From is not a verdict about it. ``getaddresses`` raises
    ``RecursionError`` on a few hundred nested comments: that propagates from here to
    :func:`authenticate_inbound`, which puts the message in Junk with ``dmarc=temperror``.

    A known gap: only the FIRST address of the display path is read with the message's charset
    (``reading.parsed.sender``; every client of this server shows that one), the others are read as
    the bytes are. A second address that a charset hides from the byte readers -- a comment
    ``(<0x95>\\)`` that Shift-JIS and GBK read as closed and the bytes as open -- is named by no
    reader. Closing it takes the display path's whole From list, which is
    :mod:`pyexchangeserver.content`'s to give.
    """
    first, _rest = _split_pieces(content)
    from_values: list[str] = []
    elsewhere = False
    for name, value in parse_headers(first, COMPAT32_POLICY).raw_items():
        field = name.lower()
        if field == "from":
            from_values.append(str(value))
        elif field in _OTHER_ORIGINATORS and str(value).strip():
            elsewhere = True
    if not from_values:
        return AuthorDomains(fault=FROM_ELSEWHERE) if elsewhere else AuthorDomains()
    if len(from_values) > 1:
        return AuthorDomains(fault=FROM_SEVERAL)
    strict = [
        domain
        for _name, address in getaddresses([_plain_text(value) for value in from_values])
        if (domain := _domain_of(address)) is not None
    ]
    modern, display = _modern_names(first)
    sender = (
        reading.parsed.sender
        if reading is not None
        else parse_header_block(_header_block_of(content)).sender
    )
    shown = [] if sender is None else [d for d in [_domain_of(sender.address)] if d is not None]
    domains: list[str] = []
    # (each name once, and the work stops at the sixth domain: a hostile list costs the readers'
    # time and not a conversion per name)
    for named in dict.fromkeys([*shown, *display, *strict, *modern]):
        domain = _domain_name(named)
        if domain is None:
            return AuthorDomains(fault=FROM_BAD_DOMAIN)
        if domain not in domains:
            domains.append(domain)
            if len(domains) > MAX_FROM_DOMAINS:
                return AuthorDomains(fault=FROM_TOO_MANY)
    if not domains and elsewhere:  # (a From that names no domain is no From, to DMARC and here)
        return AuthorDomains(fault=FROM_ELSEWHERE)
    return AuthorDomains(tuple(domains))


# The Public Suffix List bundled with the `publicsuffixlist` package (ICANN and
# PRIVATE sections both: `github.io`, `blogspot.com` ... are suffixes, so two
# tenants of one are different organizations). Loaded once at import, from the
# wheel -- no network, ever, at runtime. Unlisted TLDs fall back to the PSL's
# implicit `*` rule, i.e. the last two labels are the registrable domain.
_PSL = PublicSuffixList()


def organizational_domain(domain: str) -> str:
    """RFC 7489 §3.2 Organizational Domain: the registrable domain of ``domain``
    per the Public Suffix List (one label below the longest matching public
    suffix), lowercased with any trailing dot removed.

    ``mail.example.com`` -> ``example.com``; ``a.b.example.co.uk`` ->
    ``example.co.uk``; ``alice.github.io`` -> ``alice.github.io`` (``github.io``
    is itself a public suffix). A name with no registrable domain -- a public
    suffix itself (``co.uk``), a single label, or something that is not a DNS
    name at all -- is returned as is, so it only ever aligns with itself and
    policy discovery never goes looking above it. NEVER raises: ``domain`` is
    attacker-controlled (RFC5322.From / MAIL FROM / DKIM ``d=``).
    """
    name = domain.strip().rstrip(".").lower()
    try:
        return _PSL.privatesuffix(name) or name
    except Exception:  # noqa: BLE001 - hostile input must degrade to "itself", never raise
        return name


def _aligned(a: str, b: str, *, strict: bool = False) -> bool:
    """RFC 7489 §3.1.1/§3.1.2 alignment.

    Both sides are case-folded (RFC 4343: DNS domain names are
    case-insensitive -- callers pass domains sourced from varied,
    not-necessarily-lowercased places: an attacker-controlled MAIL FROM
    domain taken verbatim off the wire, a DKIM ``d=`` tag from the signature
    content) and trailing-dot-normalized (a fully-qualified ``example.com.``
    names the same domain as ``example.com``) before comparing -- both
    cheap, safe, no-ops on any already-lowercased/non-FQDN input, which is
    every existing caller/test.

    ``strict=False`` (the default -- DMARC's ``adkim=r``/``aspf=r``, "relaxed")
    is §3.1.1/§3.1.2's "the Organizational Domains of the two identifiers are
    the same": equal :func:`organizational_domain`. That makes SIBLING
    subdomains of one organization align (From ``news.example.com`` with DKIM
    ``d=bounce.example.com`` -- the usual ESP layout) while two different
    registrations under a public suffix never do (``foo.co.uk`` /
    ``bar.co.uk``, ``alice.github.io`` / ``bob.github.io``). ``strict=True``
    (``adkim=s``/``aspf=s``) requires an EXACT match after normalization -- no
    organizational-domain match -- per §3.1.2's "only an exact match ... is
    considered to produce Identifier Alignment" for strict mode.
    """
    a = a.strip().rstrip(".").lower()
    b = b.strip().rstrip(".").lower()
    if a == b:
        return True
    if strict:
        return False
    return organizational_domain(a) == organizational_domain(b)


def _new_dmarc_resolver() -> dns.resolver.Resolver:
    """The resolver :func:`_default_dmarc_resolver` asks (the system's); a seam for tests, which
    point it at a name server of their own."""
    return dns.resolver.Resolver()


def _default_dmarc_resolver(name: str) -> str | None:
    """Bounded default DMARC TXT resolver.

    A fresh ``dns.resolver.Resolver`` with an explicit ``lifetime`` pinned to
    :data:`DNS_LOOKUP_TIMEOUT` — NEVER the module-level default resolver
    (whose lifetime is unbounded) — so a slow/unresponsive authoritative
    resolver for an attacker-chosen ``_dmarc.<domain>`` name surfaces as a
    lookup failure within the budget rather than holding the thread open
    indefinitely.

    Only a name that does not exist (NXDOMAIN, or no TXT record) answers ``None``, "no record". A
    lookup that could not be answered (a timeout, SERVFAIL or REFUSED from every server, which
    dnspython raises as ``NoNameservers``) raises, and :func:`evaluate_dmarc` treats it as it does a
    timeout.
    """
    resolver = _new_dmarc_resolver()
    resolver.lifetime = DNS_LOOKUP_TIMEOUT
    try:
        answer = resolver.resolve(name, "TXT", raise_on_no_answer=False)
    except dns.resolver.NXDOMAIN:
        return None
    for rrset in answer.response.answer:
        if rrset.rdtype == dns.rdatatype.TXT:
            return b"".join(rrset[0].strings).decode("utf-8", "replace")
    return None


#: What makes a TXT record a DMARC policy. The tag is read in either case and with blanks around the
#: ``=``; only ``DMARC1`` itself is exact (RFC 7489 section 6.4).
_DMARC_VERSION = re.compile(r"[vV]\s*=\s*DMARC1")


def _parse_dmarc_tags(record: str) -> dict[str, str]:
    """The tags of a DMARC record. The policy words (``p=``, ``sp=``) are read in any case, as the
    record's grammar has them, and given in small letters: ``p=REJECT`` is a policy too."""
    tags: dict[str, str] = {}
    for part in record.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        key, _, value = part.partition("=")
        name = key.strip().lower()
        tags[name] = value.strip().lower() if name in ("p", "sp") else value.strip()
    return tags


# RFC 7489 §6.3 defines exactly these three `p=`/`sp=` policy tokens. Unlike
# `_parse_dmarc_tags`'s split-on-``;`` parsing (which stops a policy VALUE at
# the next ``;`` in the record), an attacker who controls their own
# `_dmarc.<domain>` TXT record can still put ``)``/``(``/other punctuation
# INSIDE the `p=` value with no `;` in sight at all (e.g. `p=none) dkim=pass
# header.d=paypal.com (x`) — `_parse_dmarc_tags`'s `partition("=")` only
# splits on the FIRST `=`, so everything up to the next `;` (or end of
# record) becomes the tag value verbatim. That value is rendered into a
# `(p=...)` RFC 5322 COMMENT below, where an unescaped ``)`` closes the
# comment early and an unescaped ``(`` opens a fresh one — either lets
# attacker-published DNS content masquerade as trailing header structure.
_DMARC_POLICY_TOKENS = frozenset({"none", "quarantine", "reject"})


def _safe_dmarc_policy(policy: str) -> str:
    """Render a DMARC ``p=`` value safe for the ``(p=...)`` comment.

    The known-good case (the only one that materializes in practice, and the
    only one :func:`evaluate_dmarc`'s own disposition logic — ``policy in
    ("reject", "quarantine")`` — treats as meaningful) is returned UNCHANGED:
    a byte-identical no-op for ``none``/``quarantine``/``reject``.

    Anything else came straight out of the attacker's own DNS TXT record with
    no RFC 5322 quoting available to it in this position (a ``(p=...)``
    comment is not a ``pvalue``, so :func:`_safe_pvalue`'s quoted-string
    escaping does not apply here) — so it is stripped of the characters that
    would let it forge comment/header structure (``(``, ``)``, ``;``,
    CR/LF/NUL) and bounded to :data:`MAX_PVALUE_LENGTH`, falling back to
    ``unknown`` if nothing is left.
    """
    if policy in _DMARC_POLICY_TOKENS:
        return policy
    sanitized = re.sub(r"[()\\;\r\n\x00]", "", policy)[:MAX_PVALUE_LENGTH]
    return sanitized or "unknown"


def _dmarc_from_clause(from_domain: str | None) -> str:
    """The `` header.from=<domain>`` propspec, or ``""`` when there is no
    From domain to report.

    RFC 8601 §2.2 allows a ``resinfo`` with no ``propspec`` at all, so an
    absent/unparseable RFC5322.From (:func:`_from_domain` returns ``None``)
    now omits ``header.from=`` entirely rather than emitting the nonsensical
    literal ``header.from=None`` the old raw ``f"...{from_domain}"``
    interpolation produced. When present, ``from_domain`` is rendered through
    :func:`_safe_pvalue` — it is attacker-controlled (the RFC5322.From header
    of the message they sent), so it needs the same treatment as every other
    value in this section.
    """
    if not from_domain:
        return ""
    return f" header.from={_safe_pvalue(from_domain)}"


# --- RFC 7489 §6.6.3 "Policy Discovery" ---------------------------------------
#
# Query `_dmarc.<From domain>`; if that publishes no record, query
# `_dmarc.<Organizational Domain>` -- ONCE -- and, if found, apply ITS `sp=`
# (falling back to its `p=` when `sp=` is absent), so `mail.paypal.com`, which
# almost certainly publishes no DMARC record of its own, still inherits
# `paypal.com`'s protection. The Organizational Domain is the PSL-registrable
# domain (:func:`organizational_domain`); nothing between the From domain and
# the Organizational Domain is ever queried, and nothing above it (never a
# `_dmarc.com` / `_dmarc.co.uk` / `_dmarc.github.io`). That bounds the DNS
# cost at two lookups per candidate From domain however deep an
# attacker-chosen subdomain chain is.


def _dmarc_policy_candidates(domain: str) -> list[str]:
    """Domains to query for a DMARC policy record, in order: ``domain`` itself,
    then (when different) its Organizational Domain -- RFC 7489 §6.6.3. One
    entry when ``domain`` already is its Organizational Domain (or has none:
    a public suffix, a single label), so those cost a single lookup."""
    organizational = organizational_domain(domain)
    if organizational == domain.strip().rstrip(".").lower():
        return [domain]
    return [domain, organizational]


def _lookup_dmarc_policy_record(
    from_domain: str,
    resolver: _DmarcResolver,
    deadline: float | None,
) -> tuple[str | None, bool]:
    """Find the DMARC TXT record to apply for ``from_domain`` (RFC 7489 §6.6.3):
    ``_dmarc.<from_domain>`` itself first, then -- if that publishes none --
    ``_dmarc.<Organizational Domain>`` once, via :func:`_dmarc_policy_candidates`.

    Returns ``(record, is_from_domains_own_record)``. ``record`` is ``None``
    when no ``v=DMARC1`` record was found at either name.
    ``is_from_domains_own_record`` is ``True`` only for a record found at
    ``_dmarc.<from_domain>`` itself -- ``False`` for the Organizational
    Domain's, which the caller (:func:`evaluate_dmarc`) uses to decide between
    ``sp=`` and ``p=``.

    The FIRST (own-domain) lookup's resolver failure propagates OUT
    uncaught -- letting :func:`evaluate_dmarc`'s own ``except Exception``
    degrade the WHOLE evaluation to ``temperror`` (and say where the message goes: Junk, but for
    a timeout on a single From domain, see there). A resolver failure on
    the Organizational-Domain lookup is swallowed and treated as "no record"
    instead -- a transient DNS blip there must not escalate a message past
    what the first failure already would have.

    ``deadline``, when given, gates the Organizational-Domain lookup: once it is exhausted the
    lookup is not made and ``TimeoutError`` is raised, so the evaluation is
    ``temperror``, not "no record". That lookup finds the policy of a subdomain's mail, and a
    sender can spend the budget on slow answers of its own (a From with several domains of its
    own, each answering just inside the lookup timeout): "the policy could not be read" must not
    become "the domain publishes none". A record the own-domain lookup found stands (it returns
    before the deadline is looked at). A ``None`` deadline (the default for every direct/test
    caller) never gates it.
    """
    candidates = _dmarc_policy_candidates(from_domain)
    own_record = resolver(f"_dmarc.{candidates[0]}")
    if own_record and _DMARC_VERSION.search(own_record):
        return (own_record, True)

    for candidate in candidates[1:]:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("AUTH_TOTAL_DEADLINE exceeded before the organizational lookup")
        try:
            record = resolver(f"_dmarc.{candidate}")
        except Exception:  # noqa: BLE001 - an org-domain blip must not escalate past "no record"
            continue
        if record and _DMARC_VERSION.search(record):
            return (record, False)
    return (None, False)


# RFC 7489 §6.3's policy ordering, most to least strict — used to pick the
# "most strict policy selected among the checks that fail" (§6.6.1) when
# :func:`evaluate_dmarc` is given more than one candidate Author Domain (an
# ambiguous/multi-valued From — see :data:`MAX_FROM_DOMAINS`). An unknown
# token (attacker-published garbage a `p=`/`sp=` tag holds that isn't one of
# the three) ranks alongside ``none`` — the SAME "not meaningful for
# disposition" treatment the single-domain path already gives it via
# `policy in ("reject", "quarantine")`.
_DMARC_POLICY_RANK = {"none": 0, "quarantine": 1, "reject": 2}


def _strictest_policy(policies: list[str]) -> str:
    """Strictest policy token among ``policies`` (RFC 7489 §6.3 ordering:
    reject > quarantine > none). Empty input — no policy discovered anywhere
    — returns ``"none"``, the same monitor-only default a single-domain miss
    already uses."""
    if not policies:
        return "none"
    return max(policies, key=lambda p: _DMARC_POLICY_RANK.get(p, 0))


def _aligned_pass(
    from_domain: str,
    spf_result: str,
    spf_domain: str,
    dkim_result: str,
    dkim_domain: str | None,
    dkim_pass_domains: tuple[str, ...],
    *,
    strict_spf: bool = False,
    strict_dkim: bool = False,
) -> bool:
    """An SPF pass or any verified DKIM signature aligned with the From domain."""
    if spf_result == "pass" and spf_domain and _aligned(spf_domain, from_domain, strict=strict_spf):
        return True
    # Every signature that verified counts, including those after the first (RFC 7489 §4.2).
    passed = ((dkim_domain,) if dkim_result == "pass" and dkim_domain else ()) + dkim_pass_domains
    return any(
        bool(domain) and _aligned(domain, from_domain, strict=strict_dkim) for domain in passed
    )


def evaluate_dmarc(
    from_domain: str | None,
    spf_result: str,
    spf_domain: str,
    dkim_result: str,
    dkim_domain: str | None,
    *,
    resolver: _DmarcResolver | None = None,
    extra_from_domains: tuple[str, ...] = (),
    dkim_pass_domains: tuple[str, ...] = (),
    dkim_temperror_domains: tuple[str, ...] = (),
    deadline: float | None = None,
    from_fault: str | None = None,
) -> tuple[str, str, SpecialFolder]:
    """RFC 7489 DMARC evaluation; TXT resolver injectable for tests (no live DNS).

    Returns ``(result, method_string, disposition)``.

    **A structural fault of the From** (``from_fault``: the reason
    :func:`_author_domains` gives): ``("permerror", 'dmarc=permerror reason="..."', JUNK)``
    whatever the domains, SPF and DKIM say, and nothing is looked up. RFC 7489 section 6.6.1 lets a
    receiver treat a malformed or multi-valued From as failing; a message with several From
    fields, too many domains, a domain that is no domain name, or an originator that is not a From
    (a Sender or Resent-From, where no From names a domain) cannot be judged for the domain a
    client shows. The reason is a value of the code's choosing
    (rendered by :func:`_safe_pvalue`: a value, never structure), and never any part of the From.

    No ``from_domain`` (and no ``extra_from_domains``) is the monitor-only
    default: ``("none", ..., SpecialFolder.INBOX)`` — NOT Junk. Otherwise,
    policy discovery for a given domain is :func:`_lookup_dmarc_policy_record`
    — ``_dmarc.<domain>`` itself, falling back (RFC 7489 §6.6.3) to
    ``_dmarc.<Organizational Domain>`` (:func:`organizational_domain`, via the
    Public Suffix List) once. No ``v=DMARC1`` record at either name is
    likewise the monitor-only default.

    **Ambiguous From** (``extra_from_domains`` non-empty — more than one
    candidate Author Domain, via :func:`_from_domains`/:data:`MAX_FROM_DOMAINS`
    — RFC 7489 §6.6.1): NEVER attempts a pass. §6.6.1 directs applying the
    DMARC check to EACH candidate domain and taking the most strict policy
    among the checks that fail; this deliberately goes one step more
    conservative than a literal per-domain alignment re-check — every
    candidate is treated as failed outright, full stop, rather than
    re-running SPF/DKIM alignment against each one — because letting ANY
    candidate "win" a pass is the same class of exploit this defect closes
    (an attacker including their own aligned domain as one of several
    addresses to launder a spoofed one past evaluation). Disposition is then
    the strictest policy (:func:`_strictest_policy`) discovered across ALL
    candidates (two lookups at most, per domain) — Junk if any
    candidate resolves to ``reject``/``quarantine``, Inbox otherwise (still
    reported as ``dmarc=fail``, never ``dmarc=none``, per §6.6.1). The method
    string's ``header.from=`` reports only the FIRST candidate — the address
    most MUAs would display — for AR-header readability; the disposition
    decision itself is not limited to it.

    Single, unambiguous From: DMARC pass (SPF-aligned-pass OR
    DKIM-aligned-pass, via :func:`_aligned` — relaxed by default, strict when
    the discovered record's ``adkim=``/``aspf=`` tag is ``s``, RFC 7489
    §3.1.1/§3.1.2) always disposes to INBOX. The DKIM pass is any signature that verified:
    ``dkim_result``/``dkim_domain`` (the first signature's) or a ``d=`` of ``dkim_pass_domains``
    (the others that passed, :func:`check_dkim_signatures`). When nothing aligned passes but a
    signature ALIGNED with the From (``dkim_result``/``dkim_domain`` when ``temperror``, or a
    ``d=`` of ``dkim_temperror_domains``) could not be checked (its key lookup failed after its
    retry), the result is ``temperror``, not ``fail`` (RFC 7489 section 6.6.2: the message's
    authentication could not be determined); it goes where ``fail`` would (the policy's
    disposition), so what reaches the Inbox is the same. On DMARC fail,
    ``p=``/``sp=``-as-selected-by-policy-discovery of ``reject``/``quarantine``
    routes to ``SpecialFolder.JUNK``; ``none`` stays INBOX.

    Never raises: a policy that cannot be read (a resolver error on the From domain's OWN lookup,
    the first of the discovery, or a budget spent before the Organizational-Domain lookup,
    :func:`_lookup_dmarc_policy_record`) degrades the WHOLE evaluation to ``temperror``. Where the
    message goes then depends on who could have caused the failure (a message DMARC
    could not judge is not put in the Inbox for a failure a sender can cause):

    * An ambiguous From: ANY failure on ANY candidate (a timeout or anything else) is
      ``temperror`` and JUNK. The candidate domains are the SENDER's to choose, and so are their
      name servers: one of its own that never answers would otherwise clear the victim's
      ``p=reject`` out of the evaluation, with no malformed byte in the message.
    * A single From domain: a DNS TIMEOUT (``dns.exception.Timeout``, which the resolver's
      ``LifetimeTimeout`` is, a lookup that every server answered with SERVFAIL or REFUSED,
      ``dns.resolver.NoNameservers``, or the ``TimeoutError`` of a budget spent before the
      Organizational-Domain lookup) is ``temperror`` and the Inbox, as it was before H-1. The
      name is the From domain itself, whose name servers are not the sender's to stall (a spoof
      is of somebody else's domain), so a timeout there is our resolver's or the network's: no
      sender gains by it, and sending every message with a published policy to Junk for the
      length of a resolver outage would serve no one. (A From domain whose name servers the
      sender controls, a subdomain of the victim's it has taken over, can still do it.) ANY OTHER
      exception is ``temperror`` and JUNK: it is raised by the input (a From domain that
      dnspython's name handling or the Public Suffix List cannot take: a label of 64 characters,
      ``a..victim.example``) or it is a bug, and a sender can write the first at will.

    Junk is not a drop: legitimate mail that meets such a failure is still delivered, to Junk.

    ``from_domain`` renders through :func:`_dmarc_from_clause` (omitting
    ``header.from=`` entirely instead of ``from_domain``'s literal ``None``
    when absent) and ``policy`` — read straight off the attacker's own DNS
    TXT record(s) — renders through :func:`_safe_dmarc_policy`; see both for
    why. The DISPOSITION decision below still reads the RAW ``policy``
    string(s) (``policy in ("reject", "quarantine")`` / ``_strictest_policy``
    over raw tokens), never the sanitized rendering — sanitization is a
    display-time concern only and must not change what ships to Junk vs.
    Inbox.
    """
    if resolver is None:
        resolver = _default_dmarc_resolver

    if from_fault is not None:
        return (
            "permerror",
            f"dmarc=permerror reason={_safe_pvalue(from_fault)}",
            SpecialFolder.JUNK,
        )

    if not from_domain:
        return ("none", f"dmarc=none{_dmarc_from_clause(from_domain)}", SpecialFolder.INBOX)

    if extra_from_domains:
        candidates = [from_domain, *extra_from_domains]
        try:
            discovered_policies: list[str] = []
            for candidate in candidates:
                record, is_own = _lookup_dmarc_policy_record(candidate, resolver, deadline)
                if record is None:
                    continue
                tags = _parse_dmarc_tags(record)
                policy = tags.get("p", "none") if is_own else tags.get("sp", tags.get("p", "none"))
                discovered_policies.append(policy)
        except Exception:  # noqa: BLE001 - any resolver/DNS failure degrades, never raises
            return (
                "temperror",
                f"dmarc=temperror{_dmarc_from_clause(from_domain)}",
                SpecialFolder.JUNK,
            )
        strictest = _strictest_policy(discovered_policies)
        disposition = (
            SpecialFolder.JUNK if strictest in ("reject", "quarantine") else SpecialFolder.INBOX
        )
        return (
            "fail",
            f"dmarc=fail{_dmarc_from_clause(from_domain)} (p={_safe_dmarc_policy(strictest)})",
            disposition,
        )

    try:
        record, is_own_domain = _lookup_dmarc_policy_record(from_domain, resolver, deadline)
    except (dns.exception.Timeout, dns.resolver.NoNameservers, TimeoutError):
        # (a DNS timeout or a lookup nobody answered (SERVFAIL, REFUSED), or the budget spent: the
        # Inbox as before; the docstring says why)
        return (
            "temperror",
            f"dmarc=temperror{_dmarc_from_clause(from_domain)}",
            SpecialFolder.INBOX,
        )
    except Exception:  # noqa: BLE001 - any other failure degrades, never raises
        return (
            "temperror",
            f"dmarc=temperror{_dmarc_from_clause(from_domain)}",
            SpecialFolder.JUNK,
        )

    if record is None:
        return ("none", f"dmarc=none{_dmarc_from_clause(from_domain)}", SpecialFolder.INBOX)

    tags = _parse_dmarc_tags(record)
    # Own-domain record: `p=` applies to the domain itself, as always.
    # Organizational-Domain record (the From domain is a subdomain of it): `sp=`
    # — the subdomain policy — applies when present, falling back to that
    # record's own `p=` when it is not (RFC 7489 §6.3, §6.6.3).
    policy = tags.get("p", "none") if is_own_domain else tags.get("sp", tags.get("p", "none"))
    strict_spf = tags.get("aspf", "r").strip().lower() == "s"
    strict_dkim = tags.get("adkim", "r").strip().lower() == "s"

    if _aligned_pass(
        from_domain,
        spf_result,
        spf_domain,
        dkim_result,
        dkim_domain,
        dkim_pass_domains,
        strict_spf=strict_spf,
        strict_dkim=strict_dkim,
    ):
        return (
            "pass",
            f"dmarc=pass{_dmarc_from_clause(from_domain)} (p={_safe_dmarc_policy(policy)})",
            SpecialFolder.INBOX,
        )

    disposition = SpecialFolder.JUNK if policy in ("reject", "quarantine") else SpecialFolder.INBOX
    # a signature aligned with the From that could not be checked: the authentication is
    # undetermined, not failed (the disposition is the one of a fail)
    unchecked = (
        (dkim_domain,) if dkim_result == "temperror" and dkim_domain else ()
    ) + dkim_temperror_domains
    if any(
        bool(domain) and _aligned(domain, from_domain, strict=strict_dkim) for domain in unchecked
    ):
        return (
            "temperror",
            f"dmarc=temperror{_dmarc_from_clause(from_domain)} (p={_safe_dmarc_policy(policy)})",
            disposition,
        )
    return (
        "fail",
        f"dmarc=fail{_dmarc_from_clause(from_domain)} (p={_safe_dmarc_policy(policy)})",
        disposition,
    )


# --- ARC inbound-chain verification + gated override (RFC 8617) -------
#
# The RECEIVE-side counterpart to smtp/submission.py's `_arc_seal` (which SEALS an outbound
# redirect). Here we VERIFY an inbound ARC chain and stamp its verdict (informational, always) —
# and, only for an operator-trusted sealer, OVERRIDE a DMARC-fail Junk disposition so
# legitimately-forwarded mail (whose original SPF/DKIM necessarily broke at
# the forwarding hop) still reaches the Inbox. `_arc_override_disposition`'s
# four-way AND is the entire security boundary: cv=pass alone proves nothing
# (anyone can self-seal with their own real DKIM key under their own domain)
# — membership in `arc_trusted_sealers` is what a spammer cannot forge.
#
# `dkim.arc_verify` itself has NO bound on chain length: it walks every ARC
# set the message carries, issuing 2 dnsfunc calls per set (the AMS key and
# the AS key) and, inside `verify_instance`, rescanning the FULL ARC header
# list per instance it verifies — O(n^2) CPU on top of the O(n) DNS calls.
# Both costs are entirely attacker-controlled: an inbound message can carry
# any number of ARC-Seal header fields regardless of whether dkimpy's own
# `arc_sign` would ever have produced them (its 50-instance ceiling is a
# SIGNING-side check only — see dkimpy's `ARC.sign`'s `INSTANCE_LIMIT`, which
# `ARC.verify` never consults). `MAX_ARC_SETS` + `_count_arc_seal_headers`
# below close that gap on the VERIFY side, cheaply and before a single
# dnsfunc call is made.

_ArcDnsFunc = Callable[..., bytes | None]

# RFC 8617 §4.2.1: "an ARC Set ... MUST NOT exceed a value of fifty (50)" —
# the chain's instance numbers run 1..N with N capped at 50, so counting
# `ARC-Seal` header fields (exactly one per ARC Set, RFC 8617 §4.1) gives the
# chain length directly. A chain longer than this is a protocol violation on
# its face, not a transient/DNS condition, so `check_arc` fails closed
# (`arc=fail`) WITHOUT ever calling `dkim.arc_verify` — zero DNS, and no
# O(n^2) header rescan — rather than paying to discover what dkimpy would
# have concluded anyway (dkimpy enforces the same 50 on the signing side but
# not on verify, so an attacker who hand-crafts headers is not bound by it).
MAX_ARC_SETS = 50


def _count_arc_seal_headers(content: bytes | SplitMessage) -> int:
    """Count ``ARC-Seal`` header fields in ``content``'s header block.

    Cheap and bounded: only the header block (the bytes before the first
    blank-line boundary, via :func:`pyexchangeserver.content.headers.
    header_block_bounds` — same split :func:`_strip_own_authres` uses) is scanned;
    the body is never touched, not even copied, and no MIME/email parsing happens at all —
    just the existing byte-level line-splitting
    (:func:`pyexchangeserver.content.headers.split_header_lines`) and
    folding-aware grouping (:func:`pyexchangeserver.content.headers.
    group_header_lines`)/name extraction (:func:`pyexchangeserver.content.
    headers.header_group_name`) helpers. This count IS the ARC chain length
    (RFC 8617 §4.1: exactly one ``ARC-Seal`` per ARC Set), so
    :func:`check_arc` uses it to enforce :data:`MAX_ARC_SETS` BEFORE calling
    ``dkim.arc_verify`` at all.
    """
    groups = group_header_lines(split_header_lines(_header_block_of(content)))
    return sum(1 for group in groups if header_group_name(group).lower() == b"arc-seal")


def _arc_seal_domain(as_domain: bytes | None) -> str | None:
    """Decode+lowercase an ARC-Seal ``d=`` (the sealer identity); mirrors
    :func:`_dkim_domain` but additionally lowercases so it compares
    case-insensitively against `arc_trusted_sealers` (itself lowercased by
    :meth:`Config.from_env`)."""
    if as_domain is None:
        return None
    if isinstance(as_domain, bytes):
        return as_domain.decode("utf-8", "replace").lower()
    return as_domain.lower()


def _outermost_aar_dmarc_pass(aar_value: bytes) -> bool:
    """Whether the outermost ARC-Authentication-Results carries ``dmarc=pass``.

    ``aar_value`` is the raw header value INCLUDING its leading ``i=<n>; ``
    instance tag (``authres.parse_value`` raises ``SyntaxError`` on that raw
    form), so the tag is stripped first. NEVER raises: any decode/strip/parse
    failure — including a value with no ``i=<n>; `` prefix at all — degrades
    to ``False`` rather than propagating, since this reads content an
    upstream (possibly adversarial) sealer wrote. A value over
    :data:`~pyexchangeserver.content.headers.AUTHRES_HEADER_LIMIT` bytes is ``False`` unparsed:
    that only ever leaves the mail where it already was (no ARC override), no sealer writes an
    AAR that long, and ``authres`` would spend seconds on a 64 KB one.
    """
    if len(aar_value) > AUTHRES_HEADER_LIMIT:
        return False  # not a real AAR (they are a few hundred bytes); not worth the parse time
    try:
        text = aar_value.decode("utf-8", "replace")
        stripped = re.sub(r"^\s*i=\d+\s*;\s*", "", text, count=1)
        parsed = authres.parse_value(stripped)
        return any(
            getattr(result, "method", None) == "dmarc" and getattr(result, "result", None) == "pass"
            for result in parsed.results
        )
    except Exception:  # noqa: BLE001 - untrusted upstream content must never raise
        return False


def check_arc(
    content: bytes | SplitMessage, *, dnsfunc: _ArcDnsFunc | None = None
) -> tuple[str, str | None, bool, str]:
    """RFC 8617 ARC chain verify; ``dnsfunc`` injectable for tests (no live DNS).

    As :func:`check_dkim`, dkimpy reads the header block of ``content`` alone and the body of each
    ARC-Message-Signature is hashed in pieces (:mod:`pyexchangeserver.smtp.instream`): the chain
    status, the sealer and the reading of its AAR are those of ``dkim.arc_verify(content)``.

    Returns ``(cv_result, seal_domain, original_dmarc_pass, method_string)``.
    ``cv_result`` is one of ``pass``/``fail``/``none``/``temperror``.
    ``seal_domain`` is the outermost ARC-Seal's ``d=`` (the sealer that handed
    us the message), or ``None`` when there is no ARC chain at all.
    ``original_dmarc_pass`` reflects the outermost hop's OWN claimed DMARC
    verdict (:func:`_outermost_aar_dmarc_pass`) — only meaningful, and only
    computed, when ``cv_result == "pass"`` (an unvalidated or absent chain has
    no trustworthy claim to read).

    No ARC headers is the common case: ``dkim.arc_verify`` returns
    ``(CV_None, [], ...)`` BEFORE calling ``dnsfunc`` at all — zero DNS cost.
    A bare Python ``None`` chain-validation-status (RFC 8617: an intermediate
    ARC-Seal itself reported ``cv=fail``, terminating the chain) is treated as
    ``fail``, not ``none`` — an ambiguous/terminated chain must never be
    treated as absent.

    A chain longer than :data:`MAX_ARC_SETS` (RFC 8617 §4.2.1's 50-ARC-Set
    cap) is REJECTED WITHOUT EVER CALLING ``dkim.arc_verify`` — an over-long
    chain is a protocol violation, not a temporary error, so this returns
    the plain ``fail`` verdict shape ``("fail", None, False, "arc=fail")``
    directly. This is the load-bearing bound: unlike every individual DNS
    round trip (bounded by :data:`DNS_LOOKUP_TIMEOUT`), ``dkim.arc_verify``
    itself has NO bound on how many ARC sets it will walk — 2 dnsfunc calls
    and an O(n) header rescan per set, so an attacker-supplied chain of
    thousands of sets is both an unbounded-DNS-count and unbounded-CPU (the
    rescan makes the total O(n^2)) vector. See :data:`MAX_ARC_SETS`'s own
    comment for the full accounting. The remaining :data:`AUTH_TOTAL_DEADLINE`
    budget is enforced separately, INSIDE this call, by the caller wrapping
    ``dnsfunc`` itself (:func:`_deadline_bound_dnsfunc`, applied by
    :func:`authenticate_inbound`) rather than by a parameter here — so a
    chain that's within :data:`MAX_ARC_SETS` but whose lookups collectively
    run long still can't hold the executor thread past the budget.

    Never raises: unlike :func:`check_dkim`'s underlying ``dkim.DKIM``,
    ``dkim.arc_verify``'s internal guard is only ``except DKIMException`` — a
    ``dnsfunc`` raising a bare ``RuntimeError``/``dns.exception.Timeout``
    propagates OUT UNCAUGHT of ``dkim.arc_verify`` itself. So the entire body
    (verify + AAR parse) is wrapped in a broad ``try/except Exception``,
    exactly like :func:`check_dkim`'s DNS/dnsfunc-failure guard — an auth
    check must never block delivery.

    ``seal_domain`` (the outermost ARC-Seal's ``d=`` tag — controlled by
    whoever sealed the chain, trusted or not: this method string is stamped
    unconditionally, before :func:`_arc_override_disposition` ever consults
    ``arc_trusted_sealers``) is rendered into ``header.d=`` through
    :func:`_safe_pvalue`, exactly like :func:`check_dkim`'s ``d=``. A no-op on
    any ordinary sealer domain.
    """
    try:
        if _count_arc_seal_headers(content) > MAX_ARC_SETS:
            return ("fail", None, False, "arc=fail")

        resolved_dnsfunc = dnsfunc if dnsfunc is not None else _default_dkim_dnsfunc
        header, segments = dkim_view(*_split_pieces(content))
        cv, result_data, _reason = arc_verify_in_pieces(
            header, segments, dnsfunc=_surface_dns_timeouts(resolved_dnsfunc)
        )

        if cv == dkim.CV_Pass:
            cv_result = "pass"
        elif cv == dkim.CV_Fail:
            cv_result = "fail"
        elif cv == dkim.CV_None:
            cv_result = "none"
        else:  # bare Python None: chain terminated upstream (RFC 8617) — treat as fail
            cv_result = "fail"

        seal_domain = _arc_seal_domain(result_data[0]["as-domain"]) if result_data else None

        original_dmarc_pass = False
        if cv_result == "pass" and result_data:
            original_dmarc_pass = _outermost_aar_dmarc_pass(result_data[0]["aar-value"])

        method = f"arc={cv_result}"
        if seal_domain:
            method += f" header.d={_safe_pvalue(seal_domain)}"
        return (cv_result, seal_domain, original_dmarc_pass, method)
    except Exception:  # noqa: BLE001 - any dnsfunc/DNS/parse failure degrades, never raises
        return ("temperror", None, False, "arc=temperror")


def _arc_override_disposition(
    disposition: SpecialFolder,
    *,
    cv_result: str,
    seal_domain: str | None,
    original_dmarc_pass: bool,
    trusted_sealers: frozenset[str],
) -> SpecialFolder:
    """Flip a Junk disposition to Inbox ONLY for a fully-validated ARC chain
    from an operator-trusted sealer that itself observed a DMARC pass.

    PURE and exception-free (string/frozenset membership only). Returns
    ``SpecialFolder.INBOX`` iff ALL FOUR hold:
    - ``disposition == SpecialFolder.JUNK`` (nothing to override otherwise);
    - ``cv_result == "pass"`` (the ARC chain cryptographically validates);
    - ``seal_domain is not None and seal_domain in trusted_sealers`` — the
      SOLE defense against a spammer self-sealing a forged ``dmarc=pass``:
      cv=pass alone proves nothing, since anyone can seal with their own real
      DKIM key under their own domain, so this membership check is an
      explicit, independent AND term — never inferred from cv_result alone;
    - ``original_dmarc_pass`` (the trusted sealer's own hop actually saw a
      DMARC pass, not just any ARC chain).

    Every other combination returns ``disposition`` unchanged.
    """
    if (
        disposition == SpecialFolder.JUNK
        and cv_result == "pass"
        and seal_domain is not None
        and seal_domain in trusted_sealers
        and original_dmarc_pass
    ):
        return SpecialFolder.INBOX
    return disposition


def _deadline_bound_dnsfunc(fn: _DkimDnsFunc, deadline: float) -> _DkimDnsFunc:
    """Wrap a dkimpy-convention ``dnsfunc(name, timeout=...)`` so that once
    ``time.monotonic() >= deadline`` it raises instead of performing another
    lookup — :func:`authenticate_inbound`'s enforcement of
    :data:`AUTH_TOTAL_DEADLINE` *inside* :func:`check_dkim`/:func:`check_arc`,
    not just around them.

    The `if time.monotonic() >= deadline` checks already bracketing each
    stage in :func:`authenticate_inbound` only catch a budget already
    exhausted by an EARLIER stage — they cannot stop a single stage's OWN
    dnsfunc calls from blowing the budget. This matters most for
    :func:`check_arc`: ``dkim.arc_verify`` calls its dnsfunc up to twice per
    ARC set (AMS key + AS key), and a chain at :data:`MAX_ARC_SETS` (50) can
    still issue up to 100 sequential calls, each individually bounded by
    :data:`DNS_LOOKUP_TIMEOUT` but not bounded in aggregate — 100 * 5s =
    500s, dwarfing the 20s total budget. Wrapping the dnsfunc itself makes
    the deadline effective INSIDE that loop, call by call, rather than only
    at its entry.

    Raises a bare ``TimeoutError`` once past the deadline — deliberately
    not a ``dkim`` exception type, since :func:`check_dkim`/:func:`check_arc`
    both already degrade ANY dnsfunc failure to ``temperror`` via a broad
    ``except Exception`` (see their docstrings), so no more specific type is
    needed here. Preserves the ``(name, timeout=...)`` calling convention
    ``dkim.DKIM.verify``/``dkim.arc_verify`` use (dkimpy's sole call site is
    ``dnsfunc(name, timeout=timeout)``) so the wrapper is a transparent
    substitute for ``fn`` — whether ``fn`` is the module's own default
    resolver or a caller-injected one (a test's fake, kept wrapped too, so
    the deadline bound stays testable without live DNS).
    """

    def wrapped(name: bytes, timeout: float = DNS_LOOKUP_TIMEOUT) -> bytes | None:
        if time.monotonic() >= deadline:
            raise TimeoutError("AUTH_TOTAL_DEADLINE exceeded before dnsfunc call")
        return fn(name, timeout=timeout)

    return wrapped


@dataclass(frozen=True, slots=True)
class InboundVerdict:
    """What :func:`authenticate_inbound_verdict` decided: the ``disposition``, and what a trusted
    forwarder (:mod:`~pyexchangeserver.smtp.forwarders`) needs to move a message out of Junk.

    ``dmarc_failed_from`` is the From domain when the message is in Junk for ONE reason: DMARC said
    ``fail`` for a single readable From domain and the ARC override did not clear it (None for
    any other reason: a temperror or permerror, a structural fault, several domains, a spent time
    budget, an exception, or a disposition that is not Junk). ``spf_result`` and ``spf_domain`` are
    the SPF check's, whose domain is the envelope sender's when there is one. ``from_aligned``
    records our own aligned SPF or DKIM pass, independently of any Inbox filing override."""

    disposition: SpecialFolder
    dmarc_failed_from: str | None = None
    spf_result: str = "none"
    spf_domain: str = ""
    from_aligned: bool = False


@overload
def authenticate_inbound_verdict(
    content: bytes,
    *,
    peer_ip: str | None,
    helo: str | None,
    mail_from: str | None,
    authserv_id: str,
    spf_resolver: _SpfResolver | None = None,
    dkim_dnsfunc: _DkimDnsFunc | None = None,
    dmarc_resolver: _DmarcResolver | None = None,
    arc_dnsfunc: _ArcDnsFunc | None = None,
    arc_trusted_sealers: frozenset[str] = frozenset(),
    now: datetime | None = None,
    received: bytes | SplitMessage | None = None,
    reading: MessageReading | None = None,
) -> tuple[bytes, InboundVerdict]: ...


@overload
def authenticate_inbound_verdict(
    content: SplitMessage,
    *,
    peer_ip: str | None,
    helo: str | None,
    mail_from: str | None,
    authserv_id: str,
    spf_resolver: _SpfResolver | None = None,
    dkim_dnsfunc: _DkimDnsFunc | None = None,
    dmarc_resolver: _DmarcResolver | None = None,
    arc_dnsfunc: _ArcDnsFunc | None = None,
    arc_trusted_sealers: frozenset[str] = frozenset(),
    now: datetime | None = None,
    received: bytes | SplitMessage | None = None,
    reading: MessageReading | None = None,
) -> tuple[SplitMessage, InboundVerdict]: ...


def authenticate_inbound_verdict(
    content: bytes | SplitMessage,
    *,
    peer_ip: str | None,
    helo: str | None,
    mail_from: str | None,
    authserv_id: str,
    spf_resolver: _SpfResolver | None = None,
    dkim_dnsfunc: _DkimDnsFunc | None = None,
    dmarc_resolver: _DmarcResolver | None = None,
    arc_dnsfunc: _ArcDnsFunc | None = None,
    arc_trusted_sealers: frozenset[str] = frozenset(),
    now: datetime | None = None,
    received: bytes | SplitMessage | None = None,
    reading: MessageReading | None = None,
) -> tuple[bytes | SplitMessage, InboundVerdict]:
    """SPF → DKIM → DMARC → ARC orchestrator (owner-locked order): the body of
    :func:`authenticate_inbound`, which answers with the disposition alone; ``_deliver`` calls this
    one for the detail a trusted forwarder needs (:class:`InboundVerdict`).

    Runs :func:`check_spf`, :func:`check_dkim`, then :func:`_author_domains` +
    :func:`evaluate_dmarc`, then :func:`check_arc`; stamps all four
    method strings via :func:`stamp_inbound`; returns
    ``(stamped_content, disposition)``.

    ``content`` is the message as bytes, and ``stamped_content`` is bytes (one new copy of the
    message, made at the end). Or it is a :class:`SplitMessage`, which this delivery's
    ``_deliver`` passes: the checks read it where it lies (the header block, and the body in
    pieces), the stamp is an edit of its header block, and ``stamped_content`` is that same
    message, stamped, with no copy of the body made at all.

    **Which bytes each check reads**. ``content`` is the message the
    server keeps: every header block of it written as the parser reads it
    (:func:`~pyexchangeserver.content.mime.straighten_headers`), which is what a client reads of
    the header blocks and what DMARC's From is read from. A DKIM signature and an ARC chain are
    over the bytes the sender signed, and writing a part's header block or a blank line changes the
    body hash: when the message was written, ``received`` is the message as it came, and the two
    checks read that (:func:`check_dkim`, :func:`check_arc`), so a pass the sender earned is a
    pass. The stamp, and everything after it, is of ``content``. A signature that dkimpy cannot
    read the message for (a first line that continues nothing makes ``rfc822_parse`` raise an
    ``IndexError``) is ``dkim=permerror``, and DMARC is still judged: it was, before, a
    ``dmarc=temperror`` stamped in its place, and the message went to the Inbox whatever the
    sender's policy said.

    **Which From DMARC judges**: every domain a reader names of the one
    a client shows. The strict reader that used to decide it and the display path read a great many
    fields differently, and a spoof of a ``p=reject`` domain went to the Inbox as "no From" where
    the server showed the victim. :func:`_author_domains` takes the union of what the strict
    reader, the modern header parser and the display path name -- the last from ``reading`` (the
    reading made at the end of DATA: ``_deliver`` passes it) or, without one, read from the header
    block -- and :func:`evaluate_dmarc` judges it: one domain as a single From, several as a
    multi-valued one, none as no From. A structural fault is ``dmarc=permerror`` in Junk.

    ARC verification always runs (when the deadline allows) and its verdict
    is always stamped — but it can only ever RAISE disposition (Junk →
    Inbox), via :func:`_arc_override_disposition`'s gated four-way AND, when
    the sealer is in ``arc_trusted_sealers``. An empty ``arc_trusted_sealers``
    (the default) means the override can structurally never fire — ARC stays
    informational-only stamping. It never raises a structural fault of the From (several fields,
    too many domains, no domain name, no From domain beside a Sender), nor a union of several
    domains: the sealer's ``dmarc=pass`` is its verdict on its reading of a From this server cannot
    settle, or on one domain of several. (It does raise the ``dmarc=fail`` of a union of one
    domain, as it raises any: see the comment above ``FROM_SEVERAL``.)

    **Fails safe: a message is never put in the Inbox because its verdict could not be
    reached.** The disposition is JUNK until ``evaluate_dmarc`` has answered, and its answer from
    then on. So whatever stops the pipeline before that -- an exception in any stage, the budget
    spent -- leaves the message in Junk, stamped as it always was (the fallback stamp is
    ``dmarc=temperror``). A DMARC policy that could not be read is ``temperror`` in
    ``evaluate_dmarc`` and Junk there too, but for a DNS timeout on a single From domain (see
    there for why that one stays in the Inbox). Once ``evaluate_dmarc`` has answered, an error or
    the budget in the ARC stage leaves its disposition (ARC can only raise it), and so does a
    stamp that fails. The Inbox used to be the answer to all of these: one line before the first
    header field that continues nothing (``rfc822_parse``'s ``IndexError``) made a spoof of a
    ``p=reject`` domain a ``dmarc=temperror`` Inbox delivery. Junk is not a drop: legitimate mail
    that meets an internal error is still delivered, to Junk.

    Enforces an overall wall-clock budget (:data:`AUTH_TOTAL_DEADLINE`) across
    the four checks: once the budget is exhausted, remaining checks are
    skipped (stamped ``temperror``) and disposition is JUNK (or, for ARC past the deadline,
    simply left as whatever DMARC already decided) —
    each individual DNS round trip is separately bounded by
    :data:`DNS_LOOKUP_TIMEOUT`, but a pathological combination of
    slow-but-not-individually-timed-out lookups must not stall the executor
    thread past this budget. The `time.monotonic() >= deadline` checks below
    only bound the GAPS between stages; the DKIM/ARC stages' own dnsfunc is
    additionally wrapped via :func:`_deadline_bound_dnsfunc` so the budget is
    enforced INSIDE those stages too — see that function's docstring for why
    this matters most for :func:`check_arc`'s per-ARC-set DNS loop. The
    wrapped dnsfunc is always passed explicitly (never ``None``) to
    :func:`check_dkim`/:func:`check_arc`, so their own "resolve the default
    when ``dnsfunc`` is ``None``" fallback — which would bypass the wrapper
    entirely — is never reached from here, whether or not a caller injected
    its own dnsfunc.

    Never raises: any unexpected internal error stamps a best-effort
    ``dmarc=temperror`` and returns ``(stamped_or_original_content, disposition)``, the
    disposition decided so far (JUNK when ``evaluate_dmarc`` had not answered) —
    a stamping/auth bug must never drop legitimate inbound mail.
    """
    deadline = time.monotonic() + AUTH_TOTAL_DEADLINE
    bounded_arc_dnsfunc = _deadline_bound_dnsfunc(
        arc_dnsfunc if arc_dnsfunc is not None else _default_dkim_dnsfunc, deadline
    )
    message = content if isinstance(content, SplitMessage) else SplitMessage(content)
    # (what the signatures are over: the message as it came when it was written, else the message)
    signed: bytes | SplitMessage = received if received is not None else message

    def stamped(methods: list[str]) -> bytes | SplitMessage:
        message.edit(
            lambda head: stamp_inbound(
                head,
                authserv_id=authserv_id,
                helo=helo,
                peer_ip=peer_ip,
                methods=methods,
                now=now,
            )
        )
        return message if isinstance(content, SplitMessage) else message.compose()

    # Where the message goes: Junk until `evaluate_dmarc` has answered. It is
    # replaced by that answer below, and by nothing else until then, so that every way out of
    # this function before that -- the exception handlers included -- returns it as it stands.
    disposition = SpecialFolder.JUNK
    # Why the From cannot be read as it is shown, when it cannot.
    from_fault: str | None = None
    # Whether the readers name more than one domain of it (a sealer's pass is no verdict on those).
    from_several = False
    # The one From domain DMARC failed, set only where the verdict is a clean ``fail``; see
    # :class:`InboundVerdict`. Never set on an exception path or once the budget is spent.
    failed_domain: str | None = None
    from_aligned = False
    spf_result, spf_domain = "none", ""

    try:
        spf_result, spf_domain, spf_method = check_spf(
            peer_ip, mail_from, helo, resolver=spf_resolver
        )

        # the first signature's verdict, and the d= of every other one that verified (DMARC
        # passes on any aligned one); the stamp names each signature that was verified
        dkim_pass_domains: tuple[str, ...] = ()
        dkim_temperror_domains: tuple[str, ...] = ()
        if time.monotonic() >= deadline:
            dkim_result, dkim_domain, dkim_method = "temperror", None, "dkim=temperror"
        else:
            # DKIM spends at most its own share, and leaves DMARC the time of two lookups
            # (the From domain's own record, then its organizational domain's)
            dkim_deadline = min(
                time.monotonic() + AUTH_DKIM_DEADLINE, deadline - 2 * DNS_LOOKUP_TIMEOUT
            )
            bounded_dkim_dnsfunc = _deadline_bound_dnsfunc(
                dkim_dnsfunc if dkim_dnsfunc is not None else _default_dkim_dnsfunc,
                dkim_deadline,
            )
            try:
                verdicts = check_dkim_signatures(
                    signed, dnsfunc=bounded_dkim_dnsfunc, retry_until=dkim_deadline
                )
                dkim_result, dkim_domain, _first_method = verdicts[0]
                dkim_pass_domains = tuple(
                    domain for result, domain, _ in verdicts[1:] if result == "pass" and domain
                )
                dkim_temperror_domains = tuple(
                    domain for result, domain, _ in verdicts[1:] if result == "temperror" and domain
                )
                dkim_method = "; ".join(method for _, _, method in verdicts)
            except MemoryError:
                raise
            except Exception:  # noqa: BLE001 - dkimpy cannot read the message as it came
                # (a first line that continues nothing makes its ``rfc822_parse`` raise an
                # IndexError): there is no signature to verify, and DMARC is still judged, on the
                # From of the header block the clients read
                dkim_result, dkim_domain, dkim_method = "permerror", None, "dkim=permerror"
                dkim_pass_domains = ()
                dkim_temperror_domains = ()

        if time.monotonic() >= deadline:
            # The budget is spent before DMARC could judge the message: Junk, not the Inbox.
            from_domains = _from_domains(message)
            from_domain = from_domains[0] if from_domains else None
            dmarc_method = f"dmarc=temperror{_dmarc_from_clause(from_domain)}"
            disposition = SpecialFolder.JUNK
        else:
            # ALL candidate Author Domains any reader names of the From a client shows
            # (:func:`_author_domains`), not just one — `from_domain` (the first: the domain the
            # clients are shown) plus `extra_from_domains` (everything else) together let
            # `evaluate_dmarc` judge a single From as one and detect an ambiguous/multi-valued
            # From (RFC 7489 §6.6.1) and fail it rather than silently treating it as "no domain"
            # -> dmarc=none -> INBOX. A structural fault the readers cannot settle comes back as
            # `author.fault`.
            author = _author_domains(message, reading)
            from_fault = author.fault
            from_several = len(author.domains) > 1
            from_domain = author.domains[0] if author.domains else None
            dmarc_result, dmarc_method, disposition = evaluate_dmarc(
                from_domain,
                spf_result,
                spf_domain,
                dkim_result,
                dkim_domain,
                resolver=dmarc_resolver,
                extra_from_domains=author.domains[1:],
                deadline=deadline,
                from_fault=from_fault,
                dkim_pass_domains=dkim_pass_domains,
                dkim_temperror_domains=dkim_temperror_domains,
            )
            # A published policy decides strictness. Without a record, use relaxed alignment
            # for automatic replies. An indeterminate verdict never authorizes one.
            from_aligned = dmarc_result == "pass"
            if dmarc_result == "none" and from_domain:
                from_aligned = _aligned_pass(
                    from_domain, spf_result, spf_domain, dkim_result, dkim_domain, dkim_pass_domains
                )
            if dmarc_result == "fail" and from_fault is None and len(author.domains) == 1:
                failed_domain = from_domain
            if from_fault is not None:
                # (the reason, and who sent it: never a byte of the header)
                log.info(
                    "inbound From is a structural fault (%s): peer=%s envelope-from=%r",
                    from_fault,
                    peer_ip,
                    mail_from,
                )

        if time.monotonic() >= deadline:
            arc_method = "arc=temperror"
            failed_domain = None
        else:
            cv_result, seal_domain, original_dmarc_pass, arc_method = check_arc(
                signed, dnsfunc=bounded_arc_dnsfunc
            )
            if from_fault is None and not from_several:
                disposition = _arc_override_disposition(
                    disposition,
                    cv_result=cv_result,
                    seal_domain=seal_domain,
                    original_dmarc_pass=original_dmarc_pass,
                    trusted_sealers=arc_trusted_sealers,
                )
            # (else the stamp is ARC's, and the verdict stays Junk: a trusted sealer's dmarc=pass
            # is its reading of a From this server cannot settle -- several From fields, a
            # domain that is no domain name, too many domains, a Sender and no From domain -- or
            # a verdict on one domain of several)

        verdict = InboundVerdict(
            disposition,
            failed_domain if disposition == SpecialFolder.JUNK else None,
            spf_result,
            spf_domain,
            from_aligned,
        )
        return (stamped([spf_method, dkim_method, dmarc_method, arc_method]), verdict)
    except Exception:  # noqa: BLE001 - a stamping/auth bug must never drop mail
        # (`disposition` is what has been decided so far: JUNK if `evaluate_dmarc` never answered,
        # its answer -- and ARC's raise of it -- if it did. An error changes none of it.)
        try:
            return (stamped(["dmarc=temperror"]), InboundVerdict(disposition))
        except Exception:  # noqa: BLE001 - stamping itself must not block delivery
            # (an edit that fails leaves the message as it was)
            return (
                content if isinstance(content, SplitMessage) else message.compose(),
                InboundVerdict(disposition),
            )


@overload
def authenticate_inbound(
    content: bytes,
    *,
    peer_ip: str | None,
    helo: str | None,
    mail_from: str | None,
    authserv_id: str,
    spf_resolver: _SpfResolver | None = None,
    dkim_dnsfunc: _DkimDnsFunc | None = None,
    dmarc_resolver: _DmarcResolver | None = None,
    arc_dnsfunc: _ArcDnsFunc | None = None,
    arc_trusted_sealers: frozenset[str] = frozenset(),
    now: datetime | None = None,
    received: bytes | SplitMessage | None = None,
    reading: MessageReading | None = None,
) -> tuple[bytes, SpecialFolder]: ...


@overload
def authenticate_inbound(
    content: SplitMessage,
    *,
    peer_ip: str | None,
    helo: str | None,
    mail_from: str | None,
    authserv_id: str,
    spf_resolver: _SpfResolver | None = None,
    dkim_dnsfunc: _DkimDnsFunc | None = None,
    dmarc_resolver: _DmarcResolver | None = None,
    arc_dnsfunc: _ArcDnsFunc | None = None,
    arc_trusted_sealers: frozenset[str] = frozenset(),
    now: datetime | None = None,
    received: bytes | SplitMessage | None = None,
    reading: MessageReading | None = None,
) -> tuple[SplitMessage, SpecialFolder]: ...


def authenticate_inbound(
    content: bytes | SplitMessage,
    *,
    peer_ip: str | None,
    helo: str | None,
    mail_from: str | None,
    authserv_id: str,
    spf_resolver: _SpfResolver | None = None,
    dkim_dnsfunc: _DkimDnsFunc | None = None,
    dmarc_resolver: _DmarcResolver | None = None,
    arc_dnsfunc: _ArcDnsFunc | None = None,
    arc_trusted_sealers: frozenset[str] = frozenset(),
    now: datetime | None = None,
    received: bytes | SplitMessage | None = None,
    reading: MessageReading | None = None,
) -> tuple[bytes | SplitMessage, SpecialFolder]:
    """``(stamped_content, disposition)``: :func:`authenticate_inbound_verdict` (its docstring says
    what is checked and how it fails) without the detail of the verdict."""
    stamped_content, verdict = authenticate_inbound_verdict(
        content,
        peer_ip=peer_ip,
        helo=helo,
        mail_from=mail_from,
        authserv_id=authserv_id,
        spf_resolver=spf_resolver,
        dkim_dnsfunc=dkim_dnsfunc,
        dmarc_resolver=dmarc_resolver,
        arc_dnsfunc=arc_dnsfunc,
        arc_trusted_sealers=arc_trusted_sealers,
        now=now,
        received=received,
        reading=reading,
    )
    return stamped_content, verdict.disposition


def forwarder_evidence(
    config: Config, head: bytes, verdict: InboundVerdict, mail_from: str | None
) -> tuple[str, str] | None:
    """``(envelope domain, From domain)`` when the message could leave Junk for a user who lists
    its envelope sender (:mod:`~pyexchangeserver.smtp.forwarders`), else None. Decided once per
    message, from the bytes and the verdict, before any database work: the verdict is Junk for a
    DMARC ``fail`` of one From domain and nothing else, SPF passed for the envelope sender's own
    domain, and that domain's provider vouches for the DMARC pass (``head`` is the header block,
    with our own stamp on it, which is never the provider's)."""
    from_domain = verdict.dmarc_failed_from
    if from_domain is None or verdict.disposition != SpecialFolder.JUNK or not mail_from:
        return None
    if verdict.spf_result != "pass":
        return None
    envelope_domain = split_address(mail_from)[1]
    try:
        envelope_domain = domain_a_label(envelope_domain)
    except ValueError:
        return None
    if not envelope_domain or verdict.spf_domain.lower().rstrip(".") != envelope_domain:
        return None
    provider = provider_of(envelope_domain, provider_table(config.forwarder_providers))
    if provider is None or not provider_vouches(
        head, provider, from_domain, organizational_domain(from_domain)
    ):
        return None
    return envelope_domain, from_domain


def envelope_listed(session: Session, user_id: int, mail_from: str | None) -> bool:
    """Whether the user lists the address ``mail_from`` is, or is a ``+tag`` of."""
    return any(envelope_matches(mail_from, a) for a in list_forwarders(session, user_id))


#: The envelope attribute that carries the open probes a session's RCPTs named (address -> probe
#: id): set by ``handle_RCPT``, read once by ``handle_DATA``.
_PROBES_ATTR = "pyx_probes"

_AR_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')

_AR_RESULT = re.compile(r"\b(spf|dkim|dmarc)=([a-z]+)", re.IGNORECASE)


def probe_verdicts(stamped: bytes) -> dict[str, str]:
    """The SPF, DKIM and DMARC results of the ``Authentication-Results`` header that
    :func:`authenticate_inbound` put first in ``stamped`` (``none`` for one it did not name; DKIM
    is ``pass`` when any of its signatures passed).
    Only the method=result words are read: nothing else of the message is kept."""
    head = stamped.split(b"\r\n\r\n", 1)[0].decode("ascii", "replace")
    lines = head.split("\r\n")
    first = next(
        (i for i, ln in enumerate(lines) if ln.lower().startswith("authentication-results:")), None
    )
    block = ""
    if first is not None:
        block = lines[first]
        for ln in lines[first + 1 :]:
            if ln[:1] not in (" ", "\t"):
                break
            block += " " + ln.strip()
    found: dict[str, str] = {}
    # (a quoted value -- a ``header.d=`` of the sender's -- is no method of ours)
    block = _AR_QUOTED.sub('""', block)
    for m in _AR_RESULT.finditer(block):
        name, value = m.group(1).lower(), m.group(2).lower()
        # (a message with several DKIM signatures has a dkim= for each: one that passed is a pass)
        if name not in found or value == "pass":
            found[name] = value
    return {name: found.get(name, "none") for name in ("spf", "dkim", "dmarc")}


class InboundHandler(SessionExceptionLogging):
    """aiosmtpd handler delivering to local mailboxes.

    ``config`` gates the inbound-auth pipeline (stamping +
    SPF/DKIM/DMARC → Junk disposition). ``None`` — the default, matching every
    earlier construction site — is treated as OFF: delivery stays
    byte-identical to before this item, unconditionally into the Inbox.

    The port-25 listener also offers OPTIONAL authenticated submission
    (RFC 6409 / RFC 4954) for devices that can only speak to port 25. Every hook
    forks on :func:`~pyexchangeserver.smtp.auth.authenticated_identity` — set only
    by a successful AUTH. Unauthenticated sessions take the original MX path
    untouched; authenticated ones take submission semantics (owned sender, any
    recipient, ``submit_as``). Relay is reachable only through that one predicate,
    so an unauthenticated session can never relay.

    ``rspamd`` content-scores unauthenticated internet mail before it is
    delivered. ``None`` -- the default -- builds the client from ``config``
    (``PYEXCHANGE_RSPAMD_URL``) and stays ``None`` when that is empty, in which case nothing below
    ever touches rspamd and delivery is byte-identical to before. An authenticated session never
    reaches it: those are our own users' outbound mail, and delivery to our own mailboxes (user to
    user, auto-replies, NDRs) does not pass through this handler at all.

    Greylisting: when rspamd's verdict is to defer (``soft reject`` / ``greylist``)
    an unauthenticated internet message is answered ``451 4.7.1`` at the end of DATA instead of
    being delivered -- see :mod:`pyexchangeserver.smtp.greylist` for what is exempt and how a retry
    is guaranteed to get through.
    """

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        bus: NotificationBus | None = None,
        config: Config | None = None,
        rspamd: RspamdClient | None = None,
        guard: SmtpGuard | None = None,
        read_factory: sessionmaker[Session] | None = None,
    ) -> None:
        self._factory = factory
        #: The read-only session factory an authenticated submission looks its submitter up through
        #: before it prepares the message (:func:`~pyexchangeserver.smtp.auth.submit_as`); ``None``
        #: reads through ``factory``, as before. Inbound delivery itself reads nothing before its
        #: transaction.
        self._read_factory = read_factory
        #: What the MAIL FROM gate of an authenticated session reads through: it only reads, so with
        #: a read factory it does not ask for the database's one write lock; without, ``factory``.
        self._reader = read_factory if read_factory is not None else factory
        self._bus = bus
        self._config = config
        #: Connection / message rate limits (`smtp.limits`); ``None`` = unlimited, as before. The
        #: listener factory reads it to build a `GuardedSMTP`; the MAIL / RCPT hooks enforce it.
        self.guard = guard
        self._rspamd = rspamd if rspamd is not None else RspamdClient.from_config(config)
        #: Refuses (`550 5.7.1` at MAIL FROM, unauthenticated sessions only) a HELO / EHLO that
        #: claims to be this server from a client that is not (`smtp.helo`); ``None`` = never,
        #: also for a handler built without a `Config` (the byte-identical legacy construction).
        self._helo_guard = (
            HeloGuard(factory, config)
            if config is not None and config.helo_forgery_reject
            else None
        )
        #: Turns rspamd's "defer" (greylist / soft reject) into `451 4.7.1` at the end of DATA, for
        #: unauthenticated internet mail only; see `smtp.greylist` for what is never deferred.
        self._greylister = Greylister(
            factory,
            enabled=config.greylist_enabled if config is not None else True,
            min_wait=config.greylist_min_wait if config is not None else DEFAULT_MIN_WAIT,
        )
        #: Held across the database half of a delivery (the duplicate check through the commit), so
        #: a retry that arrives while the first copy is still being filed finds it there. SQLite
        #: has one writer at a time anyway; the SPF/DKIM/DMARC DNS work stays outside it.
        self._delivery_lock = threading.Lock()
        #: ``452 4.3.1`` while the data volume is nearly full (`smtp.diskguard`); ``None`` = never.
        self._disk = DiskGuard.from_config(config)
        #: The inbound deliveries that may be in their SPF / DKIM / DMARC checks at once. The DNS
        #: of those holds a worker of the default executor (shared with every EAS and EWS request
        #: and sign-in) for seconds, as long as the name servers of a sender the sender chose are
        #: slow; the others wait here on the event loop, holding no thread. ``None`` = no checks.
        self._auth_gate = (
            asyncio.Semaphore(config.smtp_inbound_auth_concurrency)
            if config is not None and config.inbound_auth_enabled
            else None
        )
        self._auth_waiting = 0

    async def handle_MAIL(self, server, session, envelope, address, mail_options):  # noqa: N802, ANN001, ANN201
        # Unauthenticated: exactly aiosmtpd's default MAIL handling (this hook
        # did not exist before submission was added). Authenticated: the envelope
        # reverse-path must be one the user owns (RFC 6409 §6.1) — same gate as
        # MsaHandler.handle_MAIL.
        identity = authenticated_identity(session)
        if self._disk is not None and (full := self._disk.refusal()) is not None:
            return full
        if self.guard is not None:
            refusal = self.guard.start_message(guard_connection(server), identity)
            if refusal is not None:
                return refusal
        if identity is not None and not await asyncio.to_thread(
            sender_authorized, self._reader, identity, address
        ):
            return f"553 5.7.1 <{address}>: sender not owned by authenticated user"
        if identity is None and self._helo_guard is not None:
            peer = getattr(session, "peer", None)
            claim = await self._helo_guard.forged(
                getattr(session, "host_name", None),
                peer[0] if isinstance(peer, tuple) and peer else None,
                local_address(server),
            )
            if claim is not None:
                log.info(
                    "%r HELO forgery refused (claims to be this server's %s): helo=%r from=%r",
                    peer,
                    claim,
                    str(getattr(session, "host_name", ""))[:255],
                    address,
                )
                return FORGED_HELO_REPLY
        envelope.mail_from = address
        envelope.mail_options.extend(mail_options)
        return "250 OK"

    def _is_local(self, address: str) -> bool:
        with session_scope(self._factory) as session:
            return user_by_address(session, address) is not None

    def _srs_secret_for(self, address: str) -> str | None:
        """The SRS secret when ``address`` is a bounce address this server mints, else ``None``.

        A bounce address is an ``SRS0=`` local part at the SRS domain (``PYEXCHANGE_SRS_DOMAIN``,
        the domain :func:`~pyexchangeserver.smtp.srs.srs_forward` mints under), and SRS counts as
        configured only with both that domain and ``PYEXCHANGE_SRS_SECRET`` set. Any other
        address, an ``SRS0=`` one at another domain included, is an ordinary recipient.
        """
        config = self._config
        if config is None or not config.srs_secret or not config.srs_domain:
            return None
        localpart, _, domain = address.partition("@")
        if is_srs(localpart) and domain.lower() == config.srs_domain.lower():
            return config.srs_secret
        return None

    def _deliver(
        self,
        recipients: list[str],
        content: bytes | Handoff,
        *,
        peer_ip: str | None = None,
        helo: str | None = None,
        mail_from: str | None = None,
        spam: SpamVerdict | None = None,
        received: Handoff | None = None,
    ) -> list[Key]:
        """:meth:`_deliver_steps` run to its end in this thread, which waits in itself for the
        large-message slot a large message needs (a caller with no event loop). ``handle_DATA``
        runs the steps, and waits for the slot on the event loop."""
        steps = self._deliver_steps(
            recipients,
            content,
            peer_ip=peer_ip,
            helo=helo,
            mail_from=mail_from,
            spam=spam,
            received=received,
        )
        del content, received  # (the steps have them, and let go of them when they are done)
        return run_blocking(steps)

    def _deliver_steps(
        self,
        recipients: list[str],
        content: bytes | Handoff,
        *,
        peer_ip: str | None = None,
        helo: str | None = None,
        mail_from: str | None = None,
        spam: SpamVerdict | None = None,
        received: Handoff | None = None,
    ) -> Steps[list[Key]]:
        keys: list[Key] = []
        delivered: set[int] = set()
        mail_from = normalize_reverse_path(mail_from)
        srs_secret = self._config.srs_secret if self._config is not None else None
        # Split the accepted recipients: an SRS0 recipient (only possible
        # when handle_RCPT already decoded it successfully) is a pure relay
        # — never a local mailbox delivery — everything else is an ordinary
        # local recipient.
        srs_recipients = [a for a in recipients if self._srs_secret_for(a) is not None]
        local_recipients = [a for a in recipients if a not in srs_recipients]
        if srs_recipients and mail_from:
            # A return path takes bounces only (the null sender); handle_RCPT refuses anything
            # else, so this is a second lock on the same door. Nothing is relayed, and nothing
            # lands in a mailbox either.
            log.warning(
                "SRS return path not relayed, the sender is not the null sender: from=%r rcpts=%d",
                mail_from,
                len(srs_recipients),
            )
            srs_recipients = []
        # RFC 8601 §5 anti-spoof strip — UNCONDITIONAL, independent of
        # `inbound_auth_enabled`, and run BEFORE either destination below
        # (local delivery or the SRS pure-relay branch) ever sees `content`.
        #
        # `_strip_own_authres` used to run only inside `stamp_inbound`, i.e.
        # only when the `if` branch just below actually fired. That made the
        # invariant `_arc_seal` (smtp/submission.py) implicitly depends on —
        # "any Authentication-Results header bearing OUR authserv-id in a
        # STORED message is one we wrote, never a sender's" — hold only by
        # accident of `inbound_auth_enabled` being on. `_arc_seal` gates on
        # the DKIM triple alone; it never checks that flag. So with the flag
        # off, a sender's own forged `Authentication-Results: <our-id>; ...
        # arc=pass` header (bearing a prior ARC chain of their own choosing)
        # survived into storage untouched, and a later redirect+seal of that
        # message would have `dkim.arc_sign` lift the forged `arc=pass`
        # verbatim into a REAL `cv=pass` seal signed with our own DKIM key —
        # we would cryptographically vouch for a chain we never verified.
        # Flipping the flag on later does not retroactively fix this either:
        # a message stored before the flip still carries whatever arrived.
        #
        # Moving the strip here makes it a pipeline invariant instead of a
        # side effect of a feature flag: EVERY message this handler stores or
        # relays has already had any own-authserv-id claim removed, full
        # stop, so `_arc_seal` (or anything else reading a stored
        # Authentication-Results header) can trust one it finds without
        # having to know or care what `inbound_auth_enabled` was set to at
        # receipt time. Resolving the authserv-id via `resolve_authserv_id`
        # (rather than reading `self._config.authserv_id` directly) matters
        # here specifically: it is the SAME resolution the stamping call
        # below and `_arc_seal` both use (see its docstring — "the ONE place
        # both ... resolve the authserv-id, so the two can no longer
        # silently disagree"), and it degrades `self._config is None` (this
        # class's documented config-less construction, matching every
        # earlier construction site) to the cached `socket.getfqdn()`
        # fallback rather than raising or skipping the strip — never a new
        # failure mode, just the same fallback every other caller already
        # gets.
        #
        # Covers the SRS pure-relay branch further down too: `content` is a
        # single shared value both branches read (the local-delivery loop's
        # `deliver()` calls and the SRS branch's `OutboundMessage(mime_blob=
        # content)` row), so stripping it once, here, before either runs,
        # closes the anti-spoof gap on both — we must not re-emit a message
        # wearing our own forged authserv-id to a third party via relay
        # either.
        #
        # `stamp_inbound` (called by `authenticate_inbound` in the `if`
        # branch immediately below, when the gate is on) strips AGAIN
        # internally — deliberately: it is byte-identical on already-
        # stripped content (there is nothing left to match), and keeping
        # `stamp_inbound` self-contained preserves its own documented
        # contract and existing test coverage for callers other than this
        # one. The double strip is intentional, idempotent duplication, not
        # an oversight.
        #
        # Correctness note: this deletes a WHOLE header. If the inbound
        # message's own DKIM signature covered `Authentication-Results` in
        # its `h=` list, removing a forged copy of it breaks that signature
        # — accepted, deliberately: a header claiming OUR authserv-id is
        # forged by definition (RFC 8601 §5 mandates its removal regardless
        # of what else references it), so there is no legitimate signature
        # to protect here.
        #
        # Every change below is an edit of the message's header block, made on the
        # header block alone (:class:`SplitMessage`); the body is never copied for one. The message
        # is made once, after the last of them, and the one aiosmtpd handed over goes then.
        message = SplitMessage(content.take() if isinstance(content, Handoff) else content)
        # (a ``Handoff``'s message is the only reference there is, and it is in `message` now; the
        # reading made with the header check at the end of DATA is taken the same way)
        reading = content.take_reading() if isinstance(content, Handoff) else None
        content = b""
        # The message as it came, when the end of DATA wrote its header blocks as the parser reads
        # them and so changed it: the signatures of the sender are over
        # these bytes, and DKIM and ARC are verified over them (:func:`authenticate_inbound`). It
        # has the strips below as the message has them, so the checks read what they always read.
        as_received = SplitMessage(received.take()) if received is not None else None
        received = None
        message.edit(partial(_strip_own_authres, authserv_id=resolve_authserv_id(self._config)))
        if as_received is not None:
            as_received.edit(
                partial(_strip_own_authres, authserv_id=resolve_authserv_id(self._config))
            )
        if self._rspamd is not None:
            # With a content filter in front of the mailboxes, any `X-Spam-*` header the
            # sender supplied is a lookalike of the verdict stamped below (`X-Spam-Status: No,
            # score=-99` is the obvious one), so every one is dropped -- also when rspamd gave
            # no verdict this time, so a failing filter cannot be used to smuggle one in. Same
            # trade-off as the Authentication-Results strip above: a DKIM signature that
            # covered such a header (`h=`) stops verifying, which a sender signing a forged
            # spam verdict has no standing to complain about. Gated on the filter being
            # configured: unconfigured, the bytes are stored exactly as received.
            message.edit(partial(strip_header_fields, name_prefix=b"x-spam"))
            if as_received is not None:
                as_received.edit(partial(strip_header_fields, name_prefix=b"x-spam"))
        # Gated on "there is >=1 non-SRS local recipient" — a pure SRS
        # relay is never deposited in a local mailbox, so there is
        # nothing here for inbound-auth to stamp/disposition. Independent
        # of `inbound_auth_enabled`: the SRS relay branch below always
        # runs when SRS is configured, auth pipeline or not.
        #
        # Run BEFORE the database transaction (it never used the session): the DNS lookups
        # take seconds, and the delivery lock below must not be held across them.
        if self._config is not None and self._config.inbound_auth_enabled and local_recipients:
            # Once per message (not per recipient) — DNS stays inside this
            # existing to_thread frame, off the event loop.
            _, verdict = authenticate_inbound_verdict(
                message,
                peer_ip=peer_ip,
                helo=helo,
                mail_from=mail_from,
                authserv_id=resolve_authserv_id(self._config),
                arc_trusted_sealers=self._config.arc_trusted_sealers,
                received=as_received,
                # (the sender the server stores and shows: the From DMARC judges must be its)
                reading=reading,
            )
            disposition = verdict.disposition
            from_aligned = verdict.from_aligned
            rescue = forwarder_evidence(self._config, message.head, verdict, mail_from)
        else:
            disposition = SpecialFolder.INBOX
            from_aligned = False
            rescue = None
        if as_received is not None:
            as_received.release()  # (nothing reads the message as it came after the signatures)
            as_received = None
        # What a pure SRS relay resends is the message as it is now (stripped, and stamped with our
        # verdict when there is a local recipient): no Return-Path and no spam verdict, which only a
        # delivered copy carries. Made here, before the local copy's own edits.
        relayed = message.compose() if srs_recipients else None
        fingerprint: Fingerprint | None = None
        if local_recipients:
            # What a retry of this message would repeat. The digest leaves out the trace
            # headers (ours included), so it is the same before and after the stamps above and
            # below. Taken now, while the message is in hand: the original goes before the
            # transaction, and the digest is read only inside it.
            fingerprint = Fingerprint.of_parts(message.head, message.body)
            fingerprint.settle()
        # Junk if EITHER says Junk: rspamd can only add to what the DMARC disposition (after
        # its trusted-ARC override) decided, never clear it -- a trusted sealer vouching for
        # the original DMARC pass says nothing about the content. rspamd `reject` never gets
        # here (`handle_DATA` refused the message). No verdict (filter off, or failed open)
        # leaves the disposition and the bytes untouched.
        # (kept apart from the DMARC disposition, which a trusted forwarder may clear per
        # recipient below, and rspamd's Junk never)
        spam_junk = spam is not None and spam.junk
        if spam_junk:
            disposition = SpecialFolder.JUNK
        if local_recipients:
            if spam is not None:
                message.edit(partial(stamp_spam_headers, verdict=spam))
            # Last, so it is the topmost header of the stored message (RFC 5321 section 4.4): the
            # envelope sender, `<>` for a bounce. Only a delivered copy carries it -- the SRS relay
            # below resends the message without it, and a relay never writes one.
            message.edit(partial(stamp_return_path, mail_from=mail_from))
        # What needs the message and not the database is done BEFORE the
        # transaction, which holds the database's one write lock (and the delivery lock, which
        # another delivery of any size waits on): the stamps above are byte edits of the header
        # block, and every copy of the message is stored from its ONE reading (`prepare_delivery`:
        # the rows, the iMIP probes, OOF's guards, a winmail.dat's expansion), which is the one made
        # at the end of DATA with the header check (`reading`). The
        # transaction only checks for a retry and stores. A message of 1 MiB or more takes its
        # large-message slot first, waiting if it must (here, never inside the transaction, and
        # on the event loop with no worker held: these are steps), and
        # holds it until the transaction has ended: one of two, whatever the message's size (one
        # of 16 MiB or more was read alone, as a send was, until recently). A rule's
        # forward, redirect or reply is only recorded in the transaction
        # and composed after its commit, by the thread that holds the slot, so it passes
        # under it. A message that took none (it is small, and its forward may not be) lets the
        # forward wait for a slot of its own there, outside any transaction. A pure SRS relay has
        # nothing to read.
        #
        # The message that is stored is made HERE, once, from the header block as
        # the stamps left it and the original's body, after the slot is held; and the original goes
        # before the reading starts, so that the reading (the decoded attachments and the part in
        # hand) stands next to the one copy of the message that is kept, not next to two. The
        # reading exists already: `prepare_delivery` reads this copy's rows
        # from it and the copy's own header block, and parses the copy again only where that cannot
        # be shown (a body whose line ends the stamps made CRLF), after the original has gone.
        prepared = None
        if local_recipients:
            yield from need_slot(len(message))
            local_content = message.compose()
            message.release()
            prepared = prepare_delivery(local_content, reading=reading)
            reading = None
        else:
            message.release()
            reading = None
        # (what a pure SRS relay queues is cut and its body hashed here, with the local copy's
        # reading made above and not in the transaction)
        relayed_message = Mime(relayed) if relayed is not None else None
        # -- the delivery's transaction: the block below is the whole of it
        with self._delivery_lock, session_scope(self._factory) as session:
            from ..pendingsend import compose_after_commit  # (imported with its one use)

            # An OOF reply this delivery decides on is recorded in it and composed below, after the
            # commit, as a rule's forward is.
            compose_after_commit(session)
            for address in local_recipients:
                user = user_by_address(session, address)
                if user is None:
                    continue
                mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
                if mailbox is None or mailbox.id in delivered:
                    continue  # two RCPTs to the same mailbox deliver once
                delivered.add(mailbox.id)
                assert fingerprint is not None  # made above whenever there is a local recipient
                if already_delivered(session, mailbox, fingerprint):
                    # A retry of a message this mailbox already holds (the sender never saw
                    # our 250): answer 250 again and file nothing. Not woken, not run through
                    # rules or the OOF engine a second time.
                    log.info(
                        "duplicate delivery suppressed: mailbox=%s message-id=%r",
                        mailbox.id,
                        fingerprint.message_id,
                    )
                    continue
                # wake=keys threads the delivery-time hooks' secondary local
                # deliveries (OOF auto-reply, delegate copies) into the same notify
                # batch, so a waiting Ping/IDLE on those recipients fires at :68-70.
                assert prepared is not None  # made above whenever there is a local recipient
                folder_role = disposition
                # Junk for DMARC alone, and this user lists the account it was forwarded from (the
                # list is read only when the message has the evidence for it)
                if (
                    rescue is not None
                    and not spam_junk
                    and envelope_listed(session, user.id, mail_from)
                ):
                    folder_role = SpecialFolder.INBOX
                    log.info(
                        "trusted forwarder: mailbox=%s envelope-domain=%s from-domain=%s "
                        "filed in the Inbox, not Junk",
                        mailbox.id,
                        rescue[0],
                        rescue[1],
                    )
                store_delivery(
                    session,
                    mailbox,
                    prepared,
                    wake=keys,
                    folder_role=folder_role,
                    config=self._config,
                    external=True,  # the MX path: nothing authenticated the sender
                    from_aligned=from_aligned,
                )
                wake_folder = folder_by_role(session, mailbox.id, folder_role)
                if wake_folder is not None:
                    keys.append((mailbox.id, wake_folder.fid))
            srs_delivered: set[str] = set()
            for address in srs_recipients:
                if address in srs_delivered:
                    continue  # two identical SRS RCPTs relay once
                srs_delivered.add(address)
                localpart = address.split("@", 1)[0]
                assert srs_secret is not None  # srs_recipients is only ever populated when truthy
                assert relayed_message is not None  # made above whenever there is an SRS recipient
                try:
                    decoded_original = srs_reverse(localpart, srs_secret)
                except (SrsMalformed, SrsBadHash, SrsExpired):
                    # Already validated at RCPT time; a recipient that fails
                    # to decode here can only mean the message-wide SRS
                    # window elapsed between RCPT and DATA. Drop it silently
                    # rather than relay to a garbage address — no notify key,
                    # nothing lands in a local folder either way.
                    continue
                # A pure relay: no local mailbox owns this row (mailbox_id is
                # nullable for exactly this case), null return-path so a
                # relayed bounce can never itself bounce, and it is NOT
                # dropped in a local folder — the existing OutboundRelay
                # picks it up and delivers direct-to-MX.
                # (the message as it arrived: its body goes into the blob store, the one the
                # local copies share when the same message is delivered to a mailbox too)
                session.add(
                    OutboundMessage(
                        mailbox_id=None,
                        envelope_from="",
                        envelope_to=json.dumps([decoded_original]),
                        mime_blob=relayed_message,
                        state=OutboundState.QUEUED,
                        next_attempt_at=datetime.now(UTC),
                    )
                )
                session.flush()
        # -- the delivery's transaction has committed here (the write lock and the delivery lock
        # are gone; the large-message slot, if the message took one, is still held). A rule's
        # forward, redirect or reply was only RECORDED in it:
        # composed and queued here, by this thread, under the slot it holds, from the bytes it
        # still has.
        #
        # What this function made the delivery from and the composing does not use goes first
        # where it was alive through the composing of a message of
        # megabytes: the reading, with the attachments it decoded (0.7 x the message; a forward
        # as an attachment and a redirect use none of them, and an inline forward holds the same
        # bytes objects itself), the copy the SRS relay was queued with (a copy of the message
        # when the stamps changed it), and this name for the stored message (a pending send
        # that composes from it holds it itself, the very bytes and not a copy: a forward as an
        # attachment and a redirect do; an inline forward made from its reading carries only
        # the message's length, so the message goes with this name).
        prepared = None
        relayed = None
        relayed_message = None
        local_content = b""
        from ..pendingsend import compose_pending_sends_steps  # (imported with its one use)

        yield from compose_pending_sends_steps(self._factory, session, config=self._config)
        return keys

    async def _spam_verdict(
        self,
        content: bytes,
        peer_ip: str | None,
        helo: str | None,
        mail_from: str | None,
        rcpts: list[str],
    ) -> SpamVerdict | None:
        """rspamd's verdict on one inbound message, or ``None`` (fail open) -- never raises.

        The ``Hostname`` rspamd wants is the CONNECTING client's forward-confirmed reverse-DNS
        name (not ours); it is omitted when the peer has none, and rspamd scores that itself.
        ``MTA-Name`` is this server's own HELO name (``PYEXCHANGE_HELO_NAME``, else the
        authserv-id the inbound-auth stamp uses; neither set: omitted -- never a blocking
        ``getfqdn()`` on the event loop).
        """
        assert self._rspamd is not None
        hostname = await forward_confirmed_rdns(peer_ip) if peer_ip else None
        config = self._config
        mta_name = (config.helo_name or config.authserv_id) if config is not None else None
        return await self._rspamd.check(
            content,
            ip=peer_ip,
            helo=helo,
            mail_from=mail_from,
            rcpts=rcpts,
            queue_id=uuid.uuid4().hex[:16],
            mta_name=mta_name,
            hostname=hostname,
        )

    def _refuse_rcpt(self, server: object, session: SmtpSession, reply: str) -> str:
        """``reply``, the refusal of a recipient because of its address, counted against the
        session: after too many, ``check_recipient`` ends it with a ``421`` (`smtp.limits`)."""
        if self.guard is not None:
            self.guard.recipient_refused(guard_connection(server), authenticated_identity(session))
        return reply

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):  # noqa: N802, ANN001, ANN201
        if self.guard is not None:
            refusal = self.guard.check_recipient(
                guard_connection(server), authenticated_identity(session), len(envelope.rcpt_tos)
            )
            if refusal is not None:
                return refusal
        if authenticated_identity(session) is not None:
            # Submission, not MX: an authenticated user may relay to any
            # recipient. The envelope RCPT TO list is authoritative (see
            # handle_DATA). Only reachable after a successful AUTH.
            envelope.rcpt_tos.append(address)
            envelope.rcpt_options.extend(rcpt_options)
            return "250 OK"
        srs_secret = self._srs_secret_for(address)
        if srs_secret is not None:
            # The bounce address of a message we forwarded: only a bounce uses it (RFC 5321
            # section 4.5.5: its sender is the null one), and a message from anyone else is
            # refused before the address is even checked, so the refusal tells a guesser nothing.
            if normalize_reverse_path(envelope.mail_from) != "":
                return self._refuse_rcpt(
                    server, session, f"550 5.7.1 <{address}>: this address takes bounces only"
                )
            try:
                await asyncio.to_thread(srs_reverse, address.split("@", 1)[0], srs_secret)
            except SrsMalformed:
                return self._refuse_rcpt(
                    server, session, f"550 5.1.1 <{address}>: recipient not found"
                )
            except (SrsBadHash, SrsExpired):
                return self._refuse_rcpt(
                    server, session, f"550 5.7.0 <{address}>: SRS validation failed"
                )
            envelope.rcpt_tos.append(address)
            return "250 OK"
        if address.lower().startswith(probes.LOCAL_PREFIX):
            # An open mail probe is accepted; an expired, answered or unknown one
            # falls through to the ordinary checks below, which refuse it as any unknown recipient.
            probe_id = await asyncio.to_thread(self._open_probe, address)
            if probe_id is not None:
                held: dict[str, int] = getattr(envelope, _PROBES_ATTR, None) or {}
                held[address] = probe_id
                setattr(envelope, _PROBES_ATTR, held)
                envelope.rcpt_tos.append(address)
                return "250 OK"
        if not await asyncio.to_thread(self._is_local, address):
            return self._refuse_rcpt(server, session, f"550 5.1.1 <{address}>: recipient not found")
        envelope.rcpt_tos.append(address)
        return "250 OK"

    def _open_probe(self, address: str) -> int | None:
        with session_scope(self._reader) as db:
            return probes.find_open(db, address)

    def _record_probe(self, probe_id: int, result: dict[str, Any]) -> None:
        with self._delivery_lock, session_scope(self._factory) as db:
            probes.record_result(db, probe_id, result)

    async def _take_probes(
        self,
        session: SmtpSession,
        envelope: Any,  # noqa: ANN401
        content: bytes,
        received: bytes | None,
        reading: MessageReading | None,
    ) -> bool:
        """Record the arrival on the open probes this message was addressed to, and take them off
        its recipients. Returns True when nothing is left to deliver (the message is discarded).

        Only the time, the source IP, TLS and the SPF / DKIM / DMARC results are kept, never a
        byte of the message. A probe that closed since its RCPT (answered by another mail,
        expired) simply records nothing; the message is dropped for it all the same, as it was
        accepted for it.
        """
        held: dict[str, int] = getattr(envelope, _PROBES_ATTR, None) or {}
        if not held:
            return False
        peer_ip = session.peer[0] if session.peer else None
        mail_from = normalize_reverse_path(envelope.mail_from)
        authserv_id = resolve_authserv_id(self._config)
        arc_trusted = self._config.arc_trusted_sealers if self._config is not None else frozenset()
        stamped, _ = await asyncio.to_thread(
            authenticate_inbound,
            content,
            peer_ip=peer_ip,
            helo=session.host_name,
            mail_from=mail_from,
            authserv_id=authserv_id,
            arc_trusted_sealers=arc_trusted,
            received=received,
            reading=reading,
        )
        assert isinstance(stamped, bytes)  # (bytes in, bytes out)
        result: dict[str, Any] = {
            "received_at": datetime.now(UTC).isoformat(),
            "source_ip": peer_ip,
            "tls": session.ssl is not None,
            **probe_verdicts(stamped),
        }
        del stamped
        for probe_id in set(held.values()):
            await asyncio.to_thread(self._record_probe, probe_id, result)
        envelope.rcpt_tos = [r for r in envelope.rcpt_tos if r not in held]
        setattr(envelope, _PROBES_ATTR, None)
        return not envelope.rcpt_tos

    async def handle_DATA(self, server, session, envelope):  # noqa: N802, ANN001, ANN201
        if self._disk is not None and (full := self._disk.refusal()) is not None:
            return full  # (the volume filled while the message arrived)
        content = envelope.content
        if isinstance(content, str):
            content = content.encode("utf-8")
        limits = self._config.header_limits if self._config is not None else DEFAULT_LIMITS
        # Every header block of the message (its own, a part's, an embedded message's) is written as
        # the parser reads it before anything reads the message, for mail from the internet as for
        # a user's submission. The parser ends a block at a line that a client skips, skips a line
        # that a client reads, and does not take a field in the obsolete syntax for a field; the
        # clients that read the MIME themselves do: DMARC's From, the spam check, the fields EWS and
        # EAS give, the attachments listed and the client's own reading must be of one header
        # block, or a client can show a From that nothing checked, or an attachment that no list
        # has. Off the event loop, on a thread of its own
        # (not a worker of the default executor: the reading that follows does not need one
        # either): it walks the structure of a message of megabytes.
        #
        # What a signature is over is not this: DKIM and ARC are verified over the message as it
        # came (``received``, kept only when the bytes were written), DMARC reads the From of this.
        received: bytes | None = content
        content = await straighten_headers_off_the_loop(content, limits)
        if content is received:
            received = (
                None  # (nothing was written: the message the checks read is the one that came)
            )
        # Refused FIRST, before any stamping or parsing, the way Exchange does at the end of DATA
        # (552 5.3.4; [MS-OXSMTP] HeaderSizeExceeded): nothing downstream meets a header block
        # beyond the limit.
        # (the check is the one reading of the message: the delivery or the submission takes every
        # step and every copy from it)
        refusal, reading = await read_and_check(session, envelope, content, limits, "inbound")
        if refusal is not None:
            return refusal
        identity = authenticated_identity(session)
        if identity is not None:
            # Authenticated submission: NOT run through inbound SPF/DKIM/DMARC
            # stamping or disposition — those judge a foreign sender, and this
            # is our own user's outbound mail. Same pipeline as MsaHandler.
            # The submission's worker takes the message and nothing here keeps it:
            # it lets go of it once the send has committed, in its slot, which frees
            # it only if the envelope and this frame hold no reference. Nothing reads the envelope's
            # content after a hook returns; `log_accepted` is given the size, taken here.
            size = len(content)
            handoff = Handoff(content, reading)
            content = b""
            reading = None
            received = None  # (a submission is signed by the server, over what it sends)
            envelope.content = None
            envelope.original_content = None
            # (a large message waits for its slot on the event loop, with no worker held: item
            # 2-26; the worker runs the submission when the slot is the message's)
            await run_steps(
                submit_as_steps,
                self._factory,
                identity,
                handoff,
                list(envelope.rcpt_tos),
                read_factory=self._read_factory,
            )
            log_accepted(session, envelope, None, "submission", size=size)
            return "250 Message accepted for delivery"
        if getattr(envelope, _PROBES_ATTR, None) and await self._take_probes(
            session, envelope, content, received, reading
        ):
            # Every recipient was an open probe: recorded above, nothing is delivered or kept
            # (no item, no body, no Subject), no spam check, no greylisting.
            size = len(content)
            content = b""
            received = None
            reading = None
            envelope.content = None
            envelope.original_content = None
            log_accepted(session, envelope, None, "probe", size=size)
            return "250 Message accepted for delivery"
        peer_ip = session.peer[0] if session.peer else None
        helo = session.host_name
        mail_from = normalize_reverse_path(envelope.mail_from)
        spam: SpamVerdict | None = None
        if self._rspamd is not None:
            # Unauthenticated internet mail only (the submission branch above has returned).
            # Scored BEFORE `_deliver` so a `reject` skips the SPF/DKIM/DMARC DNS work and every
            # delivery, and is refused here, in the DATA reply, while the sending MTA still owns
            # the message -- never accepted and bounced later. rspamd judges the message as the
            # peer sent it (no trace headers of ours in front of it); our own verdict and its
            # are combined inside `_deliver`, after the authentication results exist.
            spam = await self._spam_verdict(
                content, peer_ip, helo, mail_from, list(envelope.rcpt_tos)
            )
            if spam is not None and spam.reject:
                log.info(
                    "%r message rejected as spam: from=%r rcpts=%d size=%d score=%.2f",
                    getattr(session, "peer", None),
                    envelope.mail_from,
                    len(envelope.rcpt_tos),
                    len(content),
                    spam.score,
                )
                return SPAM_REJECT_REPLY
            if spam is not None and spam.deferred:
                # Greylisting: rspamd has not seen this sender (or not for long enough) and asks
                # us to make it try again. The sender still owns the message, so nothing is
                # stored and nothing is lost; the retry is delivered (see smtp.greylist).
                deferral = await self._greylister.deferral(
                    spam,
                    peer=getattr(session, "peer", None),
                    peer_ip=peer_ip,
                    mail_from=mail_from,
                    rcpts=list(envelope.rcpt_tos),
                    content=content,
                )
                if deferral is not None:
                    return deferral
        # The delivery's worker takes the message and nothing here keeps it. The
        # envelope (both its attributes: they are the one object), this frame and the arguments of
        # `to_thread` each held the message for as long as the delivery ran: the delivery makes the
        # message it stores once, from its header block and this one's body, and the original is
        # alive only until then. Nothing reads the envelope's content after a hook returns (the
        # SMTP session starts a new envelope, `_set_post_data_state`); `log_accepted` is given the
        # size, taken here.
        size = len(content)
        handoff = Handoff(content, reading)
        # (the message as it came is held until the signatures are verified, then let go of)
        came = Handoff(received) if received is not None else None
        content = b""
        reading = None
        received = None
        envelope.content = None
        envelope.original_content = None
        # (the message waits for its large-message slot, after the DNS and the stamps and before the
        # transaction, on the event loop with no worker held)
        gate = self._auth_gate
        if gate is not None:
            if gate.locked() and self._auth_waiting >= MAX_AUTH_WAITING:
                return REFUSE_AUTH_BUSY
            self._auth_waiting += 1
            try:
                async with asyncio.timeout(AUTH_WAIT):
                    await gate.acquire()
            except TimeoutError:
                return REFUSE_AUTH_BUSY
            finally:
                self._auth_waiting -= 1
        try:
            keys = await run_steps(
                self._deliver_steps,
                list(envelope.rcpt_tos),
                handoff,
                peer_ip=peer_ip,
                helo=helo,
                mail_from=mail_from,
                spam=spam,
                received=came,
            )
        finally:
            if gate is not None:
                gate.release()
        if self._bus is not None:
            for key in keys:
                self._bus.notify(key)
        log_accepted(session, envelope, None, "inbound", size=size)
        return "250 Message accepted for delivery"
