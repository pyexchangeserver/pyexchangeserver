"""A DKIM key lookup that fails temporarily is tried once more; an aligned signature that could
not be checked makes DMARC ``temperror``, not ``fail`` (RFC 7489 section 6.6.2).

A forwarded message carried three signatures; the one aligned with the From could not be checked
because its key lookup timed out once, and DMARC failed (``p=reject``, Junk) for a signature that
verifies when looked at again. Real dkimpy signing; DNS and the clock are faked.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Callable
from types import SimpleNamespace

import dkim
import dns.exception
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.inbound import (
    AUTH_DKIM_DEADLINE,
    authenticate_inbound,
    check_dkim_signatures,
    evaluate_dmarc,
)
from pyexchangeserver.store import SpecialFolder

AUTHOR = b"author.example"
BODY = b"From: Alice <alice@author.example>\r\nTo: bob@example.com\r\nSubject: hi\r\n\r\nbody\r\n"


def _key() -> tuple[bytes, bytes]:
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


KEY_PEM, KEY_RECORD = _key()


def _sign(message: bytes, selector: bytes = b"sel", domain: bytes = AUTHOR) -> bytes:
    sig = dkim.sign(message, selector, domain, KEY_PEM, include_headers=[b"from", b"subject"])
    return sig + message


class _Clock:
    """The ``time`` of ``smtp.inbound``: it moves only when a lookup says time passed."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(inbound_module, "time", SimpleNamespace(monotonic=fake.monotonic))
    return fake


class _Dns:
    """Key lookups: ``failures`` (name -> how many first calls fail, with ``error``) then the key.
    A name in ``missing`` has no record. Each call takes ``seconds`` of ``clock``."""

    def __init__(
        self,
        failures: dict[bytes, int] | None = None,
        *,
        error: Callable[[], Exception] = lambda: dns.exception.Timeout(),
        clock: _Clock | None = None,
        seconds: float = 0.0,
        missing: frozenset[bytes] = frozenset(),
    ) -> None:
        self.failures = dict(failures or {})
        self.error = error
        self.clock = clock
        self.seconds = seconds
        self.missing = missing
        self.calls: list[bytes] = []
        self.starts: list[float] = []

    def __call__(self, name: bytes, timeout: float = 5) -> bytes | None:
        self.calls.append(name)
        if self.clock is not None:
            self.starts.append(self.clock.now)
            self.clock.now += self.seconds
        if self.failures.get(name, 0) > 0:
            self.failures[name] -= 1
            raise self.error()
        return None if name in self.missing else KEY_RECORD


def _name(selector: bytes) -> bytes:
    return selector + b"._domainkey." + AUTHOR + b"."


def _authenticate(
    message: bytes,
    dns_func: Callable[..., bytes | None],
    *,
    policy: str = "reject",
    spf_domain: str = "relay.example",
) -> tuple[str, SpecialFolder]:
    stamped, folder = authenticate_inbound(
        message,
        peer_ip="203.0.113.9",
        helo="mx.relay.example",
        mail_from=f"bounces@{spf_domain}",  # SPF passes for the relay, not for the From
        authserv_id="mx.example.com",
        spf_resolver=lambda ip, sender, helo: ("pass", "authorized"),
        dkim_dnsfunc=dns_func,
        dmarc_resolver=lambda name: (
            f"v=DMARC1; p={policy}" if name == "_dmarc.author.example" else None
        ),
        arc_dnsfunc=lambda name, timeout=5: None,
    )
    assert isinstance(stamped, bytes)
    head = stamped.split(b"\r\n\r\n", 1)[0].decode()
    line = next(ln for ln in head.split("\r\n") if ln.startswith("Authentication-Results:"))
    return line, folder


# --- the retry ---------------------------------------------------------------------------------


def test_a_key_lookup_that_times_out_once_is_answered_the_second_time() -> None:
    dns_func = _Dns({_name(b"sel"): 1})
    line, folder = _authenticate(_sign(BODY), dns_func)
    assert dns_func.calls == [_name(b"sel")] * 2
    assert "dkim=pass header.d=author.example" in line
    assert "dmarc=pass header.from=author.example" in line
    assert folder is SpecialFolder.INBOX


@pytest.mark.parametrize(
    "error",
    [
        lambda: dns.exception.Timeout(),
        lambda: TimeoutError("late"),
        lambda: OSError("network unreachable"),
    ],
    ids=["dns-timeout", "timeout-error", "other-error"],
)
def test_every_kind_of_temporary_lookup_failure_is_retried(error: Callable[[], Exception]) -> None:
    dns_func = _Dns({_name(b"sel"): 1}, error=error)
    verdicts = check_dkim_signatures(
        _sign(BODY), dnsfunc=dns_func, retry_until=inbound_module.time.monotonic() + 60
    )
    assert [(r, d) for r, d, _ in verdicts] == [("pass", "author.example")]
    assert len(dns_func.calls) == 2


