"""ARC sealing (RFC 8617) for outbound redirects.

RedirectToRecipients resends the ORIGINAL message bytes verbatim, only
rewriting the envelope MAIL FROM via SRS — so the original
sender's SPF necessarily breaks at our hop, and DKIM only survives when the
original message happened to carry one. :func:`pyexchangeserver.smtp.
submission._arc_seal` closes that DMARC gap: it adds an ARC set derived from
OUR OWN inbound ``Authentication-Results`` verdict (the header
:func:`pyexchangeserver.smtp.inbound.stamp_inbound` wrote at receipt, and
which the RFC 8601 §5 anti-spoof strip guarantees a sender cannot forge)
so a downstream receiver (Gmail) can trust "SPF/DKIM/DMARC passed when we
received it" even though it cannot recompute that itself.

Uses ``dkimpy``'s ``dkim.arc_sign``/``dkim.arc_verify`` directly (reused, not
hand-rolled) with an injected ``dnsfunc`` for verification — no live DNS,
mirroring the DKIM round-trip idiom in ``tests/smtp/test_smtp_pipeline.py``
(``_rsa_key_pair`` / ``dnsfunc=lambda name, timeout=5: txt``) and the
stamping idiom in ``tests/smtp/test_inbound_auth.py``.
"""

from __future__ import annotations

import base64
import json
import logging
import socket
import time
from collections.abc import Iterator
from email import message_from_bytes
from email.message import EmailMessage
from pathlib import Path
from uuid import uuid4

