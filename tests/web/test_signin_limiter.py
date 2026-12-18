"""Web sign-in failures count in the ONE per-IP limiter EAS, EWS and SMTP share.

The web test server's TCP peer is 127.0.0.1, so "the proxy" is 127.0.0.1 and a client is whatever
``X-Real-IP`` says (without trusted proxies the guard is inert, so every test here sets them).
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import logging
import re
import threading
from collections.abc import AsyncIterator
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from pyexchangeserver import security
from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.httpguard import HttpAuthGuard, parse_trusted_proxies
from pyexchangeserver.store import User, WebSession, WebTotp, app_passwords, session_scope

from .harness import PASSWORD, WebFactory, WebHarness, sign_in, table_rows

CLIENT_A = "203.0.113.9"
CLIENT_B = "198.51.100.7"
ADDRESS = "alice@example.invalid"
_guesses = itertools.count()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def limiter() -> AuthRateLimiter:
    return AuthRateLimiter(clock=Clock())


@pytest_asyncio.fixture
async def world(
    make_web: WebFactory, limiter: AuthRateLimiter
) -> AsyncIterator[tuple[WebHarness, TestClient]]:
    """The web app and an EAS app over one database, one guard and one limiter."""
    guard = HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"]))
    harness = await make_web(signed_in=False, guard=guard)
    harness.add_user(ADDRESS)
    eas = TestClient(TestServer(build_eas_app(harness.factory, guard=guard)))
    await eas.start_server()
    try:
        yield harness, eas
    finally:
        await eas.close()


def _wrong() -> str:
    return f"wrong-{next(_guesses)}"


async def _web(harness: WebHarness, password: str, *, via: str = CLIENT_A, user: str = ADDRESS):  # noqa: ANN202
    return await sign_in(harness.browser(), user, password, headers={"X-Real-IP": via})


def _eas_url() -> str:
    query = build_base64_query(
        EasQuery(command="FolderSync", device_id="D1", device_type="T", protocol_version="16.1")
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


async def _eas(eas: TestClient, password: str, *, via: str = CLIENT_A) -> int:
    token = base64.b64encode(f"{ADDRESS}:{password}".encode()).decode()
    response = await eas.post(
        _eas_url(),
        data=b"x",
        headers={"Authorization": f"Basic {token}", "X-Real-IP": via},
    )
    await response.read()
    return response.status


def _spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = security.verify_password

    def spy(password_hash: str, password: str) -> bool:
        calls.append(password)
        return real(password_hash, password)

    monkeypatch.setattr(security, "verify_password", spy)
    return calls


async def test_web_failures_block_the_address_for_the_web_and_for_eas(
    world: tuple[WebHarness, TestClient], limiter: AuthRateLimiter
) -> None:
    harness, eas = world
    for _ in range(5):  # five DISTINCT wrong passwords: the threshold
        assert (await _web(harness, _wrong())).status == 401
    assert limiter.blocked_for(CLIENT_A) > 0
    # blocked on the web, whatever is typed ...
    blocked = await _web(harness, PASSWORD)
    assert blocked.status == 401 and "pyxweb" not in blocked.cookies
    # ... and on EAS, with the right password
    assert await _eas(eas, PASSWORD) == 401
    # another address is untouched on both
    assert (await _web(harness, PASSWORD, via=CLIENT_B)).status == 303
    assert await _eas(eas, PASSWORD, via=CLIENT_B) != 401


async def test_eas_failures_block_the_address_for_the_web(
    world: tuple[WebHarness, TestClient], limiter: AuthRateLimiter
) -> None:
    harness, eas = world
    for _ in range(5):
        assert await _eas(eas, _wrong()) == 401
    assert limiter.blocked_for(CLIENT_A) > 0
    response = await _web(harness, PASSWORD)  # the right password, from the blocked address
    assert response.status == 401 and "pyxweb" not in response.cookies
    assert table_rows(harness, WebSession) == []
    assert (await _web(harness, PASSWORD, via=CLIENT_B)).status == 303


async def test_failures_split_across_eas_and_the_web_add_up(
    world: tuple[WebHarness, TestClient], limiter: AuthRateLimiter
) -> None:
    harness, eas = world
    for _ in range(3):
        await _eas(eas, _wrong())
    for _ in range(2):
        await _web(harness, _wrong())
    assert limiter.blocked_for(CLIENT_A) > 0


async def test_a_blocked_address_costs_no_argon2_work_and_the_block_is_logged(
    world: tuple[WebHarness, TestClient],
    limiter: AuthRateLimiter,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness, _eas = world
    for _ in range(5):
        await _web(harness, _wrong())
    calls = _spy(monkeypatch)
    caplog.set_level(logging.WARNING)
    response = await _web(harness, PASSWORD)
    assert response.status == 401 and calls == []  # refused before any verification
    assert "blocked by the limiter" in caplog.text
    assert PASSWORD not in caplog.text and ADDRESS not in caplog.text  # no secrets in the log


async def test_the_same_wrong_password_repeated_never_blocks_and_is_checked_once(
    world: tuple[WebHarness, TestClient],
    limiter: AuthRateLimiter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only DISTINCT bad passwords count: a stale saved password retried ten times is one."""
    harness, _eas = world
    calls = _spy(monkeypatch)
    for _ in range(10):
        assert (await _web(harness, "stale-saved-password")).status == 401
    assert limiter.blocked_for(CLIENT_A) == 0
    assert calls == ["stale-saved-password"]  # the repeats were refused without a lookup or argon2
    assert (await _web(harness, PASSWORD)).status == 303  # the real password still works


