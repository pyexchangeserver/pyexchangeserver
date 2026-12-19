"""The sign-in form and what a successful or failed attempt does."""

from __future__ import annotations

import asyncio
import hashlib
import re
import threading
import time
from urllib.parse import quote

import pytest

from pyexchangeserver import security
from pyexchangeserver.store import User, WebSession, session_scope
from pyexchangeserver.web.core.auth import dummy_hash
from pyexchangeserver.web.core.components.signin import FAILURE_MESSAGE
from pyexchangeserver.web.core.sessions import PreSession, PreSessionCodec, id_hash_of_cookie

from .harness import (
    ORIGIN,
    PASSWORD,
    WebFactory,
    WebHarness,
    WebUser,
    add_session,
    sign_in,
    table_rows,
)
from .helpers import assert_clean_markup, parse

#: What may differ between two failure pages: the typed address, the token, the focused field.
SEEN = re.compile(r'name="csrf_token" value="[0-9a-f]+"|value="[^"]*"| autofocus')


async def _harness(make_web: WebFactory, **kwargs) -> tuple[WebHarness, WebUser]:  # noqa: ANN003
    harness = await make_web(signed_in=False, **kwargs)
    return harness, harness.add_user("alice@example.invalid")


def _hash_spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The stored hashes ``security.verify_password`` was asked to check, in order."""
    calls: list[str] = []
    real = security.verify_password

    def spy(password_hash: str, password: str) -> bool:
        calls.append(password_hash)
        return real(password_hash, password)

    monkeypatch.setattr(security, "verify_password", spy)
    return calls


# ---- the page ------------------------------------------------------------------------------


async def test_the_form_is_plain_html_with_a_csrf_token_and_a_pre_session_cookie(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    response = await harness.client.get("/signin")
    text = await response.text()
    assert response.status == 200
    tree = parse(text)
    (form,) = tree.xpath("//form")
    assert (form.get("method"), form.get("action")) == ("post", "/signin")
    assert tree.xpath('//input[@name="csrf_token"]/@value')[0]
    assert tree.xpath('//input[@name="username"]/@autocomplete') == ["username"]
    assert tree.xpath('//input[@type="password"]/@autocomplete') == ["current-password"]
    assert tree.xpath('//input[@name="keep"][@type="checkbox"]')
    assert tree.xpath(
        '//button[@type="button"][@aria-controls="signin-password"][@aria-pressed="false"][@hidden]'
    )
    assert not tree.xpath("//header") and "Your apps" not in text  # no top bar, no app links
    assert not tree.xpath('//meta[@name="csrf-token"]')  # that one is for signed-in pages
    assert_clean_markup(text)
    pre = response.cookies["pyxpre"]
    assert pre["httponly"] and pre["samesite"] == "Lax" and pre["path"] == "/"
    assert not pre["secure"] and not pre["domain"]  # WEB_DEV: plain http on loopback


async def test_the_form_token_stays_valid_when_the_page_is_loaded_again(
    make_web: WebFactory,
) -> None:
    """A second tab (or a reload) must not invalidate the form already open in the first."""
    harness, user = await _harness(make_web)
    first = await harness.client.get("/signin")
    token = parse(await first.text()).xpath('//input[@name="csrf_token"]/@value')[0]
    second = await harness.client.get("/signin?next=/mail")
    assert "pyxpre" in second.cookies  # changed (it carries ``next`` now) ...
    response = await sign_in(harness.client, user.address, PASSWORD, token=token)
    assert response.status == 303  # ... but the nonce, and so the first form's token, is the same


async def test_a_signed_in_browser_asking_for_the_form_goes_on(make_web: WebFactory) -> None:
    harness = await make_web()
    response = await harness.client.get("/signin", allow_redirects=False)
    assert response.status == 303 and response.headers["Location"] == "/"
    response = await harness.client.get("/signin?next=/mail", allow_redirects=False)
    assert response.headers["Location"] == "/mail"


# ---- success -------------------------------------------------------------------------------


async def test_a_good_password_signs_in_and_opens_the_launcher(make_web: WebFactory) -> None:
    harness, user = await _harness(make_web)
    response = await sign_in(harness.client, user.address, PASSWORD)
    assert response.status == 303 and response.headers["Location"] == "/"
    cookie = response.cookies["pyxweb"]
    assert cookie["httponly"] and cookie["samesite"] == "Lax" and cookie["path"] == "/"
    assert not cookie["secure"] and not cookie["domain"]
    assert not cookie["max-age"]  # a browser-session cookie unless "keep me signed in"
    assert response.cookies["pyxpre"].value == ""  # the pre-session cookie is cleared
    page = await harness.client.get("/")
    text = await page.text()
    assert page.status == 200 and "Your apps" in text and user.address in text


async def test_only_a_hash_of_the_session_id_is_stored(make_web: WebFactory) -> None:
    harness, user = await _harness(make_web)
    response = await sign_in(harness.client, user.address, PASSWORD)
    value = response.cookies["pyxweb"].value
    (row,) = table_rows(harness, WebSession)
    assert row.user_id == user.user_id
    assert value not in str(row.__dict__.values())
    assert row.id_hash == id_hash_of_cookie(value) and len(row.id_hash) == 64
    assert len(row.csrf_secret) == 64 and len(row.pw_fp) == 32


async def test_keep_me_signed_in_makes_a_thirty_day_cookie(make_web: WebFactory) -> None:
    harness, user = await _harness(make_web)
    response = await sign_in(harness.client, user.address, PASSWORD, keep=True)
    assert int(response.cookies["pyxweb"]["max-age"]) == 30 * 86400
    (row,) = table_rows(harness, WebSession)
    assert row.keep is True
    assert (row.expires_at - row.created_at).days == 30


async def test_the_browser_and_address_are_recorded_for_the_browser_list(
    make_web: WebFactory,
) -> None:
    harness, user = await _harness(make_web)
    agent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/605.1.15 " + "x" * 400
    response = await sign_in(harness.client, user.address, PASSWORD, headers={"User-Agent": agent})
    assert response.status == 303
    (row,) = table_rows(harness, WebSession)
    assert row.user_agent.startswith("Mozilla/5.0") and len(row.user_agent) == 200
    assert row.ip == "127.0.0.1"


async def test_the_primary_address_is_matched_whatever_its_case(make_web: WebFactory) -> None:
    harness, user = await _harness(make_web)
    response = await sign_in(harness.client, "  ALICE@Example.Invalid ", PASSWORD)
    assert response.status == 303 and "pyxweb" in response.cookies


async def test_an_alias_signs_in_as_the_same_mailbox(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid", aliases=["Ali@example.invalid"])
    response = await sign_in(harness.client, "ALI@example.invalid", PASSWORD)
    assert response.status == 303
    (row,) = table_rows(harness, WebSession)
    assert row.user_id == user.user_id  # one mailbox, one session whichever way it was typed
    page = await (await harness.client.get("/")).text()
    assert "alice@example.invalid" in page and "ali@example.invalid" not in page.lower()


# ---- failure -------------------------------------------------------------------------------


def _normalised(text: str) -> str:
    return SEEN.sub("", text)


async def test_every_kind_of_failure_looks_the_same(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    harness.add_user("alice@example.invalid")
    harness.add_user("gone@example.invalid", active=False)
    pages = []
    for username, password in (
        ("alice@example.invalid", "wrong"),  # wrong password
        ("nobody@example.invalid", PASSWORD),  # no such user
        ("gone@example.invalid", PASSWORD),  # an inactive user's right password
        ("", ""),  # nothing typed
    ):
        response = await sign_in(harness.client, username, password)
        assert response.status == 401
        assert "pyxweb" not in response.cookies
        text = await response.text()
        assert FAILURE_MESSAGE in text
        assert PASSWORD not in text and "wrong" not in text  # the password is never echoed
        pages.append(_normalised(text))
    assert len(set(pages)) == 1  # not a word differs between the causes
    assert table_rows(harness, WebSession) == []


async def test_a_failed_attempt_keeps_the_typed_address_and_not_the_password(
    make_web: WebFactory,
) -> None:
    harness, user = await _harness(make_web)
    response = await sign_in(harness.client, user.address, "wrong")
    tree = parse(await response.text())
    assert tree.xpath('//input[@name="username"]/@value') == [user.address]
    assert not tree.xpath('//input[@type="password"]/@value')
    again = await sign_in(harness.client, user.address, PASSWORD)  # and the form still works
    assert again.status == 303


async def test_a_user_without_a_usable_password_cannot_sign_in(make_web: WebFactory) -> None:
    harness, user = await _harness(make_web)
    with session_scope(harness.factory) as session:
        row = session.get(User, user.user_id)
        assert row is not None
        row.password_hash = ""
    response = await sign_in(harness.client, user.address, "")
    assert response.status == 401


@pytest.mark.parametrize(
    "stored",
    [
        "not-an-argon2-hash",
        "$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHQ$aGFzaGhhc2g\u00e9",
        "$argon2id$v=19$m=65536,t=3,p=4$!!!!$????",
    ],
    ids=["not-argon2", "non-ascii", "undecodable"],
)
async def test_a_stored_hash_argon2_cannot_use_is_just_a_wrong_password(
    make_web: WebFactory, stored: str
) -> None:
    """A damaged row is refused like any wrong password (the form again, 401), never a
    server fault; the same account signs in again once its hash is made anew."""
    harness, user = await _harness(make_web)
    with session_scope(harness.factory) as session:
        row = session.get(User, user.user_id)
        assert row is not None
        row.password_hash = stored
    for password in (PASSWORD, ""):
        response = await sign_in(harness.client, user.address, password)
        assert response.status == 401
        assert FAILURE_MESSAGE in await response.text()
    with session_scope(harness.factory) as session:
        row = session.get(User, user.user_id)
        assert row is not None
        row.password_hash = security.hash_password(PASSWORD)
    assert (await sign_in(harness.client, user.address, PASSWORD)).status == 303


async def test_an_oversized_password_is_just_wrong(make_web: WebFactory) -> None:
    harness, user = await _harness(make_web)
    response = await sign_in(harness.client, user.address, "x" * 5000)
    assert response.status == 401


# ---- equal timing ----------------------------------------------------------------------------


async def test_an_unknown_or_inactive_user_still_costs_one_argon2_check_against_the_dummy_hash(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No early return: whatever the account, exactly one verification runs, so the answer is
    not faster for a user who does not exist."""
    harness = await make_web(signed_in=False)
    alice = harness.add_user("alice@example.invalid")
    harness.add_user("gone@example.invalid", active=False)
    calls = _hash_spy(monkeypatch)
    with session_scope(harness.factory) as session:
        alice_hash = session.get(User, alice.user_id).password_hash  # ty: ignore[unresolved-attribute]

    await sign_in(harness.client, "alice@example.invalid", "wrong")
    await sign_in(harness.client, "nobody@example.invalid", "wrong")
    await sign_in(harness.client, "gone@example.invalid", PASSWORD)
    await sign_in(harness.client, "", "wrong")
    assert calls == [alice_hash, dummy_hash(), dummy_hash(), dummy_hash()]