@pytest.mark.parametrize(
    "error",
    [lambda: dns.exception.Timeout(), lambda: TimeoutError("late")],
    ids=["dns-timeout", "timeout-error"],
)
def test_both_attempts_timing_out_is_temperror_for_dkim_and_dmarc(
    error: Callable[[], Exception],
) -> None:
    dns_func = _Dns({_name(b"sel"): 5}, error=error)
    line, folder = _authenticate(_sign(BODY), dns_func)
    assert dns_func.calls == [_name(b"sel")] * 2  # one retry, not more
    assert "dkim=temperror header.d=author.example" in line
    assert "dmarc=temperror header.from=author.example (p=reject)" in line
    assert "dmarc=fail" not in line
    assert folder is SpecialFolder.JUNK


def test_a_permanent_failure_is_not_retried() -> None:
    tampered = _sign(BODY).replace(b"body\r\n", b"BODY\r\n")
    dns_func = _Dns()
    line, folder = _authenticate(tampered, dns_func)
    assert dns_func.calls == [_name(b"sel")]
    assert "dkim=fail header.d=author.example" in line
    assert "dmarc=fail header.from=author.example (p=reject)" in line
    assert folder is SpecialFolder.JUNK


def test_a_key_that_does_not_exist_is_not_retried() -> None:
    dns_func = _Dns(missing=frozenset({_name(b"sel")}))
    line, _folder = _authenticate(_sign(BODY), dns_func)
    assert dns_func.calls == [_name(b"sel")]
    assert "dkim=fail header.d=author.example" in line
    assert "dmarc=fail header.from=author.example" in line


def test_a_wrong_key_is_not_retried() -> None:
    other_pem, _ = _key()
    message = dkim.sign(BODY, b"sel", AUTHOR, other_pem, include_headers=[b"from"]) + BODY
    dns_func = _Dns()
    verdicts = check_dkim_signatures(message, dnsfunc=dns_func, retry_until=1e12)
    assert [r for r, _, _ in verdicts] == ["fail"]
    assert len(dns_func.calls) == 1


def test_without_a_deadline_there_is_no_retry() -> None:
    """check_dkim and the other callers keep their one attempt."""
    dns_func = _Dns({_name(b"sel"): 1})
    verdicts = check_dkim_signatures(_sign(BODY), dnsfunc=dns_func)
    assert [r for r, _, _ in verdicts] == ["temperror"]
    assert len(dns_func.calls) == 1


def test_a_retry_is_logged_by_index_and_domain_only(caplog: pytest.LogCaptureFixture) -> None:
    dns_func = _Dns({_name(b"sel"): 1})
    with caplog.at_level(logging.INFO, logger=inbound_module.__name__):
        _authenticate(_sign(BODY), dns_func)
    retries = [r.getMessage() for r in caplog.records if "once more" in r.getMessage()]
    assert retries == [
        "DKIM key lookup failed for signature 0 (d=author.example): trying once more"
    ]


# --- the retry stays inside the DKIM deadline --------------------------------------------------


def test_no_retry_is_made_once_the_dkim_deadline_has_passed(clock: _Clock) -> None:
    dns_func = _Dns({_name(b"sel"): 1}, clock=clock, seconds=AUTH_DKIM_DEADLINE)
    verdicts = check_dkim_signatures(
        _sign(BODY), dnsfunc=dns_func, retry_until=clock.now + AUTH_DKIM_DEADLINE
    )
    assert [r for r, _, _ in verdicts] == ["temperror"]
    assert len(dns_func.calls) == 1


def test_a_lookup_that_uses_the_dkim_budget_gets_no_retry_and_dmarc_keeps_its_reserve(
    clock: _Clock, caplog: pytest.LogCaptureFixture
) -> None:
    dns_func = _Dns({_name(b"sel"): 5}, clock=clock, seconds=AUTH_DKIM_DEADLINE)
    dmarc_lookups: list[str] = []

    def dmarc_resolver(name: str) -> str | None:
        dmarc_lookups.append(name)
        return "v=DMARC1; p=reject"

    with caplog.at_level(logging.INFO, logger=inbound_module.__name__):
        stamped, folder = authenticate_inbound(
            _sign(BODY),
            peer_ip="203.0.113.9",
            helo="mx.relay.example",
            mail_from="bounces@relay.example",
            authserv_id="mx.example.com",
            spf_resolver=lambda ip, sender, helo: ("pass", "authorized"),
            dkim_dnsfunc=dns_func,
            dmarc_resolver=dmarc_resolver,
            arc_dnsfunc=lambda name, timeout=5: None,
        )
    assert isinstance(stamped, bytes)
    assert len(dns_func.calls) == 1
    assert not [r for r in caplog.records if "once more" in r.getMessage()]
    assert dmarc_lookups == ["_dmarc.author.example"]  # evaluate_dmarc was reached
    assert b"dmarc=temperror header.from=author.example (p=reject)" in stamped
    assert folder is SpecialFolder.JUNK


