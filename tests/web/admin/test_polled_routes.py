"""A page that polls a fragment on a timer must not keep the admin elevation alive."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from pyexchangeserver.web.apps.admin import gate as gate_module

from ..harness import WebFactory
from .support import make_ready_admin, set_window, window

#: Every route a page asks for on a timer (``hx-trigger="every ..."``), by the file that makes the
#: page poll and the number of such triggers in it. Add a polling page and this test fails until
#: its route is marked with ``polled`` and listed here.
POLLING_SOURCES = {
    "antispam_views.py": 1,
    "domains.py": 1,
    "domains_mail_views.py": 2,
    "domains_views.py": 1,
    "jobs_views.py": 1,
    "settings_views.py": 1,
}
POLLED_ROUTES = {
    "/admin/antispam/progress",
    "/admin/domains/{domain_id}/matrix",
    "/admin/domains/{domain_id}/rotation",
    "/admin/domains/{domain_id}/probe",
    "/admin/domains/{domain_id}/send-test/{queue_id}",
    "/admin/jobs/{job_id}",
    "/admin/settings/outcome",
}
SAMPLES = {
    "{domain_id}": "1",
    "{queue_id}": "1",
    "{job_id}": "1",
}


def test_every_polling_trigger_is_accounted_for() -> None:
    admin_dir = Path(gate_module.__file__).parent
    found: dict[str, int] = {}
    for path in sorted(admin_dir.glob("*.py")):
        hits = [
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if "hx_trigger" in line and "every" in line
        ]
        if hits:
            found[path.name] = len(hits)
    assert found == POLLING_SOURCES


async def test_the_marked_routes_are_exactly_the_polled_ones(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    marked = {
        res.canonical
        for res in admin.harness.app.router.resources()
        if any(getattr(r.handler, gate_module.POLLED_ATTR, False) for r in res)
    }
    assert marked == POLLED_ROUTES


@pytest.mark.parametrize("route", sorted(POLLED_ROUTES))
async def test_a_polled_request_does_not_slide_the_idle_window(
    make_web: WebFactory, route: str
) -> None:
    admin = await make_ready_admin(make_web)
    set_window(admin.harness, admin.id_hash, idle=timedelta(minutes=2))
    before = window(admin.harness, admin.id_hash).admin_until
    path = route
    for key, value in SAMPLES.items():
        path = path.replace(key, value)
    await admin.browser.get(path, allow_redirects=False)  # 200, 404 or 422: the gate ran
    assert window(admin.harness, admin.id_hash).admin_until == before


async def test_an_ordinary_request_still_slides_it(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    set_window(admin.harness, admin.id_hash, idle=timedelta(minutes=2))
    before = window(admin.harness, admin.id_hash).admin_until
    assert (await admin.browser.get("/admin")).status == 200
    after = window(admin.harness, admin.id_hash).admin_until
    assert before is not None and after is not None and after - before > timedelta(minutes=20)


async def test_a_client_header_cannot_mark_a_request_polled(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    set_window(admin.harness, admin.id_hash, idle=timedelta(minutes=2))
    before = window(admin.harness, admin.id_hash).admin_until
    headers = {"HX-Request": "true", "HX-Trigger": "poll", "X-Polled": "1"}
    await admin.browser.get("/admin/users", headers=headers)
    after = window(admin.harness, admin.id_hash).admin_until
    assert before is not None and after is not None and after > before
