"""Raw, byte-preserving RFC 5322 header-block surgery, plus the shared RFC
8601 §2.2 authserv-id extraction/normalization built on top of it.

Two kinds of primitive live here, both shared across subsystems for the same
underlying reason: forking either one into a second, separately-maintained
copy has, in this project's own history, silently reopened the anti-spoof
gap it exists to close (see "Authserv-id extraction/normalization" below).

**Byte-level surgery.** Every function operating on raw ``bytes`` NEVER
parses or re-serializes a message (no ``email.message_from_bytes`` /
``.as_bytes()`` round trip anywhere in this module) — that round trip
refolds headers and re-encodes the body under whichever policy performs it,
which silently breaks a DKIM signature computed with ``simple``
canonicalization, or over any 8-bit (non-ASCII) header/body, even though a
``relaxed``/pure-ASCII message happens to survive the round trip by
coincidence.

Three subsystems need exactly this "modify one header, touch nothing else"
primitive for exactly that reason:

* :mod:`pyexchangeserver.smtp.inbound` (``_strip_own_authres``/
  ``stamp_inbound``) strips a forged/pre-existing ``Authentication-Results``
  header claiming OUR authserv-id (RFC 8601 §5) before stamping our own
  verdict, without disturbing whatever DKIM signature the inbound message
  carries.
* :mod:`pyexchangeserver.smtp.submission` (``_sanitize_arc_verdict``)
  rewrites an out-of-range ``arc=`` result inside that SAME kind of header
  before handing the message to ``dkim.arc_sign`` (see below), again without
  disturbing anything else — including the body, which a forwarded message
  can make LOOK like it contains a second header block.
* :mod:`pyexchangeserver.rules.engine` (``_redirect_item``) replaces any
  existing ``Auto-Submitted`` header when resending a ``RedirectToRecipients``
  message VERBATIM, so the ORIGINAL sender's DKIM signature survives the hop
  (letting DMARC still pass downstream) — the entire reason the redirect
  action exists in this shape.

**Authserv-id extraction/normalization** (``skip_cfws``,
``fallback_authserv_id``, ``header_group_authserv_id``,
``unquote_authserv_id``, ``normalize_authserv_id``). RFC 8601 §2.2 places an
``Authentication-Results`` header's authserv-id inside CFWS (RFC 5322
§3.2.2: folding whitespace AND ``(...)`` comments, which may nest) and gives
it two legal spellings (``authserv-id = value``, ``value = token /
quoted-string``) — so "does this header carry OUR authserv-id" is a real
parsing problem, not a string-prefix check, and every consumer that answers
it must agree, because two answers to the same question is a spoofing
vector, not a stylistic difference. :func:`pyexchangeserver.smtp.inbound.
_strip_own_authres` uses it to decide what to delete (RFC 8601 §5's
anti-spoof strip). :func:`pyexchangeserver.smtp.submission.
_sanitize_arc_verdict` uses it to decide which header's ``arc=`` token to
legalize before ``dkim.arc_sign`` sees it — RFC 8617 §4.1.3 permits only
``cv=none``/``fail``/``pass`` on an ARC-Seal, but dkimpy derives ``cv=``
by parsing the message's OWN ``Authentication-Results`` headers with this
project's own ``authres`` dependency, filtering on authserv-id, and copying
the matched header's ``arc=`` result VERBATIM — no legality check of its
own. These two extractions used to be separately-maintained copies: this
module's hardened version (CFWS/comment-aware, both ``value`` spellings,
trailing-dot tolerant) here, and a naive first-``;``-or-whitespace scan
forked into :mod:`pyexchangeserver.smtp.submission` solely to dodge an
import cycle (``smtp.inbound`` imports ``resolve_authserv_id`` FROM
``smtp.submission``). They disagreed: a comment-form header naming our own
authserv-id (``(x) mx.example.com; ...``) parsed as ours by the hardened
copy — and by ``dkim.arc_sign`` itself, via the same ``authres`` grammar —
but as "not ours" by the naive one, which let an illegal or attacker-forged
``arc=`` value reach ``dkim.arc_sign`` completely unexamined, up to and
including an attacker vouching for their own unverified prior ARC chain
with a cryptographically real ``cv=pass`` seal. Moving both call sites onto
ONE implementation, living here where neither side's import graph is at
risk, is what makes that divergence impossible to reintroduce.

This module is deliberately free of any subsystem import (no ``eas/``,
``ews/``, ``smtp/``) so all of the above can depend on it without any one of
them pulling another's dependency tree along: ``smtp/inbound.py`` imports
``eas.notify`` (the Ping notification bus) at module scope, and
:mod:`pyexchangeserver.rules.engine` documents a deliberate, cross-referenced
invariant that it never imports ``eas/`` even transitively (see that
module's docstring and ``eas/dataclasses/email.py``'s ``CATEGORIES_KEY``/
``PT_UNICODE`` relocation, done for the same reason). Living here — a leaf
module reachable from all of them without crossing that boundary — is what
lets these primitives be shared instead of forked. "No subsystem imports"
does NOT mean "stdlib only", though: ``authres`` (this project's own RFC
8601 parsing dependency, already used elsewhere for ARC AAR parsing) is a
THIRD-PARTY package, not a ``pyexchangeserver`` subsystem, and importing it
here does not reintroduce the ``eas``/``ews``/``smtp`` coupling this module
exists to avoid — a subprocess import-guard test
(``tests/rules/test_delivery_rules.py``, asserting no ``pyexchangeserver.eas``/
``ews``/``smtp`` module ends up in ``sys.modules`` after importing this one
in a fresh interpreter) pins exactly that distinction, not a blanket
"nothing gets imported" rule.

**Bounded reading** (``AuthresBudget``, ``authserv_id_claim``). ``authres`` costs 3-10 us per byte
of header (more than that, quadratically, past ~64 KB), and every ``Authentication-Results``
header of a message used to go through it whole: seven 32 KB headers held a delivery worker for
seconds, twice (the unconditional strip, then the stamping one). What the anti-spoof logic needs
from such a header is one thing -- whether it NAMES OUR authserv-id -- and the authserv-id is at
the head of the header. So a message hands ``authres`` at most :data:`AUTHRES_MESSAGE_BUDGET`
bytes in all (:data:`AUTHRES_HEADER_LIMIT` for any one header: a real header is a few hundred
bytes, a large one a few KB) and every header past that is read by :func:`_bounded_claim`
instead, in time linear in its size and never more permissive than the full read (its docstring
has the argument).
Headers within the budget go through the code they always did, so legitimate mail decides
identically; since b21-06 they are read by :func:`_bounded_claim` as well and count as naming us if
either reading says so (a forged own-id header can no longer hide behind a lone CR / VT after the
colon: see :func:`authserv_id_claim`).
"""

