"""Sessions, the CSRF/Origin gate on a signed-in browser, HTMX
answers for an ended session, sign-out, Settings -> Signed-in browsers, and the
cross-mailbox helper."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from aiohttp import web
from sqlalchemy import delete, update

from pyexchangeserver.admin.cli import main as admin_main
from pyexchangeserver.store import User, WebSession, session_scope
from pyexchangeserver.web.apps.settings.model import describe_browser
from pyexchangeserver.web.core.sessions import (
    csrf_token,
    session_of,
)

from .harness import (
    ORIGIN,
    PASSWORD,
    WebFactory,
    WebHarness,
    add_session,
    sign_in,
    table_rows,
)
from .helpers import assert_clean_markup, assert_cross_mailbox_404, parse

#: A POST that is harmless and needs a session: "sign out every other browser".
PROBE = "/settings/browsers/signout-others"


def _age(harness: WebHarness, **changes: datetime) -> None:
    """Rewrite the (single) session row's timestamps (the way to make time pass)."""
    with session_scope(harness.factory) as session:
        session.execute(update(WebSession).values(**changes))


def _ago(**kwargs: float) -> datetime:
    return datetime.now(UTC) - timedelta(**kwargs)


async def _is_signed_in(client) -> bool:  # noqa: ANN001 - a TestClient or ClientSession
    response = await client.get("/", allow_redirects=False)
    return response.status == 200


# ---- lifetime ----------------------------------------------------------------------------------


async def test_a_session_ends_after_twelve_idle_hours_unless_kept(make_web: WebFactory) -> None:
    harness = await make_web()
    _age(harness, last_seen_at=_ago(hours=11, minutes=50))
    assert await _is_signed_in(harness.client)  # inside the idle limit
    _age(harness, last_seen_at=_ago(hours=12, minutes=1))
    response = await harness.client.get("/mail", allow_redirects=False)
    assert response.status == 303 and response.headers["Location"].startswith("/signin")
    assert table_rows(harness, WebSession) == []  # the row is deleted, not just ignored


