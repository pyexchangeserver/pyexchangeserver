"""``HttpAuthGuard.attempt_credentials`` (the web sign-in form's use of the limiter).

It is :meth:`HttpAuthGuard.attempt` for a username and password that did not come in an
``Authorization`` header. These tests drive the context manager directly; the web handlers'
use of it is tested in ``tests/web/test_signin_limiter.py`` and EAS's unchanged use of
``attempt`` in ``tests/server/test_http_auth_limit.py``.
"""

from __future__ import annotations

import itertools

import pytest
from aiohttp.test_utils import make_mocked_request

from pyexchangeserver.accesslog import AccessRecord
from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.eas.auth import AuthError
from pyexchangeserver.httpguard import (
    HttpAuthGuard,
    SignInBlockedError,
    SignInRefusedError,
    parse_trusted_proxies,
)

CLIENT = "203.0.113.9"
OTHER = "198.51.100.7"

_counter = itertools.count()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _request(via: str | None = CLIENT):  # noqa: ANN202
    headers = {"X-Real-IP": via} if via else {}
    # the trusted proxy (the test server's peer) is 127.0.0.1; the client is what X-Real-IP says
    return make_mocked_request("POST", "/signin", headers=headers).clone(remote="127.0.0.1")


def _guard() -> tuple[HttpAuthGuard, AuthRateLimiter]:
    limiter = AuthRateLimiter(clock=Clock())
    return HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"])), limiter


def _fail(guard: HttpAuthGuard, record: AccessRecord, via: str = CLIENT) -> None:
    """One wrong, never-before-seen password for alice."""
    with (
        pytest.raises(AuthError),
        guard.attempt_credentials(
            _request(via),
            record,
            "alice@example.com",
            f"wrong-{next(_counter)}",
            record_success=True,
        ),
    ):
        raise AuthError("wrong password")


def _blocked(limiter: AuthRateLimiter, ip: str = CLIENT) -> bool:
    return limiter.blocked_for(ip) > 0


def test_it_is_inert_without_trusted_proxies() -> None:
    record = AccessRecord(proto="WEB")
    ran = []
    with HttpAuthGuard().attempt_credentials(
        _request(), record, "alice@example.com", "pw", record_success=True
    ):
        ran.append(True)
    assert ran == [True] and record.ip is None


def test_it_derives_the_client_ip_onto_the_record() -> None:
    guard, _limiter = _guard()
    record = AccessRecord(proto="WEB")
    with guard.attempt_credentials(_request(), record, "a@example.com", "pw", record_success=True):
        pass
    assert record.ip == CLIENT


def test_distinct_failures_block_the_address_and_the_body_no_longer_runs() -> None:
    guard, limiter = _guard()
    record = AccessRecord(proto="WEB")
    for _ in range(5):
        _fail(guard, record)
    assert _blocked(limiter)
    ran = []
    with (
        pytest.raises(SignInBlockedError),
        guard.attempt_credentials(
            _request(), record, "alice@example.com", "the-right-one", record_success=True
        ),
    ):
        ran.append(True)  # pragma: no cover - must not run
    assert ran == []
    assert not _blocked(limiter, OTHER)  # another address is unaffected


def test_a_block_is_an_auth_error_so_callers_may_treat_both_alike() -> None:
    assert issubclass(SignInBlockedError, SignInRefusedError)
    assert issubclass(SignInRefusedError, AuthError)


def test_a_repeated_bad_credential_is_refused_without_running_and_without_counting() -> None:
    guard, limiter = _guard()
    record = AccessRecord(proto="WEB")
    for _ in range(3):  # the same wrong password, over and over
        with (
            pytest.raises(AuthError),
            guard.attempt_credentials(
                _request(), record, "alice@example.com", "stale", record_success=True
            ),
        ):
            raise AuthError("wrong password")
    assert not _blocked(limiter)
    ran = []
    with (
        pytest.raises(SignInRefusedError) as raised,
        guard.attempt_credentials(
            _request(), record, "alice@example.com", "stale", record_success=True
        ),
    ):
        ran.append(True)  # pragma: no cover
    assert ran == [] and not isinstance(raised.value, SignInBlockedError)
    # the same password for a different user is a different credential
    with (
        pytest.raises(AuthError),
        guard.attempt_credentials(
            _request(), record, "bob@example.com", "stale", record_success=True
        ),
    ):
        raise AuthError("wrong password")


