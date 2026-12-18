"""Two-step sign-in over HTTP -- the code page, pending sign-ins, the per-user budget,
the shared IP limiter staying out of it, ``PYEXCHANGE_WEB_REQUIRE_TOTP`` and the Settings page."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp import ClientSession
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import update

from pyexchangeserver.authlimit import AuthRateLimiter, Credential
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.httpguard import HttpAuthGuard, parse_trusted_proxies
from pyexchangeserver.store import (
    User,
    WebPending,
    WebSession,
    WebTotp,
    app_passwords,
    session_scope,
)
from pyexchangeserver.web.core import totp
from pyexchangeserver.web.core.auth import ENDED_NOTICE, TIMED_OUT_NOTICE
from pyexchangeserver.web.core.components.signin import CODE_FAILURE_MESSAGE

from .harness import (
    ORIGIN,
    PASSWORD,
    TotpSetup,
    WebFactory,
    WebHarness,
    WebUser,
    add_totp,
    current_code,
    dev_config,
    sign_in,
    submit_code,
    table_rows,
)
from .helpers import assert_clean_markup

ADDRESS = "alice@example.invalid"
CLIENT_A = "203.0.113.9"
WRONG = "000000"
_RECOVERY = re.compile(r"[A-Z2-7]{4}(?:-[A-Z2-7]{4}){3}")


async def _world(make_web: WebFactory, **kwargs) -> tuple[WebHarness, WebUser, TotpSetup]:  # noqa: ANN003
    harness = await make_web(signed_in=False, **kwargs)
    user = harness.add_user(ADDRESS)
    return harness, user, add_totp(harness.factory, user)


async def _to_code_page(
    harness: WebHarness,
    browser: ClientSession | None = None,
    **kwargs,  # noqa: ANN003
) -> ClientSession:
    """A browser that passed the password step and holds a pending sign-in."""
    browser = browser or harness.browser()
    response = await sign_in(browser, ADDRESS, PASSWORD, **kwargs)
    assert response.status == 303 and response.headers["Location"] == "/signin/code"
    return browser


def _pending(harness: WebHarness) -> list:  # noqa: ANN401, type: ignore[type-arg]
    return table_rows(harness, WebPending)


def _totp(harness: WebHarness):  # noqa: ANN202
    (row,) = table_rows(harness, WebTotp)
    return row


# ---- the happy path ------------------------------------------------------------------------


async def test_a_right_password_leads_to_the_code_page_not_a_session(make_web: WebFactory) -> None:
    harness, user, _setup = await _world(make_web)
    browser = harness.browser()
    response = await sign_in(browser, ADDRESS, PASSWORD, keep=True)
    assert response.status == 303 and response.headers["Location"] == "/signin/code"
    assert "pyxweb" not in response.cookies and "pyxpend" in response.cookies
    assert table_rows(harness, WebSession) == []
    (pending,) = _pending(harness)
    assert pending.user_id == user.user_id and pending.keep is True and pending.attempts == 0
    assert pending.expires_at - pending.created_at == timedelta(minutes=5)
    page = await browser.get("/signin/code")
    text = await page.text()
    assert page.status == 200 and 'name="code"' in text and 'autocomplete="one-time-code"' in text
    assert_clean_markup(text)
    home = await browser.get("/", allow_redirects=False)  # still no session
    assert home.status == 303 and home.headers["Location"].startswith("/signin")


async def test_a_right_code_makes_the_session_and_removes_the_pending_row(
    make_web: WebFactory,
) -> None:
    harness, _user, setup = await _world(make_web)
    browser = await _to_code_page(harness, keep=True)
    response = await submit_code(browser, current_code(setup.secret))
    assert response.status == 303 and response.headers["Location"] == "/"
    assert "pyxweb" in response.cookies
    assert (
        response.cookies["pyxweb"]["httponly"] and response.cookies["pyxweb"]["samesite"] == "Lax"
    )
    assert response.cookies["pyxpend"].value == "" and response.cookies["pyxpre"].value == ""
    assert _pending(harness) == []
    (session,) = table_rows(harness, WebSession)
    assert session.keep is True  # "keep me signed in" survived the second step
    assert (await browser.get("/settings")).status == 200  # and the session works


async def test_the_next_page_survives_the_second_step(make_web: WebFactory) -> None:
    harness, _user, setup = await _world(make_web)
    browser = await _to_code_page(harness, next_path="/settings")
    (pending,) = _pending(harness)
    assert pending.next == "/settings"
    response = await submit_code(browser, current_code(setup.secret))
    assert response.status == 303 and response.headers["Location"] == "/settings"


async def test_a_code_from_the_step_before_or_after_is_accepted(make_web: WebFactory) -> None:
    harness, _user, setup = await _world(make_web)
    browser = await _to_code_page(harness)
    response = await submit_code(browser, current_code(setup.secret, 1))
    assert response.status == 303 and response.headers["Location"] == "/"
    other = await _to_code_page(harness)  # step + 1 was used; step - 1 is older: refused
    assert (await submit_code(other, current_code(setup.secret, -1))).status == 401


async def test_the_second_step_works_for_an_alias(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    user = harness.add_user(ADDRESS, aliases=["ali@example.invalid"])
    setup = add_totp(harness.factory, user)
    browser = harness.browser()
    response = await sign_in(browser, "ALI@example.invalid", PASSWORD)
    assert response.headers["Location"] == "/signin/code"
    done = await submit_code(browser, current_code(setup.secret))
    assert done.status == 303 and len(table_rows(harness, WebSession)) == 1


async def test_a_user_without_two_step_signs_in_with_the_password_alone(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    harness.add_user(ADDRESS)
    response = await sign_in(harness.browser(), ADDRESS, PASSWORD)
    assert response.status == 303 and response.headers["Location"] == "/"
    assert "pyxweb" in response.cookies and _pending(harness) == []


async def test_the_code_page_without_a_pending_sign_in_goes_back_to_sign_in(
    make_web: WebFactory,
) -> None:
    harness, _user, _setup = await _world(make_web)
    browser = harness.browser()
    assert (await browser.get("/signin/code", allow_redirects=False)).headers[
        "Location"
    ] == "/signin"
    response = await submit_code(browser, "123456")
    assert response.status == 303 and response.headers["Location"] == "/signin"
    assert table_rows(harness, WebSession) == []


async def test_the_code_form_needs_its_csrf_token_and_origin(make_web: WebFactory) -> None:
    harness, _user, setup = await _world(make_web)
    browser = await _to_code_page(harness)
    code = current_code(setup.secret)
    wrong_origin = await submit_code(browser, code, origin="http://evil.example")
    assert wrong_origin.status == 403
    no_token = await browser.post(
        "/signin/code", data={"code": code}, headers={"Origin": ORIGIN}, allow_redirects=False
    )
    assert no_token.status == 403
    assert table_rows(harness, WebSession) == [] and len(_pending(harness)) == 1


# ---- wrong codes -----------------------------------------------------------------------------


async def test_five_wrong_codes_end_the_pending_sign_in(make_web: WebFactory) -> None:
    harness, _user, setup = await _world(make_web)
    browser = await _to_code_page(harness)
    for attempt in range(4):
        response = await submit_code(browser, WRONG)
        assert response.status == 401 and CODE_FAILURE_MESSAGE in await response.text(), attempt
    assert _pending(harness)[0].attempts == 4
    ended = await submit_code(browser, WRONG)
    assert ended.status == 401 and ENDED_NOTICE in await ended.text()
    assert 'name="password"' in await ended.text()  # back at the password form
    assert _pending(harness) == []
    # the pending sign-in is gone: a right code does not finish it
    after = await submit_code(browser, current_code(setup.secret))
    assert after.status == 303 and after.headers["Location"].startswith("/signin")
    assert table_rows(harness, WebSession) == []


async def test_three_rounds_of_password_and_wrong_codes_lock_the_user(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture
) -> None:
    harness, _user, setup = await _world(make_web)
    caplog.set_level(logging.WARNING)
    results: list[int] = []
    for _ in range(2):  # 5 + 5 wrong codes: the 10th locks
        browser = await _to_code_page(harness)  # the password was right every time
        for _ in range(5):
            response = await submit_code(browser, WRONG)
            results.append(response.status)
    assert results[-1] == 429 and "locked" in (await response.text()).lower()
    assert _totp(harness).locked_until is not None and _pending(harness) == []
    assert "web two-step locked for alice@example.invalid from" in caplog.text
    # round three: the password is right, the user is locked all the same, and no code is asked for
    browser = harness.browser()
    response = await sign_in(browser, ADDRESS, PASSWORD)
    assert response.status == 429 and _pending(harness) == []
    assert "pyxpend" not in response.cookies and "pyxweb" not in response.cookies
    assert "Two-step sign-in is locked" in await response.text()
    # not even the right code helps (there is no pending sign-in to give it to)
    done = await submit_code(browser, current_code(setup.secret))
    assert done.status == 303 and table_rows(harness, WebSession) == []


async def test_a_lock_ends_and_a_right_code_signs_in_again(make_web: WebFactory) -> None:
    harness, _user, setup = await _world(make_web)
    for _ in range(2):
        browser = await _to_code_page(harness)
        for _ in range(5):
            await submit_code(browser, WRONG)
    with session_scope(harness.factory) as session:  # the lock has run out
        session.execute(
            update(WebTotp).values(locked_until=datetime.now(UTC) - timedelta(seconds=1))
        )
    browser = await _to_code_page(harness)
    done = await submit_code(browser, current_code(setup.secret))
    assert done.status == 303 and done.headers["Location"] == "/"
    row = _totp(harness)
    assert row.lock_level == 0 and row.fail_count == 0


async def test_a_wrong_code_after_a_right_password_is_logged_without_secrets(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture
) -> None:
    harness, _user, setup = await _world(make_web)
    caplog.set_level(logging.WARNING)
    browser = await _to_code_page(harness)
    await submit_code(browser, "135790")
    assert "wrong code after a correct password for alice@example.invalid" in caplog.text
    for secret in ("135790", setup.secret, PASSWORD):
        assert secret not in caplog.text


# ---- the code can be used once ---------------------------------------------------------------


async def test_a_code_cannot_be_used_twice(make_web: WebFactory) -> None:
    harness, _user, setup = await _world(make_web)
    code = current_code(setup.secret)
    first = await _to_code_page(harness)
    assert (await submit_code(first, code)).status == 303
    second = await _to_code_page(harness)
    assert (await submit_code(second, code)).status == 401  # the same code, a new sign-in


async def test_two_concurrent_submissions_of_one_code_one_wins(make_web: WebFactory) -> None:
    harness, _user, setup = await _world(make_web)
    code = current_code(setup.secret)
    browsers = [await _to_code_page(harness) for _ in range(2)]
    answers = await asyncio.gather(*(submit_code(b, code) for b in browsers))
    assert sorted(a.status for a in answers) == [303, 401]
    assert len(table_rows(harness, WebSession)) == 1


async def test_a_recovery_code_signs_in_once(make_web: WebFactory) -> None:
    harness, _user, setup = await _world(make_web)
    recovery = setup.recovery_codes[0]
    first = await _to_code_page(harness)
    assert (await submit_code(first, recovery.lower())).status == 303
    second = await _to_code_page(harness)
    assert (await submit_code(second, recovery)).status == 401
    third = await _to_code_page(harness)
    assert (await submit_code(third, setup.recovery_codes[1].replace("-", ""))).status == 303


async def test_recovery_codes_count_in_the_same_budget(make_web: WebFactory) -> None:
    harness, _user, _setup = await _world(make_web)
    for _ in range(2):
        browser = await _to_code_page(harness)
        for i in range(5):
            await submit_code(browser, f"AAAA-BBBB-CCCC-DD{i}{i}")
    assert _totp(harness).locked_until is not None


# ---- pending expiry and single use ------------------------------------------------------------


async def test_an_expired_pending_sign_in_is_refused(make_web: WebFactory) -> None:
    harness, _user, setup = await _world(make_web)
    browser = await _to_code_page(harness)
    with session_scope(harness.factory) as session:
        session.execute(
            update(WebPending).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    assert (await browser.get("/signin/code", allow_redirects=False)).headers[
        "Location"
    ] == "/signin"
    response = await submit_code(browser, current_code(setup.secret))
    assert response.status == 401 and TIMED_OUT_NOTICE in await response.text()
    assert table_rows(harness, WebSession) == [] and _pending(harness) == []


async def test_the_pending_cookie_is_single_use(make_web: WebFactory) -> None:
    harness, _user, setup = await _world(make_web)
    browser = await _to_code_page(harness)
    pend = next(c for c in browser.cookie_jar if c.key == "pyxpend").value
    pre = next(c for c in browser.cookie_jar if c.key == "pyxpre").value
    assert (await submit_code(browser, current_code(setup.secret))).status == 303
    # someone replays the pending cookie they copied
    thief = harness.browser()
    response = await submit_code(
        thief,
        current_code(setup.secret, 1),
        headers={"Cookie": f"pyxpend={pend}; pyxpre={pre}"},
    )
    assert response.status == 401 and TIMED_OUT_NOTICE in await response.text()
    assert len(table_rows(harness, WebSession)) == 1  # only the first sign-in made one


async def test_a_new_password_step_replaces_the_browsers_old_pending_row(
    make_web: WebFactory,
) -> None:
    harness, _user, _setup = await _world(make_web)
    browser = await _to_code_page(harness)
    await _to_code_page(harness, browser)
    assert len(_pending(harness)) == 1


async def test_the_cookies_are_host_prefixed_secure_and_http_only_outside_dev(
    make_web: WebFactory,
) -> None:
    origin = "https://webmail.example"
    harness, _user, setup = await _world(
        make_web, config=dev_config(web_dev=False, web_origin=origin)
    )
    assert harness.names.pending == "__Host-pyxpend" and harness.names.secure
    browser = harness.browser()
    page = await browser.get("/signin")
    pre_cookie = next(h for h in page.headers.getall("Set-Cookie") if h.startswith("__Host-pyxpre"))
    pre = pre_cookie.split(";")[0]
    token = re.search(r'name="csrf_token" value="([0-9a-f]+)"', await page.text())
    assert token
    response = await sign_in(
        browser,
        ADDRESS,
        PASSWORD,
        origin=origin,
        headers={"Cookie": pre},
        token=token.group(1),
        fetch_form=False,
    )
    assert response.status == 303
    pend_cookie = next(h for h in response.headers.getall("Set-Cookie") if "pyxpend" in h)
    assert pend_cookie.startswith("__Host-pyxpend=")
    for attribute in ("Secure", "HttpOnly", "Path=/", "SameSite=Lax"):
        assert attribute in pend_cookie
    assert "Domain" not in pend_cookie
    pend = pend_cookie.split(";")[0]
    done = await browser.post(
        "/signin/code",
        data={"csrf_token": token.group(1), "code": current_code(setup.secret)},
        headers={"Cookie": f"{pre}; {pend}", "Origin": origin},
        allow_redirects=False,
    )
    assert done.status == 303
    session_cookie = next(h for h in done.headers.getall("Set-Cookie") if "pyxweb" in h)
    assert session_cookie.startswith("__Host-pyxweb=") and "Secure" in session_cookie


# ---- the shared IP limiter -------------------------------------------------------------------


class Clock:
    def __call__(self) -> float:
        return 1000.0


@pytest_asyncio.fixture
async def limited(
    make_web: WebFactory,
) -> AsyncIterator[tuple[WebHarness, TestClient, AuthRateLimiter, TotpSetup]]:
    """The web app and an EAS app over one database, one guard and one limiter (alice: two-step)."""
    limiter = AuthRateLimiter(clock=Clock())
    guard = HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"]))
    harness = await make_web(signed_in=False, guard=guard)
    user = harness.add_user(ADDRESS)
    setup = add_totp(harness.factory, user)
    eas = TestClient(TestServer(build_eas_app(harness.factory, guard=guard)))
    await eas.start_server()
    try:
        yield harness, eas, limiter, setup
    finally:
        await eas.close()


async def _eas_status(eas: TestClient, password: str) -> int:
    token = base64.b64encode(f"{ADDRESS}:{password}".encode()).decode()
    query = build_base64_query(
        EasQuery(command="FolderSync", device_id="D1", device_type="T", protocol_version="16.1")
    )
    response = await eas.post(
        f"{EAS_PATH}?{quote(query, safe='')}",
        data=b"x",
        headers={"Authorization": f"Basic {token}", "X-Real-IP": CLIENT_A},
    )
    await response.read()
    return response.status


async def test_wrong_codes_never_block_the_address_for_eas(
    limited: tuple[WebHarness, TestClient, AuthRateLimiter, TotpSetup],
) -> None:
    harness, eas, limiter, _setup = limited
    user_id = _totp(harness).user_id
    with session_scope(harness.factory) as session:
        user = session.get(User, user_id)
        assert user is not None
        phone_password = app_passwords.issue(session, user, "Phone")
    headers = {"X-Real-IP": CLIENT_A}
    for _ in range(2):  # ten wrong codes in all, from one address, passwords right each time
        browser = harness.browser()
        await sign_in(browser, ADDRESS, PASSWORD, headers=headers)
        for _ in range(5):
            await submit_code(browser, WRONG, headers=headers)
    assert _totp(harness).locked_until is not None  # the USER is locked ...
    assert limiter.blocked_for(CLIENT_A) == 0  # ... the ADDRESS is not
    assert await _eas_status(eas, PASSWORD) == 401
    assert await _eas_status(eas, phone_password) != 401  # the phone still signs in


async def test_the_password_step_does_not_reset_the_ip_budget_and_the_code_step_does(
    limited: tuple[WebHarness, TestClient, AuthRateLimiter, TotpSetup],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, _eas, limiter, setup = limited
    headers = {"X-Real-IP": CLIENT_A}
    successes: list[object] = []
    real = limiter.record_success

    def spy(ip: str | None, credential: Credential | None = None) -> None:
        successes.append(ip)
        real(ip, credential)

    monkeypatch.setattr(limiter, "record_success", spy)
    for n in range(4):  # four distinct wrong passwords: one short of the threshold
        await sign_in(harness.browser(), ADDRESS, f"wrong-{n}", headers=headers)
    browser = harness.browser()
    await sign_in(browser, ADDRESS, PASSWORD, headers=headers)
    assert successes == []  # the right password alone resets nothing ...
    await sign_in(harness.browser(), ADDRESS, "wrong-fifth", headers=headers)
    assert limiter.blocked_for(CLIENT_A) > 0  # ... so the fifth failure still blocks
    # a second address: password, then a wrong code (no limiter effect), then the right code
    other = {"X-Real-IP": "198.51.100.7"}
    second = harness.browser()
    await sign_in(second, ADDRESS, PASSWORD, headers=other)
    await submit_code(second, WRONG, headers=other)
    assert successes == []
    done = await submit_code(second, current_code(setup.secret), headers=other)
    assert done.status == 303
    assert successes == ["198.51.100.7"]  # recorded when the whole sign-in completed


# ---- PYEXCHANGE_WEB_REQUIRE_TOTP --------------------------------------------------------------


async def _setup_secret(page_text: str) -> str:
    found = re.search(r'name="secret" value="([A-Z2-7]+)"', page_text)
    assert found
    return found.group(1)


async def test_required_two_step_sends_a_user_without_it_to_setup_and_nothing_else_opens(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False, config=dev_config(web_require_totp=True))
    user = harness.add_user(ADDRESS)
    browser = harness.browser()
    response = await sign_in(browser, ADDRESS, PASSWORD)
    assert response.status == 303 and "pyxweb" in response.cookies  # the password opens a session
    for path in ("/", "/settings", "/mail"):
        answer = await browser.get(path, allow_redirects=False)
        assert answer.status == 303, path
        assert answer.headers["Location"] == "/settings/two-step", path
    post = await browser.post("/settings/browsers/signout-others", allow_redirects=False)
    assert post.status == 303 and post.headers["Location"] == "/settings/two-step"
    htmx = await browser.get("/", headers={"HX-Request": "true"}, allow_redirects=False)
    assert htmx.status == 204 and htmx.headers["HX-Redirect"] == "/settings/two-step"
    setup_page = await browser.get("/settings/two-step", allow_redirects=False)
    assert setup_page.status == 200 and "required" in (await setup_page.text()).lower()
    secret = await _setup_secret(await setup_page.text())
    # the static files still load (the setup page needs its stylesheet)
    stylesheet = re.search(r'href="(/static/[^"]+\.css)"', await setup_page.text())
    assert stylesheet and (await browser.get(stylesheet.group(1))).status == 200
    token = await harness.csrf_token(browser)  # follows the redirect to the setup page
    wrong = await browser.post(
        "/settings/two-step/enable",
        data={"csrf_token": token, "secret": secret, "code": WRONG},
        headers={"Origin": ORIGIN},
        allow_redirects=False,
    )
    assert wrong.status == 422
    assert (await browser.get("/", allow_redirects=False)).status == 303  # still shut
    done = await browser.post(
        "/settings/two-step/enable",
        data={"csrf_token": token, "secret": secret, "code": current_code(secret)},
        headers={"Origin": ORIGIN},
        allow_redirects=False,
    )
    assert done.status == 200 and len(_RECOVERY.findall(await done.text())) == 10
    assert (await browser.get("/settings", allow_redirects=False)).status == 200  # open now
    assert len(table_rows(harness, WebTotp)) == 1 and user.user_id == _totp(harness).user_id


async def test_required_two_step_cannot_be_turned_off_but_a_user_with_it_signs_in_normally(
    make_web: WebFactory,
) -> None:
    harness, user, setup = await _world(make_web, config=dev_config(web_require_totp=True))
    browser = await _to_code_page(harness)
    assert (await submit_code(browser, current_code(setup.secret))).status == 303
    assert (await browser.get("/settings", allow_redirects=False)).status == 200
    token = await harness.csrf_token(browser)
    page = await (await browser.get("/settings/two-step")).text()
    assert "Turn off" not in page and "cannot be turned off" in page
    response = await browser.post(
        "/settings/two-step/disable",
        data={"csrf_token": token, "password": PASSWORD, "code": current_code(setup.secret, 1)},
        headers={"Origin": ORIGIN},
        allow_redirects=False,
    )
    assert response.status == 403 and _totp(harness).user_id == user.user_id


async def test_two_step_is_not_required_when_the_setting_is_off(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    harness.add_user(ADDRESS)
    browser = harness.browser()
    await sign_in(browser, ADDRESS, PASSWORD)
    assert (await browser.get("/settings", allow_redirects=False)).status == 200


# ---- Settings -> Two-step sign-in ---------------------------------------------------------------


async def _signed_in(make_web: WebFactory) -> tuple[WebHarness, ClientSession, str]:
    harness = await make_web(signed_in=False)
    user = harness.add_user(ADDRESS)
    browser = harness.browser(user)
    return harness, browser, await harness.csrf_token(browser)


async def _enable(browser: ClientSession, token: str, secret: str, code: str):  # noqa: ANN202
    return await browser.post(
        "/settings/two-step/enable",
        data={"csrf_token": token, "secret": secret, "code": code},
        headers={"Origin": ORIGIN},
        allow_redirects=False,
    )


async def test_the_setup_page_shows_a_qr_code_and_the_secret_and_no_style(
    make_web: WebFactory,
) -> None:
    _harness, browser, _token = await _signed_in(make_web)
    page = await browser.get("/settings/two-step")
    text = await page.text()
    assert page.status == 200
    secret = await _setup_secret(text)
    assert "<svg" in text and 'role="img"' in text
    assert totp.group_secret(secret) in text  # the secret as text
    assert "app password" in text and "iPhone" in text and "Mac" in text
    assert "Exchange" in text and "SMTP" in text
    assert_clean_markup(text)
    assert "style=" not in text and "<style" not in text.lower()
    assert 'autocomplete="one-time-code"' in text


async def test_setup_confirms_with_a_code_and_shows_ten_recovery_codes_once(
    make_web: WebFactory,
) -> None:
    harness, browser, token = await _signed_in(make_web)
    secret = await _setup_secret(await (await browser.get("/settings/two-step")).text())
    wrong = await _enable(browser, token, secret, WRONG)
    assert wrong.status == 422 and "not right" in await wrong.text()
    assert await _setup_secret(await wrong.text()) == secret  # the same QR code stays
    assert table_rows(harness, WebTotp) == []
    done = await _enable(browser, token, secret, current_code(secret))
    text = await done.text()
    codes = _RECOVERY.findall(text)
    assert done.status == 200 and len(codes) == 10 and len(set(codes)) == 10
    assert_clean_markup(text)
    assert "only now" in text
    assert 'href="/settings/app-passwords"' in text
    row = _totp(harness)
    assert row.secret == secret
    assert all(code not in row.recovery_hashes for code in codes)  # only hashes are kept
    # the codes are not shown again
    again = await (await browser.get("/settings/two-step")).text()
    assert not _RECOVERY.findall(again)
    assert "Recovery codes left: 10" in again
    assert "Turn off two-step sign-in" in again
    assert "Set up" not in (await (await browser.get("/settings")).text())
    # and a recovery code from that page signs in
    other = harness.browser()
    await sign_in(other, ADDRESS, PASSWORD)
    assert (await submit_code(other, codes[0])).status == 303


async def test_setup_refuses_a_forged_secret_and_an_account_that_already_has_two_step(
    make_web: WebFactory,
) -> None:
    harness, browser, token = await _signed_in(make_web)
    bad = await _enable(browser, token, "not-a-secret", "123456")
    assert bad.status == 303 and bad.headers["Location"] == "/settings/two-step"
    assert table_rows(harness, WebTotp) == []
    secret = totp.new_secret()
    assert (await _enable(browser, token, secret, current_code(secret))).status == 200
    other = totp.new_secret()
    again = await _enable(browser, token, other, current_code(other))
    assert again.status == 303 and _totp(harness).secret == secret


async def test_the_settings_page_links_to_two_step(make_web: WebFactory) -> None:
    _harness, browser, _token = await _signed_in(make_web)
    text = await (await browser.get("/settings")).text()
    assert 'href="/settings/two-step"' in text and "Two-step sign-in" in text
    assert "It is off." in text


async def test_turning_off_needs_the_password_and_a_current_code(make_web: WebFactory) -> None:
    harness, browser, token = await _signed_in(make_web)
    secret = totp.new_secret()
    await _enable(browser, token, secret, current_code(secret))

    async def disable(password: str, code: str):  # noqa: ANN202
        return await browser.post(
            "/settings/two-step/disable",
            data={"csrf_token": token, "password": password, "code": code},
            headers={"Origin": ORIGIN},
            allow_redirects=False,
        )

    fresh = current_code(secret, 1)
    assert (await disable("wrong password", fresh)).status == 422  # right code, wrong password
    assert (await disable(PASSWORD, WRONG)).status == 422  # right password, wrong code
    assert _totp(harness).fail_count == 1  # the wrong code counted in the user's budget
    assert len(table_rows(harness, WebTotp)) == 1
    done = await disable(PASSWORD, fresh)
    assert done.status == 303 and done.headers["Location"] == "/settings/two-step"
    assert table_rows(harness, WebTotp) == []
    assert "Turn on two-step sign-in" in await (await browser.get("/settings/two-step")).text()
    # with two-step off the password signs in again
    other = harness.browser()
    assert (await sign_in(other, ADDRESS, PASSWORD)).headers["Location"] == "/"


async def test_settings_two_step_needs_a_session_and_its_csrf_token(make_web: WebFactory) -> None:
    harness, browser, token = await _signed_in(make_web)
    anonymous = harness.browser()
    assert (await anonymous.get("/settings/two-step", allow_redirects=False)).status == 303
    secret = totp.new_secret()
    no_token = await browser.post(
        "/settings/two-step/enable",
        data={"secret": secret, "code": current_code(secret)},
        headers={"Origin": ORIGIN},
        allow_redirects=False,
    )
    assert no_token.status == 403 and table_rows(harness, WebTotp) == []


# ---- enrolling ends the user's other sessions ---------------------------------------


async def test_required_two_step_a_password_only_session_is_not_upgraded_by_enrolment(
    make_web: WebFactory,
) -> None:
    """REQUIRE_TOTP: the owner and an attacker who knows only the password both sign in before the
    owner has set up two-step. Both sessions are gated to the setup page. When the owner enrols
    from their own browser, the attacker's session -- which never presented a second factor --
    must not open the mailbox (the gate asks whether the USER has two-step, not whether THIS
    session passed the second step)."""
    harness = await make_web(signed_in=False, config=dev_config(web_require_totp=True))
    harness.add_user(ADDRESS)
    owner, attacker = harness.browser(), harness.browser()
    assert (await sign_in(attacker, ADDRESS, PASSWORD, keep=True)).status == 303
    assert (await sign_in(owner, ADDRESS, PASSWORD)).status == 303
    for browser in (owner, attacker):
        gated = await browser.get("/mail", allow_redirects=False)
        assert gated.status == 303 and gated.headers["Location"] == "/settings/two-step"
    secret = await _setup_secret(await (await owner.get("/settings/two-step")).text())
    token = await harness.csrf_token(owner)
    done = await _enable(owner, token, secret, current_code(secret))
    assert done.status == 200
    after = await attacker.get("/mail", allow_redirects=False)
    assert after.status == 303 and after.headers["Location"].startswith("/signin")
    assert len(table_rows(harness, WebSession)) == 1  # the owner's, which just proved a code
    assert (await owner.get("/mail", allow_redirects=False)).status == 200


async def test_turning_two_step_on_ends_the_users_other_sessions(make_web: WebFactory) -> None:
    """Optional mode: a session made with the password alone must not outlive the enrolment."""
    harness = await make_web(signed_in=False)
    user = harness.add_user(ADDRESS)
    bystander = harness.add_user("bob@example.invalid")
    owner, other = harness.browser(user), harness.browser(user, keep=True)
    others_session = harness.browser(bystander)
    secret = await _setup_secret(await (await owner.get("/settings/two-step")).text())
    done = await _enable(owner, await harness.csrf_token(owner), secret, current_code(secret))
    assert done.status == 200
    assert (await other.get("/settings", allow_redirects=False)).status == 303
    assert (await owner.get("/settings", allow_redirects=False)).status == 200
    assert (await others_session.get("/settings", allow_redirects=False)).status == 200


async def test_a_wrong_enrolment_code_ends_nothing(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    user = harness.add_user(ADDRESS)
    owner, other = harness.browser(user), harness.browser(user)
    secret = await _setup_secret(await (await owner.get("/settings/two-step")).text())
    wrong = await _enable(owner, await harness.csrf_token(owner), secret, WRONG)
    assert wrong.status == 422
    assert (await other.get("/settings", allow_redirects=False)).status == 200


async def test_totp_reset_and_session_revoke_end_the_sessions_and_pending_sign_ins(
    make_web: WebFactory,
) -> None:
    """``pyexchange-admin web-totp-reset``: two-step off, sessions and pending
    sign-ins gone; then the first password-only session is gated and enrolment ends it again."""
    import argparse

    from pyexchangeserver.admin.cli import cmd_web_totp_reset

    harness, user, _setup = await _world(
        make_web, config=dev_config(web_dev=True, web_require_totp=True)
    )
    pending_browser = await _to_code_page(harness)
    signed_in = harness.browser(user)
    assert (await signed_in.get("/settings", allow_redirects=False)).status == 200
    assert len(_pending(harness)) == 1
    cmd_web_totp_reset(
        dev_config(database_url=str(harness.write_engine.url)),
        argparse.Namespace(address=ADDRESS),
    )
    assert table_rows(harness, WebTotp) == [] and _pending(harness) == []
    assert (await signed_in.get("/settings", allow_redirects=False)).status == 303
    assert (await pending_browser.get("/signin/code", allow_redirects=False)).status == 303


# ---- a pending sign-in does not survive a password change ---------------------------


async def test_a_pending_sign_in_does_not_survive_a_password_change(make_web: WebFactory) -> None:
    """The password step used the OLD password; the admin then changes it (``set-password``, the
    documented way to end web sessions). The code step must not make a session from it."""
    from pyexchangeserver import security

    harness, user, setup = await _world(make_web)
    browser = await _to_code_page(harness)
    with session_scope(harness.factory) as session:
        session.execute(
            update(User)
            .where(User.id == user.user_id)
            .values(password_hash=security.hash_password("a brand new password"))
        )
    answer = await submit_code(browser, current_code(setup.secret))
    assert answer.status == 401 and TIMED_OUT_NOTICE in await answer.text()
    assert (await browser.get("/settings", allow_redirects=False)).status == 303
    assert table_rows(harness, WebSession) == [] and _pending(harness) == []
    # the new password signs in normally, and the code was not spent
    fresh = harness.browser()
    assert (await sign_in(fresh, ADDRESS, "a brand new password")).status == 303
    assert (await submit_code(fresh, current_code(setup.secret))).status == 303
    assert (await fresh.get("/settings", allow_redirects=False)).status == 200