from __future__ import annotations

import re
from collections.abc import Callable

import authres

#: The most bytes of ONE header handed to ``authres`` whole. A real ``Authentication-Results`` is a
#: few hundred bytes (Gmail, Outlook.com, Fastmail, our own); the largest seen in the wild are a
#: few KB of comments.
AUTHRES_HEADER_LIMIT = 8 * 1024

#: The most bytes of header text handed to ``authres`` whole across ONE message's scan -- several
#: hops' worth of real headers, and a bound on the parse time of a hostile one (~0.2 s at worst).
AUTHRES_MESSAGE_BUDGET = 24 * 1024

#: The longest stretch before a header's first ``;`` that is read for its authserv-id on the
#: bounded path. The authserv-id sits at the very start (``authserv-id [version] ;``); a header
#: with this much CFWS ahead of the first ``;`` is not a real one, and is treated as naming us.
AUTHRES_HEAD_LIMIT = 2 * 1024


def split_header_lines(header_block: bytes) -> list[bytes]:
    """Split a header block into raw lines, each KEEPING its own terminator.

    Splits only on ``\\n`` (whether or not preceded by ``\\r``) — never on a
    lone ``\\r`` — so both CRLF and bare-LF line endings are handled without
    normalizing (or otherwise touching) a single byte of the original
    content. A trailing partial line with no terminator (malformed input) is
    kept as its own final entry.
    """
    lines: list[bytes] = []
    start = 0
    for i, byte in enumerate(header_block):
        if byte == 0x0A:  # b"\n"
            lines.append(header_block[start : i + 1])
            start = i + 1
    if start < len(header_block):
        lines.append(header_block[start:])
    return lines