async def test_a_kept_session_survives_idle_time_up_to_the_absolute_limit(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    browser = harness.browser(user, keep=True)
    _age(harness, last_seen_at=_ago(days=20))
    assert await _is_signed_in(browser)


async def test_the_absolute_limit_ends_even_a_kept_and_active_session(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    browser = harness.browser(user, keep=True)
    _age(harness, expires_at=_ago(seconds=1), last_seen_at=_ago(seconds=5))
    assert not await _is_signed_in(browser)
    assert table_rows(harness, WebSession) == []


async def test_a_new_session_expires_thirty_days_after_sign_in(make_web: WebFactory) -> None:
    harness = await make_web()
    (row,) = table_rows(harness, WebSession)
    assert (row.expires_at - row.created_at) == timedelta(days=30)
    assert row.keep is False


async def test_last_seen_is_written_at_most_once_a_minute(make_web: WebFactory) -> None:
    harness = await make_web()
    recent = _ago(seconds=20)
    _age(harness, last_seen_at=recent)
    for _ in range(3):
        await harness.client.get("/")
    (row,) = table_rows(harness, WebSession)
    assert row.last_seen_at == recent  # under a minute old: untouched
    stale = _ago(minutes=5)
    _age(harness, last_seen_at=stale)
    await harness.client.get("/")
    await harness.client.get("/")
    (row,) = table_rows(harness, WebSession)
    assert row.last_seen_at > stale + timedelta(minutes=4)  # rewritten (once)
    assert datetime.now(UTC) - row.last_seen_at < timedelta(seconds=30)


async def test_expired_sessions_of_other_users_are_cleaned_at_sign_in(
    make_web: WebFactory,
) -> None:
    harness = await make_web()  # alice has a session
    bob = harness.add_user("bob@example.invalid")
    add_session(harness.factory, bob)
    _age(harness, expires_at=_ago(days=1))  # both are past their end
    carol = harness.add_user("carol@example.invalid")
    response = await sign_in(harness.browser(), carol.address, PASSWORD)
    assert response.status == 303
    assert [r.user_id for r in table_rows(harness, WebSession)] == [carol.user_id]


# ---- what ends a session at once ---------------------------------------------------------------


async def test_set_password_ends_the_web_session_with_no_help_from_the_cli(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fingerprint of the password hash (``pw_fp``) is checked on every request, so the
    existing ``pyexchange-admin set-password`` signs the browser out."""
    harness = await make_web()
    assert await _is_signed_in(harness.client)
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", str(harness.write_engine.url))
    assert harness.user is not None
    assert admin_main(["set-password", harness.user.address, "--password", "a-new-password"]) == 0
    response = await harness.client.get("/mail", allow_redirects=False)
    assert response.status == 303 and response.headers["Location"].startswith("/signin")
    assert table_rows(harness, WebSession) == []
    # and the new password signs in again (the old one does not)
    anonymous = harness.browser()
    assert (await sign_in(anonymous, harness.user.address, PASSWORD)).status == 401
    assert (await sign_in(anonymous, harness.user.address, "a-new-password")).status == 303


async def test_a_user_who_becomes_inactive_is_signed_out(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    with session_scope(harness.factory) as session:
        row = session.get(User, harness.user.user_id)
        assert row is not None
        row.is_active = False
    assert not await _is_signed_in(harness.client)
    assert table_rows(harness, WebSession) == []


async def test_a_deleted_session_row_signs_the_browser_out(make_web: WebFactory) -> None:
    harness = await make_web()
    with session_scope(harness.factory) as session:
        session.execute(delete(WebSession))
    response = await harness.client.get("/", allow_redirects=False)
    assert response.status == 303
    assert response.cookies["pyxweb"].value == ""  # the dead cookie is cleared


@pytest.mark.parametrize("junk", ["", "x", "A" * 42, "A" * 44, "!" * 43, "A" * 43, "é" * 43])
async def test_a_junk_session_cookie_is_just_an_anonymous_visit(
    make_web: WebFactory, junk: str
) -> None:
    harness = await make_web(signed_in=False)
    response = await harness.client.get(
        "/", headers={"Cookie": f"pyxweb={junk}"}, allow_redirects=False
    )
    assert response.status == 303 and response.headers["Location"] == "/signin"
    page = await harness.client.get("/signin", headers={"Cookie": f"pyxweb={junk}"})
    assert page.status == 200


# ---- sign-out ----------------------------------------------------------------------------------


async def test_sign_out_ends_the_session_clears_the_cookie_and_cannot_be_replayed(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    stolen = {"Cookie": f"pyxweb={_cookie_value(harness)}"}
    response = await harness.client.post(
        "/signout", data={"csrf_token": token}, headers={"Origin": ORIGIN}, allow_redirects=False
    )
    assert response.status == 303 and response.headers["Location"] == "/signin"
    assert response.cookies["pyxweb"].value == ""
    assert table_rows(harness, WebSession) == []
    replay = await harness.browser().get("/", headers=stolen, allow_redirects=False)
    assert replay.status == 303  # the old cookie opens nothing


def _cookie_value(harness: WebHarness) -> str:
    jar = harness.client.session.cookie_jar
    return jar.filter_cookies(harness.client.make_url("/"))["pyxweb"].value


async def test_the_user_menu_has_a_sign_out_form_and_settings(make_web: WebFactory) -> None:
    harness = await make_web()
    text = await (await harness.client.get("/")).text()
    tree = parse(text)
    (form,) = tree.xpath('//form[@action="/signout"]')
    assert form.get("method") == "post"
    assert form.xpath('.//input[@name="csrf_token"]/@value') == [
        tree.xpath('//meta[@name="csrf-token"]/@content')[0]
    ]
    assert tree.xpath('//a[@href="/settings"]')
    assert harness.user is not None and harness.user.address in text
    assert_clean_markup(text)


async def test_sign_out_over_htmx_redirects_with_hx_redirect(make_web: WebFactory) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    response = await harness.client.post(
        "/signout",
        headers={"Origin": ORIGIN, "X-CSRF-Token": token, "HX-Request": "true"},
        allow_redirects=False,
    )
    assert response.status == 204 and response.headers["HX-Redirect"] == "/signin"
    assert table_rows(harness, WebSession) == []


# ---- CSRF, Origin, Sec-Fetch-Site --------------------------------------------------------------


async def _probe(harness: WebHarness, **kwargs):  # noqa: ANN003, ANN202
    kwargs.setdefault("allow_redirects", False)
    return await harness.client.post(PROBE, **kwargs)


async def test_a_post_with_the_token_and_the_origin_goes_through(make_web: WebFactory) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    by_header = await _probe(harness, headers={"Origin": ORIGIN, "X-CSRF-Token": token})
    by_field = await _probe(harness, data={"csrf_token": token}, headers={"Origin": ORIGIN})
    by_referer = await _probe(
        harness, data={"csrf_token": token}, headers={"Referer": f"{ORIGIN}/settings"}
    )
    assert [r.status for r in (by_header, by_field, by_referer)] == [303, 303, 303]
    assert by_header.headers["Location"] == "/settings"


async def test_the_token_is_derived_from_the_sessions_stored_secret(make_web: WebFactory) -> None:
    harness = await make_web()
    (row,) = table_rows(harness, WebSession)
    assert await harness.csrf_token(harness.client) == csrf_token(row.csrf_secret)


@pytest.mark.parametrize(
    "headers",
    [
        {},  # no Origin and no Referer
        {"Origin": "null"},
        {"Origin": "https://evil.example"},
        {"Origin": ORIGIN.replace("http://", "https://")},
        {"Origin": ORIGIN + ".evil.example"},
        {"Referer": "https://evil.example/settings"},
        {"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"},
        {"Origin": "null", "Referer": f"{ORIGIN}/settings"},  # a present Origin wins over Referer
    ],
)
async def test_a_post_from_another_origin_is_refused(
    make_web: WebFactory, headers: dict[str, str]
) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    response = await _probe(harness, data={"csrf_token": token}, headers=headers)
    assert response.status == 403
    good = await _probe(harness, data={"csrf_token": token}, headers={"Origin": ORIGIN})
    assert good.status == 303  # the same request from our own origin is fine


@pytest.mark.parametrize("site", ["same-origin", "same-site", "none"])
async def test_other_sec_fetch_site_values_are_fine(make_web: WebFactory, site: str) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    response = await _probe(
        harness,
        data={"csrf_token": token},
        headers={"Origin": ORIGIN, "Sec-Fetch-Site": site},
    )
    assert response.status == 303


async def test_a_post_without_or_with_a_wrong_token_is_refused(make_web: WebFactory) -> None:
    harness = await make_web()
    other = harness.add_user("bob@example.invalid")
    bobs = harness.browser(other)
    bobs_token = await harness.csrf_token(bobs)
    own = await harness.csrf_token(harness.client)
    headers = {"Origin": ORIGIN}
    for data in ({}, {"csrf_token": ""}, {"csrf_token": "0" * 64}, {"csrf_token": bobs_token},
                 {"csrf_token": own[:-1]}, {"csrf_token": own + "0"}):  # fmt: skip
        assert (await _probe(harness, data=data, headers=headers)).status == 403, data
    wrong = {**headers, "X-CSRF-Token": bobs_token}
    assert (await _probe(harness, headers=wrong)).status == 403  # another session's token
    assert len(table_rows(harness, WebSession)) == 2  # nothing was signed out


async def test_get_and_head_need_no_token_and_nothing_cross_origin_changes_state(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    response = await harness.client.get("/settings", headers={"Origin": "https://evil.example"})
    assert response.status == 200  # reads are not state-changing: no Origin rule
    # a GET to a state-changing path is a 405, never an action
    assert (await harness.client.get(PROBE, allow_redirects=False)).status == 405
    assert (await harness.client.get("/signout", allow_redirects=False)).status == 405


# ---- anonymous POSTs and htmx ------------------------------------------------------------------


async def test_an_anonymous_post_to_a_page_that_needs_a_session_goes_to_sign_in(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    response = await harness.client.post(PROBE, headers={"Origin": ORIGIN}, allow_redirects=False)
    assert response.status == 303 and response.headers["Location"] == "/signin"


async def test_an_ended_session_gets_401_and_hx_redirect_for_htmx(make_web: WebFactory) -> None:
    harness = await make_web()
    assert await _is_signed_in(harness.client)
    with session_scope(harness.factory) as session:
        session.execute(delete(WebSession))
    headers = {"HX-Request": "true"}
    for method, path in (("GET", "/mail"), ("GET", "/settings"), ("POST", PROBE)):
        response = await harness.client.request(
            method, path, headers=headers, allow_redirects=False
        )
        assert response.status == 401, path
        assert response.headers["HX-Redirect"] == "/signin"
        assert "<html" not in await response.text()


async def test_sign_in_pages_and_static_files_need_no_session(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    assert (await harness.client.get("/signin")).status == 200
    assert (await harness.client.get("/signin", headers={"HX-Request": "true"})).status == 200


# ---- Settings -> Signed-in browsers ------------------------------------------------------------


MAC = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/17 Safari/605"
IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605 Mobile Safari/604"


async def test_the_browsers_page_lists_this_users_sessions_only(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    alice = harness.add_user("alice@example.invalid")
    bob = harness.add_user("bob@example.invalid")
    here = harness.browser(alice, user_agent=MAC)
    harness.browser(alice, user_agent=IPHONE)
    harness.browser(bob, user_agent="Firefox/118.0 Windows")
    page = await here.get("/settings")
    text = await page.text()
    tree = parse(text)
    rows = [
        " ".join(li.text_content().split()) for li in tree.xpath('//ul[@class="browser-list"]/li')
    ]
    assert len(rows) == 2
    assert "Safari on Mac" in rows[0] and "This browser" in rows[0]  # the asking browser first
    assert "Safari on iPhone" in rows[1] and "This browser" not in rows[1]
    assert "127.0.0.1" in rows[0] and "last active" in rows[0]
    assert "Firefox" not in text  # nothing of bob's
    assert_clean_markup(text)


async def test_signing_out_one_other_browser(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    alice = harness.add_user("alice@example.invalid")
    here = harness.browser(alice)
    phone = harness.browser(alice)
    token = await harness.csrf_token(here)
    tree = parse(await (await here.get("/settings")).text())
    (target,) = tree.xpath(
        '//form[@action="/settings/browsers/signout"]//input[@name="session"]/@value'
    )
    response = await here.post(
        "/settings/browsers/signout",
        data={"csrf_token": token, "session": target},
        headers={"Origin": ORIGIN},
        allow_redirects=False,
    )
    assert response.status == 303 and response.headers["Location"] == "/settings"
    assert (await phone.get("/", allow_redirects=False)).status == 303  # the phone is out
    assert (await here.get("/", allow_redirects=False)).status == 200  # this one is not


async def test_one_cannot_sign_out_someone_elses_browser_or_ones_own_this_way(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    alice = harness.add_user("alice@example.invalid")
    bob = harness.add_user("bob@example.invalid")
    here = harness.browser(alice)
    bobs = harness.browser(bob)
    token = await harness.csrf_token(here)
    (bob_row,) = [r for r in table_rows(harness, WebSession) if r.user_id == bob.user_id]
    (own,) = [r for r in table_rows(harness, WebSession) if r.user_id == alice.user_id]
    own_hash = own.id_hash
    for target in (bob_row.id_hash, own_hash, "", "nonsense"):
        await here.post(
            "/settings/browsers/signout",
            data={"csrf_token": token, "session": target or ""},
            headers={"Origin": ORIGIN},
            allow_redirects=False,
        )
    assert (await bobs.get("/", allow_redirects=False)).status == 200
    assert (await here.get("/", allow_redirects=False)).status == 200


async def test_sign_out_all_others_keeps_this_browser_and_other_users(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    alice = harness.add_user("alice@example.invalid")
    bob = harness.add_user("bob@example.invalid")
    here = harness.browser(alice)
    phones = [harness.browser(alice) for _ in range(2)]
    bobs = harness.browser(bob)
    token = await harness.csrf_token(here)
    response = await here.post(
        PROBE, data={"csrf_token": token}, headers={"Origin": ORIGIN}, allow_redirects=False
    )
    assert response.status == 303
    for phone in phones:
        assert (await phone.get("/", allow_redirects=False)).status == 303
    assert (await here.get("/", allow_redirects=False)).status == 200
    assert (await bobs.get("/", allow_redirects=False)).status == 200


async def test_the_page_offers_no_bulk_button_when_there_is_only_this_browser(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    tree = parse(await (await harness.client.get("/settings")).text())
    assert not tree.xpath(f'//form[@action="{PROBE}"]')
    assert not tree.xpath('//form[@action="/settings/browsers/signout"]')


@pytest.mark.parametrize(
    ("agent", "expected"),
    [
        (MAC, "Safari on Mac"),
        (IPHONE, "Safari on iPhone"),
        ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/118.0 Safari/537.36",
         "Chrome on Windows"),
        ("Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/118.0 Safari/537.36 Edg/118.0",
         "Edge on Windows"),
        ("Mozilla/5.0 (X11; Linux x86_64; rv:118.0) Gecko/20100101 Firefox/118.0",
         "Firefox on Linux"),
        ("Mozilla/5.0 (Linux; Android 13) Chrome/118.0 Mobile Safari/537.36", "Chrome on Android"),
        ("curl/8.0", "Unknown browser"),
        ("", "Unknown browser"),
    ],
)  # fmt: skip
def test_the_browser_is_described_in_words(agent: str, expected: str) -> None:
    assert describe_browser(agent) == expected


# ---- the cross-mailbox 404 helper --------------------------------------------------


async def test_the_cross_mailbox_helper_passes_for_a_scoped_route_and_fails_for_a_leaky_one(
    make_web: WebFactory,
) -> None:
    owners: dict[int, int] = {}  # mid -> mailbox id

    async def scoped(request: web.Request) -> web.Response:
        info = session_of(request)
        if owners.get(int(request.match_info["mid"])) != info.mailbox_id:
            raise web.HTTPNotFound
        return web.Response(text="yours")

    async def leaky(request: web.Request) -> web.Response:
        if int(request.match_info["mid"]) in owners:
            raise web.HTTPForbidden  # says "exists, but not yours": an oracle
        raise web.HTTPNotFound

    harness = await make_web(
        signed_in=False,
        routes=[("GET", "/probe/{mid}", scoped), ("GET", "/leaky/{mid}", leaky)],
    )
    alice, bob = harness.add_user("alice@example.invalid"), harness.add_user("bob@example.invalid")
    owners[7] = alice.mailbox_id
    owner, intruder = harness.browser(alice), harness.browser(bob)
    assert (await owner.get("/probe/7")).status == 200  # the owner reaches it (the control)
    await assert_cross_mailbox_404(intruder, "/probe/7", "/probe/8")
    with pytest.raises(AssertionError):
        await assert_cross_mailbox_404(intruder, "/leaky/7", "/leaky/8")
