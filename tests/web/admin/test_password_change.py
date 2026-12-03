"""Self-service password change in webmail Settings."""

from __future__ import annotations

from datetime import timedelta

from pyexchangeserver import security
from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.httpguard import HttpAuthGuard, parse_trusted_proxies
from pyexchangeserver.store import User, WebPending, WebSession, session_scope

from ..harness import ORIGIN, PASSWORD, WebFactory, sign_in
from .support import make_admin, open_window, post, window

NEW = "purple-otter-lamp-92"


async def _change(browser, harness, current=PASSWORD, new=NEW, again=None, headers=None):  # noqa: ANN001, ANN202
    token = await harness.csrf_token(browser)
    return await post(
        browser,
        "/settings/password",
        {
            "current_password": current,
            "new_password": new,
            "confirm_password": new if again is None else again,
        },
        token=token,
        headers=headers,
    )


def _hash_of(harness, user) -> str:  # noqa: ANN001
    with session_scope(harness.factory) as session:
        row = session.get(User, user.user_id)
        assert row is not None
        return row.password_hash


def _sessions(harness, user) -> list[str]:  # noqa: ANN001
    with session_scope(harness.factory) as session:
        return sorted(r.id_hash for r in session.query(WebSession).filter_by(user_id=user.user_id))


async def test_the_settings_page_links_to_the_change_form(make_web: WebFactory) -> None:
    harness = await make_web()
    text = await (await harness.client.get("/settings")).text()
    assert 'href="/settings/password"' in text
    form = await (await harness.client.get("/settings/password")).text()
    for name in ("current_password", "new_password", "confirm_password"):
        assert f'name="{name}"' in form
    assert 'autocomplete="new-password"' in form and "iPhone" in form


async def test_a_change_sets_the_password_keeps_this_browser_and_ends_the_others(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    mine, other, third = harness.browser(user), harness.browser(user), harness.browser(user)
    bystander = harness.add_user("bob@example.invalid")
    bobs = harness.browser(bystander)
    before = _hash_of(harness, user)
    response = await _change(mine, harness)
    assert response.status == 200 and "Password changed" in await response.text()
    after = _hash_of(harness, user)
    assert after != before and security.verify_password(after, NEW)
    assert (await mine.get("/settings")).status == 200  # this session carried on
    for gone in (other, third):
        answer = await gone.get("/settings", allow_redirects=False)
        assert answer.status == 303 and answer.headers["Location"].startswith("/signin")
    assert (await bobs.get("/settings")).status == 200  # nobody else is touched
    assert len(_sessions(harness, user)) == 1
    # the new password signs in, the old one does not
    fresh = harness.browser()
    assert (await sign_in(fresh, user.address, PASSWORD)).status == 401
    assert (await sign_in(harness.browser(), user.address, NEW)).status == 303


async def test_pending_two_step_sign_ins_end_too(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    mine = harness.browser(user)
    from datetime import UTC, datetime

    with session_scope(harness.factory) as session:
        session.add(
            WebPending(
                id_hash="p" * 64,
                user_id=user.user_id,
                expires_at=datetime.now(UTC) + timedelta(minutes=4),
                pw_fp="x" * 32,
            )
        )
    assert (await _change(mine, harness)).status == 200
    with session_scope(harness.factory) as session:
        assert session.query(WebPending).count() == 0


async def test_a_wrong_current_password_changes_nothing_and_spends_the_limiter(
    make_web: WebFactory,
) -> None:
    limiter = AuthRateLimiter()
    guard = HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"]))
    harness = await make_web(signed_in=False, guard=guard)
    user = harness.add_user("alice@example.invalid")
    mine, other = harness.browser(user), harness.browser(user)
    before = _hash_of(harness, user)
    via = {"X-Real-IP": "203.0.113.77"}
    for index in range(5):
        response = await _change(mine, harness, current=f"wrong {index}", headers=via)
        assert response.status == 422 and "not right" in await response.text()
    assert _hash_of(harness, user) == before
    assert limiter.blocked_for("203.0.113.77") > 0
    right = await _change(mine, harness, headers=via)  # blocked now, whatever is typed
    assert right.status == 422 and _hash_of(harness, user) == before
    assert (await other.get("/settings")).status == 200  # no session was ended


async def test_the_policy_is_enforced_on_the_new_password(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    mine = harness.browser(user)
    before = _hash_of(harness, user)
    cases = {
        "short": "at least 12",
        "password1234": "common",
        "alice-is-here-today": "name of your address",
        PASSWORD: "different",
    }
    for new, words in cases.items():
        response = await _change(mine, harness, new=new)
        text = await response.text()
        assert response.status == 422 and words in text, (new, text)
    mismatch = await _change(mine, harness, new=NEW, again=NEW + "x")
    assert mismatch.status == 422 and "not the same" in await mismatch.text()
    assert _hash_of(harness, user) == before


async def test_a_post_without_the_csrf_token_or_from_another_session_is_refused(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    mine, other = harness.browser(user), harness.browser(user)
    before = _hash_of(harness, user)
    data = {"current_password": PASSWORD, "new_password": NEW, "confirm_password": NEW}
    bare = await mine.post(
        "/settings/password", data=data, headers={"Origin": ORIGIN}, allow_redirects=False
    )
    foreign = await post(mine, "/settings/password", data, token=await harness.csrf_token(other))
    assert bare.status == foreign.status == 403
    assert _hash_of(harness, user) == before


async def test_an_anonymous_visitor_cannot_reach_the_form(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    anonymous = harness.browser()
    answer = await anonymous.get("/settings/password", allow_redirects=False)
    assert answer.status == 303 and answer.headers["Location"].startswith("/signin")


async def test_the_password_in_the_form_is_never_echoed_or_logged(
    make_web: WebFactory, caplog
) -> None:  # noqa: ANN001
    import logging

    caplog.set_level(logging.DEBUG)
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    mine = harness.browser(user)
    wrong = await _change(mine, harness, current="the-secret-wrong-one", new="short-secret")
    assert "short-secret" not in await wrong.text()
    await _change(mine, harness)
    text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in (PASSWORD, NEW, "the-secret-wrong-one", "short-secret"):
        assert secret not in text


async def test_a_change_ends_the_admin_elevation_of_this_session_only(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web)
    open_window(admin.harness, admin.id_hash)
    assert window(admin.harness, admin.id_hash).admin_until is not None
    response = await _change(admin.browser, admin.harness)
    assert response.status == 200
    row = window(admin.harness, admin.id_hash)
    assert row.admin_until is None and row.admin_absolute_until is None and row.sudo_until is None
    assert (await admin.browser.get("/settings")).status == 200  # the webmail session stays
    assert (await admin.browser.get("/admin", allow_redirects=False)).status == 303  # re-elevate


async def test_an_old_password_is_refused_by_the_protocols_at_once(make_web: WebFactory) -> None:
    """The change takes effect for EAS and the others through the stored hash, with no flush."""

    from pyexchangeserver.eas.auth import AuthCache, AuthError, authenticate

    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    cache = AuthCache(ttl_seconds=3600)
    with session_scope(harness.factory) as session:
        authenticate(session, (user.address, PASSWORD), cache, now=0.0)
    assert (await _change(harness.browser(user), harness)).status == 200
    with session_scope(harness.factory) as session:
        try:
            authenticate(session, (user.address, PASSWORD), cache, now=1.0)
        except AuthError:
            pass
        else:
            raise AssertionError("the old password still worked")
        authenticate(session, (user.address, NEW), cache, now=2.0)