def group_header_lines(lines: list[bytes]) -> list[list[bytes]]:
    """Group raw header lines into whole headers (RFC 5322 §2.2 folding).

    A line beginning with a space or tab is a continuation of the previous
    header; anything else starts a new header.
    """
    groups: list[list[bytes]] = []
    for line in lines:
        if line[:1] in (b" ", b"\t") and groups:
            groups[-1].append(line)
        else:
            groups.append([line])
    return groups


def header_group_name(group: list[bytes]) -> bytes:
    """The header field-name (bytes, as-is) of a header group's first line."""
    name, _colon, _value = group[0].partition(b":")
    return name.strip(b" \t")


def header_block_bounds(content: bytes) -> tuple[int, int]:
    """Where :func:`header_block` cuts ``content``: ``(block_end, sep_end)``, so that the header
    block is ``content[:block_end]``, the separator ``content[block_end:sep_end]`` and the rest
    ``content[sep_end:]``. Nothing is copied, which is the point: the body of a message of
    megabytes is never needed to find where it starts.

    The boundary is the first ``\\r\\n\\r\\n`` or bare-LF ``\\n\\n``, whichever starts first. With
    none, both ends are ``len(content)``: the whole input is the header block, as in
    :func:`header_block`. A message whose boundary is early is found in a few bytes; one that has
    none is two scans of the message (``bytes.find`` each).
    """
    crlf = content.find(b"\r\n\r\n")
    # (a bare-LF boundary only wins when it starts before the CRLF one: look no further than that)
    lf = content.find(b"\n\n", 0, crlf + 1) if crlf != -1 else content.find(b"\n\n")
    if lf != -1:
        return lf + 1, lf + 2
    if crlf != -1:
        return crlf + 2, crlf + 4
    return len(content), len(content)


def header_block(content: bytes) -> tuple[bytes, bytes, bytes]:
    """Split ``content`` into ``(header_block, sep, rest)`` at the first
    blank-line boundary — ``\\r\\n\\r\\n`` or bare-LF ``\\n\\n``, whichever
    occurs first — WITHOUT parsing/re-serializing anything.

    Factored out so the separator-finding logic (and its byte-preserving
    contract) exists in exactly one place for every caller in both
    subsystems (``smtp.inbound``'s ``_strip_own_authres``/
    ``_count_arc_seal_headers``, ``rules.engine``'s ``_strip_header_group``),
    since all of them need "the header block, never the body" and nothing
    else.

    ``sep`` is only the SECOND line-ending of the two the matched pattern
    straddles: the first belongs to, and stays attached to, the last header
    line itself (see :mod:`pyexchangeserver.smtp.inbound`'s
    ``_strip_own_authres`` docstring for why: dropping that header must not
    leave a dangling extra blank line behind). When no boundary is found at
    all, the whole input is treated as ``header_block`` with ``sep``/``rest``
    both empty — malformed input still gets a well-defined (if maximally
    conservative) header block rather than an error.

    ``rest`` is a copy of the body. A caller that only needs the header block, or that hashes or
    writes the body and need not own it, takes :func:`header_block_bounds` instead.
    """
    block_end, sep_end = header_block_bounds(content)
    return content[:block_end], content[block_end:sep_end], content[sep_end:]


def _without_headers(content: bytes, dropped_name: Callable[[bytes], bool]) -> bytes:
    """``content`` less the header groups whose lower-cased field-name satisfies ``dropped_name``,
    or ``content`` itself when there is none. The header block is read and rebuilt; the separator
    and the body are carried over by a view, so the new message is the one copy that is made (and
    none is made when nothing is dropped)."""
    block_end, _sep_end = header_block_bounds(content)
    kept: list[bytes] = []
    dropped = False
    for group in group_header_lines(split_header_lines(content[:block_end])):
        if dropped_name(header_group_name(group).lower()):
            dropped = True
            continue
        kept.extend(group)
    if not dropped:
        return content
    return b"".join([*kept, memoryview(content)[block_end:]])