def test_several_signatures_each_timing_out_once_are_each_retried_once(clock: _Clock) -> None:
    selectors = [b"s1", b"s2", b"s3"]
    message = BODY
    for selector in selectors:
        message = _sign(message, selector)
    dns_func = _Dns({_name(s): 1 for s in selectors}, clock=clock, seconds=1.0)
    started = clock.now
    verdicts = check_dkim_signatures(
        message, dnsfunc=dns_func, retry_until=started + AUTH_DKIM_DEADLINE
    )
    assert [r for r, _, _ in verdicts] == ["pass"] * 3
    assert sorted(dns_func.calls) == sorted(_name(s) for s in selectors for _ in range(2))
    assert clock.now - started <= AUTH_DKIM_DEADLINE


def test_slow_timeouts_cannot_buy_more_lookups_than_the_deadline_allows(clock: _Clock) -> None:
    """Every lookup takes 3 s and fails: the stage stops starting lookups at the deadline,
    retries included."""
    selectors = [b"s1", b"s2", b"s3", b"s4", b"s5"]
    message = BODY
    for selector in selectors:
        message = _sign(message, selector)
    dns_func = _Dns({_name(s): 99 for s in selectors}, clock=clock, seconds=3.0)
    bound = inbound_module._deadline_bound_dnsfunc(dns_func, clock.now + AUTH_DKIM_DEADLINE)
    started = clock.now
    verdicts = check_dkim_signatures(
        message, dnsfunc=bound, retry_until=started + AUTH_DKIM_DEADLINE
    )
    assert [r for r, _, _ in verdicts] == ["temperror"] * 5
    assert all(start < started + AUTH_DKIM_DEADLINE for start in dns_func.starts)
    assert all(dns_func.calls.count(_name(s)) <= 2 for s in selectors)
    assert len(dns_func.calls) == 3  # the 3 s lookups that could start before 8 s: 0, 3, 6


# --- DMARC: an aligned signature that could not be checked ------------------------------------


def _dmarc(
    dkim_result: str,
    dkim_domain: str | None,
    *,
    passes: tuple[str, ...] = (),
    temperrors: tuple[str, ...] = (),
    policy: str = "reject; adkim=r",
    from_domain: str = "author.example",
    spf: str = "none",
) -> tuple[str, str, SpecialFolder]:
    return evaluate_dmarc(
        from_domain,
        spf,
        "relay.example",
        dkim_result,
        dkim_domain,
        resolver=lambda name: f"v=DMARC1; p={policy}",
        dkim_pass_domains=passes,
        dkim_temperror_domains=temperrors,
    )


def test_an_aligned_temperror_with_only_a_non_aligned_pass_is_temperror() -> None:
    result, method, folder = _dmarc("pass", "relay.example", temperrors=("author.example",))
    assert result == "temperror"
    assert method == "dmarc=temperror header.from=author.example (p=reject)"
    assert folder is SpecialFolder.JUNK


def test_an_aligned_temperror_as_the_first_signature_is_temperror() -> None:
    result, _, folder = _dmarc("temperror", "mail.author.example", passes=("relay.example",))
    assert (result, folder) == ("temperror", SpecialFolder.JUNK)


def test_an_aligned_pass_wins_over_an_aligned_temperror() -> None:
    assert _dmarc("temperror", "author.example", passes=("author.example",))[0] == "pass"
    assert _dmarc("pass", "author.example", temperrors=("author.example",))[0] == "pass"


def test_an_aligned_spf_pass_wins_over_an_aligned_temperror() -> None:
    assert _dmarc("temperror", "author.example", spf="pass", from_domain="relay.example")[0] == (
        "pass"
    )


def test_a_non_aligned_temperror_is_fail_as_before() -> None:
    result, method, folder = _dmarc("temperror", "relay.example", temperrors=("other.example",))
    assert result == "fail"
    assert method == "dmarc=fail header.from=author.example (p=reject)"
    assert folder is SpecialFolder.JUNK


def test_alignment_follows_adkim_for_the_temperror_too() -> None:
    relaxed = _dmarc("temperror", "mail.author.example", policy="reject; adkim=r")
    strict = _dmarc("temperror", "mail.author.example", policy="reject; adkim=s")
    assert relaxed[0] == "temperror"
    assert strict[0] == "fail"


def test_temperror_goes_where_fail_would_go() -> None:
    for policy in ("none", "quarantine", "reject"):
        unchecked = _dmarc("temperror", "author.example", policy=policy)
        failed = _dmarc("fail", "author.example", policy=policy)
        assert unchecked[0] == "temperror" and failed[0] == "fail"
        assert unchecked[2] is failed[2]


def test_an_aligned_pass_on_a_second_signature_passes_dmarc_end_to_end() -> None:
    """The first signature's key never answers, the second's does: pass, Inbox."""
    message = _sign(_sign(BODY, b"good"), b"bad")
    dns_func = _Dns({_name(b"bad"): 9})
    line, folder = _authenticate(message, dns_func)
    assert "dkim=temperror header.d=author.example; dkim=pass header.d=author.example" in line
    assert "dmarc=pass header.from=author.example" in line
    assert folder is SpecialFolder.INBOX
    assert dns_func.calls.count(_name(b"bad")) == 2