async def test_the_dummy_hash_is_a_real_argon2_hash_nobody_can_match() -> None:
    assert dummy_hash().startswith("$argon2id$")
    assert dummy_hash() == dummy_hash()  # made once
    assert not security.verify_password(dummy_hash(), "")
    assert not security.verify_password(dummy_hash(), PASSWORD)


async def test_at_most_two_argon2_checks_run_at_once(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness, user = await _harness(make_web)
    running = 0
    peak = 0
    lock = threading.Lock()

    def slow(_hash: str, _password: str) -> bool:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.15)
        with lock:
            running -= 1
        return False

    monkeypatch.setattr(security, "verify_password", slow)
    page = await harness.client.get("/signin")
    token = parse(await page.text()).xpath('//input[@name="csrf_token"]/@value')[0]

    async def attempt(i: int) -> int:
        response = await harness.client.post(
            "/signin",
            data={"csrf_token": token, "username": user.address, "password": f"guess-{i}"},
            headers={"Origin": ORIGIN},
        )
        return response.status

    statuses = await asyncio.gather(*(attempt(i) for i in range(6)))
    assert statuses == [401] * 6
    assert peak == 2


# ---- fixation ---------------------------------------------------------------------------------


async def test_signing_in_makes_a_new_session_id_and_ends_the_old_one(
    make_web: WebFactory,
) -> None:
    """A sign-in form left open in a tab that has since signed in (as someone else): posting it
    replaces that browser's session rather than adding a second one."""
    harness = await make_web(signed_in=False)
    alice = harness.add_user("alice@example.invalid")
    bob = harness.add_user("bob@example.invalid")
    browser = harness.browser()
    form = await (await browser.get("/signin")).text()
    token = parse(form).xpath('//input[@name="csrf_token"]/@value')[0]
    old = add_session(harness.factory, alice)
    browser.cookie_jar.update_cookies({"pyxweb": old.cookie_value})
    assert (await browser.get("/")).status == 200  # the old session works
    response = await sign_in(browser, bob.address, PASSWORD, token=token, fetch_form=False)
    assert response.status == 303
    new_value = response.cookies["pyxweb"].value
    assert new_value != old.cookie_value
    rows = {row.id_hash: row for row in table_rows(harness, WebSession)}
    assert list(rows) == [id_hash_of_cookie(new_value)]  # the old row is gone
    assert rows[id_hash_of_cookie(new_value)].user_id == bob.user_id