def strip_header_fields(content: bytes, name_prefix: bytes) -> bytes:
    """Remove every header whose field-name starts with ``name_prefix`` (case-insensitive),
    folded continuation lines included.

    The same byte-preserving surgery as the ``Authentication-Results`` strip in
    :mod:`pyexchangeserver.smtp.inbound`: the header block is split into whole headers, the
    matching ones are dropped, and every other byte -- the other headers, the blank-line
    separator, the whole body, the original CRLF/LF choices -- is returned untouched (nothing is
    parsed and re-serialized, so no unrelated DKIM signature is disturbed). ``content`` with no
    identifiable header/body boundary is treated as all header block, exactly as
    :func:`header_block` does. Returns ``content`` itself when nothing matches.
    """
    prefix = name_prefix.lower()
    return _without_headers(content, lambda name: name.startswith(prefix))


def strip_header(content: bytes, name: bytes) -> bytes:
    """Remove every header field named exactly ``name`` (case-insensitive), folded lines included.

    The same byte-preserving surgery as :func:`strip_header_fields`, for ONE field name rather than
    a prefix (``Return-Path`` must not also take a ``Return-Path-Foo``): everything that is not a
    matching header -- the other headers, the separator, the body, the original line endings -- is
    returned untouched. Returns ``content`` itself when nothing matches.
    """
    target = name.lower()
    return _without_headers(content, lambda candidate: candidate == target)


def skip_cfws(text: str, i: int) -> int:
    """Advance ``i`` past RFC 5322 §3.2.2 CFWS: runs of folding whitespace
    and ``(...)`` comments, which may NEST and may themselves contain
    quoted-pairs (``\\)``) that don't close the comment. Used only by
    :func:`fallback_authserv_id`'s hand-rolled tokenizer — the primary path
    (``authres``) has its own ABNF-driven lexer and never calls this.
    """
    n = len(text)
    while i < n:
        if text[i] in " \t":
            i += 1
        elif text[i] == "(":
            depth = 1
            i += 1
            while i < n and depth > 0:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if text[i] == "(":
                    depth += 1
                elif text[i] == ")":
                    depth -= 1
                i += 1
        else:
            break
    return i


def fallback_authserv_id(text: str) -> str | None:
    """Conservative CFWS-aware authserv-id extraction for header values
    ``authres.AuthenticationResultsHeader.parse`` refuses to parse at all
    (e.g. no ``none``/resinfo following — a shape authres's grammar rejects
    outright but which still unambiguously starts with an authserv-id; a
    QUOTED authserv-id, RFC 8601 §2.2's other legal shape — see below — is
    another one, since ``authres``'s own authserv-id grammar only implements
    the dot-atom-shaped ``token`` alternative and never ``quoted-string``, so
    it raises on ``"mx.example.com"; dkim=pass`` too, not just on this
    function's original no-resinfo trigger).

    Mirrors RFC 8601 §2.2's ``authserv-id [version] ";" ...`` shape but skips
    leading CFWS (:func:`skip_cfws`) before reading the token, so a leading
    ``(comment)`` is never mistaken for the authserv-id itself.

    RFC 8601 §2.2 gives ``authserv-id = value`` and ``value = token /
    quoted-string`` (inherited verbatim from RFC 7601, itself from RFC 2045's
    original ``value`` production) — a bare unquoted token is not the only
    legal spelling. So after skipping CFWS, when the next character is ``"``
    the ENTIRE RFC 5322 §3.2.4 quoted-string — opening quote, contents, and
    the matching CLOSING quote — is read as a single token, honoring
    ``quoted-pair`` escapes (``\\`` followed by any character, which does
    NOT end the string) the same way :func:`skip_cfws` already does for a
    ``\\)`` inside a comment. This matters: without it, a ``;``/whitespace/
    ``(`` INSIDE the quotes (all legal ``qcontent``) would be mistaken for
    the end of the token by the bare-token scan below, truncating the
    authserv-id to a prefix that then fails to match anything. The returned
    token still carries its surrounding quotes and any backslash escapes
    unresolved — unquoting is :func:`normalize_authserv_id`'s job, not this
    function's, so this stays a pure "read the next RFC 8601 grammar token"
    reader with no comparison-specific normalization baked in.
    """
    _name, colon, value = text.partition(":")
    if not colon:
        return None
    value = value.replace("\r\n", " ").replace("\n", " ")
    i = skip_cfws(value, 0)
    start = i
    n = len(value)
    if i < n and value[i] == '"':
        i += 1
        while i < n:
            if value[i] == "\\" and i + 1 < n:
                i += 2
                continue
            if value[i] == '"':
                i += 1
                break
            i += 1
    else:
        while i < n and value[i] not in " \t;(":
            i += 1
    token = value[start:i]
    return token or None