def test_the_username_is_canonicalised_like_every_other_surface() -> None:
    guard, limiter = _guard()
    record = AccessRecord(proto="WEB")
    for spelling in ("Alice@Example.com", "alice@example.com", " ALICE@EXAMPLE.COM"):
        with (
            pytest.raises(AuthError),
            guard.attempt_credentials(
                _request(), record, spelling.strip(), "same-password", record_success=True
            ),
        ):
            raise AuthError("wrong password")
    assert not _blocked(limiter)  # one credential, counted once


def test_success_with_record_success_resets_the_counter() -> None:
    guard, limiter = _guard()
    record = AccessRecord(proto="WEB")
    for _ in range(4):
        _fail(guard, record)
    with guard.attempt_credentials(
        _request(), record, "alice@example.com", "right", record_success=True
    ):
        pass
    for _ in range(4):  # a full budget again: four more do not block
        _fail(guard, record)
    assert not _blocked(limiter)


def test_success_without_record_success_leaves_the_counter_alone() -> None:
    """The password step of a two-step sign-in: a correct password must not wipe the failures."""
    guard, limiter = _guard()
    record = AccessRecord(proto="WEB")
    for _ in range(4):
        _fail(guard, record)
    with guard.attempt_credentials(
        _request(), record, "alice@example.com", "right", record_success=False
    ):
        pass
    _fail(guard, record)  # the fifth distinct failure still blocks
    assert _blocked(limiter)


def test_record_credentials_success_finishes_a_two_step_sign_in() -> None:
    guard, limiter = _guard()
    record = AccessRecord(proto="WEB")
    for _ in range(4):
        _fail(guard, record)
    with guard.attempt_credentials(
        _request(), record, "alice@example.com", "right", record_success=False
    ):
        pass
    guard.record_credentials_success(_request(), record, "alice@example.com")
    for _ in range(4):
        _fail(guard, record)
    assert not _blocked(limiter)


def test_record_credentials_success_forgets_the_users_remembered_bad_passwords() -> None:
    guard, limiter = _guard()
    record = AccessRecord(proto="WEB")
    with (
        pytest.raises(AuthError),
        guard.attempt_credentials(
            _request(), record, "alice@example.com", "old", record_success=True
        ),
    ):
        raise AuthError("wrong password")
    credential = limiter.credential("alice@example.com", "old", web=True)
    assert limiter.is_known_bad(CLIENT, credential)
    guard.record_credentials_success(_request(), record, "alice@example.com")
    assert not limiter.is_known_bad(CLIENT, credential)


def test_record_credentials_success_is_inert_without_trusted_proxies() -> None:
    record = AccessRecord(proto="WEB")
    HttpAuthGuard().record_credentials_success(_request(), record, "alice@example.com")
    assert record.ip is None


def test_a_server_fault_in_the_body_counts_nothing() -> None:
    guard, limiter = _guard()
    record = AccessRecord(proto="WEB")
    for _ in range(10):
        with (
            pytest.raises(RuntimeError),
            guard.attempt_credentials(
                _request(), record, "alice@example.com", f"pw-{next(_counter)}", record_success=True
            ),
        ):
            raise RuntimeError("database is locked")
    assert not _blocked(limiter)


def test_limiter_key_is_the_key_the_limiter_counts_under() -> None:
    """Audit A3: the web sign-in runs its checks one at a time per limiter key; the key is the
    limiter's own (an IPv6 address by its /64), and there is none when no limit applies."""
    guard, limiter = _guard()
    assert guard.limiter_key(_request(CLIENT)) == CLIENT == limiter.key_for(CLIENT)
    first, second = (
        guard.limiter_key(_request("2001:db8:1:2::1")),
        guard.limiter_key(_request("2001:db8:1:2:ffff::9")),
    )
    assert first == second == "2001:db8:1:2::/64"
    assert guard.limiter_key(_request("2001:db8:1:3::1")) != first
    assert guard.limiter_key(_request(None)) == "127.0.0.1"  # no X-Real-IP: the peer itself
    assert HttpAuthGuard().limiter_key(_request()) is None  # no trusted proxy: inert
    assert HttpAuthGuard(None, parse_trusted_proxies(["127.0.0.1"])).limiter_key(_request()) is None
    off = HttpAuthGuard(AuthRateLimiter(enabled=False), parse_trusted_proxies(["127.0.0.1"]))
    assert off.limiter_key(_request()) is None
