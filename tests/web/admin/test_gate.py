"""The admin gate: deny by default, elevation, step-up, headers.

Written hostile first: every rule has the test that tries to get round it.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta

import pytest
from aiohttp import web
from yarl import URL

from pyexchangeserver.adminops import roles
from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.httpguard import HttpAuthGuard, parse_trusted_proxies
from pyexchangeserver.store import User, WebSession, WebTotp, session_scope
from pyexchangeserver.web.apps.admin.gate import ADMIN_CSP, is_admin_path, sensitive
from pyexchangeserver.web.core.security import CONTENT_SECURITY_POLICY

from ..harness import ORIGIN, PASSWORD, TotpSetup, WebFactory, current_code
from .support import (
    Admin,
    audit_rows,
    make_admin,
    open_window,
    post,
    session_id,
    set_window,
    window,
)


async def _probe_get(request: web.Request) -> web.Response:
    return web.Response(text="probe-get-ok")


async def _probe_post(request: web.Request) -> web.Response:
    return web.Response(text="probe-post-ok")


PROBES = [
    ("GET", "/admin/_probe", _probe_get),
    ("POST", "/admin/_probe", _probe_post),
    ("POST", "/admin/_sensitive", sensitive(_probe_post)),
    ("GET", "/admin/_sensitive", _probe_get),
    ("GET", "/admin/_dyn/{name}", _probe_get),
]


def _url(pattern: str) -> str:
    return re.sub(r"\{[^}]*\}", "x", pattern)


def _admin_routes(app: web.Application) -> list[tuple[str, str]]:
    found = []
    for resource in app.router.resources():
        if not is_admin_path(resource.canonical):
            continue
        for route in resource:
            if route.method != "HEAD":
                found.append((route.method, _url(resource.canonical)))
    return found


async def _unknown_and(admin: Admin, path: str, method: str = "GET"):  # noqa: ANN202
    """The answer for ``path`` and for a path that exists nowhere, from the same browser."""
    harness = admin.harness
    token = await harness.csrf_token(admin.browser)
    send = {"X-CSRF-Token": token, "Origin": ORIGIN}
    asked = await admin.browser.request(method, path, headers=send, allow_redirects=False)
    nothing = await admin.browser.request(
        method, "/no-such-page-here", headers=send, allow_redirects=False
    )
    return asked, nothing


# ---------------------------------------------------------------------------------------------
# Deny by default
# ---------------------------------------------------------------------------------------------


async def test_a_signed_in_non_admin_gets_the_404_of_an_unknown_route(
    make_web: WebFactory,
) -> None:
    harness = await make_web(routes=PROBES)  # alice, not an admin
    assert harness.user is not None
    admin = Admin(harness, harness.user, TotpSetup("", []), harness.browser(harness.user), "")
    for method, path in _admin_routes(harness.app):
        asked, nothing = await _unknown_and(admin, path, method)
        assert asked.status == nothing.status == 404, (method, path)
        assert await asked.text() == await nothing.text(), (method, path)
        for header in ("Content-Type", "Content-Security-Policy", "Cache-Control", "Vary"):
            assert asked.headers.get(header) == nothing.headers.get(header), (method, path, header)


async def test_the_404_is_the_same_for_spellings_of_the_path(make_web: WebFactory) -> None:
    harness = await make_web(routes=PROBES)
    unknown = await harness.client.get("/nowhere")
    for raw in ("/admin", "/admin/", "/admin/elevate", "/admin%2Felevate", "/admin/%2e%2e/admin"):
        response = await harness.client.get(URL(raw, encoded=True), allow_redirects=False)
        assert response.status == 404, raw
        assert await response.text() == await unknown.text(), raw


async def test_an_anonymous_visitor_is_sent_to_sign_in_and_sees_nothing(
    make_web: WebFactory,
) -> None:
    harness = await make_web(routes=PROBES, signed_in=False)
    browser = harness.browser()
    for method, path in _admin_routes(harness.app):
        response = await browser.request(method, path, allow_redirects=False)
        assert response.status in (303, 403, 404), (method, path)
        assert "probe" not in await response.text()


async def test_every_admin_route_is_behind_the_gate(make_web: WebFactory) -> None:
    """The route-walking test: as a non-admin, no /admin route answers anything but 404; as an
    admin who has not elevated, none shows a page other than the elevation form."""
    harness = await make_web(routes=PROBES)
    routes = _admin_routes(harness.app)
    assert len(routes) >= 8  # the real ones and the probes: the walk is not empty
    assert harness.user is not None
    alice = harness.browser(harness.user)
    token = await harness.csrf_token(alice)
    for method, path in routes:
        response = (
            await post(alice, path, token=token)
            if method == "POST"
            else (await alice.get(path, allow_redirects=False))
        )
        assert response.status == 404, (method, path)

    admin = await make_admin(make_web, routes=PROBES)
    token = await admin.harness.csrf_token(admin.browser)
    for method, path in _admin_routes(admin.harness.app):
        if method == "POST":
            response = await post(admin.browser, path, token=token)
        else:
            response = await admin.browser.get(path, allow_redirects=False)
        text = await response.text()
        assert "probe-" not in text, (method, path)
        if path == "/admin/elevate":
            continue
        assert response.status in (303, 404), (method, path, response.status)
        if response.status == 303:
            assert response.headers["Location"].startswith("/admin/elevate"), (method, path)


async def test_a_plain_webmail_session_of_an_admin_opens_no_admin_page(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web)
    for path in ("/admin", "/admin/confirm", "/admin/users"):
        response = await admin.browser.get(path, allow_redirects=False)
        assert response.status in (303, 404), path
        if response.status == 303:
            assert response.headers["Location"].startswith("/admin/elevate")
    # the webmail itself still works
    assert (await admin.browser.get("/settings")).status == 200


async def test_unelevated_get_remembers_where_it_was_going(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    response = await admin.browser.get("/admin/_probe?a=1", allow_redirects=False)
    assert response.status == 303
    assert response.headers["Location"] == "/admin/elevate?next=%2Fadmin%2F_probe%3Fa%3D1"


async def test_an_htmx_request_without_elevation_is_told_where_to_go(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    response = await admin.browser.get(
        "/admin/_probe", headers={"HX-Request": "true"}, allow_redirects=False
    )
    assert response.status == 204
    assert response.headers["HX-Redirect"].startswith("/admin/elevate")


async def test_an_htmx_request_by_a_non_admin_is_the_plain_404(make_web: WebFactory) -> None:
    harness = await make_web(routes=PROBES)
    asked = await harness.client.get("/admin/_probe", headers={"HX-Request": "true"})
    nothing = await harness.client.get("/no-such", headers={"HX-Request": "true"})
    assert asked.status == nothing.status == 404
    assert await asked.text() == await nothing.text()


# ---------------------------------------------------------------------------------------------
# Elevation
# ---------------------------------------------------------------------------------------------


async def test_password_and_a_fresh_code_open_the_admin(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    from .support import elevate

    response = await elevate(admin, next_value="/admin/_probe")
    assert response.status == 303 and response.headers["Location"] == "/admin/_probe"
    row = window(admin.harness, admin.id_hash)
    now = datetime.now(UTC)
    assert row.admin_until is not None and row.admin_absolute_until is not None
    assert timedelta(minutes=29) < row.admin_until - now <= timedelta(minutes=30)
    assert timedelta(hours=7, minutes=59) < row.admin_absolute_until - now <= timedelta(hours=8)
    assert row.sudo_until is not None and row.sudo_until - now <= timedelta(minutes=5)
    page = await admin.browser.get("/admin/_probe")
    assert page.status == 200 and await page.text() == "probe-get-ok"
    actions = [r.action for r in audit_rows(admin.harness)]
    assert actions == ["admin-elevate"]


async def test_elevation_is_per_session_not_per_user(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    from .support import elevate

    await elevate(admin)
    other = admin.harness.browser(admin.user)  # the same admin, a second browser
    response = await other.get("/admin/_probe", allow_redirects=False)
    assert response.status == 303 and "elevate" in response.headers["Location"]


async def test_a_wrong_password_is_refused_and_audited(make_web: WebFactory) -> None:
    admin = await make_admin(make_web)
    from .support import elevate

    response = await elevate(admin, password="not the password")
    assert response.status == 401
    assert "not right" in await response.text()
    assert window(admin.harness, admin.id_hash).admin_until is None
    rows = audit_rows(admin.harness)
    assert [r.action for r in rows] == ["admin-elevate-refused"]
    assert "wrong password" in rows[0].detail
    assert not any("not the password" in r.detail for r in rows)


async def test_a_wrong_code_is_refused_audited_and_spends_the_budget(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web)
    from .support import elevate

    response = await elevate(admin, code="000000")
    assert response.status == 401 and "not right" in await response.text()
    assert window(admin.harness, admin.id_hash).admin_until is None
    with session_scope(admin.harness.factory) as session:
        row = session.get(WebTotp, admin.user.user_id)
        assert row is not None and row.fail_count == 1
    assert [r.action for r in audit_rows(admin.harness)] == ["admin-elevate-refused"]


async def test_ten_wrong_codes_lock_the_code_step_even_for_the_right_code(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web)
    from .support import elevate

    for _ in range(10):
        await elevate(admin, code="000000")
    response = await elevate(admin)  # a right recovery code now
    assert response.status == 429
    assert window(admin.harness, admin.id_hash).admin_until is None


async def test_wrong_passwords_spend_the_shared_limiter(make_web: WebFactory) -> None:
    limiter = AuthRateLimiter()
    guard = HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"]))
    admin = await make_admin(make_web, guard=guard)
    from .support import elevate

    for index in range(5):  # five DISTINCT wrong passwords: the threshold
        response = await elevate(
            admin, password=f"wrong {index}", headers={"X-Real-IP": "203.0.113.9"}
        )
        assert response.status == 401
    assert limiter.blocked_for("203.0.113.9") > 0
    blocked = await elevate(admin, headers={"X-Real-IP": "203.0.113.9"})  # right password, now
    assert blocked.status == 401
    assert window(admin.harness, admin.id_hash).admin_until is None
    # the web sign-in of the same address is blocked too: it is the one limiter
    elsewhere = await elevate(admin, headers={"X-Real-IP": "198.51.100.7"})
    assert elsewhere.status == 303


async def test_a_recovery_code_elevates_once_and_is_then_spent(make_web: WebFactory) -> None:
    admin = await make_admin(make_web)
    from .support import elevate

    spent = admin.totp.recovery_codes[0]
    assert (await elevate(admin, code=spent)).status == 303
    set_window(admin.harness, admin.id_hash, clear=True)
    assert (await elevate(admin, code=spent)).status == 401
    assert window(admin.harness, admin.id_hash).admin_until is None


async def test_a_totp_code_is_single_use_for_elevation_too(make_web: WebFactory) -> None:
    admin = await make_admin(make_web)
    from .support import elevate

    code = current_code(admin.totp.secret)
    assert (await elevate(admin, code=code)).status == 303
    set_window(admin.harness, admin.id_hash, clear=True)
    assert (await elevate(admin, code=code)).status == 401


async def test_an_account_without_two_step_is_sent_to_set_it_up(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, two_step=False)
    page = await admin.browser.get("/admin/elevate")
    text = await page.text()
    assert page.status == 422 and "/settings/two-step" in text and 'name="code"' not in text
    from .support import elevate

    response = await elevate(admin, code="123456")
    assert response.status == 422
    assert window(admin.harness, admin.id_hash).admin_until is None


async def test_someone_elses_password_does_not_elevate(make_web: WebFactory) -> None:
    admin = await make_admin(make_web)
    admin.harness.add_user("bob@example.invalid", password="bob has another password")
    from .support import elevate

    response = await elevate(admin, password="bob has another password")
    assert response.status == 401
    assert window(admin.harness, admin.id_hash).admin_until is None


async def test_a_non_admin_cannot_elevate_even_with_all_the_right_factors(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web)
    with session_scope(admin.harness.factory) as session:
        user = session.get(User, admin.user.user_id)
        assert user is not None
        user.is_admin = False
    from .support import elevate

    response = await elevate(admin)
    assert response.status == 404
    assert window(admin.harness, admin.id_hash).admin_until is None


async def test_the_second_factor_check_refuses_a_session_that_is_not_the_users(
    make_web: WebFactory,
) -> None:
    """A code-step call naming another user's session elevates nothing."""
    from pyexchangeserver.web.apps.admin import model

    admin = await make_admin(make_web)
    bob = admin.harness.add_user("bob@example.invalid")
    admin.harness.browser(bob)  # bob signs in
    bob_id = session_id(admin.harness, bob)
    with session_scope(admin.harness.factory) as session:
        outcome, rotated = model.second_factor(
            session,
            id_hash=bob_id,
            user_id=admin.user.user_id,
            code=admin.code(),
            kind=model.StepKind.ELEVATE,
            ip="",
            user_agent="",
        )
    assert outcome is model.StepOutcome.GONE and rotated is None
    assert window(admin.harness, bob_id).admin_until is None


