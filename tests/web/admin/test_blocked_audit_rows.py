"""A blocked client writes one audit row per address per window, not one per request."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import update

from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.httpguard import HttpAuthGuard, parse_trusted_proxies
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import AdminAudit

from .support import audit_rows, make_admin, post


async def _blocked_admin(make_web):  # noqa: ANN001, ANN202
    limiter = AuthRateLimiter()
    guard = HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"]))
    admin = await make_admin(make_web, guard=guard)
    token = await admin.harness.csrf_token(admin.browser)
    return admin, limiter, token


async def _try(admin, token: str, ip: str, password: str):  # noqa: ANN001, ANN202
    return await post(
        admin.browser,
        "/admin/elevate",
        {"password": password, "code": "000000"},
        token=token,
        headers={"X-Real-IP": ip},
    )


async def test_a_blocked_address_writes_one_row_not_a_hundred(make_web) -> None:
    admin, limiter, token = await _blocked_admin(make_web)
    for i in range(8):
        await _try(admin, token, "203.0.113.77", f"wrong-{i}")
    assert limiter.blocked_for("203.0.113.77") > 0
    before = len(audit_rows(admin.harness))
    for _ in range(100):
        r = await _try(admin, token, "203.0.113.77", "x")
        assert r.status == 401
    rows = audit_rows(admin.harness)
    blocked = [r for r in rows if "address blocked" in r.detail]
    assert len(blocked) == 1 and len(rows) - before <= 1


async def test_another_address_gets_its_own_row_and_the_window_ends(make_web) -> None:
    admin, limiter, token = await _blocked_admin(make_web)
    for ip in ("203.0.113.77", "203.0.113.78"):
        for i in range(8):
            await _try(admin, token, ip, f"wrong-{i}")
        for _ in range(3):
            await _try(admin, token, ip, "x")
    blocked = [r for r in audit_rows(admin.harness) if "address blocked" in r.detail]
    assert sorted(r.ip for r in blocked) == ["203.0.113.77", "203.0.113.78"]
    # a row older than the window does not suppress the next one
    old = datetime.now(UTC) - timedelta(minutes=11)
    with session_scope(admin.harness.factory) as session:
        session.execute(update(AdminAudit).values(at=old))
    await _try(admin, token, "203.0.113.77", "x")
    blocked = [r for r in audit_rows(admin.harness) if "address blocked" in r.detail]
    assert len(blocked) == 3


async def test_wrong_passwords_are_still_each_audited(make_web) -> None:
    admin, _limiter, token = await _blocked_admin(make_web)
    for i in range(3):
        await _try(admin, token, "203.0.113.90", f"wrong-{i}")
    rows = [r for r in audit_rows(admin.harness) if "wrong password" in r.detail]
    assert len(rows) == 3