async def test_unknown_users_count_when_the_guess_is_new(
    world: tuple[WebHarness, TestClient], limiter: AuthRateLimiter
) -> None:
    harness, _eas = world
    for i in range(5):
        await _web(harness, "same-password", user=f"nobody-{i}@example.invalid")
    assert limiter.blocked_for(CLIENT_A) > 0


async def test_a_success_resets_the_budget(
    world: tuple[WebHarness, TestClient], limiter: AuthRateLimiter
) -> None:
    harness, _eas = world
    for _ in range(4):
        await _web(harness, _wrong())
    assert (await _web(harness, PASSWORD)).status == 303
    for _ in range(4):  # the budget is whole again
        await _web(harness, _wrong())
    assert limiter.blocked_for(CLIENT_A) == 0


async def test_a_good_sign_in_makes_the_users_old_bad_password_checkable_again(
    world: tuple[WebHarness, TestClient], limiter: AuthRateLimiter
) -> None:
    harness, _eas = world
    await _web(harness, "old-password")
    credential = limiter.credential(ADDRESS, "old-password", web=True)
    assert limiter.is_known_bad(CLIENT_A, credential)
    await _web(harness, PASSWORD)  # success forgets the user's remembered failures
    assert not limiter.is_known_bad(CLIENT_A, credential)


async def test_an_enrolled_users_web_and_device_credentials_can_fail_on_the_other_surface(
    world: tuple[WebHarness, TestClient],
) -> None:
    harness, eas = world
    with session_scope(harness.factory) as session:
        user = session.query(User).filter_by(primary_address=ADDRESS).one()
        session.add(WebTotp(user_id=user.id, secret="JBSWY3DPEHPK3PXP"))
        session.flush()
        phone = app_passwords.issue(session, user, "Phone")
    # An old device retrying the mailbox password must leave the user able to sign in
    # from the same network to get its replacement.
    assert await _eas(eas, PASSWORD) == 401
    response = await _web(harness, PASSWORD)
    assert response.status == 303 and response.headers["Location"] == "/signin/code"
    assert (await _web(harness, phone)).status == 401
    assert await _eas(eas, phone) not in (401, 500)


async def test_without_trusted_proxies_the_guard_is_inert_and_the_form_still_works(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False, guard=HttpAuthGuard())
    harness.add_user(ADDRESS)
    for _ in range(8):
        assert (await _web(harness, _wrong())).status == 401
    assert (await _web(harness, PASSWORD)).status == 303  # never blocked: nothing is counted


# ---- simultaneous guesses are limited like sequential ones --------------------------


async def _form(browser, via: str) -> str:  # noqa: ANN001
    """The sign-in form's CSRF token for ``browser`` (and its pre-session cookie)."""
    page = await browser.get("/signin", headers={"X-Real-IP": via})
    found = re.search(r'name="csrf_token" value="([0-9a-f]+)"', await page.text())
    assert found
    return found.group(1)


async def _burst(harness: WebHarness, vias: list[str]) -> list[int]:
    """One wrong password from each of ``len(vias)`` browsers at the same moment."""
    browsers = [harness.browser() for _ in vias]
    tokens = [await _form(browser, via) for browser, via in zip(browsers, vias, strict=True)]
    results = await asyncio.gather(
        *(
            sign_in(
                browser,
                ADDRESS,
                _wrong(),
                token=token,
                fetch_form=False,
                headers={"X-Real-IP": via},
            )
            for browser, token, via in zip(browsers, tokens, vias, strict=True)
        )
    )
    return [r.status for r in results]