async def test_a_session_id_chosen_by_an_attacker_is_never_accepted(make_web: WebFactory) -> None:
    """Fixation: the attacker plants a cookie of their own making and waits for the victim to
    sign in. The planted value must not become the session."""
    harness, user = await _harness(make_web)
    planted = "A" * 43
    harness.client.session.cookie_jar.update_cookies({"pyxweb": planted})
    response = await sign_in(harness.client, user.address, PASSWORD)
    assert response.status == 303
    assert response.cookies["pyxweb"].value != planted
    rows = table_rows(harness, WebSession)
    assert [r.id_hash for r in rows] == [id_hash_of_cookie(response.cookies["pyxweb"].value)]
    assert id_hash_of_cookie(planted) not in [r.id_hash for r in rows]
    assert hashlib.sha256(planted.encode()).hexdigest() not in [r.id_hash for r in rows]


async def test_two_sign_ins_never_share_a_session_id(make_web: WebFactory) -> None:
    harness, user = await _harness(make_web)
    values = set()
    for _ in range(2):
        browser = harness.browser()
        response = await sign_in(browser, user.address, PASSWORD)
        values.add(response.cookies["pyxweb"].value)
    assert len(values) == 2 and len(table_rows(harness, WebSession)) == 2


# ---- where a sign-in goes: ``next`` ----------------------------------------------------------