def header_group_authserv_id(group: list[bytes]) -> str | None:
    """The authserv-id token of an ``Authentication-Results`` header group.

    RFC 8601 §2.2's ABNF places the authserv-id inside CFWS (RFC 5322
    §3.2.2: folding whitespace AND ``(...)`` comments, which may nest) — a
    forged header can hide behind ``(x) mail.example.com; ...`` or
    ``mail.example.com(x); ...``, and a naive first-whitespace/``;``-token
    split reads the WRONG authserv-id (``(x)`` / ``mail.example.com(x)``,
    neither of which equals ours), so a match-or-preserve comparison built
    on that naive split misses it and the forged verdict survives — while a
    real ``authres``-based consumer (which includes ``dkim.arc_sign``
    itself, via this project's own ``authres`` dependency) reads straight
    through the comment to the real authserv-id and gets fooled by it.

    Primary path: parse the WHOLE header value with ``authres`` (already a
    dependency, used elsewhere for ARC AAR parsing) — its ABNF-driven lexer
    is CFWS-aware by construction, so this reads exactly what a real
    ``authres``-based consumer would read, keeping us in agreement with it.
    Falls back to :func:`fallback_authserv_id`'s hand-rolled
    comment-stripping tokenizer only when ``authres`` can't parse the value
    at all. Folding is collapsed (continuation-line bytes joined in) before
    either path runs, since the authserv-id could in principle be split
    across a fold.

    Shared by both :func:`pyexchangeserver.smtp.inbound._strip_own_authres`
    (RFC 8601 §5's anti-spoof strip, deciding what to delete from an inbound
    message) and :func:`pyexchangeserver.smtp.submission.
    _sanitize_arc_verdict` (deciding which header's ``arc=`` token to
    legalize before ``dkim.arc_sign`` sees it, RFC 8617 §4.1.3) — the two of
    them used to read this off separately-maintained copies that disagreed
    on the comment-form case above, which is exactly the security hole this
    module's docstring describes closing. Keeping this the ONE
    implementation both import is what keeps them from silently drifting
    apart again.
    """
    joined = b"".join(group)
    text = joined.decode("utf-8", "replace")

    try:
        parsed = authres.AuthenticationResultsHeader.parse(text)
    except Exception:  # noqa: BLE001 - untrusted header content must never raise
        return fallback_authserv_id(text)
    return parsed.authserv_id or None


def unquote_authserv_id(token: str) -> str:
    """Unquote ``token`` if — and only if — it is an RFC 5322 §3.2.4
    ``quoted-string``: a leading ``"`` matched by a (distinct) trailing ``"``.

    RFC 8601 §2.2 gives ``authserv-id = value`` and ``value = token /
    quoted-string`` (inherited verbatim from RFC 7601's grammar, itself
    carried over unchanged from RFC 2045's original ``value`` production) —
    so ``"mx.example.org"`` is LEGAL SYNTAX for naming an authserv-id, not
    merely the bare-token spelling every RFC 8601 example happens to use. A
    receiver that only ever recognises the bare-token spelling of its own
    authserv-id leaves a forged ``Authentication-Results:
    "mx.example.org"; spf=pass ...`` header in place under a sender's own
    DKIM signature, indistinguishable from a real verdict — exactly the
    anti-spoof hole :func:`pyexchangeserver.smtp.inbound._strip_own_authres`
    exists to close, just reached through the OTHER half of the ``value``
    grammar.

    ``quoted-pair`` escapes (RFC 5322 §3.2.1: a backslash followed by any
    character stands for that character, unescaped) are resolved here too —
    ``"mx\\.example\\.org"`` is a legal, if unusual, way to quote the same
    authserv-id, and a naive "just strip the surrounding quotes" unquoter
    would leave the backslashes in and never match.

    Returns ``token`` UNCHANGED when it is not recognizably a quoted-string
    (no leading+matching-trailing ``"``, including the too-short ``"``/``""``
    edge cases treated as "not quoted" rather than "quoted-and-empty" —
    :func:`fallback_authserv_id` never emits a bare lone ``"`` anyway) — a
    byte-identical no-op on the ordinary bare-token case, which is every
    existing test and real-world header.
    """
    if len(token) < 2 or token[0] != '"' or token[-1] != '"':
        return token
    inner = token[1:-1]
    chars: list[str] = []
    i = 0
    n = len(inner)
    while i < n:
        if inner[i] == "\\" and i + 1 < n:
            chars.append(inner[i + 1])
            i += 2
        else:
            chars.append(inner[i])
            i += 1
    return "".join(chars)


