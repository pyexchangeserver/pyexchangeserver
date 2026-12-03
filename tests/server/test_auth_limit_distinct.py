"""The limiter counts DISTINCT failed credentials, not attempts.

A device stuck on one stale saved password retries relentlessly; counting every retry let ONE
such device block a household's shared public IP, after which the phone and laptop with the
CORRECT password were refused too (and could not succeed to reset the counter). Now a failure
counts toward the threshold/escalation only when its ``(username, password)`` is new for that
source key within the window, and a repeat skips the argon2 verification outright. Brute force
(distinct guesses) is limited exactly as before.

Unit tests drive the limiter with a fake clock; the SMTP surface is exercised end to
end (the EAS/EWS/Autodiscover surfaces are in ``test_http_auth_limit.py``).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from aiosmtpd.smtp import SMTP, AuthResult, Envelope, LoginPassword
from aiosmtpd.smtp import Session as SmtpSession

from pyexchangeserver.authlimit import MAX_FINGERPRINTS, AuthRateLimiter
from pyexchangeserver.eas import auth as eas_auth
from pyexchangeserver.smtp.auth import AUTH_BLOCKED_REPLY, SmtpAuthenticator
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

M15, H1 = 900, 3600
IP = "203.0.113.5"
PW = "correct-horse"
STALE = "the-old-password"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _limiter(clock: Clock | None = None, **kw: Any) -> AuthRateLimiter:
    return AuthRateLimiter(clock=clock or Clock(), **kw)


def _cred(lim: AuthRateLimiter, password: str, user: str = "alice@example.com"):  # noqa: ANN202
    cred = lim.credential(user, password)
    assert cred is not None
    return cred


# --- the limiter: counting ----------------------------------------------------


def test_fifty_repeats_of_one_failing_credential_never_block() -> None:
    lim = _limiter()
    stale = _cred(lim, STALE)
    for _ in range(50):
        assert lim.record_failure(IP, stale) == 0.0
    assert lim.blocked_for(IP) == 0.0
    # Only ONE failure was counted: three more distinct guesses are still inside the budget...
    for i in range(3):
        assert lim.record_failure(IP, _cred(lim, f"guess-{i}")) == 0.0
    assert lim.blocked_for(IP) == 0.0
    # ...and the fifth distinct credential trips the block, exactly as before.
    assert lim.record_failure(IP, _cred(lim, "guess-3")) == M15
    assert lim.blocked_for(IP) > 0


def test_five_distinct_wrong_passwords_block_and_escalate_as_before() -> None:
    clock = Clock()
    lim = _limiter(clock)
    assert max(lim.record_failure(IP, _cred(lim, f"a-{i}")) for i in range(5)) == M15
    assert lim.blocked_for(IP) > 0
    clock.advance(M15 + 1)
    assert lim.blocked_for(IP) == 0.0
    # A second offence (five new distinct guesses) climbs to the 1 h rung.
    assert max(lim.record_failure(IP, _cred(lim, f"b-{i}")) for i in range(5)) == H1


def test_the_same_password_for_different_users_is_credential_stuffing_and_counts() -> None:
    lim = _limiter()
    results = [
        lim.record_failure(IP, _cred(lim, "Summer2026!", f"user{i}@example.com")) for i in range(5)
    ]
    assert results[-1] == M15


def test_one_user_with_distinct_passwords_counts_even_if_a_password_repeats() -> None:
    lim = _limiter()
    for pw in ("p1", "p2", "p1", "p3", "p2", "p4", "p1"):
        lim.record_failure(IP, _cred(lim, pw))
    assert lim.blocked_for(IP) == 0.0  # 4 distinct
    assert lim.record_failure(IP, _cred(lim, "p5")) == M15


def test_username_spellings_are_one_credential() -> None:
    lim = _limiter()
    spellings = [
        "alice@example.com",
        "Alice@Example.COM",
        "example.com\\alice",
        "EXAMPLE.com\\Alice",
    ]
    first = _cred(lim, STALE, spellings[0])
    for name in spellings:
        cred = _cred(lim, STALE, name)
        assert (cred.fingerprint, cred.user) == (first.fingerprint, first.user)
    assert lim.record_failure(IP, first) == 0.0
    for name in spellings[1:]:
        assert lim.is_known_bad(IP, _cred(lim, STALE, name))


def test_a_failure_without_a_credential_still_counts_every_time() -> None:
    """Callers that cannot fingerprint keep the old per-attempt counting."""
    lim = _limiter()
    assert max(lim.record_failure(IP) for _ in range(5)) == M15


def test_a_blocked_key_stays_blocked_and_repeats_do_not_extend_it() -> None:
    clock = Clock()
    lim = _limiter(clock)
    for i in range(5):
        lim.record_failure(IP, _cred(lim, f"a-{i}"))
    remaining = lim.blocked_for(IP)
    for _ in range(20):
        lim.record_failure(IP, _cred(lim, "a-0"))  # repeat: no effect
    assert lim.blocked_for(IP) == remaining


# --- the limiter: known-bad fingerprints --------------------------------------


def test_known_bad_is_per_key_per_credential() -> None:
    lim = _limiter()
    stale = _cred(lim, STALE)
    assert not lim.is_known_bad(IP, stale)
    lim.record_failure(IP, stale)
    assert lim.is_known_bad(IP, stale)
    assert not lim.is_known_bad("198.51.100.9", stale)  # another source
    assert not lim.is_known_bad(IP, _cred(lim, "other"))  # another password
    assert not lim.is_known_bad(IP, _cred(lim, STALE, "bob@example.com"))  # another user
    assert not lim.is_known_bad(None, stale) and not lim.is_known_bad(IP, None)


def test_known_bad_expires_with_the_window_and_then_counts_again() -> None:
    clock = Clock()
    lim = _limiter(clock)
    stale = _cred(lim, STALE)
    lim.record_failure(IP, stale)
    clock.advance(M15 - 1)
    assert lim.is_known_bad(IP, stale)
    clock.advance(2)
    assert not lim.is_known_bad(IP, stale)  # verified for real again...
    assert lim.record_failure(IP, stale) == 0.0  # ...and, failing again, it is a NEW failure:
    assert lim.is_known_bad(IP, stale)
    for i in range(3):
        assert lim.record_failure(IP, _cred(lim, f"g-{i}")) == 0.0
    assert lim.record_failure(IP, _cred(lim, "g-3")) == M15  # 1 (stale) + 4 = 5 distinct


def test_a_success_of_the_user_invalidates_their_fingerprints_everywhere() -> None:
    lim = _limiter()
    stale_here = _cred(lim, STALE)
    stale_there = _cred(lim, STALE)
    lim.record_failure(IP, stale_here)
    lim.record_failure("198.51.100.9", stale_there)
    other_user = _cred(lim, STALE, "bob@example.com")
    lim.record_failure(IP, other_user)
    # alice logs in successfully from a THIRD address (password reset / typo corrected).
    lim.record_success("192.0.2.77", _cred(lim, "the-new-password"))
    assert not lim.is_known_bad(IP, stale_here)
    assert not lim.is_known_bad("198.51.100.9", stale_there)
    assert lim.is_known_bad(IP, other_user)  # bob's fingerprint is untouched


def test_a_failure_after_the_success_is_remembered_again() -> None:
    lim = _limiter()
    stale = _cred(lim, STALE)
    lim.record_failure(IP, stale)
    lim.record_success("192.0.2.77", _cred(lim, PW))
    assert not lim.is_known_bad(IP, stale)
    lim.record_failure(IP, stale)
    assert lim.is_known_bad(IP, stale)


def test_a_success_without_a_credential_resets_the_key_but_keeps_fingerprints_elsewhere() -> None:
    lim = _limiter()
    stale = _cred(lim, STALE)
    lim.record_failure("198.51.100.9", stale)
    lim.record_success(IP)  # the old signature: key reset only
    assert lim.is_known_bad("198.51.100.9", stale)


def test_a_success_from_the_key_resets_its_counter_and_fingerprints() -> None:
    lim = _limiter()
    for i in range(4):
        lim.record_failure(IP, _cred(lim, f"g-{i}"))
    lim.record_success(IP, _cred(lim, PW))
    for i in range(4, 8):
        lim.record_failure(IP, _cred(lim, f"g-{i}"))
    assert lim.blocked_for(IP) == 0.0


# --- the limiter: bounds and secrecy ------------------------------------------


def test_the_fingerprint_set_is_bounded_per_key() -> None:
    lim = _limiter(threshold=10_000)  # never blocks, so every credential is recorded
    creds = [_cred(lim, f"guess-{i}") for i in range(MAX_FINGERPRINTS * 4)]
    for cred in creds:
        lim.record_failure(IP, cred)
    entry = lim._entries[lim.key_for(IP)]
    assert len(entry.bad) == MAX_FINGERPRINTS == 32
    # The oldest were evicted, the newest are remembered.
    assert not lim.is_known_bad(IP, creds[0])
    assert lim.is_known_bad(IP, creds[-1])
    assert lim.is_known_bad(IP, creds[-MAX_FINGERPRINTS])


def test_the_bound_is_configurable_and_eviction_never_helps_brute_force() -> None:
    lim = _limiter(max_fingerprints=3)
    creds = [_cred(lim, f"g-{i}") for i in range(5)]
    # 3 + 2 distinct failures: eviction forgot the first, but each was counted when it was new.
    assert max(lim.record_failure(IP, c) for c in creds) == M15


def test_the_success_markers_are_bounded() -> None:
    lim = _limiter(max_tracked=5)
    for i in range(50):
        lim.record_success(None, _cred(lim, PW, f"user{i}@example.com"))
    assert len(lim._user_success) <= 5


def test_only_keyed_truncated_fingerprints_are_kept() -> None:
    lim = _limiter()
    cred = _cred(lim, "hunter2-secret")
    lim.record_failure(IP, cred)
    entry = lim._entries[lim.key_for(IP)]
    (fingerprint,) = entry.bad
    assert len(fingerprint) == 16 and len(cred.user) == 16
    haystack = repr(cred) + repr(entry.bad) + repr(lim._user_success)
    assert "hunter2" not in haystack
    assert "hunter2" not in repr(vars(lim))
    assert repr(cred) == "Credential(<redacted>)"
    assert b"hunter2-secret" not in fingerprint


def test_fingerprints_depend_on_a_per_process_random_key() -> None:
    a, b = _limiter(), _limiter()
    assert _cred(a, STALE).fingerprint != _cred(b, STALE).fingerprint
    assert _cred(a, STALE).fingerprint == _cred(a, STALE).fingerprint


def test_a_disabled_limiter_fingerprints_nothing() -> None:
    lim = _limiter(enabled=False)
    assert lim.credential("alice@example.com", STALE) is None
    assert lim.is_known_bad(IP, None) is False


# --- SMTP surface ---------------------------------------------------------------


@pytest.fixture
def factory(tmp_path: Path):  # noqa: ANN201
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'distinct.db'}")
    init_schema(engine)
    f = create_session_factory(engine)
    with session_scope(f) as db:
        create_user(db, "alice@example.com", PW)
    return f


@pytest.fixture
def argon_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = eas_auth.verify_password

    def spy(hashed: str, password: str) -> bool:
        calls.append(password)
        return real(hashed, password)

    monkeypatch.setattr(eas_auth, "verify_password", spy)
    return calls


def _smtp_auth(
    factory, lim: AuthRateLimiter, ip: str, password: str, login: str = "alice@example.com"
) -> AuthResult:  # noqa: ANN001
    loop = asyncio.new_event_loop()
    session = SmtpSession(loop)
    loop.close()
    setattr(session, "peer", (ip, 4242))  # noqa: B010 - real peers are tuples
    return SmtpAuthenticator(factory, limiter=lim)(
        SMTP(InboundHandler(factory)),
        session,
        Envelope(),
        "LOGIN",
        LoginPassword(login.encode(), password.encode()),
    )


def test_smtp_a_stuck_device_never_blocks_the_ip_and_costs_one_verification(
    factory,  # noqa: ANN001
    argon_calls: list[str],
) -> None:
    lim = _limiter()
    for _ in range(50):  # the printer resending with its stale saved password
        r = _smtp_auth(factory, lim, IP, STALE)
        assert r.success is False and r.message != AUTH_BLOCKED_REPLY
    assert argon_calls == [STALE]  # verified ONCE; the 49 repeats skipped argon2
    assert lim.blocked_for(IP) == 0.0
    # The household's other device, same public IP, correct password: succeeds.
    assert _smtp_auth(factory, lim, IP, PW).success is True


def test_smtp_distinct_wrong_passwords_still_block(factory, argon_calls: list[str]) -> None:  # noqa: ANN001
    lim = _limiter()
    for i in range(5):
        assert not _smtp_auth(factory, lim, IP, f"guess-{i}").success
    assert len(argon_calls) == 5
    r = _smtp_auth(factory, lim, IP, PW)
    assert r.success is False and r.message == AUTH_BLOCKED_REPLY
    assert len(argon_calls) == 5


def test_smtp_success_re_arms_verification_of_the_old_password(
    factory,  # noqa: ANN001
    argon_calls: list[str],
) -> None:
    """After the user logs in successfully the 'known bad' memory is void: the stale value is
    verified again (it could have just become the right password) and counts as new."""
    lim = _limiter()
    assert not _smtp_auth(factory, lim, IP, STALE).success
    assert not _smtp_auth(factory, lim, IP, STALE).success
    assert argon_calls == [STALE]
    assert _smtp_auth(factory, lim, "198.51.100.77", PW).success  # alice logs in elsewhere
    assert not _smtp_auth(factory, lim, IP, STALE).success
    assert argon_calls == [STALE, PW, STALE]


def _reset_password(factory, password: str) -> None:  # noqa: ANN001
    from pyexchangeserver.security import hash_password
    from pyexchangeserver.store import user_by_address

    with session_scope(factory) as db:
        user = user_by_address(db, "alice@example.com")
        assert user is not None
        user.password_hash = hash_password(password)


def test_smtp_password_reset_to_the_old_value_is_not_stuck(factory, argon_calls: list[str]) -> None:  # noqa: ANN001
    """The owner resets the password to the very value the stuck device already failed with.
    As soon as anyone authenticates as that user the memory is void and the device gets in."""
    lim = _limiter()
    assert not _smtp_auth(factory, lim, IP, STALE).success
    _reset_password(factory, STALE)
    assert _smtp_auth(factory, lim, "198.51.100.77", STALE).success  # alice, from elsewhere
    assert _smtp_auth(factory, lim, IP, STALE).success is True


def test_smtp_password_reset_to_the_old_value_is_stuck_for_at_most_one_window(
    factory,  # noqa: ANN001
    argon_calls: list[str],
) -> None:
    """Nobody else authenticated as the user: the documented residual -- the repeat is refused
    without verification, but only until the fingerprint expires with the window."""
    clock = Clock()
    lim = _limiter(clock)
    assert not _smtp_auth(factory, lim, IP, STALE).success
    _reset_password(factory, STALE)
    assert not _smtp_auth(factory, lim, IP, STALE).success  # refused unverified
    clock.advance(M15 + 1)
    assert _smtp_auth(factory, lim, IP, STALE).success is True