@pytest.mark.parametrize("target", ["/mail", "/calendar?day=2026-10-18", "/settings"])
async def test_next_is_followed_when_it_is_a_local_route(make_web: WebFactory, target: str) -> None:
    harness, user = await _harness(make_web)
    response = await sign_in(harness.client, user.address, PASSWORD, next_path=target)
    assert response.status == 303 and response.headers["Location"] == target


@pytest.mark.parametrize(
    "target",
    [
        "//evil.example/mail",
        "/\\evil.example",
        "/\\/evil.example",
        "https://evil.example/",
        "http://127.0.0.1:18444/mail",
        "javascript:alert(1)",
        "mail",
        "/not-a-route",
        "/signin",
        "/static/00000000/css/tokens.css",
        "/%2f%2fevil.example",
        "/mail\r\nSet-Cookie: x=y",
        "/mail\tx",
        "/" + "a" * 600,
        "",
    ],
)
async def test_an_unsafe_next_is_ignored(make_web: WebFactory, target: str) -> None:
    harness, user = await _harness(make_web)
    response = await sign_in(harness.client, user.address, PASSWORD, next_path=target)
    assert response.status == 303 and response.headers["Location"] == "/"


async def test_next_comes_from_the_signed_cookie_never_from_a_form_field(
    make_web: WebFactory,
) -> None:
    harness, user = await _harness(make_web)
    response = await sign_in(
        harness.client, user.address, PASSWORD, extra={"next": "/mail", "redirect": "/mail"}
    )
    assert response.headers["Location"] == "/"
    assert 'name="next"' not in await (await harness.client.get("/signin?next=/mail")).text()


