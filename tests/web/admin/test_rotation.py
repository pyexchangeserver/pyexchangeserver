"""A successful elevation or step-up moves the session to a new id.

A webmail cookie copied before the admin elevated must not ride the elevation: the old cookie is
dead, the victim's browser carries on with the new one.
"""

from __future__ import annotations

import asyncio

from aiohttp import ClientSession
from sqlalchemy import select
from yarl import URL

from pyexchangeserver.store import WebSession, session_scope
from pyexchangeserver.web.core.app import LIVE_KEY
from pyexchangeserver.web.core.live import LiveStreams

from ..harness import ORIGIN, PASSWORD
from .support import (
    Admin,
    add_domain,
    elevate,
    make_admin,
    make_ready_admin,
    post,
    session_id,
    window,
)


def _thief(admin: Admin) -> ClientSession:
    """A second browser holding a copy of the admin's cookie as it is now."""
    thief = admin.harness.browser(admin.user)
    cookies = {c.key: c.value for c in admin.browser.cookie_jar}
    thief.cookie_jar.clear()
    thief.cookie_jar.update_cookies(cookies, URL(ORIGIN))
    with session_scope(admin.harness.factory) as session:  # the harness signed the thief in
        for row in session.scalars(select(WebSession)).all():
            if row.id_hash != admin.id_hash:
                session.delete(row)
    return thief


def _csrf_secrets(admin: Admin) -> list[str]:
    with session_scope(admin.harness.factory) as session:
        return list(
            session.scalars(
                select(WebSession.csrf_secret).where(WebSession.user_id == admin.user.user_id)
            )
        )


async def test_the_thiefs_copy_of_the_cookie_is_dead_and_the_victim_carries_on(make_web) -> None:
    admin = await make_admin(make_web)
    h = admin.harness
    thief = _thief(admin)
    assert (await thief.get("/admin", allow_redirects=False)).status in (302, 303)
    before_hash, before_secret = admin.id_hash, _csrf_secrets(admin)[0]

    response = await elevate(admin)
    assert response.status == 303

    new_hash = admin.id_hash
    assert new_hash != before_hash
    assert _csrf_secrets(admin) != [before_secret] and len(_csrf_secrets(admin)) == 1
    with session_scope(h.factory) as session:
        assert session.get(WebSession, before_hash) is None
    # the victim's browser got the new cookie and is elevated, with step-up
    assert (await admin.browser.get("/admin", allow_redirects=False)).status == 200
    # the thief's copy leads nowhere: not admin, not webmail
    for path in ("/admin", "/"):
        got = await thief.get(path, allow_redirects=False)
        assert got.status in (302, 303, 401), path
        assert "/signin" in got.headers.get("Location", "/signin"), path
    tok = await h.csrf_token(admin.browser)
    other = h.add_user("victim@example.invalid")
    add_domain(h)
    r = await post(
        thief,
        f"/admin/users/{other.user_id}/password",
        {"new_password": "correct-horse-battery-9"},
        token=tok,
    )
    assert r.status != 303 or "notice=password" not in r.headers.get("Location", "")


async def test_the_window_and_the_session_facts_move_to_the_new_row(make_web) -> None:
    admin = await make_admin(make_web)
    old = window(admin.harness, admin.id_hash)
    await elevate(admin)
    new = window(admin.harness, session_id(admin.harness, admin.user))
    assert new.created_at == old.created_at and new.expires_at == old.expires_at
    assert new.keep == old.keep and new.pw_fp == old.pw_fp
    assert new.admin_until is not None and new.sudo_until is not None


async def test_a_step_up_rotates_too(make_web) -> None:
    admin = await make_ready_admin(make_web, sudo=False)
    h = admin.harness
    thief = _thief(admin)
    old_hash = admin.id_hash
    tok = await h.csrf_token(admin.browser)
    r = await post(
        admin.browser, "/admin/confirm", {"password": PASSWORD, "code": admin.code()}, token=tok
    )
    assert r.status == 303
    assert session_id(h, admin.user) != old_hash
    assert (await thief.get("/admin", allow_redirects=False)).status in (302, 303, 401)
    assert (await admin.browser.get("/admin", allow_redirects=False)).status == 200


async def test_a_refused_step_does_not_rotate(make_web) -> None:
    admin = await make_admin(make_web)
    r = await elevate(admin, code="000000")
    assert r.status == 401
    assert session_id(admin.harness, admin.user) == admin.id_hash


async def test_live_streams_end_and_the_browser_reconnects_with_the_new_cookie(make_web) -> None:
    admin = await make_admin(make_web)
    h = admin.harness
    live: LiveStreams = h.app[LIVE_KEY]
    live.session_check = 0.2
    live.heartbeat = 5.0
    stream = await admin.browser.get("/live", headers={"Accept": "text/event-stream"})
    assert stream.status == 200
    await asyncio.wait_for(stream.content.readline(), 3)
    thief = _thief(admin)
    await elevate(admin)

    # the old stream ends within a check (a quiet end: the browser reconnects after a second)
    async def drain() -> None:
        while await stream.content.readline() != b"":
            pass

    await asyncio.wait_for(drain(), 5)
    again = await admin.browser.get("/live", headers={"Accept": "text/event-stream"})
    assert again.status == 200
    again.close()
    assert (await thief.get("/live", headers={"Accept": "text/event-stream"})).status == 401
    # an open tab's old CSRF token is dead (the secret is new); a reload brings the new one
    fresh = await h.csrf_token(admin.browser)
    assert fresh