@pytest.mark.parametrize(
    "value",
    [
        "//evil.example/admin",
        "https://evil.example/",
        "/\\evil.example",
        "javascript:alert(1)",
        "/mail",
        "/admin/elevate",
        "/admin/not-a-page",
        "",
    ],
)
async def test_next_goes_through_next_path_and_stays_under_admin(
    make_web: WebFactory, value: str
) -> None:
    admin = await make_admin(make_web)
    from .support import elevate

    response = await elevate(admin, next_value=value)
    assert response.status == 303 and response.headers["Location"] == "/admin"


async def test_next_in_the_form_is_escaped(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    page = await admin.browser.get(
        "/admin/elevate?next=%2Fadmin%2F_probe%3Fx%3D%22%3E%3Cscript%3Ealert(1)%3C%2Fscript%3E"
    )
    text = await page.text()
    assert "<script>alert(1)" not in text
    assert "&gt;" in text or "&#34;" in text or "&quot;" in text


# ---------------------------------------------------------------------------------------------
# Time: idle, absolute, role, password, step-up
# ---------------------------------------------------------------------------------------------


async def test_an_idle_elevation_has_ended(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    assert (await admin.browser.get("/admin/_probe")).status == 200
    set_window(admin.harness, admin.id_hash, idle=timedelta(seconds=-1))
    response = await admin.browser.get("/admin/_probe", allow_redirects=False)
    assert response.status == 303 and "elevate" in response.headers["Location"]


async def test_the_absolute_limit_ends_an_elevation_that_is_never_idle(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    set_window(admin.harness, admin.id_hash, absolute=timedelta(seconds=-1))
    response = await admin.browser.get("/admin/_probe", allow_redirects=False)
    assert response.status == 303 and "elevate" in response.headers["Location"]


async def test_every_admin_request_slides_the_idle_end_but_never_past_the_absolute(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    set_window(admin.harness, admin.id_hash, idle=timedelta(minutes=10))
    await admin.browser.get("/admin/_probe")
    now = datetime.now(UTC)
    slid = window(admin.harness, admin.id_hash).admin_until
    assert slid is not None and slid - now > timedelta(minutes=29)
    set_window(
        admin.harness, admin.id_hash, idle=timedelta(minutes=10), absolute=timedelta(minutes=12)
    )
    await admin.browser.get("/admin/_probe")
    row = window(admin.harness, admin.id_hash)
    assert row.admin_until is not None and row.admin_absolute_until is not None
    assert row.admin_until <= row.admin_absolute_until


async def test_a_role_revoked_mid_session_ends_everything_at_once(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    second = admin.harness.add_user("second@example.invalid")
    open_window(admin.harness, admin.id_hash)
    assert (await admin.browser.get("/admin/_probe")).status == 200
    with session_scope(admin.harness.factory) as session:
        mine = session.get(User, admin.user.user_id)
        other = session.get(User, second.user_id)
        assert mine is not None and other is not None
        roles.grant_admin(session, other, strict=False)
        roles.revoke_admin(session, mine)
    response = await admin.browser.get("/admin/_probe")
    assert response.status == 404
    row = window(admin.harness, admin.id_hash)
    assert row.admin_until is None and row.sudo_until is None  # and a re-grant starts afresh
    with session_scope(admin.harness.factory) as session:
        mine = session.get(User, admin.user.user_id)
        assert mine is not None
        roles.grant_admin(session, mine, strict=False)
    response = await admin.browser.get("/admin/_probe", allow_redirects=False)
    assert response.status == 303  # not elevated any more


async def test_a_flag_cleared_behind_the_gates_back_is_still_a_404(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    with session_scope(admin.harness.factory) as session:
        mine = session.get(User, admin.user.user_id)
        assert mine is not None
        mine.is_admin = False  # no CLI, no helper: the gate re-reads the column
    assert (await admin.browser.get("/admin/_probe")).status == 404


async def test_a_password_changed_mid_session_ends_the_session_and_the_elevation(
    make_web: WebFactory,
) -> None:
    from pyexchangeserver.security import hash_password

    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    assert (await admin.browser.get("/admin/_probe")).status == 200
    with session_scope(admin.harness.factory) as session:
        mine = session.get(User, admin.user.user_id)
        assert mine is not None
        mine.password_hash = hash_password("a new password altogether")
    response = await admin.browser.get("/admin/_probe", allow_redirects=False)
    assert response.status == 303 and response.headers["Location"].startswith("/signin")
    with session_scope(admin.harness.factory) as session:
        assert session.get(WebSession, admin.id_hash) is None


async def test_a_disabled_account_loses_the_admin_with_its_session(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    with session_scope(admin.harness.factory) as session:
        mine = session.get(User, admin.user.user_id)
        assert mine is not None
        mine.is_active = False
    response = await admin.browser.get("/admin/_probe", allow_redirects=False)
    assert response.status == 303 and response.headers["Location"].startswith("/signin")


async def test_signing_out_ends_the_elevation(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    token = await admin.harness.csrf_token(admin.browser)
    assert (await post(admin.browser, "/signout", token=token)).status == 303
    with session_scope(admin.harness.factory) as session:
        assert session.get(WebSession, admin.id_hash) is None
    response = await admin.browser.get("/admin/_probe", allow_redirects=False)
    assert response.status == 303 and response.headers["Location"].startswith("/signin")


async def test_leaving_the_admin_closes_the_window_and_keeps_webmail(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    token = await admin.harness.csrf_token(admin.browser)
    response = await post(admin.browser, "/admin/leave", token=token)
    assert response.status == 303 and response.headers["Location"] == "/"
    row = window(admin.harness, admin.id_hash)
    assert row.admin_until is None and row.admin_absolute_until is None and row.sudo_until is None
    assert (await admin.browser.get("/settings")).status == 200
    assert (await admin.browser.get("/admin/_probe", allow_redirects=False)).status == 303


# ---------------------------------------------------------------------------------------------
# Step-up
# ---------------------------------------------------------------------------------------------


async def test_a_sensitive_action_without_a_step_up_goes_to_confirm(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    set_window(admin.harness, admin.id_hash, sudo=timedelta(seconds=-1))
    token = await admin.harness.csrf_token(admin.browser)
    response = await post(
        admin.browser,
        "/admin/_sensitive",
        token=token,
        headers={"Referer": f"{ORIGIN}/admin/_sensitive"},
    )
    assert response.status == 303
    assert response.headers["Location"] == "/admin/confirm?next=%2Fadmin%2F_sensitive"
    assert "probe-post-ok" not in await response.text()


async def test_the_step_up_next_is_never_taken_from_a_foreign_referer(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    set_window(admin.harness, admin.id_hash, sudo=timedelta(seconds=-1))
    token = await admin.harness.csrf_token(admin.browser)
    for referer in ("https://evil.example/admin/_sensitive", "javascript:1", f"{ORIGIN}/mail"):
        response = await post(
            admin.browser, "/admin/_sensitive", token=token, headers={"Referer": referer}
        )
        assert response.status == 303
        assert response.headers["Location"] in (
            "/admin/confirm?next=%2Fadmin%2F_sensitive",
            "/admin/confirm?next=%2Fadmin",
        )
    # no Referer at all
    response = await post(admin.browser, "/admin/_sensitive", token=token)
    assert response.headers["Location"] == "/admin/confirm?next=%2Fadmin"


async def test_a_sensitive_action_over_htmx_without_a_step_up_gets_hx_redirect(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    set_window(admin.harness, admin.id_hash, sudo=timedelta(seconds=-1))
    token = await admin.harness.csrf_token(admin.browser)
    response = await post(
        admin.browser, "/admin/_sensitive", token=token, headers={"HX-Request": "true"}
    )
    assert response.status == 204 and response.headers["HX-Redirect"].startswith("/admin/confirm")


async def test_confirm_with_password_and_code_opens_the_step_up_window(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    set_window(admin.harness, admin.id_hash, sudo=timedelta(seconds=-1))
    token = await admin.harness.csrf_token(admin.browser)
    sensitive_post = await post(admin.browser, "/admin/_sensitive", token=token)
    assert sensitive_post.status == 303
    response = await post(
        admin.browser,
        "/admin/confirm",
        {"password": PASSWORD, "code": admin.code(), "next": "/admin/_sensitive"},
        token=token,
    )
    assert response.status == 303 and response.headers["Location"] == "/admin/_sensitive"
    token = await admin.harness.csrf_token(admin.browser)  # the step-up moved the session
    done = await post(admin.browser, "/admin/_sensitive", token=token)
    assert done.status == 200 and await done.text() == "probe-post-ok"
    assert [r.action for r in audit_rows(admin.harness)] == ["admin-stepup"]


async def test_confirm_with_a_wrong_password_or_code_is_refused_and_audited(
    make_web: WebFactory,
) -> None:
    limiter = AuthRateLimiter()
    guard = HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"]))
    admin = await make_admin(make_web, routes=PROBES, guard=guard)
    open_window(admin.harness, admin.id_hash)
    set_window(admin.harness, admin.id_hash, sudo=timedelta(seconds=-1))
    token = await admin.harness.csrf_token(admin.browser)
    via = {"X-Real-IP": "203.0.113.50"}
    bad_password = await post(
        admin.browser,
        "/admin/confirm",
        {"password": "nope", "code": admin.code()},
        token=token,
        headers=via,
    )
    bad_code = await post(
        admin.browser,
        "/admin/confirm",
        {"password": PASSWORD, "code": "000000"},
        token=token,
        headers=via,
    )
    assert bad_password.status == bad_code.status == 401
    still = window(admin.harness, admin.id_hash).sudo_until
    assert still is not None and still < datetime.now(UTC)
    with session_scope(admin.harness.factory) as session:
        totp = session.get(WebTotp, admin.user.user_id)
        assert totp is not None and totp.fail_count == 1  # the code spent the budget
    assert [r.action for r in audit_rows(admin.harness)] == ["admin-stepup-refused"] * 2
    # the wrong password counted in the shared limiter (one failure of five)
    for index in range(4):
        await post(
            admin.browser,
            "/admin/confirm",
            {"password": f"nope {index}", "code": "x"},
            token=token,
            headers=via,
        )
    assert limiter.blocked_for("203.0.113.50") > 0


async def test_a_step_up_needs_the_elevation_first(make_web: WebFactory) -> None:
    admin = await make_admin(make_web)
    token = await admin.harness.csrf_token(admin.browser)
    response = await post(
        admin.browser, "/admin/confirm", {"password": PASSWORD, "code": admin.code()}, token=token
    )
    assert response.status == 303 and "elevate" in response.headers["Location"]
    assert window(admin.harness, admin.id_hash).sudo_until is None


async def test_the_sensitive_decorator_fails_closed_without_the_gate() -> None:
    from aiohttp.test_utils import make_mocked_request

    guarded = sensitive(_probe_post)
    with pytest.raises(web.HTTPNotFound):
        await guarded(make_mocked_request("POST", "/anywhere"))


# ---------------------------------------------------------------------------------------------
# CSRF, Origin and htmx on every admin POST
# ---------------------------------------------------------------------------------------------


async def test_every_admin_post_refuses_a_missing_or_wrong_token_and_origin(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    token = await admin.harness.csrf_token(admin.browser)
    posts = [p for m, p in _admin_routes(admin.harness.app) if m == "POST"]
    assert {"/admin/elevate", "/admin/confirm", "/admin/leave", "/admin/_sensitive"} <= set(posts)
    for path in posts:
        no_token = await admin.browser.post(
            path, data={}, headers={"Origin": ORIGIN}, allow_redirects=False
        )
        assert no_token.status == 403, path
        wrong = await post(admin.browser, path, token="0" * 64)
        assert wrong.status == 403, path
        foreign = await post(admin.browser, path, token=token, origin="https://evil.example")
        assert foreign.status == 403, path
        cross = await post(
            admin.browser, path, token=token, headers={"Sec-Fetch-Site": "cross-site"}
        )
        assert cross.status == 403, path
        no_origin = await post(admin.browser, path, token=token, origin=None)
        assert no_origin.status == 403, path
        form_only = await admin.browser.post(
            path, data={"csrf_token": "f" * 64}, headers={"Origin": ORIGIN}, allow_redirects=False
        )
        assert form_only.status == 403, path
    assert window(admin.harness, admin.id_hash).admin_until is not None  # leave never ran


async def test_the_token_of_another_session_is_not_good_here(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    other = admin.harness.browser(admin.user)
    foreign_token = await admin.harness.csrf_token(other)
    response = await post(admin.browser, "/admin/leave", token=foreign_token)
    assert response.status == 403


async def test_a_session_of_another_user_is_not_the_admins(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    open_window(admin.harness, admin.id_hash)
    bob = admin.harness.add_user("bob@example.invalid")
    bob_browser = admin.harness.browser(bob)
    assert (await bob_browser.get("/admin/_probe")).status == 404
    # the admin's CSRF token does not make bob's POST pass either: he is a 404 / 403, never ok
    admin_token = await admin.harness.csrf_token(admin.browser)
    response = await post(bob_browser, "/admin/_sensitive", token=admin_token)
    assert response.status == 403
    bob_token = await admin.harness.csrf_token(bob_browser)
    response = await post(bob_browser, "/admin/_sensitive", token=bob_token)
    assert response.status == 404
    # nor can bob's cookie carry the admin's window: it is on the admin's row alone
    assert window(admin.harness, session_id(admin.harness, bob)).admin_until is None


# ---------------------------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------------------------


def test_the_admin_policy_is_the_webmail_one_with_two_things_taken_out() -> None:
    assert "frame-src 'none'" in ADMIN_CSP and "frame-src 'self'" in CONTENT_SECURITY_POLICY
    assert "style-src-attr" not in ADMIN_CSP and "style-src-attr" in CONTENT_SECURITY_POLICY
    stripped = CONTENT_SECURITY_POLICY.replace("frame-src 'self'", "frame-src 'none'").replace(
        " style-src-attr 'unsafe-inline';", ""
    )
    assert stripped == ADMIN_CSP


async def test_admin_pages_are_no_store_with_the_stricter_policy(make_web: WebFactory) -> None:
    admin = await make_admin(make_web, routes=PROBES)
    for path in ("/admin/elevate", "/admin/_probe"):
        response = await admin.browser.get(path, allow_redirects=False)
        assert response.headers["Cache-Control"] == "no-store", path
        assert response.headers["Content-Security-Policy"] == ADMIN_CSP, path
    open_window(admin.harness, admin.id_hash)
    response = await admin.browser.get("/admin/_probe")
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Content-Security-Policy"] == ADMIN_CSP
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    # webmail keeps its own
    settings = await admin.browser.get("/settings")
    assert settings.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY


async def test_the_elevation_pages_are_clean_markup(make_web: WebFactory) -> None:
    from ..helpers import assert_clean_markup

    admin = await make_admin(make_web)
    assert_clean_markup(await (await admin.browser.get("/admin/elevate")).text())
    open_window(admin.harness, admin.id_hash)
    assert_clean_markup(await (await admin.browser.get("/admin/confirm")).text())


async def test_no_password_or_code_reaches_the_audit_table_or_the_log(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    admin = await make_admin(make_web, routes=PROBES)
    from .support import elevate

    secret_code = admin.totp.recovery_codes[0]
    await elevate(admin, password="a-secret-wrong-password")
    await elevate(admin, code="987654")
    await elevate(admin, code=secret_code)
    haystack = "\n".join(r.getMessage() for r in caplog.records)
    haystack += "\n".join(
        f"{r.actor}{r.ip}{r.action}{r.target}{r.detail}" for r in audit_rows(admin.harness)
    )
    for needle in ("a-secret-wrong-password", "987654", secret_code, PASSWORD, admin.totp.secret):
        assert needle not in haystack, needle