import dkim
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.delivery import deliver
from pyexchangeserver.smtp.inbound import stamp_inbound
from pyexchangeserver.smtp.outbound import make_dkim_signer
from pyexchangeserver.smtp.submission import (
    _arc_seal,
    _fallback_authserv_id,
    _sanitize_arc_verdict,
    prepare_submission,
    resolve_authserv_id,
    submit,
)
from pyexchangeserver.store import (
    InboxRule,
    Mailbox,
    OutboundMessage,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from rule_sends import settle_rule_sends

AUTHSERV_ID = "mx.example.com"
OWNER = "alice@example.com"
SENDER = "carol@remote.example"
EXTERNAL_TARGET = "dana@remote.example"


def _rsa_key_pair() -> tuple[bytes, bytes]:
    """A test-only RSA key as (PEM private key, DKIM DNS TXT record value) —
    mirrors ``tests/smtp/test_smtp_pipeline.py``'s ``_rsa_key_pair``."""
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


def _arc_config(key_path: Path, *, authserv_id: str | None = AUTHSERV_ID) -> Config:
    return Config(
        dkim_domain="example.com",
        dkim_selector="sel",
        dkim_key_path=key_path,
        authserv_id=authserv_id,
    )


def _mail(*, sender: str = SENDER, to: str = OWNER, subject: str = "Quarterly numbers") -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{uuid4().hex}@remote.example>"
    msg.set_content("plain body")
    return msg.as_bytes()


@pytest.fixture
def _fresh_fqdn_cache() -> Iterator[None]:
    """Clears :func:`_fallback_authserv_id`'s process-lifetime ``lru_cache``
    before and after the test.

    Needed by any test that monkeypatches ``socket.getfqdn``: the cache
    lives across tests (it's process-lifetime by design — see that
    function's docstring), so a fake return value cached here would
    otherwise leak into a later test after ``monkeypatch`` has already
    reverted ``socket.getfqdn`` itself, and a real value cached by an
    earlier test would make this test's monkeypatch pointless."""
    _fallback_authserv_id.cache_clear()
    yield
    _fallback_authserv_id.cache_clear()


def _stamped_mail() -> bytes:
    """A message carrying a stamped ``Authentication-Results`` header for OUR
    ``AUTHSERV_ID`` — exactly the shape :func:`stamp_inbound` produces on
    inbound SMTP delivery, which is what ``_arc_seal``/``arc_sign`` reads."""
    return stamp_inbound(
        _mail(),
        authserv_id=AUTHSERV_ID,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=[
            "spf=pass smtp.mailfrom=carol@remote.example",
            "dkim=pass header.d=remote.example",
            "dmarc=pass",
        ],
    )


def _stamped_mail_with_arc(cv: str) -> bytes:
    """Like :func:`_stamped_mail`, but with an ``arc=<cv>`` method recorded —
    exactly the shape :func:`pyexchangeserver.smtp.inbound.check_arc` adds
    when the inbound message already carried an ARC chain (``cv`` is
    whatever ``check_arc`` returned, including ``temperror`` on a lookup
    failure — see :func:`pyexchangeserver.smtp.submission._sanitize_arc_verdict`)."""
    return stamp_inbound(
        _mail(),
        authserv_id=AUTHSERV_ID,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=[
            "spf=pass smtp.mailfrom=carol@remote.example",
            "dkim=pass header.d=remote.example",
            "dmarc=pass",
            f"arc={cv}",
        ],
    )


# --------------------------------------------------------------------------- #
# _arc_seal — happy path
# --------------------------------------------------------------------------- #


def test_arc_seal_adds_valid_arc_set(tmp_path: Path) -> None:
    """A stamped message, sealed with a fully-configured Config, gains an ARC
    set that a downstream receiver's ``dkim.arc_verify`` accepts (cv=pass)."""
    pem, txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    stamped = _stamped_mail()

    sealed = _arc_seal(stamped, _arc_config(key_path))

    assert sealed != stamped
    assert sealed.endswith(stamped)  # prepend-only, same shape as the DKIM signer
    assert sealed.startswith(b"ARC-Seal:")
    assert b"ARC-Message-Signature:" in sealed
    assert b"ARC-Authentication-Results:" in sealed

    cv, results, reason = dkim.arc_verify(sealed, dnsfunc=lambda name, timeout=5: txt)
    assert cv == dkim.CV_Pass, reason
    assert results and results[0]["instance"] == 1


def test_arc_seal_with_dkim_signature_on_top_both_verify(tmp_path: Path) -> None:
    """The real relay stacks a DKIM-Signature over an already-ARC-sealed
    message (our own outbound DKIM signer, ``make_dkim_signer``); both
    the ARC chain and the DKIM signature must independently verify."""
    pem, txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    sealed = _arc_seal(_stamped_mail(), _arc_config(key_path))

    signer = make_dkim_signer("example.com", "sel", pem)
    doubly_signed = signer(sealed)

    assert doubly_signed.startswith(b"DKIM-Signature:")
    cv, _results, reason = dkim.arc_verify(doubly_signed, dnsfunc=lambda name, timeout=5: txt)
    assert cv == dkim.CV_Pass, reason
    assert dkim.verify(doubly_signed, dnsfunc=lambda name, timeout=5: txt)


# --------------------------------------------------------------------------- #
# _sanitize_arc_verdict / _arc_seal — RFC 8617 §4.1.3 cv= legality (Fix #9 /
# audit #9,#10 on `main`; independently found and fixed as "bounce re-forward
# loop + RFC 8617-illegal ARC-Seal cv=" on audit/opus5-independent-pass).
#
# ``dkim.arc_sign`` copies the ``arc=`` token off our OWN Authentication-
# Results header verbatim into the new ARC-Seal's ``cv=`` tag, with no
# legality check. ``check_arc`` legitimately records ``arc=temperror`` when
# a DNS/lookup failure prevents re-verifying an inbound ARC chain that was
# already present — a value RFC 8617 §4.1.3 does NOT permit on ``cv=`` (only
# none/fail/pass are legal). These tests pin that ``_sanitize_arc_verdict``
# downgrades any out-of-range token to the conservative legal value ``fail``
# before signing, and passes every genuine legal verdict through unchanged —
# both as a direct unit test of the helper and end to end through
# :func:`_arc_seal` itself.
# --------------------------------------------------------------------------- #


def test_sanitize_arc_verdict_downgrades_temperror_to_fail() -> None:
    stamped = _stamped_mail_with_arc("temperror")

    sanitized = _sanitize_arc_verdict(stamped, AUTHSERV_ID)

    assert b"arc=temperror" not in sanitized
    assert b"arc=fail" in sanitized


@pytest.mark.parametrize("cv", ["none", "fail", "pass"])
def test_sanitize_arc_verdict_passes_legal_values_through_unchanged(cv: str) -> None:
    stamped = _stamped_mail_with_arc(cv)

    assert _sanitize_arc_verdict(stamped, AUTHSERV_ID) == stamped


def test_sanitize_arc_verdict_downgrades_unexpected_token_to_fail() -> None:
    """Any token outside {none, fail, pass} — not just ``temperror`` — must be
    downgraded; ``dkim.arc_sign`` has no legality check of its own."""
    stamped = _stamped_mail_with_arc("bogus")

    sanitized = _sanitize_arc_verdict(stamped, AUTHSERV_ID)

    assert b"arc=bogus" not in sanitized
    assert b"arc=fail" in sanitized


def test_sanitize_arc_verdict_downgrades_temperror_across_header_fold() -> None:
    """Real-path regression: submit() runs raw_mime through
    _prepare_for_transmission's ``message.as_bytes()`` pass BEFORE _arc_seal,
    which re-folds our long stamped Authentication-Results header so the
    ``arc=`` token lands on a continuation line. A value pattern that stopped
    at the first CRLF would miss it and leave the illegal ``arc=temperror``
    for dkim.arc_sign to copy verbatim into ``cv=``."""
    folded = message_from_bytes(_stamped_mail_with_arc("temperror")).as_bytes()
    # Precondition: the fold actually pushed arc= onto a continuation line
    # (otherwise this test wouldn't exercise the multiline path).
    assert b"arc=temperror" in folded
    ar_line = next(
        line for line in folded.splitlines() if line.startswith(b"Authentication-Results:")
    )
    assert b"arc=temperror" not in ar_line  # it's on a folded continuation, not the first line

    sanitized = _sanitize_arc_verdict(folded, AUTHSERV_ID)

    assert b"arc=temperror" not in sanitized
    assert b"arc=fail" in sanitized


def _dummy_prior_arc_seal() -> bytes:
    """A minimal placeholder prior ARC set (``i=1``) — just enough shape for
    ``dkim.arc_sign``'s ``sorted_arc_headers`` to see an existing chain and
    assign OUR new seal instance 2.

    This is the ONLY case where a non-``none`` ``cv=`` is even legal to
    produce at all: RFC 8617 §4.1.3 requires instance 1's ``cv=`` be
    ``none`` (dkimpy enforces this itself — ``ARC.sign`` raises
    ``ParameterError`` otherwise), so an illegal/``temperror`` verdict can
    only ever reach the wire on instance >= 2 — i.e. exactly the real-world
    shape this defect describes: redirecting a message that arrived
    ALREADY ARC-sealed by an upstream forwarder, where our OWN
    :func:`~pyexchangeserver.smtp.inbound.check_arc` hit a transient DNS
    failure verifying THAT existing chain.

    The content is otherwise inert and does not need to be cryptographically
    real: dkimpy drops every OLDER ARC set from what it signs over once the
    new ``chain_validation_status`` is ``fail`` (``ARC.sign``'s own "if our
    chain is failing... we only grab the most recent set" behaviour) — this
    header's only job here is to make ``sorted_arc_headers`` see instance 1
    already used, bumping our new seal to instance 2.
    """
    return b"ARC-Seal: i=1; a=rsa-sha256; cv=none; d=example.com; s=sel; t=1700000000; b=AAAA\r\n"


def test_sanitize_arc_verdict_matches_folded_arc_token() -> None:
    """Direct unit test of the helper :func:`_arc_seal` relies on: the
    stamped AR header is often long enough that
    :func:`~pyexchangeserver.smtp.submission._prepare_for_transmission`'s
    SMTP-policy re-serialization (when it fires) folds it, routinely landing
    the ``arc=`` token on a CONTINUATION line, not the header's first
    physical line — the common case for a realistically long header, not an
    edge case. A match scoped to only the first line would silently miss
    it; ``_sanitize_arc_verdict`` must not."""
    folded_ar = (
        b"Authentication-Results: mx.example.com;\r\n"
        b" spf=pass smtp.mailfrom=carol@remote.example smtp.helo=mail.sender.example;\r\n"
        b" dkim=pass header.d=remote.example header.s=selector header.a=rsa-sha256;\r\n"
        b" dmarc=pass (p=reject) header.from=remote.example;\r\n"
        b" arc=temperror\r\n"
    )
    content = folded_ar + b"From: carol@remote.example\r\nTo: alice@example.com\r\n\r\nbody\r\n"

    sanitized = _sanitize_arc_verdict(content, "mx.example.com")

    assert sanitized != content
    assert b"arc=fail" in sanitized
    assert b"arc=temperror" not in sanitized
    # Every byte OTHER than the illegal token itself is untouched — folding,
    # CRLFs, and every other header/property survive exactly.
    assert sanitized == content.replace(b"arc=temperror", b"arc=fail")


def test_sanitize_arc_verdict_is_byte_identical_when_already_legal() -> None:
    """No ``Authentication-Results`` header for our authserv-id at all (or
    one already carrying a legal result) is a byte-identical no-op — the
    same "only re-serialize when something actually changes" contract
    :func:`_prepare_for_transmission`/:func:`~pyexchangeserver.rules.engine.
    _redirect_item` already keep on this path."""
    content = _stamped_mail()  # no `arc=` method at all in its methods list

    assert _sanitize_arc_verdict(content, AUTHSERV_ID) is content


def test_sanitize_arc_verdict_does_not_touch_a_lookalike_line_in_the_body() -> None:
    """The sanitize scan must be scoped to the HEADER BLOCK only (via
    :func:`~pyexchangeserver.content.headers.header_block`), never the body:
    a forwarded/quoted message inside the body can coincidentally contain a
    line that looks exactly like our own stamped Authentication-Results
    header. If the scan were not header-scoped it would rewrite that body
    text too, corrupting content the sender never asked us to touch and,
    worse, changing the bytes dkim.arc_sign hashes into the
    ARC-Message-Signature it computes from this same "sanitized" copy."""
    content = (
        f"Authentication-Results: {AUTHSERV_ID}; spf=pass; dmarc=pass; arc=pass\r\n"
        "From: a@x.example\r\nTo: b@y.example\r\nSubject: hi\r\n\r\n"
        "Forwarded message included below:\r\n"
        f"Authentication-Results: {AUTHSERV_ID}; arc=temperror\r\n"
        "rest of body\r\n"
    ).encode()

    sanitized = _sanitize_arc_verdict(content, AUTHSERV_ID)

    assert sanitized is content  # the real header's arc=pass was already legal: untouched
    assert b"arc=temperror" in sanitized  # the body lookalike line must survive verbatim


def test_arc_seal_sanitizes_illegal_temperror_verdict_to_legal_fail(tmp_path: Path) -> None:
    """The defect itself, closed: an inbound-stamped ``arc=temperror``
    verdict (check_arc's legitimate DNS/dnsfunc-failure fallback) must never
    reach the wire as an illegal ``cv=temperror`` — it seals as the
    conservative, legal ``cv=fail`` instead (we could not validate the
    chain, so the seal must not claim we did)."""
    pem, _txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    stamped = stamp_inbound(
        _dummy_prior_arc_seal() + _mail(),
        authserv_id=AUTHSERV_ID,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=[
            "spf=pass smtp.mailfrom=carol@remote.example",
            "dkim=pass header.d=remote.example",
            "dmarc=pass",
            "arc=temperror",
        ],
    )

    sealed = _arc_seal(stamped, _arc_config(key_path))

    assert sealed != stamped
    assert sealed.startswith(b"ARC-Seal:")
    assert b"cv=fail" in sealed
    assert b"cv=temperror" not in sealed


def test_arc_seal_sanitizes_illegal_verdict_on_folded_ar_header(tmp_path: Path) -> None:
    """End to end through :func:`_arc_seal` itself (not just the sanitize
    helper in isolation): a REALISTICALLY long, already-FOLDED stamped AR
    header — the shape :func:`~pyexchangeserver.smtp.submission.
    _prepare_for_transmission`'s SMTP-policy re-serialization produces once
    the AR header it reads is long enough to wrap — with its ``arc=`` token
    on a continuation line, not the first. Must still seal with a legal
    ``cv=``."""
    pem, _txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    folded_ar = (
        f"Authentication-Results: {AUTHSERV_ID};\r\n"
        " spf=pass smtp.mailfrom=carol@remote.example smtp.helo=mail.sender.example;\r\n"
        " dkim=pass header.d=remote.example header.s=selector header.a=rsa-sha256;\r\n"
        " dmarc=pass (p=reject) header.from=remote.example;\r\n"
        " arc=temperror\r\n"
    ).encode()
    content = folded_ar + _dummy_prior_arc_seal() + _mail()

    sealed = _arc_seal(content, _arc_config(key_path))

    assert sealed.startswith(b"ARC-Seal:")
    assert b"cv=fail" in sealed
    assert b"cv=temperror" not in sealed


def test_arc_seal_preserves_legal_pass_verdict(tmp_path: Path) -> None:
    """A legal ``arc=pass`` verdict is untouched by sanitization — only an
    illegal result is ever mapped to ``fail``, never a legal one."""
    pem, _txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    stamped = stamp_inbound(
        _dummy_prior_arc_seal() + _mail(),
        authserv_id=AUTHSERV_ID,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=[
            "spf=pass smtp.mailfrom=carol@remote.example",
            "dkim=pass header.d=remote.example",
            "dmarc=pass",
            "arc=pass header.d=sealer.example",
        ],
    )

    sealed = _arc_seal(stamped, _arc_config(key_path))

    assert sealed.startswith(b"ARC-Seal:")
    assert b"cv=pass" in sealed
    assert b"cv=fail" not in sealed
    assert b"cv=temperror" not in sealed


_UPSTREAM_AUTHSERV_ID = "upstream.example"


def _already_arc_chained_mail_with_our_verdict(
    cv: str, upstream_pem: bytes, upstream_selector: bytes = b"sel1"
) -> bytes:
    """Model the EXACT scenario Fix #9 is about: a message that ALREADY
    carries a real (instance-1) ARC chain from a prior hop, arriving at us,
    where OUR OWN Authentication-Results records ``arc=<cv>`` — the verdict
    :func:`pyexchangeserver.smtp.inbound.check_arc` reached re-verifying
    THAT existing chain (``temperror`` on a DNS/lookup failure, or a genuine
    none/fail/pass). Building a real instance-1 seal (rather than a bare
    ``arc=`` token with no chain behind it) is required for ``dkim.arc_sign``
    to produce a meaningful instance-2 ``cv=pass``/``cv=fail`` at all — it
    raises on those without a real prior chain present.
    """
    upstream_ar = (
        f"Authentication-Results: {_UPSTREAM_AUTHSERV_ID}; "
        "spf=pass smtp.mailfrom=carol@remote.example; dkim=pass; dmarc=pass\r\n"
    ).encode()
    hop1 = upstream_ar + _mail()
    arc_set_1 = dkim.arc_sign(
        hop1,
        upstream_selector,
        _UPSTREAM_AUTHSERV_ID.encode(),
        upstream_pem,
        srv_id=_UPSTREAM_AUTHSERV_ID.encode(),
    )
    chained = b"".join(arc_set_1) + hop1
    return stamp_inbound(
        chained,
        authserv_id=AUTHSERV_ID,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=[
            "spf=pass smtp.mailfrom=carol@remote.example",
            "dkim=pass header.d=remote.example",
            "dmarc=pass",
            f"arc={cv}",
        ],
    )


def _chained_dnsfunc(
    upstream_txt: bytes, our_txt: bytes, upstream_selector: bytes = b"sel1"
) -> object:
    return lambda name, timeout=5: upstream_txt if upstream_selector in name else our_txt


def test_arc_seal_temperror_verdict_seals_with_cv_fail_never_temperror(tmp_path: Path) -> None:
    """End-to-end through the real signer: a message that already carries an
    ARC chain, and whose recorded (re-verified) verdict is ``temperror``,
    must seal with ``ARC-Seal: ...cv=fail`` — never the RFC 8617 §4.1.3
    illegal ``cv=temperror`` dkimpy would otherwise copy in verbatim."""
    upstream_pem, upstream_txt = _rsa_key_pair()
    our_pem, our_txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(our_pem)
    stamped = _already_arc_chained_mail_with_our_verdict("temperror", upstream_pem)

    sealed = _arc_seal(stamped, _arc_config(key_path))

    assert sealed.startswith(b"ARC-Seal:")
    seal_header = sealed.split(b"\r\n", 1)[0]
    assert b"cv=temperror" not in seal_header
    assert b"cv=fail" in seal_header
    # cv=fail is still RFC-legal, so dkimpy's own chain walk accepts it as a
    # (deliberately) terminated chain rather than rejecting the seal outright.
    _cv, _results, reason = dkim.arc_verify(sealed, dnsfunc=_chained_dnsfunc(upstream_txt, our_txt))
    assert reason == "ARC-Seal[2] reported failure, the chain is terminated", reason


def test_arc_seal_genuine_none_verdict_passes_through_unchanged(tmp_path: Path) -> None:
    """``arc=none`` is legitimately recorded when the inbound message carries
    NO existing ARC set at all (there's nothing to re-verify) — the ``none``
    counterpart to the ``fail``/``pass`` cases below, which by contrast
    require a real prior chain to be meaningful at all."""
    pem, txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    stamped = _stamped_mail_with_arc("none")

    sealed = _arc_seal(stamped, _arc_config(key_path))

    seal_header = sealed.split(b"\r\n", 1)[0]
    assert b"cv=none" in seal_header
    verify_cv, _results, reason = dkim.arc_verify(sealed, dnsfunc=lambda name, timeout=5: txt)
    assert verify_cv == dkim.CV_Pass, reason


@pytest.mark.parametrize("cv", ["fail", "pass"])
def test_arc_seal_genuine_fail_or_pass_verdict_passes_through_unchanged(
    cv: str, tmp_path: Path
) -> None:
    """A genuinely legal recorded verdict re-verifying an EXISTING chain
    (fail or pass) must reach the seal exactly as recorded — sanitization
    must not rewrite legal input."""
    upstream_pem, upstream_txt = _rsa_key_pair()
    our_pem, our_txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(our_pem)
    stamped = _already_arc_chained_mail_with_our_verdict(cv, upstream_pem)

    sealed = _arc_seal(stamped, _arc_config(key_path))

    seal_header = sealed.split(b"\r\n", 1)[0]
    assert f"cv={cv}".encode() in seal_header
    if cv == "pass":
        verify_cv, _results, reason = dkim.arc_verify(
            sealed, dnsfunc=_chained_dnsfunc(upstream_txt, our_txt)
        )
        assert verify_cv == dkim.CV_Pass, reason


# --------------------------------------------------------------------------- #
# _sanitize_arc_verdict / _arc_seal — comment-form authserv-id (RFC 8601 §2.2
# CFWS: RFC 5322 §3.2.2 folding whitespace AND `(...)` comments) must be
# recognized as OURS, exactly like `_strip_own_authres`'s anti-spoof strip
# and `dkim.arc_sign` itself (dkimpy parses each Authentication-Results
# header with this project's own `authres` dependency, filtering on
# authserv-id the same way).
#
# Before this fix, `_sanitize_arc_verdict` matched authserv-ids with a
# separate, naive first-`;`-or-whitespace scan that stopped at `(` and read
# it as part of the token — so a comment-form header naming our authserv-id
# (`(x) mx.example.com; ...`) was judged "not ours" here while `_strip_own_
# authres` and `dkim.arc_sign` both judged it "ours". An ILLEGAL `arc=`
# value on exactly that header shape sailed past the sanitizer, straight
# into `dkim.arc_sign`'s verbatim `cv=` copy — reachable whenever
# INBOUND_AUTH is off and a redirect rule fires, since `_arc_seal` gates on
# the DKIM triple only, never on `inbound_auth_enabled`. This is what this
# fix closes: an illegal comment-form verdict is now downgraded exactly
# like the plain-token case, at any ARC instance. What it does NOT (and
# structurally cannot) close is the edge one test below pins explicitly: an
# already-LEGAL `arc=pass` forged claim was always going to be read the
# SAME way by `dkim.arc_sign` regardless of this sanitizer, because a legal
# value is never rewritten in the first place — that is a separate,
# pre-existing trust-boundary gap in `_arc_seal`'s design, not a
# consequence of which authserv-id matcher it uses.
# --------------------------------------------------------------------------- #


def test_sanitize_arc_verdict_downgrades_temperror_in_comment_form_authserv_id() -> None:
    """Direct unit test of the gap itself: a comment hides our authserv-id
    (`(forged) mx.example.com`, RFC 8601 §2.2's CFWS-embedded shape) on a
    header carrying an illegal `arc=temperror`. The naive pre-fix scan read
    the parenthesized comment as the authserv-id, judged it not ours, and
    left `arc=temperror` untouched — which `dkim.arc_sign` would then copy
    verbatim into an RFC-8617-illegal `cv=temperror`. Must be recognized and
    downgraded to `arc=fail`, same as the plain-token case."""
    content = (
        f"Authentication-Results: (forged) {AUTHSERV_ID}; spf=pass; arc=temperror\r\n"
        "From: carol@remote.example\r\nTo: alice@example.com\r\n\r\nbody\r\n"
    ).encode()

    sanitized = _sanitize_arc_verdict(content, AUTHSERV_ID)

    assert sanitized != content
    assert b"arc=fail" in sanitized
    assert b"arc=temperror" not in sanitized
    # Byte-preserving on everything but the illegal token itself — the
    # comment, the rest of the header, and the body all survive verbatim.
    assert sanitized == content.replace(b"arc=temperror", b"arc=fail")


def test_arc_seal_comment_form_illegal_verdict_still_downgraded_with_prior_chain(
    tmp_path: Path,
) -> None:
    """The "instance >= 2" variant of the gap: with a prior ARC chain
    present (:func:`_dummy_prior_arc_seal`, bumping our new seal to instance
    2), RFC 8617 §4.1.3's `cv=none`-at-instance-1 guard (dkimpy's own
    `ParameterError`) does not apply — the ONLY thing standing between an
    illegal/forged `arc=` verdict and the wire is `_sanitize_arc_verdict`
    correctly recognizing which header is ours. A comment-form header
    naming our authserv-id with an illegal `arc=temperror` must still be
    downgraded to `arc=fail` here, exactly as at instance 1
    (:func:`test_sanitize_arc_verdict_downgrades_temperror_in_comment_form_
    authserv_id`) — the fix does not depend on instance/chain state."""
    pem, _txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    forged_ar = (
        f"Authentication-Results: (looks legit) {AUTHSERV_ID}; "
        "spf=pass smtp.mailfrom=carol@remote.example; dkim=pass; dmarc=pass; "
        "arc=temperror\r\n"
    ).encode()
    content = forged_ar + _dummy_prior_arc_seal() + _mail()

    sealed = _arc_seal(content, _arc_config(key_path))

    assert sealed.startswith(b"ARC-Seal:")
    seal_header = sealed.split(b"\r\n", 1)[0]
    assert b"cv=temperror" not in seal_header
    assert b"cv=fail" in seal_header


def test_sanitize_arc_verdict_comment_form_legal_pass_is_a_residual_trust_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Documents the EDGE of what this fix closes, so it is never mistaken
    for closing more than it does. `_sanitize_arc_verdict`/`_legalize_arc_
    method` only ever downgrade an OUT-OF-RANGE `arc=` token
    (:data:`_LEGAL_ARC_RESULTS` — none/fail/pass); an already-legal
    `arc=pass` is passed through UNCHANGED regardless of whether the
    authserv-id match is correct — this is unchanged, intentional
    behaviour, identical to the pre-existing plain-token pinning
    (:func:`test_sanitize_arc_verdict_passes_legal_values_through_unchanged`).
    Consequently, an attacker who fabricates a comment-form `Authentication-
    Results` header for our authserv-id claiming `arc=pass` OUTRIGHT (no
    prior chain even required in reality, since `dkim.arc_sign` derives
    `cv=` from this header's `arc=` value with no independent verification
    of its own — confirmed directly: calling `dkim.arc_sign` on this exact
    UNSANITIZED content also yields `cv=pass`) gets that claim sealed
    verbatim, with or without this fix. That is a separate, pre-existing
    trust-boundary gap in `_arc_seal` (it trusts ANY legal-looking `arc=`
    value, not just ones `check_arc`/`stamp_inbound` actually computed, and
    is gated on the DKIM triple only — never on `inbound_auth_enabled`) and
    is NOT something a duplicate-authserv-id-matcher fix can close: fixing
    the match only ever makes this sanitizer agree with what `dkim.arc_sign`
    was ALREADY going to read off this header regardless."""
    pem, _txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    forged_ar = (
        f"Authentication-Results: (looks legit) {AUTHSERV_ID}; "
        "spf=pass smtp.mailfrom=carol@remote.example; dkim=pass; dmarc=pass; "
        "arc=pass header.d=attacker.example\r\n"
    ).encode()
    # A prior ARC set (instance 1) is required for dkimpy to accept a
    # non-none cv= at all (RFC 8617 §4.1.3's cv=none-at-instance-1 guard,
    # dkimpy's own ParameterError) — same construction as the illegal-verdict
    # instance>=2 test above.
    content = forged_ar + _dummy_prior_arc_seal() + _mail()

    # The sanitizer itself: a legal claim on a correctly-recognized header
    # is untouched, byte-identical.
    assert _sanitize_arc_verdict(content, AUTHSERV_ID) is content

    # End to end: unsanitized or sanitized, the seal is identical, because
    # dkim.arc_sign's own (unaffected-by-our-bug) authres-based match was
    # always going to read this same "arc=pass" verbatim.
    # dkim.arc_sign stamps t=int(time.time()) into the ARC-Seal, so two
    # independent signings straddling a second boundary differ in those bytes.
    # Comparing them byte-for-byte is therefore a race: it passes on an idle
    # box and fails intermittently under load (observed in a full-suite run
    # that overlapped another). Freeze the clock so the comparison tests what
    # it means to test -- that _arc_seal produces the SAME seal as a direct
    # arc_sign -- rather than whether both calls landed in the same second.
    monkeypatch.setattr(time, "time", lambda: 1_787_989_749)
    directly_signed = dkim.arc_sign(
        content, b"sel", b"example.com", pem, srv_id=AUTHSERV_ID.encode()
    )
    via_arc_seal = _arc_seal(content, _arc_config(key_path))

    assert b"".join(directly_signed) + content == via_arc_seal
    assert b"cv=pass" in via_arc_seal.split(b"\r\n", 1)[0]


def test_sanitize_arc_verdict_preserves_different_authserv_id_in_comment_form() -> None:
    """Over-aggression fence: a genuine upstream hop's AR header naming a
    DIFFERENT authserv-id, itself spelled in the same comment-CFWS shape
    (`(x) upstream.example; ...`), must be left completely untouched — the
    shared, hardened extraction recognizing the comment-form spelling of
    OUR OWN authserv-id must not be mistaken for "any comment-form header is
    ours"."""
    content = (
        f"Authentication-Results: (relay-1) {_UPSTREAM_AUTHSERV_ID}; "
        "spf=pass; arc=temperror\r\n"
        "From: carol@remote.example\r\nTo: alice@example.com\r\n\r\nbody\r\n"
    ).encode()

    sanitized = _sanitize_arc_verdict(content, AUTHSERV_ID)

    assert sanitized is content


def test_sanitize_arc_verdict_comment_form_still_scoped_to_header_block_only() -> None:
    """The header-block-only scoping fence (never the body — a forwarded
    mail can contain a lookalike AR line, and rewriting body bytes would
    desync the ARC-Message-Signature body hash) keeps holding on the
    comment-form path too: a comment-form lookalike buried in the body must
    survive verbatim even though the REAL header (also comment-form) gets
    sanitized."""
    content = (
        f"Authentication-Results: (forged) {AUTHSERV_ID}; arc=temperror\r\n"
        "From: carol@remote.example\r\nTo: alice@example.com\r\nSubject: hi\r\n\r\n"
        "Forwarded message included below:\r\n"
        f"Authentication-Results: (forged) {AUTHSERV_ID}; arc=temperror\r\n"
        "rest of body\r\n"
    ).encode()

    sanitized = _sanitize_arc_verdict(content, AUTHSERV_ID)

    header_part, body_part = sanitized.split(b"\r\n\r\n", 1)
    assert b"arc=fail" in header_part
    assert b"arc=temperror" not in header_part
    assert b"arc=temperror" in body_part  # body lookalike survives verbatim


# --------------------------------------------------------------------------- #
# _arc_seal — fail-safe: byte-identical input on any gating miss or error
# --------------------------------------------------------------------------- #


def test_arc_seal_no_matching_auth_results_header_is_noop(tmp_path: Path) -> None:
    """``arc_sign`` returns ``[]`` when there's no AR header for our
    ``srv_id`` (inbound-auth was off, or a different authserv-id) — sealing
    a message with no verdict to attest would be meaningless."""
    pem, _txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    plain = _mail()  # no stamped Authentication-Results header at all

    assert _arc_seal(plain, _arc_config(key_path)) == plain


def test_arc_seal_none_config_is_byte_identical() -> None:
    stamped = _stamped_mail()
    assert _arc_seal(stamped, None) is stamped


def test_arc_seal_missing_authserv_id_falls_back_to_fqdn_and_seals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fresh_fqdn_cache: None
) -> None:
    """Regression fence for the authserv-id-mismatch defect this test
    replaces (formerly ``test_arc_seal_missing_authserv_id_is_byte_
    identical``, which pinned the BUGGY behaviour): ``Config.authserv_id``
    unset is a documented, supported configuration —
    :mod:`pyexchangeserver.smtp.inbound`'s stamping call site has always
    fallen back to ``socket.getfqdn()`` for exactly this case — so a
    message arriving with DKIM fully configured but no explicit
    ``authserv_id`` DOES get stamped (under the FQDN) on receipt. Before
    this fix, ``_arc_seal`` required ``authserv_id`` truthy and silently
    skipped sealing that same message, even though a perfectly good AR
    header for the FQDN was sitting right there — the two call sites
    disagreed about what "our authserv-id" was. Now both resolve it via
    :func:`resolve_authserv_id`, so this message IS sealed.

    ``socket.getfqdn`` is monkeypatched (and the cache reset by
    ``_fresh_fqdn_cache``) so this is hermetic — no real DNS/NSS lookup —
    and the AR header is stamped under that SAME fake value, exactly
    mirroring how ``InboundHandler._deliver`` would have stamped it in
    production with ``authserv_id`` unset.
    """
    fake_fqdn = "fallback.example.net"
    monkeypatch.setattr(socket, "getfqdn", lambda: fake_fqdn)

    pem, txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    stamped_under_fqdn = stamp_inbound(
        _mail(),
        authserv_id=fake_fqdn,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=[
            "spf=pass smtp.mailfrom=carol@remote.example",
            "dkim=pass header.d=remote.example",
            "dmarc=pass",
        ],
    )

    sealed = _arc_seal(stamped_under_fqdn, _arc_config(key_path, authserv_id=None))

    assert sealed != stamped_under_fqdn
    assert sealed.startswith(b"ARC-Seal:")
    cv, results, reason = dkim.arc_verify(sealed, dnsfunc=lambda name, timeout=5: txt)
    assert cv == dkim.CV_Pass, reason
    assert results and results[0]["instance"] == 1