async def test_a_pre_session_cookie_that_is_not_ours_is_refused(make_web: WebFactory) -> None:
    harness, user = await _harness(make_web)
    page = await harness.client.get("/signin")
    token = parse(await page.text()).xpath('//input[@name="csrf_token"]/@value')[0]
    genuine = page.cookies["pyxpre"].value
    tampered = genuine[:-1] + ("0" if genuine[-1] != "0" else "1")
    other_process = PreSessionCodec().encode(PreSession("0" * 32, "/mail"))
    for forged in (tampered, other_process, "e30.0000", "garbage", ""):
        browser = harness.browser()
        response = await sign_in(
            browser,
            user.address,
            PASSWORD,
            token=token,
            fetch_form=False,
            headers={"Cookie": f"pyxpre={forged}"},
        )
        assert response.status == 403, forged
    ok = await sign_in(
        harness.browser(),
        user.address,
        PASSWORD,
        token=token,
        fetch_form=False,
        headers={"Cookie": f"pyxpre={genuine}"},
    )
    assert ok.status == 303  # the genuine cookie with its own token is fine


async def test_an_anonymous_visit_remembers_where_it_was_going(make_web: WebFactory) -> None:
    harness, user = await _harness(make_web)
    response = await harness.client.get("/mail?q=hello", allow_redirects=False)
    assert response.headers["Location"] == f"/signin?next={quote('/mail?q=hello', safe='')}"
    followed = await sign_in(harness.client, user.address, PASSWORD, next_path="/mail?q=hello")
    assert followed.headers["Location"] == "/mail?q=hello"


async def test_a_redirect_never_uses_the_host_header(make_web: WebFactory) -> None:
    harness, user = await _harness(make_web)
    headers = {"Host": "evil.example", "X-Forwarded-Host": "evil.example"}
    anonymous = await harness.client.get("/mail", headers=headers, allow_redirects=False)
    response = await sign_in(
        harness.client, user.address, PASSWORD, next_path="/mail", headers=headers
    )
    for location in (anonymous.headers["Location"], response.headers["Location"]):
        assert location.startswith("/") and "evil" not in location and "//" not in location[:2]


# ---- the web UI off the dev cookies -------------------------------------------------------------


async def test_outside_dev_the_cookies_are_host_prefixed_and_secure(make_web: WebFactory) -> None:
    """Over the real https origin (the jar will not return Secure cookies to plain http, so the
    test carries them by hand)."""
    harness = await make_web(dev=False, signed_in=False)
    harness.add_user("alice@example.invalid")
    page = await harness.client.get("/signin")
    pre = page.cookies["__Host-pyxpre"]
    assert pre["secure"] and pre["httponly"] and pre["samesite"] == "Lax"
    assert pre["path"] == "/" and not pre["domain"]
    token = parse(await page.text()).xpath('//input[@name="csrf_token"]/@value')[0]
    response = await harness.client.post(
        "/signin",
        data={"csrf_token": token, "username": "alice@example.invalid", "password": PASSWORD},
        headers={"Origin": ORIGIN, "Cookie": f"__Host-pyxpre={pre.value}"},
        allow_redirects=False,
    )
    assert response.status == 303
    cookie = response.cookies["__Host-pyxweb"]
    assert cookie["secure"] and cookie["httponly"] and cookie["samesite"] == "Lax"
    assert cookie["path"] == "/" and not cookie["domain"]
    assert "pyxweb" not in response.cookies and "pyxpre" not in response.cookies
    raw = [v for k, v in response.raw_headers if k.lower() == b"set-cookie"]
    assert any(h.startswith(b"__Host-pyxweb=") and b"; Secure" in h for h in raw)
    page = await harness.client.get(
        "/", headers={"Cookie": f"__Host-pyxweb={cookie.value}"}, allow_redirects=False
    )
    assert page.status == 200
