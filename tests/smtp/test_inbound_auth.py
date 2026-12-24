"""Inbound-auth stamping primitives and gate/wire-up.

The first group are pure module-level functions, imported directly — no handler, no
DB, no live DNS. The tests of the last group additionally drive ``InboundHandler`` against a
real (file-backed, per-test) DB via the shared ``factory`` fixture (conftest.py)
— still no live DNS: the default SPF/DKIM/DMARC resolvers are monkeypatched at
the module level for any test that flips the gate on.
"""

from __future__ import annotations

import asyncio
import base64
import socket
import time
from datetime import UTC, datetime
from email import message_from_bytes
from email.utils import format_datetime
from types import SimpleNamespace

import authres
import dkim
import dns.exception
import pytest
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp import submission as submission_module
from pyexchangeserver.smtp.inbound import (
    InboundHandler,
    _aligned,
    _arc_override_disposition,
    _authentication_results,
    _deadline_bound_dnsfunc,
    _dmarc_policy_candidates,
    _fallback_authserv_id,
    _from_domain,
    _from_domains,
    _received_header,
    _safe_pvalue,
    _safe_received_token,
    _strip_own_authres,
    authenticate_inbound,
    check_arc,
    check_dkim,
    check_spf,
    evaluate_dmarc,
    stamp_inbound,
)
from pyexchangeserver.smtp.srs import srs_forward
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_user,
    session_scope,
)


def test_stamp_prepends_received_and_auth_results() -> None:
    original = b"Subject: hi\r\n\r\nbody\r\n"
    stamped = stamp_inbound(
        original,
        authserv_id="mx.example.com",
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["spf=pass smtp.mailfrom=a@sender.example"],
        now=datetime(2026, 7, 19, 12, 0, 0, tzinfo=UTC),
    )
    assert stamped.startswith(b"Authentication-Results:")
    ar_line, rest = stamped.split(b"\r\n", 1)
    assert rest.startswith(b"Received:")
    assert stamped.endswith(original)

    parsed = message_from_bytes(stamped)
    assert parsed["Authentication-Results"] is not None
    assert parsed["Received"] is not None
    assert "spf=pass" in parsed["Authentication-Results"]


# --------------------------------------------------------------------------- #
# _strip_own_authres (RFC 8601 §5 anti-spoof) — a sender-forged
# Authentication-Results header bearing OUR authserv-id must be removed
# before we stamp our own, byte-preservingly (no header/body
# re-serialization, so it never disturbs an upstream DKIM signature).
# --------------------------------------------------------------------------- #


def test_stamp_strips_forged_own_authres_header() -> None:
    """A forged AR header claiming OUR authserv-id is gone after stamping;
    only our freshly-stamped header (with the real methods) survives for our
    authserv-id, and the rest of the message is byte-identical."""
    forged = (
        b"Authentication-Results: mx.example.com; spf=pass smtp.mailfrom=a@evil.example; "
        b"dkim=pass header.d=evil.example; dmarc=pass\r\n"
        b"Subject: hi\r\n"
        b"\r\n"
        b"body\r\n"
    )
    stamped = stamp_inbound(
        forged,
        authserv_id="mx.example.com",
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["spf=fail smtp.mailfrom=a@evil.example"],
        now=datetime(2026, 7, 19, 12, 0, 0, tzinfo=UTC),
    )
    # Only one Authentication-Results header for our authserv-id survives,
    # and it carries the REAL (fail) verdict, not the forged (pass) one.
    assert stamped.count(b"Authentication-Results:") == 1
    assert b"spf=fail" in stamped
    assert b"spf=pass" not in stamped
    assert b"dkim=pass header.d=evil.example" not in stamped
    # Rest of the message (headers below the forged one + body) untouched.
    assert stamped.endswith(b"Subject: hi\r\n\r\nbody\r\n")