def test_arc_seal_explicit_authserv_id_unaffected_and_skips_fqdn_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression fence: an explicit ``Config.authserv_id`` (the case
    ``test_arc_seal_adds_valid_arc_set`` above already covers end to end)
    must keep behaving exactly as before ``resolve_authserv_id`` existed —
    including NEVER falling back to ``socket.getfqdn()``. Proven directly by
    making ``socket.getfqdn`` raise: if ``_arc_seal``/``resolve_authserv_id``
    ever called it despite an explicit ``authserv_id`` being set, this test
    fails with that exception instead of sealing successfully."""

    def _must_not_be_called() -> str:
        raise AssertionError("socket.getfqdn() must not be called when authserv_id is explicit")

    monkeypatch.setattr(socket, "getfqdn", _must_not_be_called)

    pem, txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    stamped = _stamped_mail()

    sealed = _arc_seal(stamped, _arc_config(key_path))  # authserv_id=AUTHSERV_ID, explicit

    assert sealed.startswith(b"ARC-Seal:")
    cv, _results, reason = dkim.arc_verify(sealed, dnsfunc=lambda name, timeout=5: txt)
    assert cv == dkim.CV_Pass, reason


def test_resolve_authserv_id_caches_fqdn_fallback_across_calls(
    monkeypatch: pytest.MonkeyPatch, _fresh_fqdn_cache: None
) -> None:
    """``resolve_authserv_id`` calling ``socket.getfqdn()`` fresh on every
    invocation would reintroduce, on the outbound-redirect send path, the
    exact per-send DNS-ish cost ``_arc_seal`` never used to pay (it no-opped
    on a missing ``authserv_id`` instead of resolving a fallback at all) —
    see :func:`_fallback_authserv_id`'s docstring. Proven directly: three
    calls (two with no explicit ``authserv_id``) issue at most one real
    ``socket.getfqdn()`` call between them."""
    calls: list[None] = []

    def _counting_getfqdn() -> str:
        calls.append(None)
        return "counted.example.net"

    monkeypatch.setattr(socket, "getfqdn", _counting_getfqdn)

    first = resolve_authserv_id(None)
    second = resolve_authserv_id(Config())
    third = resolve_authserv_id(None)

    assert first == second == third == "counted.example.net"
    assert len(calls) == 1


def test_resolve_authserv_id_prefers_the_helo_name_to_the_host_name(
    monkeypatch: pytest.MonkeyPatch, _fresh_fqdn_cache: None
) -> None:
    """In a container the host name is the container's random id, new with every recreate: a
    header stamped under it would stop being recognised as this server's own. The HELO name (the
    public mail host the wizard writes) is stable, so it comes first; an explicit authserv-id
    still wins over both."""
    monkeypatch.setattr(socket, "getfqdn", lambda: "3f2a9c1d7e4b")
    assert resolve_authserv_id(Config(helo_name="mail.example.org")) == "mail.example.org"
    assert (
        resolve_authserv_id(Config(helo_name="mail.example.org", authserv_id="mx.example.org"))
        == "mx.example.org"
    )
    assert resolve_authserv_id(Config()) == "3f2a9c1d7e4b"


def test_arc_seal_missing_dkim_fields_is_byte_identical(tmp_path: Path) -> None:
    stamped = _stamped_mail()
    # dkim_domain/selector/key_path all unset (Config() defaults) alongside an
    # authserv_id — any ONE missing field is enough to gate sealing off.
    assert _arc_seal(stamped, Config(authserv_id=AUTHSERV_ID)) is stamped
    assert _arc_seal(stamped, Config(dkim_domain="example.com", authserv_id=AUTHSERV_ID)) is stamped


def test_arc_seal_unreadable_key_path_is_byte_identical_and_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    stamped = _stamped_mail()
    missing_key = tmp_path / "missing.pem"

    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.smtp.submission"):
        result = _arc_seal(stamped, _arc_config(missing_key))

    assert result == stamped
    assert "ARC sealing failed" in caplog.text


def test_arc_seal_unparseable_key_is_byte_identical_and_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    stamped = _stamped_mail()
    key_path = tmp_path / "garbage.pem"
    key_path.write_bytes(b"not a key")

    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.smtp.submission"):
        result = _arc_seal(stamped, _arc_config(key_path))

    assert result == stamped
    assert "ARC sealing failed" in caplog.text


# --------------------------------------------------------------------------- #
# submit(config=..., arc_seal=True) — the end-to-end kwarg gate
# --------------------------------------------------------------------------- #


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'arc.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw", display_name="Alice Example")
    return factory


def _mailbox(session: Session) -> Mailbox:
    return session.execute(
        select(Mailbox).where(Mailbox.owner.has(primary_address=OWNER))
    ).scalar_one()


def test_submit_arc_seal_true_seals_the_stored_and_relayed_bytes(
    factory: sessionmaker[Session], tmp_path: Path
) -> None:
    pem, txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)

    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        outbound = submit(
            session,
            mailbox,
            _stamped_mail(),
            save_to_sent=False,
            local_delivery_hooks=False,
            recipients=[EXTERNAL_TARGET],
            config=_arc_config(key_path),
            arc_seal=True,
        )
        assert outbound.mime_blob.startswith(b"ARC-Seal:")
        cv, _r, reason = dkim.arc_verify(outbound.mime_blob, dnsfunc=lambda name, timeout=5: txt)
        assert cv == dkim.CV_Pass, reason


def test_submit_arc_seal_false_is_unchanged(factory: sessionmaker[Session], tmp_path: Path) -> None:
    """Every existing ``submit`` caller omits ``arc_seal`` — must stay
    byte-identical to the behaviour before ARC sealing."""
    pem, _txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)

    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        outbound = submit(
            session,
            mailbox,
            _stamped_mail(),
            save_to_sent=False,
            local_delivery_hooks=False,
            recipients=[EXTERNAL_TARGET],
            config=_arc_config(key_path),
            # arc_seal omitted -> default False
        )
        assert not outbound.mime_blob.startswith(b"ARC-Seal:")


# --------------------------------------------------------------------------- #
# Engine-level: a redirect delivered with SRS + DKIM/authserv_id config seals
# --------------------------------------------------------------------------- #

SRS_SECRET = "test-srs-secret"  # noqa: S105 - test fixture value, not a real credential
SRS_DOMAIN = "example.com"


def _redirect_rule(session: Session, mailbox: Mailbox) -> InboxRule:
    rule = InboxRule(
        mailbox_id=mailbox.id,
        rule_id=uuid4().hex,
        display_name="redirect",
        priority=0,
        is_enabled=True,
        is_stop=False,
        conditions_json=json.dumps({"predicate": "", "conditions_xml": "", "exceptions_xml": ""}),
        actions_json=json.dumps([{"redirect": [EXTERNAL_TARGET]}]),
    )
    session.add(rule)
    session.flush()
    return rule


def test_redirect_with_srs_and_dkim_config_seals_the_outbound_copy(
    factory: sessionmaker[Session], tmp_path: Path
) -> None:
    """A RedirectToRecipients rule, delivered with a config carrying BOTH SRS
    (so the redirect fires at all) and DKIM+authserv_id (so the relay seals
    it), produces an OutboundMessage whose mime_blob starts with an
    ARC-Seal — driven through the real ``deliver()`` seam, exactly like the
    existing redirect tests in ``tests/rules/test_delivery_rules.py``."""
    pem, txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    config = Config(
        srs_secret=SRS_SECRET,
        srs_domain=SRS_DOMAIN,
        dkim_domain="example.com",
        dkim_selector="sel",
        dkim_key_path=key_path,
        authserv_id=AUTHSERV_ID,
    )

    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _redirect_rule(session, mailbox)

        deliver(session, mailbox, _stamped_mail(), config=config)
        settle_rule_sends(session, factory, config=config)

        (outbound,) = session.scalars(select(OutboundMessage)).all()
        assert outbound.mime_blob.startswith(b"ARC-Seal:")
        cv, _r, reason = dkim.arc_verify(outbound.mime_blob, dnsfunc=lambda name, timeout=5: txt)
        assert cv == dkim.CV_Pass, reason
        # Redirect still preserves the ORIGINAL From — only an ARC set was added.
        sent = message_from_bytes(outbound.mime_blob)
        assert sent["From"] == SENDER


def test_redirect_with_srs_only_config_does_not_seal(
    factory: sessionmaker[Session], tmp_path: Path
) -> None:
    """SRS configured but DKIM/authserv_id not (the baseline before ARC
    sealing) — the redirect still fires, but unsealed: fully gated, no behaviour
    change for a deployment that hasn't turned ARC sealing on."""
    config = Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)

    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _redirect_rule(session, mailbox)

        deliver(session, mailbox, _stamped_mail(), config=config)
        settle_rule_sends(session, factory, config=config)

        (outbound,) = session.scalars(select(OutboundMessage)).all()
        assert outbound.mime_blob  # (the composed message: a row not yet composed holds none)
        assert not outbound.mime_blob.startswith(b"ARC-Seal:")