def normalize_authserv_id(raw: str) -> str:
    """Normalize a raw authserv-id token for a match-or-preserve comparison
    against our own configured authserv-id (see
    :func:`pyexchangeserver.smtp.inbound._strip_own_authres` and
    :func:`pyexchangeserver.smtp.submission._sanitize_arc_verdict`, its two
    callers): unquote it (:func:`unquote_authserv_id`), then strip exactly
    one trailing ``.`` if present.

    The trailing-dot strip is DELIBERATE CONSERVATISM, not a claim of RFC
    equivalence: ``mx.example.org.`` (fully-qualified form) and
    ``mx.example.org`` are, strictly, two different tokens — RFC 8601 draws no
    equivalence between them, and this is defence-in-depth rather than a
    spec-mandated normalization. But a sender appending a single trailing dot
    for no reason OTHER than to slip a forged own-authserv-id header past an
    exact-match strip is doing precisely what that comparison exists to
    prevent, so the two forms are collapsed here anyway. Only ONE trailing
    dot is ever stripped (``mx.example.org..`` still differs from
    ``mx.example.org`` after normalization) — a malformed double-dot input is
    not the FQDN-vs-bare-name equivalence this exists to approximate.

    Applied identically to a value read off an inbound header AND to this
    deployment's own configured ``authserv_id`` (an operator could configure
    IT with a trailing dot too) — see the two callers' own docstrings for
    their call sites. Applying the normalization to only one side would let
    the exact scenario this closes (an attacker appending a dot) desync the
    comparison right back open whenever the operator's own config happens to
    lack one. The SAME reasoning is why both callers must call this ONE
    function rather than each normalizing independently: two independently
    "equivalent" normalizations are exactly how the comment-form divergence
    this module's docstring describes happened in the first place.

    Case-folding is deliberately NOT done here — it is the caller's job
    (both callers already lowercase both normalized sides), keeping this
    function's contract to quoting/dot-form only.
    """
    unquoted = unquote_authserv_id(raw)
    if unquoted.endswith("."):
        unquoted = unquoted[:-1]
    return unquoted


class AuthresBudget:
    """How many bytes of header text one message's scan may still hand to ``authres`` whole.

    One instance per scan of a message's header block (:func:`~pyexchangeserver.smtp.inbound.
    _strip_own_authres`, :func:`~pyexchangeserver.smtp.submission._sanitize_arc_verdict`), shared by
    every ``Authentication-Results`` header the scan meets.
    """

    __slots__ = ("remaining",)

    def __init__(self, total: int = AUTHRES_MESSAGE_BUDGET) -> None:
        self.remaining = total

    def take(self, size: int) -> bool:
        """Spend ``size`` bytes on one header; False (nothing spent) when it is over the per-header
        limit or the message has used its budget."""
        if size > AUTHRES_HEADER_LIMIT or size > self.remaining:
            return False
        self.remaining -= size
        return True


_WHITESPACE = re.compile(r"\s")


def _authres_head(value: str) -> str | None:
    """``value`` up to the first ``;`` outside a comment: where ``authserv-id [version]`` ends and
    the first result begins ([RFC 8601] section 2.2). The whole of ``value`` when it has none;
    None when that stretch is longer than :data:`AUTHRES_HEAD_LIMIT`.

    Comments nest and a backslash inside one escapes the next character (RFC 5322 section 3.2.2),
    which is all the structure that can hide a ``;`` from this scan -- exactly how ``authres`` reads
    a comment it accepts. Linear in the head, which is a few dozen bytes in any real header.
    """
    depth = 0
    i = 0
    n = len(value)
    while i < n:
        if i >= AUTHRES_HEAD_LIMIT:
            return None
        char = value[i]
        if char == "\\" and depth:
            i += 2
            continue
        if char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        elif char == ";" and not depth:
            return value[:i]
        i += 1
    return value


