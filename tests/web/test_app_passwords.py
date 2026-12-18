"""Managing per-device passwords in webmail Settings."""

from __future__ import annotations

import pytest
from aiohttp import ClientResponse, ClientSession

from pyexchangeserver.store import User, WebTotp, app_passwords, session_scope
from pyexchangeserver.store.models import AppPassword
from pyexchangeserver.web.core.auth import LoginCandidate, SignIn

from .harness import (
    ORIGIN,
    PASSWORD,
    TotpSetup,
    WebFactory,
    WebHarness,
    add_totp,
    current_code,
    sign_in,
    table_rows,
)
from .helpers import assert_clean_markup, parse

PATH = "/settings/app-passwords"
REVOKE = f"{PATH}/revoke"
ADDRESS = "alice@example.invalid"


async def _enrolled(
    make_web: WebFactory,
) -> tuple[WebHarness, ClientSession, str, TotpSetup]:
    harness = await make_web(signed_in=False)
    user = harness.add_user(ADDRESS)
    setup = add_totp(harness.factory, user)
    browser = harness.browser(user)
    return harness, browser, await harness.csrf_token(browser), setup


async def _post(browser: ClientSession, path: str, token: str, **data: str) -> ClientResponse:
    return await browser.post(
        path,
        data={"csrf_token": token, "password": PASSWORD, **data},
        headers={"Origin": ORIGIN},
        allow_redirects=False,
    )


async def test_two_step_is_required(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    browser = harness.browser(harness.add_user(ADDRESS))
    token = await harness.csrf_token(browser)
    assert PATH not in await (await browser.get("/settings")).text()
    assert (await browser.get(PATH)).status == 403
    for path in (PATH, REVOKE):
        assert (await _post(browser, path, token, label="Mac")).status == 403
    assert table_rows(harness, AppPassword) == []


async def test_create_and_revoke_need_both_factors_and_csrf(make_web: WebFactory) -> None:
    harness, browser, token, setup = await _enrolled(make_web)
    assert f'href="{PATH}"' in await (await browser.get("/settings")).text()
    page = await (await browser.get(PATH)).text()
    assert "Exchange" in page and "SMTP" in page and token in page
    assert_clean_markup(page)
    code = current_code(setup.secret)
    name = "Mac <work>"
    assert (await _post(browser, PATH, "", label=name, code=code)).status == 403
    wrong = await _post(browser, PATH, token, label=name, code=code, password="wrong")
    assert wrong.status == 422
    assert (await _post(browser, PATH, token, label=name, code="wrong")).status == 422
    assert table_rows(harness, WebTotp)[0].fail_count == 1
    assert table_rows(harness, AppPassword) == []

    created = await _post(browser, PATH, token, label=name, code=code)
    assert created.status == 200 and created.headers["Cache-Control"] == "no-store"
    markup = await created.text()
    assert_clean_markup(markup)
    (secret,) = parse(markup).xpath('//p[@class="two-step-secret"]/text()')
    (row,) = table_rows(harness, AppPassword)
    assert row.label == name and secret != row.digest
    with session_scope(harness.factory) as session:
        user = session.get(User, row.user_id)
        assert user is not None
        assert app_passwords.matching_id(session, user, secret) == row.id
    assert (await sign_in(harness.browser(), ADDRESS, secret)).status == 401
    again = await (await browser.get(PATH)).text()
    assert_clean_markup(again)
    assert row.id in again and "Mac &lt;work&gt;" in again
    assert secret not in again and row.digest not in again

    recovery = setup.recovery_codes[0]
    data = {"password_id": row.id, "code": recovery}
    assert (await _post(browser, REVOKE, "", **data)).status == 403
    assert (await _post(browser, REVOKE, token, password="wrong", **data)).status == 422
    replay = await _post(browser, REVOKE, token, password_id=row.id, code=code)
    assert replay.status == 422 and len(table_rows(harness, AppPassword)) == 1
    done = await _post(browser, REVOKE, token, **data)
    assert done.status == 303 and done.headers["Location"] == PATH
    assert table_rows(harness, AppPassword) == []
    assert (await _post(browser, PATH, token, label=name, code=recovery)).status == 422


async def test_invalid_changes_never_spend_a_recovery_code_or_touch_another_account(
    make_web: WebFactory,
) -> None:
    harness, browser, token, setup = await _enrolled(make_web)
    bob = harness.add_user("bob@example.invalid")
    add_totp(harness.factory, bob)
    with session_scope(harness.factory) as session:
        user = session.get(User, bob.user_id)
        assert user is not None
        app_passwords.issue(session, user, "Bob's phone")
    (other,) = table_rows(harness, AppPassword)
    page = await (await browser.get(PATH)).text()
    assert other.id not in page and "Bob" not in page
    code = setup.recovery_codes[0]
    refused = await _post(browser, REVOKE, token, password_id=other.id, code=code)
    assert refused.status == 422
    assert (await _post(browser, PATH, token, label="  ", code=code)).status == 422
    assert (await _post(browser, PATH, token, label="Mac", code=code)).status == 200
    assert {r.label for r in table_rows(harness, AppPassword)} == {"Bob's phone", "Mac"}


@pytest.mark.parametrize("change", ["disabled", "password", "two-step"])
async def test_create_rechecks_the_account_after_the_password_check(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    harness, browser, token, setup = await _enrolled(make_web)
    check = SignIn.check_credentials

    async def race(signin: SignIn, typed: str, password: str) -> LoginCandidate:
        candidate = await check(signin, typed, password)
        with session_scope(harness.factory) as session:
            user = session.get(User, candidate.user_id)
            assert user is not None
            if change == "disabled":
                user.is_active = False
            elif change == "password":
                user.password_hash = "changed"
            else:
                session.delete(session.get(WebTotp, user.id))
        return candidate

    monkeypatch.setattr(SignIn, "check_credentials", race)
    refused = await _post(browser, PATH, token, label="Mac", code=setup.recovery_codes[0])
    assert refused.status == 422 and table_rows(harness, AppPassword) == []


@pytest.mark.parametrize("change", ["password", "two-step"])
async def test_account_changes_revoke_app_passwords(make_web: WebFactory, change: str) -> None:
    harness, browser, token, setup = await _enrolled(make_web)
    made = await _post(browser, PATH, token, label="Mac", code=setup.recovery_codes[0])
    assert made.status == 200 and len(table_rows(harness, AppPassword)) == 1
    if change == "password":
        new = "purple-otter-lamp-92"
        changed = await _post(
            browser,
            "/settings/password",
            token,
            current_password=PASSWORD,
            new_password=new,
            confirm_password=new,
        )
        assert changed.status == 200
    else:
        disabled = await _post(
            browser, "/settings/two-step/disable", token, code=setup.recovery_codes[1]
        )
        assert disabled.status == 303
    assert table_rows(harness, AppPassword) == []