def test_redirect_item_helper_receives_config_and_arc_seal_kwargs(
    factory: sessionmaker[Session], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unit-level pin on the wiring itself: a redirect must reach ``prepare_submission`` with
    ``config=config, arc_seal=True`` — independent of whether sealing actually produces output
    (covered above). The redirect is composed after the delivery
    commits (``pendingsend``) and no longer by the engine's call of ``submit``; the preparation is
    what ``submit`` passed those two keywords to."""
    calls: list[dict[str, object]] = []

    def fake_prepare(raw: bytes, **kwargs: object) -> object:
        calls.append(kwargs)
        return prepare_submission(raw, **kwargs)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr("pyexchangeserver.pendingsend.prepare_submission", fake_prepare)
    config = Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)

    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _redirect_rule(session, mailbox)

        deliver(session, mailbox, _stamped_mail(), config=config)
        settle_rule_sends(session, factory, config=config)

    assert len(calls) == 1
    assert calls[0]["config"] is config
    assert calls[0]["arc_seal"] is True


# --------------------------------------------------------------------------- #
# Redirect + submit() DKIM survival on 8-bit content — the reproduced defect,
# closed across BOTH of its layers: ``_redirect_item``'s own byte-preserving
# stamp (rules/engine.py) and ``_prepare_for_transmission``'s byte-identity
# fast path (smtp/submission.py), which sits between it and ``_arc_seal`` on
# every ``submit()`` call and would otherwise silently re-break the
# signature one call later even with the first layer fixed.
# --------------------------------------------------------------------------- #


def _dkim_signed_8bit_message(
    pem: bytes, *, canonicalize: tuple[bytes, bytes], sender: str = SENDER, to: str = OWNER
) -> bytes:
    """A real dkimpy-signed message with an 8-bit Subject AND an 8-bit body —
    the common case (non-ASCII mail) the audit found broken: a parse+
    ``as_bytes()`` round trip anywhere on the redirect path re-encodes
    non-ASCII content (and can refold headers), breaking the signature even
    when the SAME round trip looks like a harmless no-op for ASCII/
    ``relaxed`` mail. Carries a Date and a Message-ID up front so the
    message also exercises ``_prepare_for_transmission``'s byte-identical
    branch, not just its Bcc-stripping one — a received message being
    redirected always already has both.
    """
    header = (
        f"From: {sender}\r\n"
        f"To: {to}\r\n"
        "Subject: Café quarterly numbers\r\n"
        "Date: Tue, 04 Aug 2026 12:00:00 +0000\r\n"
        "Message-ID: <redirect-dkim-test@remote.example>\r\n"
    ).encode()
    body = "Body with non-ASCII: café naïve\r\n".encode()
    unsigned = header + b"\r\n" + body
    domain = sender.split("@", 1)[1].encode()
    signature = dkim.sign(
        unsigned,
        b"sel",
        domain,
        pem,
        include_headers=[b"from", b"to", b"subject", b"date", b"message-id"],
        canonicalize=canonicalize,
    )
    return signature + unsigned


@pytest.mark.parametrize(
    "canonicalize",
    [
        pytest.param((b"relaxed", b"relaxed"), id="relaxed-relaxed"),
        pytest.param((b"simple", b"simple"), id="simple-simple"),
        pytest.param((b"relaxed", b"simple"), id="relaxed-simple"),
    ],
)
def test_redirect_of_8bit_message_still_verifies_dkim_after_full_send(
    factory: sessionmaker[Session], canonicalize: tuple[bytes, bytes]
) -> None:
    """The reproduced defect, closed end-to-end: an 8-bit-body/8-bit-Subject
    message, DKIM-signed by the original sender under each canonicalization
    pair the audit found broken, is redirected through the REAL delivery
    seam (``deliver()`` -> the matched rule -> ``_redirect_item`` ->
    ``submit()`` -> ``_prepare_for_transmission`` -> ``_arc_seal``), and the
    signature still verifies on the exact bytes that land in the outbound
    queue. A test that stopped at ``_redirect_item``'s own return value
    would have kept passing while ``_prepare_for_transmission`` silently
    re-broke it one call later — this one exercises the whole path
    ``submit()`` actually takes."""
    pem, txt = _rsa_key_pair()
    signed = _dkim_signed_8bit_message(pem, canonicalize=canonicalize)

    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _redirect_rule(session, mailbox)

        # SRS only (no DKIM/authserv_id config): isolates the byte-preservation
        # fix from ARC sealing, which is covered separately above.
        config = Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)
        deliver(session, mailbox, signed, config=config)
        settle_rule_sends(session, factory, config=config)

        (outbound,) = session.scalars(select(OutboundMessage)).all()
        wire = outbound.mime_blob

    assert dkim.DKIM(wire).verify(dnsfunc=lambda name, timeout=5: txt)


def test_submit_arc_seal_false_preserves_dkim_of_8bit_message(
    factory: sessionmaker[Session],
) -> None:
    """Isolates ``submit()``/``_prepare_for_transmission`` from the rules
    engine: handed an 8-bit, ``simple``/``simple``-signed message directly
    (exactly the shape ``_redirect_item`` now hands ``submit()``) with
    ``arc_seal=False`` — so an ARC prepend cannot be masking a
    ``_prepare_for_transmission`` re-serialize by coincidence — the
    signature must still verify on the stored ``OutboundMessage``."""
    pem, txt = _rsa_key_pair()
    signed = _dkim_signed_8bit_message(pem, canonicalize=(b"simple", b"simple"))

    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        outbound = submit(
            session,
            mailbox,
            signed,
            save_to_sent=False,
            local_delivery_hooks=False,
            recipients=[EXTERNAL_TARGET],
            envelope_from=SENDER,
            # arc_seal omitted -> default False
        )
        wire = outbound.mime_blob

    assert dkim.DKIM(wire).verify(dnsfunc=lambda name, timeout=5: txt)


def test_redirect_of_8bit_message_survives_arc_verdict_sanitization(
    factory: sessionmaker[Session], tmp_path: Path
) -> None:
    """End-to-end fence for the dc0c475 byte-preservation property, extended
    through THIS fix: :func:`~pyexchangeserver.smtp.submission.
    _sanitize_arc_verdict` builds a SEPARATE, corrected copy to feed
    ``dkim.arc_sign`` and must never touch the bytes actually sealed and
    sent. Proven with ARC sealing FULLY engaged (unlike
    ``test_redirect_of_8bit_message_still_verifies_dkim_after_full_send``
    above, which deliberately omits DKIM/authserv_id config to isolate the
    byte-preservation fix from ARC sealing) AND with the sanitize step
    actually performing a real substitution (``arc=temperror`` ->
    ``arc=fail``): the original sender's DKIM signature — over an 8-bit
    body/8-bit Subject, ``simple``-canonicalized (the exact shape dc0c475
    fixed) — must still verify on the wire bytes that land in the outbound
    queue."""
    pem, txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    signed = _dkim_signed_8bit_message(pem, canonicalize=(b"simple", b"simple"))
    # Stamp it as inbound delivery would: OUR OWN AR header, prepended
    # byte-preserving-ly (never touching the original sender's DKIM-signed
    # bytes beneath it), carrying an arc=temperror verdict that NEEDS
    # sanitizing before _arc_seal can legally seal it.
    stamped = stamp_inbound(
        _dummy_prior_arc_seal() + signed,
        authserv_id=AUTHSERV_ID,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=[
            "spf=pass smtp.mailfrom=carol@remote.example",
            "dkim=pass header.d=remote.example",
            "dmarc=pass",
            "arc=temperror",
        ],
    )

    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _redirect_rule(session, mailbox)

        config = Config(
            srs_secret=SRS_SECRET,
            srs_domain=SRS_DOMAIN,
            dkim_domain="example.com",
            dkim_selector="sel",
            dkim_key_path=key_path,
            authserv_id=AUTHSERV_ID,
        )
        deliver(session, mailbox, stamped, config=config)
        settle_rule_sends(session, factory, config=config)

        (outbound,) = session.scalars(select(OutboundMessage)).all()
        wire = outbound.mime_blob

    assert wire.startswith(b"ARC-Seal:")
    assert b"cv=fail" in wire  # sanitized: the illegal cv=temperror never reached the wire
    assert b"cv=temperror" not in wire
    # The dc0c475 property: the ORIGINAL sender's DKIM signature still
    # verifies on the exact bytes that landed in the outbound queue — the
    # sanitize step's "corrected copy" fed to arc_sign never touched what
    # was actually sealed and sent.
    assert dkim.DKIM(wire).verify(dnsfunc=lambda name, timeout=5: txt)