def _bounded_claim(joined: bytes, target: str) -> bool:
    """Whether a header too big for ``authres`` (see :class:`AuthresBudget`) names ``target``.

    Never more permissive than the full read it stands in for. That read answers with
    ``authres``'s authserv-id when ``authres`` parses the WHOLE header, else with
    :func:`fallback_authserv_id`'s. This answers yes when ANY of these does:

    * :func:`fallback_authserv_id` on the whole header (linear) -- the answer of the full read
      whenever ``authres`` rejects the header;
    * the same tokenizer after every whitespace character (a lone CR / VT / FF too) has been read
      as a space, as ``authres``'s ``\\s*`` after the colon does;
    * ``authres`` on the head of the header alone (:func:`_authres_head`, with a synthetic
      ``; none`` result): ``authres`` reads the authserv-id and version from that same prefix
      whatever follows it, so when the full header parses, its authserv-id is this one.

    So where the full read says yes, this does. It can say yes where the full read would not (a
    header ``authres`` rejects as a whole for another reason, or reads the lone-CR / VT / FF
    corner differently, but whose head names us): a header claiming our authserv-id is stripped,
    never kept, so that is the safe direction -- and :func:`authserv_id_claim` therefore applies
    it to a header within the budget too. A head that is not even readable in the limit says yes
    as well; no real header is built so.
    """
    text = joined.decode("utf-8", "replace")
    token = fallback_authserv_id(text)
    if token is not None and normalize_authserv_id(token).lower() == target:
        return True
    # The same tokenizer with every whitespace character read as whitespace. ``authres`` (and so
    # dkimpy) skips ``\s*`` after the colon, which includes a lone CR / VT / FF; the tokenizer
    # above does not, and takes that character for the authserv-id. Only the start of the header
    # matters: past the head limit the header is "unreadable" below anyway.
    spaced = _WHITESPACE.sub(" ", text[: AUTHRES_HEAD_LIMIT + 256])
    token = fallback_authserv_id(spaced)
    if token is not None and normalize_authserv_id(token).lower() == target:
        return True
    head = _authres_head(text.partition(":")[2])
    if head is None:
        return True
    try:
        parsed = authres.AuthenticationResultsHeader.parse(f"Authentication-Results:{head}; none")
    except Exception:  # noqa: BLE001 - untrusted header content must never raise
        return False
    return bool(parsed.authserv_id) and normalize_authserv_id(parsed.authserv_id).lower() == target


def authserv_id_claim(group: list[bytes], target: str, budget: AuthresBudget) -> tuple[bool, bool]:
    """``(names_target, read_in_full)`` for an ``Authentication-Results`` header group.

    ``target`` is OUR authserv-id as :func:`normalize_authserv_id` and ``.lower()`` leave it; the
    answer is whether the header's authserv-id, normalized and lower-cased the same way, equals it.
    A header within the ``budget`` is read as :func:`header_group_authserv_id` always read it
    (``read_in_full`` True) AND by :func:`_bounded_claim`, and names ``target`` if either does;
    one over the per-header limit or past the message's budget is read by :func:`_bounded_claim`
    alone (False), which the callers also use to leave it out of what they hand ``dkimpy``.

    The second reading inside the budget is a deliberate tightening (b21-06). The full read takes
    ``authres``'s authserv-id when ``authres`` accepts the WHOLE header and the CFWS tokenizer's
    otherwise, and that tokenizer does not treat a lone CR / VT / FF as whitespace as ``authres``
    does: ``Authentication-Results:<CR> mx.example.com; spf=pass;`` (a result list ``authres``
    rejects) was read as the authserv-id "<CR>", so a forged header claiming OUR id survived the
    strip in the stored mail. (``dkim.arc_sign`` skips such a header, so it could not become a
    seal; the stored lookalike was the exposure.) Stripping a header that claims our id is the
    safe direction, and no header a real sender writes reads differently.
    """
    joined = b"".join(group)
    if budget.take(len(joined)):
        candidate = header_group_authserv_id(group)
        if candidate is not None and normalize_authserv_id(candidate).lower() == target:
            return True, True
        return _bounded_claim(joined, target), True
    return _bounded_claim(joined, target), False
