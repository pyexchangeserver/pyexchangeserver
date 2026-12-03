"""The Audit log panel (filter, chain check, CSV). Hostile first."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime

from sqlalchemy import update

from pyexchangeserver.adminops import audit
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import AdminAudit

from ..harness import WebFactory
from .support import Admin, make_admin, make_ready_admin


def _row(
    admin: Admin,
    *,
    action: str,
    actor: str = "",
    target: str = "",
    ip: str = "",
    detail: dict[str, str] | None = None,
) -> None:
    with session_scope(admin.harness.factory) as session:
        audit.record(session, action=action, actor=actor, target=target, ip=ip, detail=detail)


async def test_a_non_admin_and_an_unelevated_admin_see_nothing(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    alice = harness.browser(harness.user)
    for path in ("/admin/audit", "/admin/audit/export.csv"):
        assert (await alice.get(path)).status == 404
    admin = await make_admin(make_web)
    for path in ("/admin/audit", "/admin/audit/export.csv"):
        answer = await admin.browser.get(path, allow_redirects=False)
        assert answer.status == 303 and answer.headers["Location"].startswith("/admin/elevate")


async def test_the_page_filters_and_escapes_hostile_text(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    _row(admin, action="user-create", actor="<script>boom()</script>", target="a@x.test")
    _row(admin, action="user-delete", actor="b@x.test", target="b@x.test", detail={"n": "<b>"})
    page = await (await admin.browser.get("/admin/audit")).text()
    assert "<script>boom" not in page and "&lt;script&gt;boom()" in page and "&lt;b&gt;" in page
    only = await (await admin.browser.get("/admin/audit?action=user-delete")).text()
    assert "b@x.test" in only and "a@x.test" not in only
    by_actor = await (await admin.browser.get("/admin/audit?actor=BOOM")).text()
    assert "a@x.test" in by_actor and "b@x.test" not in by_actor
    future = await (await admin.browser.get("/admin/audit?since=2999-01-01")).text()
    assert "0 row(s) match" in future
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    assert (
        "row(s) match"
        in await (await admin.browser.get(f"/admin/audit?since={today}&until={today}")).text()
    )
    for odd in (
        "since=yesterday",
        "since=2026-13-45",
        "until=%00",
        "page=-5",
        "page=zzz",
        "action=%27%3B--",
    ):
        assert (await admin.browser.get(f"/admin/audit?{odd}")).status == 200, odd
    bad = await (await admin.browser.get("/admin/audit?since=yesterday")).text()
    assert "Dates are written like" in bad


async def test_the_chain_check_says_it_holds_and_then_that_it_is_broken(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    _row(admin, action="one", actor="a")
    _row(admin, action="two", actor="a")
    ok = await (await admin.browser.get("/admin/audit?verify=1")).text()
    assert "The chain holds" in ok and "The chain is broken" not in ok
    assert "The chain holds" not in await (await admin.browser.get("/admin/audit")).text()
    with session_scope(admin.harness.factory) as session:
        session.execute(update(AdminAudit).where(AdminAudit.action == "one").values(actor="forged"))
    broken = await (await admin.browser.get("/admin/audit?verify=1")).text()
    assert "The chain is broken" in broken and "does not fit" in broken


async def test_the_csv_is_an_attachment_follows_the_filter_and_has_no_live_formulas(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    _row(admin, action="=evil()", actor="+1", target="@x", ip="-9", detail={"k": "=1"})
    _row(admin, action="user-create", actor="b@x.test", target="t")
    response = await admin.browser.get("/admin/audit/export.csv")
    assert response.status == 200
    assert response.headers["Content-Type"].startswith("text/csv")
    assert "attachment" in response.headers["Content-Disposition"]
    assert "no-store" in response.headers["Cache-Control"]
    rows = list(csv.reader(io.StringIO(await response.text())))
    assert rows[0][0] == "id"
    for row in rows[1:]:
        assert not any(cell[:1] in ("=", "+", "-", "@") for cell in row), row
    evil = next(r for r in rows if "evil" in r[4])
    assert evil[2] == "'+1" and evil[5] == "'@x" and evil[4] == "'=evil()"
    narrowed = list(
        csv.reader(
            io.StringIO(
                await (await admin.browser.get("/admin/audit/export.csv?actor=b%40x")).text()
            )
        )
    )
    assert [r[4] for r in narrowed[1:]] == ["user-create"]