async def test_concurrent_wrong_passwords_are_limited_like_sequential_ones(
    world: tuple[WebHarness, TestClient],
    limiter: AuthRateLimiter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The limiter is checked when a sign-in arrives and the failure recorded after the argon2
    work: twenty guesses at once all passed the check and were all verified. Sequentially, only
    five would be."""
    harness, _eas = world
    calls = _spy(monkeypatch)
    statuses = await _burst(harness, [CLIENT_A] * 20)
    assert statuses == [401] * 20
    assert limiter.blocked_for(CLIENT_A) > 0
    assert len(calls) <= 5, f"{len(calls)} passwords were verified for one blocked-after-5 address"


async def test_the_addresses_of_one_ipv6_64_share_one_queue_and_one_budget(
    world: tuple[WebHarness, TestClient],
    limiter: AuthRateLimiter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, _eas = world
    calls = _spy(monkeypatch)
    vias = [f"2001:db8:1:2::{i:x}" for i in range(1, 13)]  # twelve addresses, one /64
    assert set(await _burst(harness, vias)) == {401}
    assert limiter.blocked_for("2001:db8:1:2::99") > 0
    assert len(calls) <= 5
    assert limiter.blocked_for("2001:db8:1:3::1") == 0  # the next /64 is untouched


async def test_one_addresss_queue_does_not_hold_up_another_address(
    world: tuple[WebHarness, TestClient],
) -> None:
    harness, _eas = world
    flood = asyncio.create_task(_burst(harness, [CLIENT_A] * 10))
    other = await _web(harness, PASSWORD, via=CLIENT_B)
    assert other.status == 303
    await flood


async def _app_with_queue(
    make_web: WebFactory, limiter: AuthRateLimiter, monkeypatch: pytest.MonkeyPatch, **bounds: int
) -> WebHarness:
    """A web app whose sign-in queue has the given bounds (``MAX_PER_KEY`` / ``MAX_TOTAL``,
    read when the app is built)."""
    from pyexchangeserver.web.core import turns

    for name, value in bounds.items():
        monkeypatch.setattr(turns, name, value)
    guard = HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"]))
    harness = await make_web(signed_in=False, guard=guard)
    harness.add_user(ADDRESS)
    return harness


async def test_a_full_queue_is_answered_like_a_block_without_argon2_or_a_failure(
    make_web: WebFactory,
    limiter: AuthRateLimiter,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With room for two per address, a burst of six verifies two; the other four are refused at
    once with the ordinary failure page and count nothing in the limiter."""
    harness = await _app_with_queue(make_web, limiter, monkeypatch, MAX_PER_KEY=2)
    release = threading.Event()
    started: list[str] = []
    real = security.verify_password

    def slow(password_hash: str, password: str) -> bool:
        started.append(password)
        release.wait(10)
        return real(password_hash, password)

    monkeypatch.setattr(security, "verify_password", slow)
    caplog.set_level(logging.WARNING)
    task = asyncio.create_task(_burst(harness, [CLIENT_A] * 6))
    for _ in range(200):  # until four answers are out: the refused ones
        await asyncio.sleep(0.05)
        if (
            "too many sign-ins from this address" in caplog.text
            and caplog.text.count("too many sign-ins from this address") >= 4
        ):
            break
    assert caplog.text.count("too many sign-ins from this address") == 4
    assert not task.done()  # two are still verifying, one waiting for the other
    release.set()
    assert await task == [401] * 6
    assert len(started) == 2
    assert limiter.blocked_for(CLIENT_A) == 0  # two real failures, none counted for the refused


async def test_the_total_queue_is_bounded_across_addresses(
    make_web: WebFactory, limiter: AuthRateLimiter, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await _app_with_queue(make_web, limiter, monkeypatch, MAX_TOTAL=3)
    release = threading.Event()
    started: list[str] = []
    real = security.verify_password

    def slow(password_hash: str, password: str) -> bool:
        started.append(password)
        release.wait(10)
        return real(password_hash, password)

    monkeypatch.setattr(security, "verify_password", slow)
    vias = [f"203.0.113.{i}" for i in range(20, 26)]  # six addresses, three places
    task = asyncio.create_task(_burst(harness, vias))
    for _ in range(200):
        await asyncio.sleep(0.05)
        if len(started) >= 2:
            break
    await asyncio.sleep(0.3)
    release.set()
    assert await task == [401] * 6
    assert len(started) == 3  # only the three that got a place were verified