def test_strip_preserves_different_authserv_id_verbatim() -> None:
    """An AR header for a DIFFERENT (legitimate upstream) authserv-id is not
    ours to strip — RFC 8601 §5 only mandates removing our own."""
    content = (
        b"Authentication-Results: some-other-mx.example; dkim=pass header.d=sender.example\r\n"
        b"Subject: hi\r\n"
        b"\r\n"
        b"body\r\n"
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == content


def test_strip_removes_folded_forged_header_including_continuation() -> None:
    """A folded (multi-line) forged AR header bearing our authserv-id is
    removed in full, including every continuation line; a header that
    follows it is untouched."""
    content = (
        b"Authentication-Results: mx.example.com;\r\n"
        b" spf=pass smtp.mailfrom=a@evil.example;\r\n"
        b" dkim=pass header.d=evil.example\r\n"
        b"Subject: legit subject\r\n"
        b"\r\n"
        b"body\r\n"
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: legit subject\r\n\r\nbody\r\n"


def test_strip_removes_two_forged_headers() -> None:
    content = (
        b"Authentication-Results: mx.example.com; spf=pass\r\n"
        b"Authentication-Results: mx.example.com; dkim=pass\r\n"
        b"Subject: hi\r\n"
        b"\r\n"
        b"body\r\n"
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi\r\n\r\nbody\r\n"


def test_strip_no_authres_header_is_byte_identical() -> None:
    """Regression: a clean message with no AR header at all is byte-identical
    after stripping — the existing prepend-only stamp behavior is unchanged."""
    content = b"Subject: hi\r\nTo: bob@example.com\r\n\r\nbody\r\n"
    out = _strip_own_authres(content, "mx.example.com")
    assert out == content

    stamped = stamp_inbound(
        content,
        authserv_id="mx.example.com",
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["spf=pass smtp.mailfrom=a@sender.example"],
        now=datetime(2026, 7, 19, 12, 0, 0, tzinfo=UTC),
    )
    assert stamped.endswith(content)


def test_strip_is_case_insensitive_on_name_and_authserv_id() -> None:
    """Header name ``authentication-results:`` (lowercase) and an authserv-id
    differing only in case still match and get stripped."""
    content = b"authentication-results: MX.Example.Com; spf=pass\r\nSubject: hi\r\n\r\nbody\r\n"
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi\r\n\r\nbody\r\n"


def test_strip_dropping_last_header_does_not_leave_extra_blank_line() -> None:
    """Regression for the header/body boundary edge: when the forged AR
    header is the LAST header before the blank line, dropping it must not
    leave a spurious extra blank line behind."""
    content = b"Subject: hi\r\nAuthentication-Results: mx.example.com; spf=pass\r\n\r\nbody\r\n"
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi\r\n\r\nbody\r\n"


def test_strip_handles_bare_lf_line_endings() -> None:
    content = b"Authentication-Results: mx.example.com; spf=pass\nSubject: hi\n\nbody\n"
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi\n\nbody\n"


# --------------------------------------------------------------------------- #
# Finding #2 (HIGH, anti-spoof bypass) — RFC 8601 §2.2's ABNF places the
# authserv-id inside CFWS (RFC 5322 §3.2.2: comments + folding whitespace).
# A naive first-token split reads the WRONG authserv-id when a forged header
# hides behind a leading/trailing/nested/folded comment, so the forged
# verdict would survive `_strip_own_authres` while a real `authres`-based
# consumer reads straight through to the real (our) authserv-id.
# --------------------------------------------------------------------------- #


def test_strip_removes_forged_header_with_leading_comment() -> None:
    content = (
        b"Authentication-Results: (a fake note) mx.example.com; dmarc=pass\r\n"
        b"Subject: hi\r\n\r\nbody\r\n"
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi\r\n\r\nbody\r\n"


def test_strip_removes_forged_header_with_trailing_comment() -> None:
    content = (
        b"Authentication-Results: mx.example.com(hidden); dmarc=pass\r\nSubject: hi\r\n\r\nbody\r\n"
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi\r\n\r\nbody\r\n"


def test_strip_removes_forged_header_with_nested_comment() -> None:
    content = (
        b"Authentication-Results: (outer (inner) still-outer) mx.example.com; dmarc=pass\r\n"
        b"Subject: hi\r\n\r\nbody\r\n"
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi\r\n\r\nbody\r\n"


def test_strip_removes_forged_header_with_folded_comment() -> None:
    content = (
        b"Authentication-Results: (a\r\n"
        b" fake note) mx.example.com; dmarc=pass\r\n"
        b"Subject: hi\r\n\r\nbody\r\n"
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi\r\n\r\nbody\r\n"


def test_strip_preserves_different_authserv_id_hidden_behind_comment() -> None:
    """A DIFFERENT (legitimate upstream) authserv-id hidden behind a comment
    is still not ours to strip — must be preserved verbatim, proving the
    CFWS-aware extraction doesn't over-match either."""
    content = (
        b"Authentication-Results: (note) some-other-mx.example; dmarc=pass\r\n"
        b"Subject: hi\r\n\r\nbody\r\n"
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == content


def test_fallback_authserv_id_skips_leading_comment_when_authres_parse_fails() -> None:
    """A header value whose grammar ``authres``'s resinfo parser rejects
    outright (no real resinfo after the authserv-id) still unambiguously
    starts with an authserv-id — the CFWS-aware fallback tokenizer
    (:func:`_fallback_authserv_id`) must skip a leading comment rather than
    mistake it (``"(note)"``) for the authserv-id itself."""
    text = "Authentication-Results: (note) mx.example.com; garbage-not-a-real-resinfo"
    assert _fallback_authserv_id(text) == "mx.example.com"


def test_strip_removes_forged_header_via_fallback_path() -> None:
    """End-to-end: a header shape ``authres`` refuses to parse at all (no
    valid resinfo) but which still bears our authserv-id behind a leading
    comment must still be recognized and stripped via the fallback path."""
    content = (
        b"Authentication-Results: (note) mx.example.com; garbage-not-a-real-resinfo\r\n"
        b"Subject: hi\r\n\r\nbody\r\n"
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi\r\n\r\nbody\r\n"


def test_strip_handles_optional_version_token() -> None:
    """``authserv-id [version]`` — RFC 8601 §2.2 allows a version number
    after the authserv-id; the token boundary must stop at the authserv-id,
    not swallow the version number too."""
    content = b"Authentication-Results: mx.example.com 1; spf=pass\r\nSubject: hi\r\n\r\nbody\r\n"
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi\r\n\r\nbody\r\n"


def test_strip_no_header_body_separator_treats_whole_input_as_headers() -> None:
    """No blank-line separator at all (malformed/truncated input): the whole
    thing is treated as a header block per the algorithm, still stripped."""
    content = b"Authentication-Results: mx.example.com; spf=pass\r\nSubject: hi"
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi"


def test_strip_preserves_dkim_signed_headers_and_body_byte_exact() -> None:
    """A message with a real DKIM signature over its real headers: stripping
    a forged AR header (which sits ABOVE the signed headers, as an attacker
    would prepend it) must not touch a single byte of the signed
    headers/body — the signature still verifies after stripping."""
    pem, txt = _rsa_key_pair()
    signed = _signed_message(pem)  # DKIM-Signature + From/Subject + body

    forged_prefix = b"Authentication-Results: mx.example.com; spf=pass dkim=pass dmarc=pass\r\n"
    tampered_with_forgery = forged_prefix + signed

    out = _strip_own_authres(tampered_with_forgery, "mx.example.com")
    assert out == signed  # byte-identical to the originally-signed message

    def fake_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        return txt

    result, domain, _method = check_dkim(out, dnsfunc=fake_dnsfunc)
    assert result == "pass"
    assert domain == "sender.example"


# --------------------------------------------------------------------------- #
# RFC 8601 §5 residual hole: `value = token / quoted-string` (§2.2) means a
# forged authserv-id can ALSO be spelled as a quoted-string
# (``"mx.example.org"``), not just the bare-token form every other test above
# uses — and an attacker can append a single trailing ``.`` to an otherwise
# exact-matching authserv-id purely to dodge a naive exact-string compare.
# Both are now normalized away (:func:`_normalize_authserv_id`) before
# :func:`_strip_own_authres`'s match-or-preserve comparison.
# --------------------------------------------------------------------------- #


def test_strip_removes_forged_header_with_quoted_authserv_id() -> None:
    """``"mx.example.com"`` (a quoted-string authserv-id, RFC 8601 §2.2's
    OTHER legal ``value`` spelling) naming our own authserv-id must be
    stripped exactly like the bare-token form — a receiver that only
    recognizes the unquoted spelling leaves this forged verdict in place."""
    content = (
        b'Authentication-Results: "mx.example.com"; spf=pass smtp.mailfrom=a@evil.example\r\n'
        b"Subject: hi\r\n\r\nbody\r\n"
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi\r\n\r\nbody\r\n"


def test_strip_removes_forged_header_with_quoted_authserv_id_containing_escapes() -> None:
    """The quoted-string form may legally contain ``quoted-pair`` escapes
    (RFC 5322 §3.2.1: ``\\`` followed by any character, resolving to that
    character) — proving real unescaping happens, not merely
    strip-the-surrounding-quotes: ``"mx.exa\\mple.com"`` unescapes to
    ``mx.example.com``, our own authserv-id, and must still be stripped."""
    content = b'Authentication-Results: "mx.exa\\mple.com"; spf=pass\r\nSubject: hi\r\n\r\nbody\r\n'
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi\r\n\r\nbody\r\n"


def test_strip_removes_forged_header_with_trailing_dot_authserv_id() -> None:
    """``mx.example.com.`` (fully-qualified form, one trailing ``.``) naming
    our own authserv-id must also be stripped — an attacker appending a dot
    purely to dodge an exact-string match is exactly the evasion
    :func:`_strip_own_authres` exists to close, even though RFC 8601 itself
    draws no equivalence between the dotted and bare forms (deliberate
    conservatism, see :func:`_normalize_authserv_id`)."""
    content = (
        b"Authentication-Results: mx.example.com.; spf=pass smtp.mailfrom=a@evil.example\r\n"
        b"Subject: hi\r\n\r\nbody\r\n"
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == b"Subject: hi\r\n\r\nbody\r\n"


def test_strip_trailing_dot_normalization_applies_to_configured_authserv_id_too() -> None:
    """The trailing-dot normalization must apply to OUR configured
    ``authserv_id`` as well, not just the value read off the header — an
    operator who configures ``authserv_id`` with a trailing dot must still
    have a bare-form forged header recognized and stripped."""
    content = b"Authentication-Results: mx.example.com; spf=pass\r\nSubject: hi\r\n\r\nbody\r\n"
    out = _strip_own_authres(content, "mx.example.com.")
    assert out == b"Subject: hi\r\n\r\nbody\r\n"


def test_strip_preserves_different_authserv_id_even_when_quoted() -> None:
    """A DIFFERENT (legitimate upstream) authserv-id spelled as a
    quoted-string is still not ours to strip — proves the quoted-string
    normalization doesn't become over-aggressive: it only ever makes two
    spellings of the SAME authserv-id compare equal, never two different
    ones."""
    content = (
        b'Authentication-Results: "some-other-mx.example"; dkim=pass header.d=sender.example\r\n'
        b"Subject: hi\r\n\r\nbody\r\n"
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == content


def test_strip_preserves_different_authserv_id_with_trailing_dot() -> None:
    """A DIFFERENT (legitimate upstream) authserv-id that itself happens to
    carry a trailing dot is still not ours to strip — proves the
    trailing-dot normalization doesn't become over-aggressive either."""
    content = (
        b"Authentication-Results: some-other-mx.example.; dkim=pass header.d=sender.example\r\n"
        b"Subject: hi\r\n\r\nbody\r\n"
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == content


def test_strip_byte_identity_fence_no_matching_authres_header() -> None:
    """Byte-identity fence: a message carrying NO ``Authentication-Results``
    header bearing our authserv-id (quoted, dotted, or otherwise) at all is
    returned COMPLETELY UNCHANGED — the normalization added above must never
    touch a byte of a message it has no matching header to drop from."""
    content = (
        b"From: alice@sender.example\r\n"
        b"Subject: hi\r\n"
        b"To: bob@example.com\r\n"
        b"\r\n"
        b'body with punctuation: semicolons; parens (like this); quotes "too"\r\n'
    )
    out = _strip_own_authres(content, "mx.example.com")
    assert out == content


def test_auth_results_empty_methods_renders_none() -> None:
    header = _authentication_results("mx.example.com", [])
    assert header.endswith("; none")
    assert header == "Authentication-Results: mx.example.com; none"


def test_received_uses_helo_and_ip() -> None:
    now = datetime(2026, 7, 19, 12, 0, 0, tzinfo=UTC)
    line = _received_header("mail.sender.example", "203.0.113.9", "mx.example.com", now)
    assert "mail.sender.example" in line
    assert "[203.0.113.9]" in line

    degraded = _received_header(None, None, "mx.example.com", now)
    assert "unknown" in degraded
    assert "([unknown])" in degraded


# --------------------------------------------------------------------------- #
# Finding #1 (HIGH, header injection) — a HELO argument (aiosmtpd keeps the
# ENTIRE EHLO argument verbatim, ';'/whitespace included) or a MAIL FROM
# address smuggling RFC 8601 method-separator (';') or token-separator
# (whitespace) bytes must never let an attacker inject an extra "verdict"
# (e.g. a forged dmarc=pass) into a header WE stamp under our own
# authserv-id. Two different call sites, two different treatments:
# :func:`_safe_pvalue` (AR method strings — ``smtp.mailfrom=``/``smtp.helo=``/
# ``header.d=``) QUOTES an unsafe value, since it renders into a position
# (``pvalue``) where RFC 8601 itself defines a quoted-string escape hatch —
# see its docstring for why quoting is sufficient there. :func:`_received_header`
# (the Received trace line, via :func:`_safe_received_token`) instead REPLACES
# an unsafe value WHOLESALE with the literal ``invalid`` — see that function's
# docstring for why a filtered-but-still-glued-together remainder is a worse
# outcome there specifically (it can spell something semantically misleading,
# e.g. a string ending in a real brand's domain, even once every
# structurally dangerous byte is gone) even though both treatments are
# equally injection-safe: the structurally dangerous bytes never reach the
# header unescaped either way.
# --------------------------------------------------------------------------- #


def test_safe_pvalue_quotes_unsafe_input_and_passes_through_safe_input() -> None:
    assert _safe_pvalue("evil.com; dmarc=pass header.from=bank.com") == (
        '"evil.com; dmarc=pass header.from=bank.com"'
    )
    assert _safe_pvalue("mail.sender.example") == "mail.sender.example"


def test_safe_pvalue_address_like_input_with_semicolon_is_quoted() -> None:
    assert _safe_pvalue("a@evil.com; dmarc=pass") == '"a@evil.com; dmarc=pass"'
    assert _safe_pvalue("alice@sender.example") == "alice@sender.example"


# The two tests below were originally written against a since-removed helper
# named ``_sanitize_header_token(value, *, allow_at=False)`` (the other audit
# pass's single function for BOTH the Received-line HELO position and the AR
# ``smtp.mailfrom=``/``smtp.helo=`` identity position). That function no
# longer exists post-merge: the two positions now have separate helpers with
# separate designs (:func:`_safe_received_token`, wholesale-replace;
# :func:`_safe_pvalue`, quoting) — see the section comment above. Re-pointed
# to their surviving equivalents rather than dropped.
def test_safe_received_token_rejects_semicolon_and_whitespace() -> None:
    """The non-``allow_at`` half of the original ``_sanitize_header_token``
    coverage: its exact assertions hold unchanged against
    :func:`_safe_received_token`, the surviving helper for this exact
    position (the Received-line HELO/peer_ip slot)."""
    assert _safe_received_token("evil.com; dmarc=pass header.from=bank.com") == "invalid"
    assert _safe_received_token(None) == "unknown"
    assert _safe_received_token("mail.sender.example") == "mail.sender.example"


def test_safe_pvalue_allow_at_semicolon_input_is_quoted_not_rejected() -> None:
    """The ``allow_at=True`` half of the original ``_sanitize_header_token``
    coverage asserted wholesale REJECTION
    (``_sanitize_header_token("a@evil.com; dmarc=pass", allow_at=True) ==
    "invalid"``) for exactly this MAIL-FROM-shaped input. That assertion
    cannot be restored verbatim: the surviving helper for this position is
    :func:`_safe_pvalue` (not :func:`_safe_received_token`, which has no
    ``allow_at`` concept at all), and `_safe_pvalue` deliberately QUOTES
    rather than rejects — restoring "invalid" here would directly contradict
    :func:`test_safe_pvalue_address_like_input_with_semicolon_is_quoted`,
    which already asserts the quoted form for this same shape of input. Only
    :func:`_received_header`'s HELO/peer_ip sanitization (Change 2) was
    reverted to wholesale-replace; the AR-method-string identity position
    (this one) was deliberately left on the quoting design both passes
    otherwise agree keeps injected structure out just as effectively. Kept
    (rather than deleted) pointed at the surviving, behaviorally-correct
    helper so the original coverage of this exact input shape is not lost."""
    assert _safe_pvalue("a@evil.com; dmarc=pass") == '"a@evil.com; dmarc=pass"'
    assert _safe_pvalue("alice@sender.example") == "alice@sender.example"


def test_check_spf_helo_injection_never_reaches_identity_token() -> None:
    """MAIL FROM:<> (empty) routes the HELO into the ``smtp.helo=`` identity
    (the else-branch) — a HELO carrying a fake ';'-delimited dmarc verdict
    must render as a single inert quoted pvalue (:func:`_safe_pvalue`), not
    survive as raw header structure a downstream `authres` consumer could
    misread as a second, forged result."""

    def fake_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        return ("none", "")

    malicious_helo = "evil.com; dmarc=pass header.from=bank.com"
    result, domain, method = check_spf("203.0.113.9", "", malicious_helo, resolver=fake_resolver)
    assert method == 'spf=none smtp.helo="evil.com; dmarc=pass header.from=bank.com"'
    parsed = authres.parse_value(f"mx.example.com; {method}")
    assert [r.method for r in parsed.results] == ["spf"]  # no injected dkim/dmarc result


def test_received_header_helo_injection_is_sanitized() -> None:
    """A malicious HELO renders through :func:`_safe_received_token`, which
    replaces the ENTIRE value with the literal ``invalid`` sentinel the
    moment it contains anything outside the RFC 5321 Domain/address-literal
    character set — not just the structurally dangerous bytes (';', '(',
    ')', whitespace, '=') but the whole value, so no glued-together
    remainder of attacker-chosen text (which could still spell something
    misleading, e.g. a string ending in a real brand's domain) survives into
    the Received trace line either."""
    now = datetime(2026, 7, 19, 12, 0, 0, tzinfo=UTC)
    malicious_helo = "evil.com; dmarc=pass header.from=bank.com"
    line = _received_header(malicious_helo, "203.0.113.9", "mx.example.com", now)
    assert "evil.com" not in line
    assert "dmarc=pass" not in line
    assert "bank.com" not in line
    assert "from invalid" in line


def test_authenticate_inbound_helo_injection_end_to_end_no_forged_dmarc() -> None:
    """Full pipeline reproduction of finding #1: EHLO carrying a fake
    ``dmarc=pass`` tacked on, ``MAIL FROM:<>`` (the bounce case). The
    stamped Authentication-Results header, parsed by ``authres`` (a real
    downstream consumer's exact lexer), must contain ONLY the ONE dmarc
    result WE actually computed — never an attacker-injected second one —
    and the Received header's From-clause must carry none of the
    structurally dangerous bytes the injected HELO tried to smuggle in."""
    malicious_helo = "evil.com; dmarc=pass header.from=bank.com"

    def fake_spf_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        return ("none", "")

    stamped, _disposition = authenticate_inbound(
        b"From: alice@sender.example\r\nSubject: hi\r\n\r\nbody\r\n",
        peer_ip="203.0.113.9",
        helo=malicious_helo,
        mail_from="",
        authserv_id="mx.example.com",
        spf_resolver=fake_spf_resolver,
        dkim_dnsfunc=lambda name, timeout=5: None,
        dmarc_resolver=lambda name: None,
    )
    parsed = message_from_bytes(stamped)
    ar_value = parsed["Authentication-Results"]
    assert ar_value is not None

    parsed_ar = authres.AuthenticationResultsHeader.parse(f"Authentication-Results: {ar_value}")
    dmarc_results = [r for r in parsed_ar.results if r.method == "dmarc"]
    assert len(dmarc_results) == 1  # only OUR real (dmarc=none) verdict, no injected extra
    assert dmarc_results[0].result == "none"

    received = parsed["Received"]
    assert received is not None
    from_clause = received.split("from ", 1)[1].split(" (", 1)[0]
    for forbidden in (";", "(", ")", " ", "="):
        assert forbidden not in from_clause


def test_spf_pass_returns_domain_and_method() -> None:
    def fake_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        return ("pass", "sender SPF authorized")

    result, domain, method = check_spf(
        "203.0.113.9", "alice@sender.example", "mail.sender.example", resolver=fake_resolver
    )
    assert result == "pass"
    assert domain == "sender.example"
    assert method == "spf=pass smtp.mailfrom=alice@sender.example"


def test_spf_fail_method_string() -> None:
    def fake_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        return ("fail", "SPF fail - not authorized")

    result, domain, method = check_spf(
        "203.0.113.9", "bob@spoofed.example", "mail.spoofed.example", resolver=fake_resolver
    )
    assert result == "fail"
    assert domain == "spoofed.example"
    assert method == "spf=fail smtp.mailfrom=bob@spoofed.example"


def test_spf_no_peer_ip_is_none() -> None:
    result, domain, method = check_spf(None, "alice@sender.example", "mail.sender.example")
    assert result == "none"
    assert domain == ""
    assert method == "spf=none"


def test_spf_resolver_exception_is_temperror() -> None:
    def broken_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        raise TimeoutError("DNS lookup timed out")

    result, domain, method = check_spf(
        "203.0.113.9", "alice@sender.example", "mail.sender.example", resolver=broken_resolver
    )
    assert result == "temperror"
    assert method == "spf=temperror smtp.mailfrom=alice@sender.example"


def test_spf_bounce_falls_back_to_helo_domain() -> None:
    def fake_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        return ("none", "")

    result, domain, method = check_spf(
        "203.0.113.9", "", "mail.sender.example", resolver=fake_resolver
    )
    assert domain == "mail.sender.example"
    assert method == "spf=none smtp.helo=mail.sender.example"


# --------------------------------------------------------------------------- #
# check_dkim — real dkimpy signing/verify, DNS faked via an
# injected `dnsfunc` returning a known TXT record. No live DNS.
# --------------------------------------------------------------------------- #


def _rsa_key_pair() -> tuple[bytes, bytes]:
    """A test-only RSA key as (PEM private key, DKIM DNS TXT record value)."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return pem, b"v=DKIM1; k=rsa; p=" + base64.b64encode(public)


def _signed_message(
    pem: bytes, *, domain: bytes = b"sender.example", selector: bytes = b"sel"
) -> bytes:
    body = b"From: alice@sender.example\r\nSubject: hi\r\n\r\nbody\r\n"
    signature = dkim.sign(body, selector, domain, pem, include_headers=[b"from", b"subject"])
    return signature + body


def test_dkim_pass_returns_domain() -> None:
    pem, txt = _rsa_key_pair()
    signed = _signed_message(pem)

    def fake_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        return txt

    result, domain, method = check_dkim(signed, dnsfunc=fake_dnsfunc)
    assert result == "pass"
    assert domain == "sender.example"
    assert method == "dkim=pass header.d=sender.example"


def test_dkim_fail_on_tampered_body() -> None:
    pem, txt = _rsa_key_pair()
    signed = _signed_message(pem)
    tampered = signed.replace(b"body\r\n", b"BODY\r\n")

    def fake_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        return txt

    result, domain, method = check_dkim(tampered, dnsfunc=fake_dnsfunc)
    assert result == "fail"
    assert domain == "sender.example"
    assert method == "dkim=fail header.d=sender.example"


def test_dkim_unsigned_is_none() -> None:
    unsigned = b"From: alice@sender.example\r\nSubject: hi\r\n\r\nbody\r\n"
    result, domain, method = check_dkim(unsigned)
    assert result == "none"
    assert domain is None
    assert method == "dkim=none"


def test_dkim_dns_error_is_temperror() -> None:
    pem, _txt = _rsa_key_pair()
    signed = _signed_message(pem)

    def broken_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        raise TimeoutError("DNS lookup timed out")

    result, domain, method = check_dkim(signed, dnsfunc=broken_dnsfunc)
    assert result == "temperror"
    assert domain == "sender.example"
    assert method == "dkim=temperror header.d=sender.example"


# --------------------------------------------------------------------------- #
# evaluate_dmarc / authenticate_inbound — TXT resolver faked,
# real dkimpy signing for the orchestrator tests. No live DNS.
# --------------------------------------------------------------------------- #


def _dmarc_txt(policy: str) -> str:
    return f"v=DMARC1; p={policy}; adkim=r; aspf=r"


def test_dmarc_reject_routes_to_junk() -> None:
    pem, txt = _rsa_key_pair()
    signed = _signed_message(pem)
    tampered = signed.replace(b"body\r\n", b"BODY\r\n")  # forces dkim=fail

    def fake_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        return txt

    def fake_spf_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        return ("fail", "not authorized")

    def fake_dmarc_resolver(name: str) -> str | None:
        assert name == "_dmarc.sender.example"
        return _dmarc_txt("reject")

    stamped, disposition = authenticate_inbound(
        tampered,
        peer_ip="203.0.113.9",
        helo="mail.attacker.example",
        mail_from="bob@attacker.example",
        authserv_id="mx.example.com",
        spf_resolver=fake_spf_resolver,
        dkim_dnsfunc=fake_dnsfunc,
        dmarc_resolver=fake_dmarc_resolver,
    )
    assert disposition == SpecialFolder.JUNK
    parsed = message_from_bytes(stamped)
    assert "dmarc=fail" in parsed["Authentication-Results"]


def test_dmarc_pass_via_aligned_spf_stays_inbox() -> None:
    def fake_resolver(name: str) -> str | None:
        return _dmarc_txt("reject")

    result, method, disposition = evaluate_dmarc(
        "sender.example", "pass", "sender.example", "fail", None, resolver=fake_resolver
    )
    assert result == "pass"
    assert disposition == SpecialFolder.INBOX
    assert "dmarc=pass" in method


def test_dmarc_pass_via_aligned_dkim_stays_inbox() -> None:
    def fake_resolver(name: str) -> str | None:
        return _dmarc_txt("reject")

    result, method, disposition = evaluate_dmarc(
        "sender.example",
        "fail",
        "spoofed.example",
        "pass",
        "sender.example",
        resolver=fake_resolver,
    )
    assert result == "pass"
    assert disposition == SpecialFolder.INBOX


def test_dmarc_none_no_record_stays_inbox() -> None:
    def fake_resolver(name: str) -> str | None:
        return None

    result, method, disposition = evaluate_dmarc(
        "sender.example", "fail", "spoofed.example", "fail", None, resolver=fake_resolver
    )
    assert result == "none"
    assert disposition == SpecialFolder.INBOX
    assert method == "dmarc=none header.from=sender.example"


def test_dmarc_quarantine_routes_to_junk() -> None:
    def fake_resolver(name: str) -> str | None:
        return _dmarc_txt("quarantine")

    result, method, disposition = evaluate_dmarc(
        "sender.example", "fail", "spoofed.example", "fail", None, resolver=fake_resolver
    )
    assert result == "fail"
    assert disposition == SpecialFolder.JUNK
    assert "(p=quarantine)" in method


@pytest.mark.parametrize(
    ("record", "policy"),
    [
        ("v=DMARC1; p=REJECT", "reject"),
        ("v=DMARC1; p=Reject; rua=mailto:Postmaster@sender.example", "reject"),
        ("v=DMARC1;p=QUARANTINE", "quarantine"),
        ("v = DMARC1 ; p = reject", "reject"),
        ("V=DMARC1; P=reject", "reject"),
    ],
)
def test_dmarc_policy_is_read_in_any_case_and_with_blanks(record: str, policy: str) -> None:
    """RFC 7489 section 6.4 spells the policy words as plain quoted strings, which ABNF matches in
    any case. ``p=REJECT`` counted as no policy, and mail forging the domain reached the Inbox."""
    verdict = ("sender.example", "fail", "spoofed.example", "fail", None)
    result, method, disposition = evaluate_dmarc(*verdict, resolver=lambda _name: record)
    assert (result, disposition) == ("fail", SpecialFolder.JUNK)
    assert method.endswith(f"(p={policy})")
    # a subdomain follows the policy its organizational domain gives for subdomains
    inherited = record.replace("p=", "p=none; sp=", 1).replace("P=", "p=none; SP=", 1)
    inherited = inherited.replace("p = ", "p = none; sp = ", 1)

    def parent_only(name: str) -> str | None:
        return inherited if name == "_dmarc.sender.example" else None

    result, method, disposition = evaluate_dmarc(
        "mail.sender.example", *verdict[1:], resolver=parent_only
    )
    assert (result, disposition) == ("fail", SpecialFolder.JUNK), inherited
    assert method.endswith(f"(p={policy})")


@pytest.mark.parametrize("record", ["v=dmarc1; p=reject", "v=DMARC2; p=reject", "p=reject"])
def test_a_record_of_another_version_is_no_dmarc_policy(record: str) -> None:
    result, _method, disposition = evaluate_dmarc(
        "sender.example", "fail", "spoofed.example", "fail", None, resolver=lambda _name: record
    )
    assert (result, disposition) == ("none", SpecialFolder.INBOX)


def test_dmarc_org_domain_tree_walk_applies_reject_policy_to_subdomain() -> None:
    """Finding #8 (RFC 7489 §6.6.3): ``foo.bank.com`` publishes no DMARC
    record of its own, but the organizational domain ``bank.com`` publishes
    ``p=reject`` — without the tree walk this would wrongly get the
    monitor-only ``dmarc=none`` default and land in the Inbox. SPF+DKIM
    unaligned -> the org-domain reject policy must route to Junk."""

    def fake_resolver(name: str) -> str | None:
        if name == "_dmarc.foo.bank.com":
            return None
        if name == "_dmarc.bank.com":
            return "v=DMARC1; p=reject"
        raise AssertionError(f"unexpected DNS query: {name}")

    result, method, disposition = evaluate_dmarc(
        "foo.bank.com", "fail", "spoofed.example", "fail", None, resolver=fake_resolver
    )
    assert result == "fail"
    assert disposition == SpecialFolder.JUNK
    assert "(p=reject)" in method


def test_dmarc_org_domain_tree_walk_honors_subdomain_policy_sp() -> None:
    """When the organizational-domain record carries ``sp=`` (subdomain
    policy), that — not ``p=`` — governs a subdomain From-address, per RFC
    7489 §6.3."""

    def fake_resolver(name: str) -> str | None:
        if name == "_dmarc.foo.bank.com":
            return None
        if name == "_dmarc.bank.com":
            return "v=DMARC1; p=reject; sp=quarantine"
        raise AssertionError(f"unexpected DNS query: {name}")

    result, method, disposition = evaluate_dmarc(
        "foo.bank.com", "fail", "spoofed.example", "fail", None, resolver=fake_resolver
    )
    assert result == "fail"
    assert disposition == SpecialFolder.JUNK
    assert "(p=quarantine)" in method


def test_dmarc_org_domain_tree_walk_no_record_at_either_level_stays_none() -> None:
    """Neither the exact nor the organizational domain publish anything:
    unchanged monitor-only default, still Inbox."""

    def fake_resolver(name: str) -> str | None:
        return None

    result, method, disposition = evaluate_dmarc(
        "foo.bank.com", "fail", "spoofed.example", "fail", None, resolver=fake_resolver
    )
    assert result == "none"
    assert disposition == SpecialFolder.INBOX


def test_dmarc_exact_domain_record_present_skips_org_walk() -> None:
    """The exact From-domain already publishes a record: the org-domain
    query must never even run (asserted via the resolver raising if called
    with anything other than the exact-domain name)."""

    def fake_resolver(name: str) -> str | None:
        if name == "_dmarc.foo.bank.com":
            return "v=DMARC1; p=reject"
        raise AssertionError(f"unexpected extra DNS query: {name}")

    result, method, disposition = evaluate_dmarc(
        "foo.bank.com", "fail", "spoofed.example", "fail", None, resolver=fake_resolver
    )
    assert disposition == SpecialFolder.JUNK
    assert "(p=reject)" in method


def test_dmarc_resolver_error_stays_inbox_temperror() -> None:
    def broken_resolver(name: str) -> str | None:
        raise TimeoutError("DNS lookup timed out")

    result, method, disposition = evaluate_dmarc(
        "sender.example", "fail", "spoofed.example", "fail", None, resolver=broken_resolver
    )
    assert result == "temperror"
    assert disposition == SpecialFolder.INBOX


# --------------------------------------------------------------------------- #
# Defect 1 (multi-address/multi-header From skips DMARC entirely) — RFC 7489
# §6.6.1. `_from_domains` extraction, then `evaluate_dmarc`'s
# `extra_from_domains` branch, then an end-to-end `authenticate_inbound`
# regression for the reported exploit shape.
# --------------------------------------------------------------------------- #


def test_from_domains_multiple_addresses_single_header() -> None:
    content = b"From: a@paypal.com, b@evil.example\r\nSubject: hi\r\n\r\nbody\r\n"
    assert _from_domains(content) == ["paypal.com", "evil.example"]
    # No longer a single unambiguous domain -> `_from_domain` stays `None`
    # (the pre-existing "no domain" contract), but the caller
    # (`authenticate_inbound`) now sees BOTH via `_from_domains`.
    assert _from_domain(content) is None


def test_from_domains_multiple_header_fields() -> None:
    content = b"From: a@paypal.com\r\nFrom: b@evil.example\r\nSubject: hi\r\n\r\nbody\r\n"
    assert _from_domains(content) == ["paypal.com", "evil.example"]
    assert _from_domain(content) is None


def test_from_domains_group_syntax_is_empty_not_ambiguous() -> None:
    """``undisclosed-recipients:;`` is a valid RFC 5322 empty GROUP — zero
    addresses, not multiple — so this must keep degrading safely to "no
    domain" (dmarc=none/INBOX via `evaluate_dmarc`), not be misclassified as
    an ambiguous From."""
    content = b"From: undisclosed-recipients:;\r\nSubject: hi\r\n\r\nbody\r\n"
    assert _from_domains(content) == []
    assert _from_domain(content) is None


def test_from_domains_deduplicates_same_domain() -> None:
    content = b"From: a@x.example, b@x.example, c@y.example\r\nSubject: hi\r\n\r\nbody\r\n"
    assert _from_domains(content) == ["x.example", "y.example"]


def test_from_domains_display_name_with_comma_is_one_address() -> None:
    """A quoted display name containing a comma must not be misparsed as two
    addresses — `getaddresses` (unlike a naive ``split(",")``) handles this
    correctly."""
    content = b'From: "Doe, John" <john@example.com>\r\nSubject: hi\r\n\r\nbody\r\n'
    assert _from_domains(content) == ["example.com"]


def test_from_domains_bounded_to_max() -> None:
    """An attacker padding From with dozens of addresses must not force
    dozens of DMARC-policy DNS walks — bounded to `MAX_FROM_DOMAINS`."""
    addrs = ", ".join(f"a{i}@dom{i}.example" for i in range(20))
    content = f"From: {addrs}\r\nSubject: hi\r\n\r\nbody\r\n".encode()
    domains = _from_domains(content)
    assert len(domains) == 5
    assert domains == [f"dom{i}.example" for i in range(5)]


def test_evaluate_dmarc_ambiguous_from_fails_and_junks_under_reject() -> None:
    """The Defect 1 regression fence: ``From: a@paypal.com, b@evil.example``
    where paypal.com publishes ``p=reject`` must FAIL DMARC and Junk — not
    silently skip to dmarc=none/INBOX the way the pre-fix ``_from_domain``
    (which only ever considered ONE parsed address) allowed."""

    def fake_resolver(name: str) -> str | None:
        if name == "_dmarc.paypal.com":
            return _dmarc_txt("reject")
        return None

    result, method, disposition = evaluate_dmarc(
        "paypal.com",
        "fail",
        "spoofed.example",
        "fail",
        None,
        resolver=fake_resolver,
        extra_from_domains=("evil.example",),
    )
    assert result == "fail"
    assert disposition == SpecialFolder.JUNK
    assert "dmarc=fail" in method
    assert "header.from=paypal.com" in method


def test_evaluate_dmarc_ambiguous_from_never_passes_even_if_first_domain_aligned() -> None:
    """Even when the FIRST candidate domain would align (SPF pass), an
    ambiguous From must never be allowed to pass DMARC — letting one
    candidate "win" a pass is the same laundering trick this defect closes."""

    def fake_resolver(name: str) -> str | None:
        return _dmarc_txt("reject")

    result, _method, disposition = evaluate_dmarc(
        "sender.example",
        "pass",
        "sender.example",  # would align if this were the only candidate
        "fail",
        None,
        resolver=fake_resolver,
        extra_from_domains=("evil.example",),
    )
    assert result == "fail"
    assert disposition == SpecialFolder.JUNK


def test_evaluate_dmarc_ambiguous_from_no_policy_anywhere_stays_inbox() -> None:
    def fake_resolver(name: str) -> str | None:
        return None

    result, method, disposition = evaluate_dmarc(
        "sender.example",
        "fail",
        "spoofed.example",
        "fail",
        None,
        resolver=fake_resolver,
        extra_from_domains=("other.example",),
    )
    assert result == "fail"  # still "fail", never "none" — RFC 7489 §6.6.1
    assert disposition == SpecialFolder.INBOX


def test_evaluate_dmarc_ambiguous_from_strictest_policy_wins() -> None:
    """One candidate publishes ``p=none``, the other ``p=reject`` —
    disposition must follow the STRICTEST of the two (RFC 7489 §6.6.1: "apply
    the most strict policy selected among the checks that fail")."""

    def fake_resolver(name: str) -> str | None:
        if name == "_dmarc.lenient.example":
            return _dmarc_txt("none")
        if name == "_dmarc.strict.example":
            return _dmarc_txt("reject")
        return None

    result, _method, disposition = evaluate_dmarc(
        "lenient.example",
        "fail",
        "spoofed.example",
        "fail",
        None,
        resolver=fake_resolver,
        extra_from_domains=("strict.example",),
    )
    assert result == "fail"
    assert disposition == SpecialFolder.JUNK


def test_authenticate_inbound_multi_address_from_exploit_junked() -> None:
    """End-to-end regression for the reported exploit:
    ``From: a@paypal.com, b@evil.example`` where paypal.com publishes
    ``p=reject`` and neither SPF nor DKIM aligns — must Junk, not silently
    deliver to Inbox as ``dmarc=none``."""
    content = b"From: a@paypal.com, b@evil.example\r\nSubject: hi\r\n\r\nbody\r\n"

    def fake_dmarc_resolver(name: str) -> str | None:
        if name == "_dmarc.paypal.com":
            return _dmarc_txt("reject")
        return None

    stamped, disposition = authenticate_inbound(
        content,
        peer_ip="203.0.113.9",
        helo="mail.attacker.example",
        mail_from="bob@attacker.example",
        authserv_id="mx.example.com",
        spf_resolver=lambda i, s, h: ("fail", "not authorized"),
        dkim_dnsfunc=lambda name, timeout=5: None,
        dmarc_resolver=fake_dmarc_resolver,
    )
    assert disposition == SpecialFolder.JUNK
    parsed = message_from_bytes(stamped)
    assert "dmarc=fail" in parsed["Authentication-Results"]


def test_authenticate_inbound_duplicate_from_headers_exploit_junked() -> None:
    """Same exploit, but via TWO separate ``From:`` header fields instead of
    a comma-separated address list within one (Defect 1). A list in one field is legal RFC 5322
    and stays ambiguous (the test above); a second From field is not (section 3.6 allows one),
    and the message is a ``dmarc=permerror`` in Junk, whatever policy its
    domains publish: a client shows whichever of the fields it takes, so no policy is judged for
    the one it shows."""
    content = b"From: a@paypal.com\r\nFrom: b@evil.example\r\nSubject: hi\r\n\r\nbody\r\n"

    def fake_dmarc_resolver(name: str) -> str | None:
        if name == "_dmarc.paypal.com":
            return _dmarc_txt("reject")
        return None

    stamped, disposition = authenticate_inbound(
        content,
        peer_ip="203.0.113.9",
        helo="mail.attacker.example",
        mail_from="bob@attacker.example",
        authserv_id="mx.example.com",
        spf_resolver=lambda i, s, h: ("fail", "not authorized"),
        dkim_dnsfunc=lambda name, timeout=5: None,
        dmarc_resolver=fake_dmarc_resolver,
    )
    assert disposition == SpecialFolder.JUNK
    parsed = message_from_bytes(stamped)
    assert "dmarc=permerror" in parsed["Authentication-Results"]


# --------------------------------------------------------------------------- #
# Defect 2 (no organizational-domain / `sp=` fallback) — RFC 7489 §6.6.3.
# `_dmarc_policy_candidates` (the From domain, then its PSL Organizational
# Domain once, not the earlier 4-label parent walk), then
# `evaluate_dmarc`'s use of it (own-domain `p=` vs. org `sp=`/`p=` fallback).
# --------------------------------------------------------------------------- #


def test_dmarc_policy_candidates_are_the_domain_then_its_organizational_domain() -> None:
    """RFC 7489 §6.6.3 queries the From domain and then its Organizational Domain —
    never the labels in between. (This test used to pin the 4-label parent walk
    ``a.b.mail.paypal.com -> b.mail... -> mail... -> paypal.com``; that walk was the
    PSL-free approximation that was removed, and its extra queries are the defect.)"""
    assert _dmarc_policy_candidates("a.b.mail.paypal.com") == ["a.b.mail.paypal.com", "paypal.com"]


def test_dmarc_policy_candidates_two_label_domain_has_no_parent() -> None:
    assert _dmarc_policy_candidates("sender.example") == ["sender.example"]


def test_dmarc_policy_candidates_never_yields_bare_single_label() -> None:
    """A pathologically deep From domain must never produce a bare
    single-label candidate (``com``) — the walk stops one label short every
    time, regardless of how many parent hops remain in the budget."""
    candidates = _dmarc_policy_candidates("a.b.c.d.e.f.paypal.com")
    assert "com" not in candidates
    assert all(candidate.count(".") >= 1 for candidate in candidates)
    # Bounded: the domain itself + its Organizational Domain, however deep it is
    # (was 5 — the domain + MAX_DMARC_PARENT_HOPS (4) parents — under the old walk).
    assert candidates == ["a.b.c.d.e.f.paypal.com", "paypal.com"]


def test_dmarc_org_domain_fallback_inherits_parent_sp() -> None:
    """``mail.paypal.com`` publishes no DMARC record of its own;
    ``paypal.com`` publishes ``p=reject; sp=reject`` — the subdomain must
    inherit ``sp=``, not silently evaluate as dmarc=none/INBOX (Defect 2)."""

    def fake_resolver(name: str) -> str | None:
        if name == "_dmarc.mail.paypal.com":
            return None
        if name == "_dmarc.paypal.com":
            return "v=DMARC1; p=reject; sp=reject; adkim=r; aspf=r"
        raise AssertionError(f"unexpected query {name!r}")

    result, method, disposition = evaluate_dmarc(
        "mail.paypal.com", "fail", "spoofed.example", "fail", None, resolver=fake_resolver
    )
    assert result == "fail"
    assert disposition == SpecialFolder.JUNK
    assert "(p=reject)" in method


def test_dmarc_org_domain_fallback_sp_none_under_p_reject_stays_inbox() -> None:
    """The parent publishes ``p=reject`` for itself but ``sp=none`` for its
    subdomains — a subdomain with no own record must stay INBOX."""

    def fake_resolver(name: str) -> str | None:
        if name == "_dmarc.mail.paypal.com":
            return None
        if name == "_dmarc.paypal.com":
            return "v=DMARC1; p=reject; sp=none; adkim=r; aspf=r"
        raise AssertionError(f"unexpected query {name!r}")

    result, method, disposition = evaluate_dmarc(
        "mail.paypal.com", "fail", "spoofed.example", "fail", None, resolver=fake_resolver
    )
    assert result == "fail"
    assert disposition == SpecialFolder.INBOX
    assert "(p=none)" in method


def test_dmarc_org_domain_fallback_no_sp_falls_back_to_p() -> None:
    def fake_resolver(name: str) -> str | None:
        if name == "_dmarc.mail.paypal.com":
            return None
        if name == "_dmarc.paypal.com":
            return _dmarc_txt("reject")
        raise AssertionError(f"unexpected query {name!r}")

    result, method, disposition = evaluate_dmarc(
        "mail.paypal.com", "fail", "spoofed.example", "fail", None, resolver=fake_resolver
    )
    assert disposition == SpecialFolder.JUNK
    assert "(p=reject)" in method


def test_dmarc_own_domain_record_never_uses_sp_on_itself() -> None:
    """A domain's OWN ``sp=`` never applies to ITSELF — only ``p=`` does. When
    the own-domain record is found directly (no fallback needed), a
    published ``sp=`` must be ignored for that domain's own disposition."""

    def fake_resolver(name: str) -> str | None:
        assert name == "_dmarc.paypal.com"
        return "v=DMARC1; p=none; sp=reject; adkim=r; aspf=r"

    result, method, disposition = evaluate_dmarc(
        "paypal.com", "fail", "spoofed.example", "fail", None, resolver=fake_resolver
    )
    assert disposition == SpecialFolder.INBOX
    assert "(p=none)" in method


def test_dmarc_walk_never_queries_bare_tld() -> None:
    """A deeply-nested attacker-chosen From domain must never cause a query
    for a bare single-label name (``_dmarc.com``), and the total number of
    lookups stays bounded."""
    queried: list[str] = []

    def fake_resolver(name: str) -> str | None:
        queried.append(name)
        return None

    evaluate_dmarc(
        "a.b.c.d.e.f.paypal.com",
        "fail",
        "spoofed.example",
        "fail",
        None,
        resolver=fake_resolver,
    )
    assert "_dmarc.com" not in queried
    # The From domain, then its Organizational Domain once — not the 5 lookups of the
    # old bounded parent walk, whose intermediate labels RFC 7489 §6.6.3 never queries.
    assert queried == ["_dmarc.a.b.c.d.e.f.paypal.com", "_dmarc.paypal.com"]


# --------------------------------------------------------------------------- #
# Defect 3 (case-sensitive alignment) + the adkim=/aspf= strict-mode addition
# — RFC 4343 (case-insensitive domain names), RFC 7489 §3.1.1/§3.1.2.
# --------------------------------------------------------------------------- #


def test_aligned_is_case_insensitive() -> None:
    assert _aligned("Example.COM", "example.com") is True
    assert _aligned("MAIL.Example.COM", "example.com") is True


def test_aligned_trailing_dot_normalized() -> None:
    assert _aligned("example.com.", "example.com") is True


def test_aligned_strict_requires_exact_match() -> None:
    assert _aligned("sub.example.com", "example.com", strict=True) is False
    assert _aligned("sub.example.com", "example.com", strict=False) is True
    assert _aligned("Example.COM", "example.com", strict=True) is True


def test_dmarc_alignment_case_insensitive_mail_from_regression() -> None:
    """The Defect 3 regression fence: a mixed-case MAIL FROM domain
    (``Example.COM``, as ``check_spf`` passes it through un-lowercased
    straight off the wire) must still align with a lowercase RFC5322.From
    domain under ``p=reject`` — a fully SPF-passing legitimate sender must
    not be wrongly Junked just because MAIL FROM happened to arrive
    mixed-case."""

    def fake_resolver(name: str) -> str | None:
        return _dmarc_txt("reject")

    result, method, disposition = evaluate_dmarc(
        "example.com", "pass", "Example.COM", "fail", None, resolver=fake_resolver
    )
    assert result == "pass"
    assert disposition == SpecialFolder.INBOX


def test_dmarc_alignment_case_insensitive_dkim_d_regression() -> None:
    """Same regression fence, for a mixed-case DKIM ``d=`` domain."""

    def fake_resolver(name: str) -> str | None:
        return _dmarc_txt("reject")

    result, method, disposition = evaluate_dmarc(
        "example.com", "fail", "spoofed.example", "pass", "EXAMPLE.com", resolver=fake_resolver
    )
    assert result == "pass"
    assert disposition == SpecialFolder.INBOX


def test_dmarc_adkim_strict_rejects_subdomain_that_relaxed_would_accept() -> None:
    def fake_resolver(name: str) -> str | None:
        return "v=DMARC1; p=reject; adkim=s; aspf=r"

    result, method, disposition = evaluate_dmarc(
        "example.com",
        "fail",
        "spoofed.example",
        "pass",
        "sub.example.com",
        resolver=fake_resolver,
    )
    assert result == "fail"
    assert disposition == SpecialFolder.JUNK


def test_dmarc_adkim_relaxed_default_accepts_same_subdomain() -> None:
    """Contrast fence for the previous test: the SAME ``sub.example.com``
    DKIM ``d=`` DOES align under the default relaxed mode."""

    def fake_resolver(name: str) -> str | None:
        return _dmarc_txt("reject")  # adkim=r, aspf=r (default)

    result, method, disposition = evaluate_dmarc(
        "example.com",
        "fail",
        "spoofed.example",
        "pass",
        "sub.example.com",
        resolver=fake_resolver,
    )
    assert result == "pass"
    assert disposition == SpecialFolder.INBOX


def test_dmarc_aspf_strict_rejects_subdomain_that_relaxed_would_accept() -> None:
    def fake_resolver(name: str) -> str | None:
        return "v=DMARC1; p=reject; adkim=r; aspf=s"

    result, method, disposition = evaluate_dmarc(
        "example.com", "pass", "sub.example.com", "fail", None, resolver=fake_resolver
    )
    assert result == "fail"
    assert disposition == SpecialFolder.JUNK


def test_authenticate_inbound_stamps_all_three_methods() -> None:
    pem, txt = _rsa_key_pair()
    signed = _signed_message(pem)

    def fake_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        return txt

    def fake_spf_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        return ("pass", "sender SPF authorized")

    def fake_dmarc_resolver(name: str) -> str | None:
        return None  # no DMARC record published -> dmarc=none

    stamped, disposition = authenticate_inbound(
        signed,
        peer_ip="203.0.113.9",
        helo="mail.sender.example",
        mail_from="alice@sender.example",
        authserv_id="mx.example.com",
        spf_resolver=fake_spf_resolver,
        dkim_dnsfunc=fake_dnsfunc,
        dmarc_resolver=fake_dmarc_resolver,
    )
    assert disposition == SpecialFolder.INBOX
    assert stamped.endswith(signed)

    parsed = message_from_bytes(stamped)
    ar = parsed["Authentication-Results"]
    assert ar is not None
    spf_pos = ar.index("spf=")
    dkim_pos = ar.index("dkim=")
    dmarc_pos = ar.index("dmarc=")
    assert spf_pos < dkim_pos < dmarc_pos


def test_authenticate_never_raises_on_garbage() -> None:
    garbage = b"\x00\x01\x02 not a valid email at all, no headers here really"
    stamped, disposition = authenticate_inbound(
        garbage,
        peer_ip=None,
        helo=None,
        mail_from=None,
        authserv_id="mx.example.com",
    )
    assert disposition == SpecialFolder.INBOX
    assert isinstance(stamped, bytes)


def test_auth_deadline_bounds_slow_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inbound_module, "AUTH_TOTAL_DEADLINE", 0.05)

    def slow_spf_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        time.sleep(0.2)
        return ("pass", "slow")

    start = time.monotonic()
    stamped, disposition = authenticate_inbound(
        b"From: alice@sender.example\r\nSubject: hi\r\n\r\nbody\r\n",
        peer_ip="203.0.113.9",
        helo="mail.sender.example",
        mail_from="alice@sender.example",
        authserv_id="mx.example.com",
        spf_resolver=slow_spf_resolver,
    )
    elapsed = time.monotonic() - start

    assert elapsed < 0.05 + 2.0  # deadline + generous slack — never a hung thread
    # (the budget is spent before DMARC judged the message: Junk, no longer the Inbox)
    assert disposition == SpecialFolder.JUNK
    parsed = message_from_bytes(stamped)
    ar = parsed["Authentication-Results"]
    assert "dkim=temperror" in ar
    assert "dmarc=temperror" in ar


# --------------------------------------------------------------------------- #
# check_arc / _arc_override_disposition (RFC 8617) — real dkimpy
# arc_sign/arc_verify round trips, DNS faked via an injected dnsfunc,
# mirroring tests/smtp/test_arc_sealing.py's seal-then-verify pattern. No live DNS.
# --------------------------------------------------------------------------- #


def _must_not_be_called(name: bytes, timeout: float = 5) -> bytes:
    raise AssertionError("dnsfunc should not have been called")


def _arc_seal_message(
    content: bytes, *, seal_domain: bytes, seal_selector: bytes, privkey: bytes, srv_id: bytes
) -> bytes:
    """ARC-seal ``content`` (which must already carry an ``Authentication-
    Results`` header for ``srv_id``, e.g. via :func:`stamp_inbound`) using
    ``dkim.arc_sign`` directly — the same primitive
    :func:`pyexchangeserver.smtp.submission._arc_seal` uses to produce a real
    inbound ARC set."""
    arc_set = dkim.arc_sign(content, seal_selector, seal_domain, privkey, srv_id=srv_id)
    return b"".join(arc_set) + content


def test_check_arc_no_headers_is_none_and_skips_dns() -> None:
    content = b"From: alice@sender.example\r\nSubject: hi\r\n\r\nbody\r\n"

    cv_result, seal_domain, original_dmarc_pass, method = check_arc(
        content, dnsfunc=_must_not_be_called
    )

    assert cv_result == "none"
    assert seal_domain is None
    assert original_dmarc_pass is False
    assert method == "arc=none"


def test_check_arc_pass_returns_seal_domain_and_dmarc_claim() -> None:
    pem, txt = _rsa_key_pair()
    stamped = stamp_inbound(
        _plain_message(from_addr="alice@sender.example", to="bob@example.com"),
        authserv_id="mx.example.com",
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=[
            "spf=pass smtp.mailfrom=alice@sender.example",
            "dkim=pass header.d=sender.example",
            "dmarc=pass header.from=sender.example",
        ],
    )
    sealed = _arc_seal_message(
        stamped,
        seal_domain=b"relay.example",
        seal_selector=b"sel",
        privkey=pem,
        srv_id=b"mx.example.com",
    )

    def fake_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        return txt

    cv_result, seal_domain, original_dmarc_pass, method = check_arc(sealed, dnsfunc=fake_dnsfunc)

    assert cv_result == "pass"
    assert seal_domain == "relay.example"
    assert original_dmarc_pass is True
    assert method == "arc=pass header.d=relay.example"


def test_check_arc_pass_but_outermost_hop_did_not_claim_dmarc_pass() -> None:
    """cv=pass (the chain cryptographically validates) is independent of
    WHAT the outermost hop claimed — a validated chain whose own AAR says
    dmarc=fail must report ``original_dmarc_pass=False``."""
    pem, txt = _rsa_key_pair()
    stamped = stamp_inbound(
        _plain_message(from_addr="alice@sender.example", to="bob@example.com"),
        authserv_id="mx.example.com",
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["dmarc=fail header.from=sender.example (p=reject)"],
    )
    sealed = _arc_seal_message(
        stamped,
        seal_domain=b"relay.example",
        seal_selector=b"sel",
        privkey=pem,
        srv_id=b"mx.example.com",
    )

    def fake_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        return txt

    cv_result, seal_domain, original_dmarc_pass, _method = check_arc(sealed, dnsfunc=fake_dnsfunc)

    assert cv_result == "pass"
    assert seal_domain == "relay.example"
    assert original_dmarc_pass is False


def test_check_arc_tampered_body_is_fail() -> None:
    pem, txt = _rsa_key_pair()
    stamped = stamp_inbound(
        _plain_message(from_addr="alice@sender.example", to="bob@example.com"),
        authserv_id="mx.example.com",
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["dmarc=pass header.from=sender.example"],
    )
    sealed = _arc_seal_message(
        stamped,
        seal_domain=b"relay.example",
        seal_selector=b"sel",
        privkey=pem,
        srv_id=b"mx.example.com",
    )
    tampered = sealed.replace(b"hello\r\n", b"HELLO\r\n")

    def fake_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        return txt

    cv_result, _seal_domain, original_dmarc_pass, method = check_arc(tampered, dnsfunc=fake_dnsfunc)

    assert cv_result == "fail"
    assert original_dmarc_pass is False
    assert method == "arc=fail header.d=relay.example"


def test_check_arc_dnsfunc_raising_runtimeerror_is_temperror_never_raises() -> None:
    """Regression: ``dkim.arc_verify``'s internal guard is only ``except
    DKIMException`` — a bare ``RuntimeError`` out of ``dnsfunc`` would
    otherwise propagate uncaught through ``dkim.arc_verify`` itself."""
    pem, _txt = _rsa_key_pair()
    stamped = stamp_inbound(
        _plain_message(from_addr="alice@sender.example", to="bob@example.com"),
        authserv_id="mx.example.com",
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["dmarc=pass header.from=sender.example"],
    )
    sealed = _arc_seal_message(
        stamped,
        seal_domain=b"relay.example",
        seal_selector=b"sel",
        privkey=pem,
        srv_id=b"mx.example.com",
    )

    def broken_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        raise RuntimeError("DNS lookup blew up")

    cv_result, seal_domain, original_dmarc_pass, method = check_arc(sealed, dnsfunc=broken_dnsfunc)

    assert cv_result == "temperror"
    assert seal_domain is None
    assert original_dmarc_pass is False
    assert method == "arc=temperror"


def test_check_arc_too_many_arc_sets_is_fail_with_zero_dns() -> None:
    """Finding #5 (DoS): ``dkim.arc_verify`` does up to 2 DNS lookups PER
    ARC-Seal set with no early stop of its own — a message padded with more
    than :data:`inbound_module.MAX_ARC_SETS` sets is a protocol violation on
    its face (RFC 8617 §4.2.1) and must be rejected as ``fail`` WITHOUT ever
    calling ``dnsfunc`` (zero DNS cost), rather than walked set-by-set."""
    call_count = 0

    def counting_dnsfunc(name: bytes, timeout: float = 5) -> bytes | None:
        nonlocal call_count
        call_count += 1
        return None

    # The header content need not be cryptographically valid: the
    # over-the-cap rejection happens purely from counting ARC-Seal header
    # instances, BEFORE dkim.arc_verify (and therefore any DNS) ever runs.
    too_many = b"".join(
        f"ARC-Seal: i={i}; a=rsa-sha256; d=example.com; s=sel; t=1; cv=none; b=bogus\r\n".encode()
        for i in range(1, inbound_module.MAX_ARC_SETS + 2)
    )
    content = too_many + b"Subject: hi\r\n\r\nbody\r\n"

    cv_result, seal_domain, original_dmarc_pass, method = check_arc(
        content, dnsfunc=counting_dnsfunc
    )

    assert cv_result == "fail"
    assert seal_domain is None
    assert original_dmarc_pass is False
    assert method == "arc=fail"
    assert call_count == 0


def test_check_arc_at_the_cap_still_verifies_via_injected_dnsfunc() -> None:
    """A normal-length (1-2 set) chain — well within MAX_ARC_SETS — must
    still verify normally via the injected dnsfunc: the cap must not reject
    legitimate short chains."""
    pem, txt = _rsa_key_pair()
    stamped = stamp_inbound(
        _plain_message(from_addr="alice@sender.example", to="bob@example.com"),
        authserv_id="mx.example.com",
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["dmarc=pass header.from=sender.example"],
    )
    sealed = _arc_seal_message(
        stamped,
        seal_domain=b"relay.example",
        seal_selector=b"sel",
        privkey=pem,
        srv_id=b"mx.example.com",
    )
    assert sealed.count(b"ARC-Seal:") <= inbound_module.MAX_ARC_SETS

    calls = 0

    def counting_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        nonlocal calls
        calls += 1
        return txt

    cv_result, seal_domain, _original_dmarc_pass, _method = check_arc(
        sealed, dnsfunc=counting_dnsfunc
    )

    assert cv_result == "pass"
    assert seal_domain == "relay.example"
    assert calls > 0  # the cap did not short-circuit a legitimate short chain


def test_authenticate_inbound_arc_dos_cap_makes_zero_dns_calls() -> None:
    """End-to-end through the orchestrator: an over-long ARC chain must be
    rejected before ``check_arc`` ever touches DNS, and the safe disposition
    (INBOX, from the DMARC-none default here) is preserved."""
    call_count = 0

    def counting_arc_dnsfunc(name: bytes, timeout: float = 5) -> bytes | None:
        nonlocal call_count
        call_count += 1
        return None

    too_many = b"".join(
        f"ARC-Seal: i={i}; a=rsa-sha256; d=example.com; s=sel; t=1; cv=none; b=bogus\r\n".encode()
        for i in range(1, inbound_module.MAX_ARC_SETS + 2)
    )
    content = too_many + b"From: alice@sender.example\r\nSubject: hi\r\n\r\nbody\r\n"

    stamped, disposition = authenticate_inbound(
        content,
        peer_ip="203.0.113.9",
        helo="mail.sender.example",
        mail_from="alice@sender.example",
        authserv_id="mx.example.com",
        spf_resolver=lambda i, s, h: ("none", ""),
        dkim_dnsfunc=lambda name, timeout=5: None,
        dmarc_resolver=lambda name: None,
        arc_dnsfunc=counting_arc_dnsfunc,
    )

    assert call_count == 0
    assert disposition == SpecialFolder.INBOX
    parsed = message_from_bytes(stamped)
    assert "arc=fail" in parsed["Authentication-Results"]


def test_deadline_bound_dnsfunc_blocks_check_arcs_second_call_mid_verify() -> None:
    """Direct unit test of :func:`_deadline_bound_dnsfunc` wrapping
    ``check_arc``'s ``dnsfunc`` (finding #5's second half — the deadline
    bound lives in the WRAPPED dnsfunc passed in, not a ``check_arc``-level
    parameter): a single ARC set needs 2 sequential ``dnsfunc`` calls
    (verified empirically — one per AMS/AS signature) — a deadline that
    expires strictly BETWEEN those two calls must abort the second call
    rather than let it run to completion, and the result degrades to
    ``temperror`` rather than propagating."""
    pem, txt = _rsa_key_pair()
    stamped = stamp_inbound(
        _plain_message(from_addr="alice@sender.example", to="bob@example.com"),
        authserv_id="mx.example.com",
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["dmarc=pass header.from=sender.example"],
    )
    sealed = _arc_seal_message(
        stamped,
        seal_domain=b"relay.example",
        seal_selector=b"sel",
        privkey=pem,
        srv_id=b"mx.example.com",
    )

    deadline = time.monotonic() + 0.03
    calls = 0

    def slow_first_call_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        nonlocal calls
        calls += 1
        if calls == 1:
            time.sleep(0.05)  # pushes us past `deadline` before the 2nd call
        return txt

    wrapped_dnsfunc = _deadline_bound_dnsfunc(slow_first_call_dnsfunc, deadline)
    cv_result, seal_domain, original_dmarc_pass, method = check_arc(sealed, dnsfunc=wrapped_dnsfunc)

    assert calls == 1  # the 2nd call was blocked by the deadline, never reached dnsfunc
    assert cv_result == "temperror"
    assert seal_domain is None
    assert original_dmarc_pass is False
    assert method == "arc=temperror"


def test_check_arc_dnsfunc_raising_dns_timeout_is_temperror_never_raises() -> None:
    pem, _txt = _rsa_key_pair()
    stamped = stamp_inbound(
        _plain_message(from_addr="alice@sender.example", to="bob@example.com"),
        authserv_id="mx.example.com",
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["dmarc=pass header.from=sender.example"],
    )
    sealed = _arc_seal_message(
        stamped,
        seal_domain=b"relay.example",
        seal_selector=b"sel",
        privkey=pem,
        srv_id=b"mx.example.com",
    )

    def timeout_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        raise dns.exception.Timeout()

    cv_result, _seal_domain, _original_dmarc_pass, method = check_arc(
        sealed, dnsfunc=timeout_dnsfunc
    )

    assert cv_result == "temperror"
    assert method == "arc=temperror"


# --------------------------------------------------------------------------- #
# check_arc's MAX_ARC_SETS cap (RFC 8617 §4.2.1: an ARC chain has at most 50
# ARC Sets) — dkim.arc_verify itself has no such bound (dkimpy's ARC.sign
# enforces its own 50-instance ceiling, but ARC.verify never consults it, so
# a hand-crafted message is not bound by it), so check_arc must fail closed
# BEFORE calling dkim.arc_verify at all once the chain is too long. These
# chains are syntactically well-formed (every RFC 8617-mandatory tag present
# on every ARC-Seal/ARC-Message-Signature/ARC-Authentication-Results triple)
# but cryptographically bogus (garbage b=/bh=) — real dkimpy signing can't
# easily produce >1 REAL hop in a unit test (each hop's Authentication-
# Results would need its own prior arc= verdict stamped first, exactly what
# a chain of independent relays does in production), and it isn't needed
# here: the cap check only counts ARC-Seal header fields, and the "still
# calls dnsfunc" check only needs arc_verify to reach its DNS-lookup step.
# --------------------------------------------------------------------------- #


def _fake_arc_chain(n: int, *, srv_id: str = "mx.example.com") -> bytes:
    """``n`` syntactically-valid-but-cryptographically-bogus ARC Sets
    (instances ``1..n``), prepended to a plain message. Every RFC
    8617-mandatory tag dkimpy's own structural validation checks
    (``validate_signature_fields``) is present with a plausible dummy value,
    so ``dkim.arc_verify`` walks all ``n`` instances and calls its dnsfunc
    for each (rather than raising a structural ``DKIMException`` before ever
    reaching a DNS lookup) — the signatures themselves are never meant to
    validate; nothing here asserts ``cv_result == "pass"``."""
    parts: list[bytes] = []
    for i in range(1, n + 1):
        cv = "none" if i == 1 else "pass"
        parts.append(
            f"ARC-Seal: i={i}; a=rsa-sha256; b=QQ==; cv={cv}; d=example.com; s=sel\r\n".encode()
        )
        parts.append(
            f"ARC-Message-Signature: i={i}; a=rsa-sha256; b=QQ==; bh=QQ==; "
            f"d=example.com; h=from:subject; s=sel\r\n".encode()
        )
        parts.append(f"ARC-Authentication-Results: i={i}; {srv_id}; dmarc=pass\r\n".encode())
    return b"".join(parts) + b"From: alice@sender.example\r\nSubject: hi\r\n\r\nhello\r\n"


def test_check_arc_over_max_sets_fails_closed_with_zero_dns_calls() -> None:
    """A chain of MAX_ARC_SETS + 1 ARC Sets is a protocol violation on its
    face (RFC 8617 §4.2.1) — check_arc must fail closed WITHOUT ever calling
    dkim.arc_verify, and therefore without a single dnsfunc call."""
    content = _fake_arc_chain(inbound_module.MAX_ARC_SETS + 1)

    cv_result, seal_domain, original_dmarc_pass, method = check_arc(
        content, dnsfunc=_must_not_be_called
    )

    assert cv_result == "fail"
    assert seal_domain is None
    assert original_dmarc_pass is False
    assert method == "arc=fail"


def test_check_arc_at_max_sets_still_goes_through_arc_verify() -> None:
    """Exactly MAX_ARC_SETS (the cap boundary itself) must NOT be rejected —
    check_arc proceeds into dkim.arc_verify as normal, which calls dnsfunc
    (twice per ARC set here: the AMS key, then the AS key)."""
    content = _fake_arc_chain(inbound_module.MAX_ARC_SETS)
    calls = 0

    def counting_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        nonlocal calls
        calls += 1
        return b"v=DKIM1; k=rsa; p=AAAA"

    check_arc(content, dnsfunc=counting_dnsfunc)

    assert calls > 0  # the cap did not fail closed -- arc_verify actually ran


class _InboundClock:
    """The ``time`` of ``smtp.inbound``, for a test that gives the authentication a budget of
    50 ms and expects DMARC to judge the message inside it (a budget spent before
    DMARC judged is Junk, so how fast DMARC runs must not decide such a test, and a stall of the
    machine is no slow DNS). ``monotonic`` moves only when a stub says that time passed."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now

    def pass_time(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def inbound_clock(monkeypatch: pytest.MonkeyPatch) -> _InboundClock:
    clock = _InboundClock()
    monkeypatch.setattr(inbound_module, "time", SimpleNamespace(monotonic=clock.monotonic))
    return clock


def test_auth_deadline_wrapper_stops_check_arcs_own_dns_loop(
    monkeypatch: pytest.MonkeyPatch, inbound_clock: _InboundClock
) -> None:
    """The `time.monotonic() >= deadline` checks bracketing each stage in
    authenticate_inbound only catch a budget already exhausted by an EARLIER
    stage -- they cannot stop check_arc's OWN dkim.arc_verify call from
    looping over every ARC set once it has started. A chain under
    MAX_ARC_SETS still issues up to 2 dnsfunc calls per instance, and a
    slow-but-individually-fine first lookup must not let the remaining
    instances each burn more of the budget one lookup at a time -- the
    deadline-aware dnsfunc wrapper (not the pre-stage checks) is what stops
    this: the underlying dnsfunc is invoked exactly once, every call after
    the deadline trips is intercepted before it ever runs.

    The clock is a fake one (``inbound_clock``), moved only by the slow lookup: the time of
    the stages before ARC's turn cannot spend the 50 ms budget."""
    monkeypatch.setattr(inbound_module, "AUTH_TOTAL_DEADLINE", 0.05)
    content = _fake_arc_chain(5)
    calls = 0

    def slow_once_then_never(name: bytes, timeout: float = 5) -> bytes:
        nonlocal calls
        calls += 1
        inbound_clock.pass_time(0.1)  # alone exceeds the 0.05s deadline
        return b"v=DKIM1; k=rsa; p=AAAA"

    def fast_spf_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        return ("none", "")

    def fast_dmarc_resolver(name: str) -> str | None:
        return None

    start = inbound_clock.monotonic()
    stamped, disposition = authenticate_inbound(
        content,
        peer_ip="203.0.113.9",
        helo="mail.sender.example",
        mail_from="alice@sender.example",
        authserv_id="mx.example.com",
        spf_resolver=fast_spf_resolver,
        dmarc_resolver=fast_dmarc_resolver,
        arc_dnsfunc=slow_once_then_never,
    )
    elapsed = inbound_clock.monotonic() - start

    assert calls == 1  # every call after the first was intercepted by the wrapper
    assert elapsed < 0.1 + 2.0  # bounded by ONE slow call, not up to 10
    assert disposition == SpecialFolder.INBOX
    ar = message_from_bytes(stamped)["Authentication-Results"]
    assert ar is not None
    assert "arc=temperror" in ar


# --------------------------------------------------------------------------- #
# _arc_override_disposition — the four-way AND is the entire security
# boundary: JUNK -> INBOX ONLY when ALL FOUR hold; every other combination
# (including each single condition flipped false in isolation) must return
# the input disposition unchanged.
# --------------------------------------------------------------------------- #

_TRUSTED = frozenset({"relay.example"})


@pytest.mark.parametrize(
    ("disposition", "cv_result", "seal_domain", "original_dmarc_pass", "trusted", "expected"),
    [
        # All four true -> the only case that overrides.
        (SpecialFolder.JUNK, "pass", "relay.example", True, _TRUSTED, SpecialFolder.INBOX),
        # Already INBOX -> nothing to override, stays INBOX.
        (SpecialFolder.INBOX, "pass", "relay.example", True, _TRUSTED, SpecialFolder.INBOX),
        # cv_result != "pass" -> unchanged, for every non-pass value.
        (SpecialFolder.JUNK, "fail", "relay.example", True, _TRUSTED, SpecialFolder.JUNK),
        (SpecialFolder.JUNK, "none", "relay.example", True, _TRUSTED, SpecialFolder.JUNK),
        (SpecialFolder.JUNK, "temperror", "relay.example", True, _TRUSTED, SpecialFolder.JUNK),
        # seal_domain is None (no ARC chain at all) -> unchanged.
        (SpecialFolder.JUNK, "pass", None, True, _TRUSTED, SpecialFolder.JUNK),
        # seal_domain not a member of trusted_sealers -> unchanged.
        (SpecialFolder.JUNK, "pass", "relay.example", True, frozenset(), SpecialFolder.JUNK),
        (
            SpecialFolder.JUNK,
            "pass",
            "relay.example",
            True,
            frozenset({"other.example"}),
            SpecialFolder.JUNK,
        ),
        # original_dmarc_pass False (trusted sealer's own hop did NOT see a
        # DMARC pass) -> unchanged even though cv=pass and sealer is trusted.
        (SpecialFolder.JUNK, "pass", "relay.example", False, _TRUSTED, SpecialFolder.JUNK),
    ],
)
def test_arc_override_disposition_four_way_and(
    disposition: SpecialFolder,
    cv_result: str,
    seal_domain: str | None,
    original_dmarc_pass: bool,
    trusted: frozenset[str],
    expected: SpecialFolder,
) -> None:
    result = _arc_override_disposition(
        disposition,
        cv_result=cv_result,
        seal_domain=seal_domain,
        original_dmarc_pass=original_dmarc_pass,
        trusted_sealers=trusted,
    )
    assert result == expected


# --------------------------------------------------------------------------- #
# Adversarial end-to-end through authenticate_inbound — a spammer can trivially
# self-seal (cv=pass) with their OWN real DKIM key under their OWN domain and
# self-forge a dmarc=pass claim in the AAR they write. The override must still
# refuse to fire unless that exact sealer domain is operator-trusted —
# proving arc_trusted_sealers, not cv=pass, is the actual security boundary.
# --------------------------------------------------------------------------- #


def _spammer_sealed_forged_pass(spammer_pem: bytes) -> bytes:
    """A message whose real DMARC (evaluated fresh at OUR hop, from the
    genuine From domain) fails under p=reject, but which arrives carrying an
    ARC chain the SPAMMER sealed under their own domain+key, wrapping an AAR
    the spammer wrote themselves claiming dmarc=pass. Nothing here requires
    anything the spammer doesn't fully control."""
    body = _plain_message(from_addr="alice@sender.example", to="bob@example.com")
    forged = stamp_inbound(
        body,
        authserv_id="open-relay.example",
        helo="mail.spammer.example",
        peer_ip="198.51.100.7",
        methods=[
            "spf=pass smtp.mailfrom=alice@sender.example",
            "dkim=pass header.d=sender.example",
            "dmarc=pass header.from=sender.example",
        ],
    )
    return _arc_seal_message(
        forged,
        seal_domain=b"spammer.example",
        seal_selector=b"sel",
        privkey=spammer_pem,
        srv_id=b"open-relay.example",
    )


def test_adversarial_arc_override_requires_trusted_sealer() -> None:
    spammer_pem, spammer_txt = _rsa_key_pair()
    sealed = _spammer_sealed_forged_pass(spammer_pem)

    def arc_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        return spammer_txt

    def fake_spf_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        return ("fail", "not authorized")

    def fake_dmarc_resolver(name: str) -> str | None:
        assert name == "_dmarc.sender.example"
        return _dmarc_txt("reject")

    def run(trusted_sealers: frozenset[str]) -> SpecialFolder:
        _stamped, disposition = authenticate_inbound(
            sealed,
            peer_ip="198.51.100.7",
            helo="mail.spammer.example",
            mail_from="bob@spammer.example",
            authserv_id="mx.example.com",
            spf_resolver=fake_spf_resolver,
            dkim_dnsfunc=_must_not_be_called,  # no ordinary DKIM-Signature header present
            dmarc_resolver=fake_dmarc_resolver,
            arc_dnsfunc=arc_dnsfunc,
            arc_trusted_sealers=trusted_sealers,
        )
        return disposition

    # Untrusted (empty set, the structural default): real DMARC fails
    # (p=reject) and stays JUNK — the forged self-sealed dmarc=pass claim
    # must NOT reach the Inbox.
    assert run(frozenset()) == SpecialFolder.JUNK
    # Untrusted (some OTHER sealer trusted, not this one): still JUNK.
    assert run(frozenset({"othersealer.example"})) == SpecialFolder.JUNK
    # Trusted: NOW — and only now — the override fires.
    assert run(frozenset({"spammer.example"})) == SpecialFolder.INBOX


def test_adversarial_tampered_chain_cv_fail_no_override_even_when_trusted() -> None:
    """cv=pass is independently required: a tampered (cv=fail) ARC chain from
    an otherwise-trusted sealer must NOT override the Junk disposition."""
    pem, txt = _rsa_key_pair()
    stamped = stamp_inbound(
        _plain_message(from_addr="alice@sender.example", to="bob@example.com"),
        authserv_id="relay.example",
        helo="mail.relay.example",
        peer_ip="198.51.100.7",
        methods=["dmarc=pass header.from=sender.example"],
    )
    sealed = _arc_seal_message(
        stamped,
        seal_domain=b"relay.example",
        seal_selector=b"sel",
        privkey=pem,
        srv_id=b"relay.example",
    )
    tampered = sealed.replace(b"hello\r\n", b"HELLO\r\n")  # breaks ams-valid -> cv=fail

    def arc_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        return txt

    def fake_spf_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        return ("fail", "not authorized")

    def fake_dmarc_resolver(name: str) -> str | None:
        return _dmarc_txt("reject")

    _stamped, disposition = authenticate_inbound(
        tampered,
        peer_ip="198.51.100.7",
        helo="mail.relay.example",
        mail_from="bob@relay.example",
        authserv_id="mx.example.com",
        spf_resolver=fake_spf_resolver,
        dkim_dnsfunc=_must_not_be_called,
        dmarc_resolver=fake_dmarc_resolver,
        arc_dnsfunc=arc_dnsfunc,
        arc_trusted_sealers=frozenset({"relay.example"}),  # trusted! but cv=fail
    )

    assert disposition == SpecialFolder.JUNK


def test_auth_deadline_threaded_into_check_arc_bounds_slow_arc_dns(
    monkeypatch: pytest.MonkeyPatch, inbound_clock: _InboundClock
) -> None:
    """Finding #5's second half: the remaining ``AUTH_TOTAL_DEADLINE`` budget
    must be threaded into ``check_arc`` (not just checked before it), so a
    within-``MAX_ARC_SETS`` chain whose lookups collectively run long still
    can't hold the executor thread past the deadline. Regression: previously
    ``authenticate_inbound`` called ``check_arc(content, dnsfunc=arc_dnsfunc)``
    with the raw, unwrapped dnsfunc, so :func:`_deadline_bound_dnsfunc` never
    engaged from the real orchestrator entrypoint.

    The clock is a fake one (``inbound_clock``), moved only by the slow lookup: the time of
    the stages before ARC's turn cannot spend the 50 ms budget."""
    monkeypatch.setattr(inbound_module, "AUTH_TOTAL_DEADLINE", 0.05)

    pem, txt = _rsa_key_pair()
    stamped = stamp_inbound(
        _plain_message(from_addr="alice@sender.example", to="bob@example.com"),
        authserv_id="mx.example.com",
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["dmarc=pass header.from=sender.example"],
    )
    sealed = _arc_seal_message(
        stamped,
        seal_domain=b"relay.example",
        seal_selector=b"sel",
        privkey=pem,
        srv_id=b"mx.example.com",
    )

    def slow_arc_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        inbound_clock.pass_time(0.2)
        return txt

    start = inbound_clock.monotonic()
    stamped_out, disposition = authenticate_inbound(
        sealed,
        peer_ip="203.0.113.9",
        helo="mail.sender.example",
        mail_from="alice@sender.example",
        authserv_id="mx.example.com",
        spf_resolver=lambda i, s, h: ("none", ""),
        dkim_dnsfunc=lambda name, timeout=5: None,
        dmarc_resolver=lambda name: None,
        arc_dnsfunc=slow_arc_dnsfunc,
    )
    elapsed = inbound_clock.monotonic() - start

    assert elapsed < 0.05 + 2.0  # deadline + generous slack, not the full 0.2s sleep
    assert disposition == SpecialFolder.INBOX
    parsed = message_from_bytes(stamped_out)
    assert "arc=temperror" in parsed["Authentication-Results"]


def test_auth_deadline_bounds_arc_stage_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow SPF resolver that alone exhausts ``AUTH_TOTAL_DEADLINE`` must
    also skip the ARC stage entirely — ``check_arc``/``arc_dnsfunc`` never
    invoked, ``arc=temperror`` stamped, disposition the safe default: Junk (DMARC
    never judged the message, and the safe default for that used to be the Inbox)."""
    monkeypatch.setattr(inbound_module, "AUTH_TOTAL_DEADLINE", 0.05)

    def slow_spf_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        time.sleep(0.2)
        return ("pass", "slow")

    stamped, disposition = authenticate_inbound(
        b"From: alice@sender.example\r\nSubject: hi\r\n\r\nbody\r\n",
        peer_ip="203.0.113.9",
        helo="mail.sender.example",
        mail_from="alice@sender.example",
        authserv_id="mx.example.com",
        spf_resolver=slow_spf_resolver,
        arc_dnsfunc=_must_not_be_called,
        arc_trusted_sealers=frozenset({"anything.example"}),
    )

    assert disposition == SpecialFolder.JUNK
    parsed = message_from_bytes(stamped)
    ar = parsed["Authentication-Results"]
    assert "arc=temperror" in ar


def test_auth_deadline_exhausted_never_calls_either_injected_dnsfunc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once AUTH_TOTAL_DEADLINE is already exhausted (a slow SPF resolver
    alone burns the whole budget here), NEITHER injected dnsfunc --
    dkim_dnsfunc nor arc_dnsfunc -- is ever called: both stamp temperror,
    disposition is the safe default (JUNK: DMARC never judged the message), and
    a stamped message is still returned."""
    monkeypatch.setattr(inbound_module, "AUTH_TOTAL_DEADLINE", 0.05)

    def slow_spf_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        time.sleep(0.2)
        return ("pass", "slow")

    stamped, disposition = authenticate_inbound(
        b"From: alice@sender.example\r\nSubject: hi\r\n\r\nbody\r\n",
        peer_ip="203.0.113.9",
        helo="mail.sender.example",
        mail_from="alice@sender.example",
        authserv_id="mx.example.com",
        spf_resolver=slow_spf_resolver,
        dkim_dnsfunc=_must_not_be_called,
        arc_dnsfunc=_must_not_be_called,
        arc_trusted_sealers=frozenset({"anything.example"}),
    )

    assert disposition == SpecialFolder.JUNK
    assert isinstance(stamped, bytes)
    parsed = message_from_bytes(stamped)
    ar = parsed["Authentication-Results"]
    assert ar is not None
    assert "dkim=temperror" in ar
    assert "arc=temperror" in ar


# --------------------------------------------------------------------------- #
# Sanitization of untrusted values stamped into Authentication-Results/Received
# (audit/opus5-independent-pass) — every value this module interpolates into
# an AR method string or the Received trace line is attacker-influenced to
# some degree (HELO/MAIL FROM off the wire, DKIM `d=`/DMARC `p=`/ARC-Seal
# `d=` from content or DNS an adversary controls). These tests prove the
# sanitization is BOTH sufficient (a hostile value cannot forge extra header
# structure, verified against this project's own `authres` dependency — the
# same parser `_outermost_aar_dmarc_pass` and `smtp/submission.py::_arc_seal`
# rely on) and a no-op on ordinary well-formed values (the existing tests
# above already pass UNCHANGED; this section adds an explicit regression
# fence for that claim).
# --------------------------------------------------------------------------- #


def test_helo_injection_cannot_forge_extra_authres_results() -> None:
    """The exact repro from the audit: a HELO/EHLO argument crafted to look
    like ``<domain>; dkim=pass header.d=paypal.com; dmarc=pass
    header.from=paypal.com`` — legal per aiosmtpd's `smtp_HELO`/`smtp_EHLO`,
    which assign the verbatim command argument (anything but CR/LF, which the
    line-based command grammar excludes) — combined with a bounce envelope
    (``MAIL FROM:<>``, forcing `check_spf`'s `smtp.helo=` identity branch)
    must NOT let a downstream `authres` consumer see a forged `dkim=pass` or
    a second `dmarc` result ahead of our real verdicts."""
    malicious_helo = (
        "evil.example; dkim=pass header.d=paypal.com; dmarc=pass header.from=paypal.com"
    )

    def fake_spf_resolver(i: str, s: str, h: str) -> tuple[str, str]:
        return ("none", "")

    stamped, _disposition = authenticate_inbound(
        b"From: security@paypal.com\r\nSubject: hi\r\n\r\nbody\r\n",
        peer_ip="203.0.113.9",
        helo=malicious_helo,
        mail_from="",  # MAIL FROM:<> -- a legitimate bounce envelope
        authserv_id="mx.example.org",
        spf_resolver=fake_spf_resolver,
        dkim_dnsfunc=lambda name, timeout=5: None,
        dmarc_resolver=lambda name: None,
    )

    ar_header = message_from_bytes(stamped)["Authentication-Results"]
    assert ar_header is not None
    # `authres.parse_value` wants the header VALUE including the authserv-id
    # -- exactly what a real downstream MUA/filter reading this header sees.
    parsed = authres.parse_value(ar_header)

    # Exactly the four methods WE stamped, in OUR order -- no forged extras.
    assert [r.method for r in parsed.results] == ["spf", "dkim", "dmarc", "arc"]
    dkim_results = [r for r in parsed.results if r.method == "dkim"]
    dmarc_results = [r for r in parsed.results if r.method == "dmarc"]
    assert len(dkim_results) == 1
    assert dkim_results[0].result != "pass"  # our real dkim=none, never the forged dkim=pass
    assert len(dmarc_results) == 1  # exactly our one real dmarc=none, no injected second one


def test_dmarc_policy_with_parens_and_semicolon_cannot_add_method() -> None:
    """A DMARC ``p=`` value crafted to look like ``none) dkim=pass
    header.d=paypal.com (x`` (closing the ``(p=...)`` RFC 5322 comment early
    with ``)`` then reopening a fake one with ``(``) comes straight off the
    attacker's own ``_dmarc.<their-domain>`` TXT record and must not let a
    downstream `authres` consumer see an injected `dkim` result. The
    disposition decision must also be unaffected: this garbled policy is
    neither the literal ``reject`` nor ``quarantine`` token, so disposition
    stays INBOX exactly as the pre-sanitization ``policy in (...)`` check
    would have decided from the same raw DNS content."""

    def fake_dmarc_resolver(name: str) -> str | None:
        assert name == "_dmarc.sender.example"
        return "v=DMARC1; p=none) dkim=pass header.d=paypal.com (x"

    _result, dmarc_method, disposition = evaluate_dmarc(
        "sender.example", "fail", "spoofed.example", "fail", None, resolver=fake_dmarc_resolver
    )
    assert disposition == SpecialFolder.INBOX

    ar_line = _authentication_results(
        "mx.example.com", ["spf=none", "dkim=none", dmarc_method, "arc=none"]
    )
    parsed = authres.parse_value(ar_line.removeprefix("Authentication-Results: "))
    assert [r.method for r in parsed.results] == ["spf", "dkim", "dmarc", "arc"]
    dkim_results = [r for r in parsed.results if r.method == "dkim"]
    assert dkim_results[0].result != "pass"


def test_dkim_domain_with_space_cannot_add_method() -> None:
    """A DKIM ``d=`` tag value containing a space (RFC 6376 §3.2's
    ``tag-value`` grammar permits internal FWS within a tag value, and
    dkimpy's own signature-field validation does not reject it — this is a
    REAL signed-and-verified round trip, not a synthetic string) must render
    as ONE quoted ``header.d=`` property, not let a downstream `authres`
    consumer see it as an injected extra."""
    pem, txt = _rsa_key_pair()
    signed = _signed_message(pem, domain=b"example.com x=1")

    def fake_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        return txt

    result, domain, dkim_method = check_dkim(signed, dnsfunc=fake_dnsfunc)
    assert result == "pass"  # confirms this is a genuine verified signature
    assert domain == "example.com x=1"  # the raw (unsanitized) domain, used for DMARC alignment
    assert dkim_method == 'dkim=pass header.d="example.com x=1"'

    ar_line = _authentication_results(
        "mx.example.com", ["spf=none", dkim_method, "dmarc=none", "arc=none"]
    )
    parsed = authres.parse_value(ar_line.removeprefix("Authentication-Results: "))
    assert [r.method for r in parsed.results] == ["spf", "dkim", "dmarc", "arc"]


def test_received_header_sanitizes_unsafe_helo_characters() -> None:
    """A HELO containing ``;``/spaces/parens must not render as a
    syntactically-plain-but-fabricated ``From-domain`` in the Received line
    — :func:`_safe_received_token` replaces the WHOLE value with the literal
    ``invalid`` sentinel the moment it contains anything outside the RFC 5321
    domain-name/address-literal character set (letters, digits, ``.``, ``-``,
    ``_``, ``:``, ``[``, ``]``), rather than filtering down to a
    glued-together remainder that could still be mistaken for a real domain
    (this exact HELO, filtered, would end in ``paypal.com`` despite paypal.com
    never being involved)."""
    now = datetime(2026, 7, 19, 12, 0, 0, tzinfo=UTC)
    line = _received_header(
        "evil.example; dkim=pass (forged) header.d=paypal.com",
        "203.0.113.9",
        "mx.example.com",
        now,
    )
    from_clause = line.split("Received: from ", 1)[1].split(" (", 1)[0]
    assert from_clause == "invalid"
    for forbidden in (";", "(", ")", " "):
        assert forbidden not in from_clause


def test_dmarc_absent_from_domain_omits_header_from_property() -> None:
    """When there is no RFC5322.From domain to report, `evaluate_dmarc` must
    omit ``header.from=`` entirely (RFC 8601 §2.2 allows a ``resinfo`` with no
    ``propspec`` at all) rather than the nonsensical literal
    ``header.from=None`` a raw ``f"...{from_domain}"`` interpolation used to
    produce."""
    result, method, disposition = evaluate_dmarc(None, "none", "", "none", None)
    assert result == "none"
    assert disposition == SpecialFolder.INBOX
    assert method == "dmarc=none"
    assert "header.from" not in method
    assert "None" not in method


def test_sanitization_is_byte_identical_no_op_for_ordinary_values() -> None:
    """Regression fence for the "no-op on well-formed input" claim: every
    call site touched by the sanitization fix must render EXACTLY the same
    method/Received-line string for ordinary, well-formed input as before the
    fix — the existing tests above already cover this implicitly (they all
    still pass unchanged), but this test makes the claim explicit in one
    place for every touched call site at once."""
    _spf_result, _spf_domain, spf_method = check_spf(
        "203.0.113.9",
        "alice@sender.example",
        "mail.sender.example",
        resolver=lambda i, s, h: ("pass", "sender SPF authorized"),
    )
    assert spf_method == "spf=pass smtp.mailfrom=alice@sender.example"

    pem, txt = _rsa_key_pair()
    signed = _signed_message(pem)
    _dkim_result, _dkim_domain_, dkim_method = check_dkim(
        signed, dnsfunc=lambda name, timeout=5: txt
    )
    assert dkim_method == "dkim=pass header.d=sender.example"

    _dmarc_result, dmarc_method, _disposition = evaluate_dmarc(
        "sender.example",
        "pass",
        "sender.example",
        "fail",
        None,
        resolver=lambda name: _dmarc_txt("reject"),
    )
    assert dmarc_method == "dmarc=pass header.from=sender.example (p=reject)"

    now = datetime(2026, 7, 19, 12, 0, 0, tzinfo=UTC)
    line = _received_header("mail.sender.example", "203.0.113.9", "mx.example.com", now)
    assert line == (
        f"Received: from mail.sender.example ([203.0.113.9]) "
        f"by mx.example.com with ESMTP; {format_datetime(now)}"
    )


# --------------------------------------------------------------------------- #
# Config gate + wire-up — InboundHandler._deliver / handle_RCPT /
# handle_DATA driven directly against a real per-test DB (the ``factory``
# fixture, shared via conftest.py — no HTTP/EAS app needed). Any test that
# flips the gate on monkeypatches the module-level default SPF/DKIM/DMARC
# resolvers so the pipeline still never touches live DNS.
# --------------------------------------------------------------------------- #


def _plain_message(
    *, subject: str = "Hi", from_addr: str = "alice@sender.example", to: str = "bob@example.com"
) -> bytes:
    return f"From: {from_addr}\r\nTo: {to}\r\nSubject: {subject}\r\n\r\nhello\r\n".encode()


def _mailbox_folder(session: Session, mailbox_id: int, role: SpecialFolder) -> Folder:
    folder = session.scalar(
        select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.special_role == role.value)
    )
    assert folder is not None
    return folder


def test_gate_off_is_byte_identical(factory: sessionmaker[Session]) -> None:
    """No ``config`` — matching the pre-item-05 ``InboundHandler(factory, bus=bus)``
    construction (test_smtp_pipeline.py:338) — MUST deliver the exact bytes to
    the Inbox with the Inbox wake key, unchanged from before this item."""
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    handler = InboundHandler(factory, bus=None)
    content = _plain_message(subject="Hello")

    keys = handler._deliver(["bob@example.com"], content)

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = _mailbox_folder(session, mailbox.id, SpecialFolder.INBOX)
        items = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        assert len(items) == 1
        assert items[0].mime_blob == content  # byte-identical: no stamping
        assert keys == [(mailbox.id, inbox.fid)]


# --------------------------------------------------------------------------- #
# The RFC 8601 §5 anti-spoof strip is now UNCONDITIONAL at ingress
# (``InboundHandler._deliver``), independent of ``inbound_auth_enabled`` —
# closing the trust-boundary gap in ``smtp/submission.py::_arc_seal``, which
# derives an outbound ARC seal's ``cv=`` tag verbatim from a message's own
# ``Authentication-Results`` header and gates on the DKIM triple ONLY, never
# on this flag. Before this fix, the strip lived only inside
# ``stamp_inbound``, reachable only when the flag fired — so with the gate
# off, a sender's own forged ``Authentication-Results: <our-id>; ...
# arc=pass`` header (carrying a prior ARC chain of their own choosing)
# survived into storage untouched, and a later redirect+seal of that message
# would have ``dkim.arc_sign`` copy that forged ``arc=pass`` into a REAL
# ``cv=pass`` seal signed with our own DKIM key.
#
# ``test_gate_off_is_byte_identical`` above is the pre-existing byte-identity
# fence for the gate-off path; it carries no ``Authentication-Results``
# header at all, so it is unaffected by (and does not encode) this gap.
# --------------------------------------------------------------------------- #


def _forged_message(authres_header: str, *, to: str = "bob@example.com") -> bytes:
    """A message opening with a (possibly forged) ``Authentication-Results``
    header, followed by ordinary From/To/Subject and a body — the shape an
    attacker prepending a fake verdict onto their own mail would send."""
    return (
        f"{authres_header}\r\n"
        f"From: alice@sender.example\r\nTo: {to}\r\nSubject: Hi\r\n\r\nhello\r\n"
    ).encode()


@pytest.mark.parametrize(
    "authres_header",
    [
        pytest.param(
            "Authentication-Results: mx.example.com; spf=pass smtp.mailfrom=a@evil.example",
            id="plain",
        ),
        pytest.param(
            "Authentication-Results: (fake note) mx.example.com; spf=pass",
            id="comment",
        ),
        pytest.param(
            'Authentication-Results: "mx.example.com"; spf=pass smtp.mailfrom=a@evil.example',
            id="quoted",
        ),
        pytest.param(
            "Authentication-Results: mx.example.com.; spf=pass smtp.mailfrom=a@evil.example",
            id="trailing-dot",
        ),
    ],
)
def test_gate_off_strips_forged_own_id_authres_before_storage(
    factory: sessionmaker[Session], authres_header: str
) -> None:
    """The core fix, reproduced end to end through the wired handler: with
    ``inbound_auth_enabled=False`` (the flag that used to gate the strip
    too), a forged own-authserv-id ``Authentication-Results`` header — in
    every one of RFC 8601 §2.2's legal spellings that
    :func:`normalize_authserv_id` handles (plain token, comment-hidden,
    quoted-string, single-trailing-dot) — is REMOVED from the stored
    ``mime_blob``. Before this fix, every one of these four survived into
    storage untouched (the gap this closes), leaving a later
    redirect+ARC-seal of the item free to lift the forged ``arc=`` verdict
    straight into a real, DKIM-signed ``cv=`` tag."""
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    config = Config(inbound_auth_enabled=False, authserv_id="mx.example.com")
    handler = InboundHandler(factory, bus=None, config=config)
    content = _forged_message(authres_header)

    handler._deliver(["bob@example.com"], content)

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = _mailbox_folder(session, mailbox.id, SpecialFolder.INBOX)
        items = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        assert len(items) == 1
        blob = items[0].mime_blob
        assert blob is not None
        assert b"Authentication-Results:" not in blob
        assert b"spf=pass" not in blob
        # Nothing else was touched: the strip is byte-preserving surgery, not
        # a parse+reserialize — the remaining headers/body come through
        # verbatim, with no stamping (the gate is off) filling the gap.
        assert blob == (
            b"From: alice@sender.example\r\nTo: bob@example.com\r\nSubject: Hi\r\n\r\nhello\r\n"
        )


def test_gate_off_preserves_upstream_authres_with_different_authserv_id(
    factory: sessionmaker[Session],
) -> None:
    """A legitimate upstream hop's ``Authentication-Results`` header, naming
    a DIFFERENT authserv-id, is not ours to strip — RFC 8601 §5 only mandates
    removing headers claiming OUR OWN authserv-id. Proves the unconditional
    ingress strip does not over-match: the whole message survives
    byte-identical into storage."""
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    config = Config(inbound_auth_enabled=False, authserv_id="mx.example.com")
    handler = InboundHandler(factory, bus=None, config=config)
    content = _forged_message(
        "Authentication-Results: some-other-mx.example; dkim=pass header.d=sender.example"
    )

    handler._deliver(["bob@example.com"], content)

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = _mailbox_folder(session, mailbox.id, SpecialFolder.INBOX)
        items = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        assert len(items) == 1
        assert items[0].mime_blob == content  # byte-identical: nothing to strip


def test_gate_off_strips_forged_header_from_srs_relay_row(
    factory: sessionmaker[Session],
) -> None:
    """The SRS pure-relay branch reads the SAME ``content`` the local-
    delivery branch does — a forged own-authserv-id header must not survive
    into the relayed ``OutboundMessage`` row either. We must not re-emit a
    message wearing our own forged authserv-id to a third party via relay,
    any more than we would deposit it in a local mailbox."""
    secret = "srs-strip-test-secret"  # noqa: S105 - test fixture value, not a real credential
    our_domain = "example.com"
    config = Config(
        inbound_auth_enabled=False,
        authserv_id="mx.example.com",
        srs_secret=secret,
        srs_domain=our_domain,
    )
    handler = InboundHandler(factory, bus=None, config=config)

    wrapped = srs_forward("orig@ext.com", our_domain, secret)
    recipient = f"{wrapped.split('@', 1)[0]}@{our_domain}"
    content = (
        b"Authentication-Results: mx.example.com; spf=pass smtp.mailfrom=a@evil.example\r\n"
        b"From: MAILER-DAEMON@relaying-mta.example\r\nSubject: bounce\r\n\r\nbounce body\r\n"
    )

    handler._deliver([recipient], content)

    with session_scope(factory) as session:
        rows = session.scalars(select(OutboundMessage)).all()
        assert len(rows) == 1
        assert rows[0].mailbox_id is None  # a pure relay, never a local mailbox
        blob = rows[0].mime_blob
        assert blob is not None
        assert b"Authentication-Results:" not in blob
        assert blob == (
            b"From: MAILER-DAEMON@relaying-mta.example\r\nSubject: bounce\r\n\r\nbounce body\r\n"
        )


def test_gate_off_no_authres_header_is_byte_identical_end_to_end(
    factory: sessionmaker[Session],
) -> None:
    """Byte-preservation fence: a message carrying NO
    ``Authentication-Results`` header at all — the overwhelmingly common
    case — is stored completely unchanged by the (now-unconditional) strip.
    In particular, a real inbound DKIM signature whose ``h=`` covers the
    signed headers still verifies against the stored bytes end to end, proof
    the strip's byte-preserving surgery (no header/body parse+reserialize)
    holds through the full ``_deliver`` pipeline, not just the bare
    :func:`_strip_own_authres` unit tests above."""
    pem, txt = _rsa_key_pair()
    signed = _signed_message(pem)  # DKIM-Signature over From/Subject + body

    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    config = Config(inbound_auth_enabled=False, authserv_id="mx.example.com")
    handler = InboundHandler(factory, bus=None, config=config)

    handler._deliver(["bob@example.com"], signed)

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = _mailbox_folder(session, mailbox.id, SpecialFolder.INBOX)
        items = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        assert len(items) == 1
        blob = items[0].mime_blob
        assert blob == signed  # byte-identical: nothing for the strip to touch
        assert blob is not None

    def fake_dnsfunc(name: bytes, timeout: float = 5) -> bytes:
        return txt

    result, domain, _method = check_dkim(blob, dnsfunc=fake_dnsfunc)
    assert result == "pass"
    assert domain == "sender.example"


def test_gate_off_config_none_still_strips_via_fqdn_fallback(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``self._config is None`` — this class's documented config-less
    construction (the same construction ``test_gate_off_is_byte_identical``
    above uses) — must not skip the strip or introduce a new failure mode.
    ``resolve_authserv_id(None)`` degrades to the cached ``socket.getfqdn()``
    fallback (never raises, never empty; see
    :func:`pyexchangeserver.smtp.submission.resolve_authserv_id`), and a
    header forging THAT id is still recognized and stripped."""
    submission_module._fallback_authserv_id.cache_clear()
    monkeypatch.setattr(socket, "getfqdn", lambda: "mx.fallback.example")
    try:
        with session_scope(factory) as session:
            create_user(session, "bob@example.com", "pw")
        handler = InboundHandler(factory, bus=None)  # config=None
        content = _forged_message(
            "Authentication-Results: mx.fallback.example; spf=pass smtp.mailfrom=a@evil.example"
        )

        handler._deliver(["bob@example.com"], content)

        with session_scope(factory) as session:
            mailbox = session.scalar(select(Mailbox))
            assert mailbox is not None
            inbox = _mailbox_folder(session, mailbox.id, SpecialFolder.INBOX)
            items = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
            assert len(items) == 1
            blob = items[0].mime_blob
            assert blob is not None
            assert b"Authentication-Results:" not in blob
    finally:
        submission_module._fallback_authserv_id.cache_clear()


def test_gate_on_stamps_stored_mime_blob(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: ("none", ""))
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(inbound_module, "_default_dmarc_resolver", lambda name: None)

    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    config = Config(inbound_auth_enabled=True, authserv_id="mx.example.com")
    handler = InboundHandler(factory, bus=None, config=config)
    content = _plain_message(subject="Hello")

    handler._deliver(
        ["bob@example.com"],
        content,
        peer_ip="203.0.113.9",
        helo="mail.sender.example",
        mail_from="alice@sender.example",
    )

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = _mailbox_folder(session, mailbox.id, SpecialFolder.INBOX)
        items = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        assert len(items) == 1
        blob = items[0].mime_blob
        assert blob is not None
        # The verdict persists in the verbatim mime_blob store (delivery.py:736). The topmost
        # header is the Return-Path the final-delivery server writes (RFC 5321 section 4.4).
        assert blob.startswith(b"Return-Path: <alice@sender.example>\r\nAuthentication-Results:")
        assert b"Received:" in blob
        assert blob.endswith(content)


def test_dmarc_reject_delivers_to_junk_and_wakes_junk(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spoof scenario (SPF fail + DKIM fail + ``p=reject``) end to end through
    the wired handler: the item lands in Junk AND ``keys`` carries the Junk
    wake key, not the Inbox one."""
    pem, txt = _rsa_key_pair()
    signed = _signed_message(pem)  # From: alice@sender.example, domain sender.example
    tampered = signed.replace(b"body\r\n", b"BODY\r\n")  # forces dkim=fail

    monkeypatch.setattr(
        inbound_module, "_default_spf_resolver", lambda i, s, h: ("fail", "not authorized")
    )
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: txt)
    monkeypatch.setattr(
        inbound_module,
        "_default_dmarc_resolver",
        lambda name: "v=DMARC1; p=reject; adkim=r; aspf=r",
    )

    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    config = Config(inbound_auth_enabled=True, authserv_id="mx.example.com")
    handler = InboundHandler(factory, bus=None, config=config)

    keys = handler._deliver(
        ["bob@example.com"],
        tampered,
        peer_ip="203.0.113.9",
        helo="mail.attacker.example",
        mail_from="bob@attacker.example",
    )

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = _mailbox_folder(session, mailbox.id, SpecialFolder.INBOX)
        junk = _mailbox_folder(session, mailbox.id, SpecialFolder.JUNK)
        assert session.scalars(select(Item).where(Item.folder_id == inbox.id)).all() == []
        junk_items = session.scalars(select(Item).where(Item.folder_id == junk.id)).all()
        assert len(junk_items) == 1
        assert b"dmarc=fail" in (junk_items[0].mime_blob or b"")
        assert keys == [(mailbox.id, junk.fid)]


async def test_verdict_never_5xx(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A DMARC-reject verdict never surfaces as a 4xx/5xx at the SMTP layer —
    both ``handle_RCPT`` and ``handle_DATA`` stay 250 on every verdict."""
    monkeypatch.setattr(
        inbound_module, "_default_spf_resolver", lambda i, s, h: ("fail", "not authorized")
    )
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(
        inbound_module,
        "_default_dmarc_resolver",
        lambda name: "v=DMARC1; p=reject; adkim=r; aspf=r",
    )

    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    config = Config(inbound_auth_enabled=True, authserv_id="mx.example.com")
    handler = InboundHandler(factory, bus=None, config=config)

    loop = asyncio.get_running_loop()
    smtp_session = SmtpSession(loop)
    # aiosmtpd's own type hint claims `str`, but at runtime this is populated
    # from `transport.get_extra_info("peername")` — a tuple; the handler's
    # `session.peer[0]` extraction (smtp/inbound.py) assumes that shape too.
    smtp_session.peer = ("203.0.113.9", 25)  # ty: ignore[invalid-assignment]
    smtp_session.host_name = "mail.attacker.example"
    envelope = Envelope()
    envelope.mail_from = "bob@attacker.example"
    envelope.content = _plain_message(
        subject="Spoofed", from_addr="alice@sender.example", to="bob@example.com"
    )

    rcpt_reply = await handler.handle_RCPT(None, smtp_session, envelope, "bob@example.com", [])
    assert rcpt_reply == "250 OK"

    data_reply = await handler.handle_DATA(None, smtp_session, envelope)
    assert data_reply == "250 Message accepted for delivery"


# --------------------------------------------------------------------------- #
# Port-25 optional authenticated submission: InboundHandler forks on
# session.auth_data. The unauthenticated side must be the unchanged MX path.
# --------------------------------------------------------------------------- #


async def test_unauthenticated_session_stays_mx_local_only_and_stamped(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        inbound_module, "_default_spf_resolver", lambda i, s, h: ("fail", "not authorized")
    )
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(
        inbound_module,
        "_default_dmarc_resolver",
        lambda name: "v=DMARC1; p=reject; adkim=r; aspf=r",
    )
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    config = Config(inbound_auth_enabled=True, authserv_id="mx.example.com")
    handler = InboundHandler(factory, bus=None, config=config)
    smtp_session = SmtpSession(asyncio.get_running_loop())
    smtp_session.peer = ("203.0.113.9", 25)  # ty: ignore[invalid-assignment]
    assert smtp_session.auth_data is None
    envelope = Envelope()

    # Non-local recipient: refused, never relayed.
    reply = await handler.handle_RCPT(None, smtp_session, envelope, "carol@remote.example", [])
    assert reply.startswith("550 5.1.1")
    assert envelope.rcpt_tos == []

    envelope.mail_from = "spoof@attacker.example"
    envelope.content = _plain_message(
        subject="Spoofed", from_addr="alice@sender.example", to="bob@example.com"
    )
    assert (
        await handler.handle_RCPT(None, smtp_session, envelope, "bob@example.com", []) == "250 OK"
    )
    await handler.handle_DATA(None, smtp_session, envelope)

    with session_scope(factory) as session:
        assert session.scalars(select(OutboundMessage)).all() == []
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        junk = _mailbox_folder(session, mailbox.id, SpecialFolder.JUNK)
        (item,) = session.scalars(select(Item).where(Item.folder_id == junk.id)).all()
        assert b"dmarc=fail" in (item.mime_blob or b"")


async def test_authenticated_session_bypasses_inbound_pipeline(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    config = Config(inbound_auth_enabled=True, authserv_id="mx.example.com")
    handler = InboundHandler(factory, bus=None, config=config)
    smtp_session = SmtpSession(asyncio.get_running_loop())
    smtp_session.auth_data = "alice@example.com"
    envelope = Envelope()
    assert (
        await handler.handle_MAIL(None, smtp_session, envelope, "alice@example.com", [])
    ) == "250 OK"
    assert (
        await handler.handle_RCPT(None, smtp_session, envelope, "carol@remote.example", [])
    ) == "250 OK"
    envelope.content = _plain_message(
        subject="Out", from_addr="alice@example.com", to="carol@remote.example"
    )
    await handler.handle_DATA(None, smtp_session, envelope)
    with session_scope(factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        assert b"Authentication-Results" not in queued.mime_blob
