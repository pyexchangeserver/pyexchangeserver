"""The Backups panel. Hostile first: a key that must be shown once and nowhere else,
secrets that never reach the audit or the log, an already-configured box that cannot be overwritten
without a typed confirmation, the helper absent."""

from __future__ import annotations

import json
import logging

import pytest
from sqlalchemy import select

from pyexchangeserver.config import Config
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import AdminAudit
from pyexchangeserver.web.apps.admin.backups import own_hosts

from ..harness import WebFactory, dev_config
from ..helpers import assert_clean_markup
from .fake_helper import FakeHelper
from .support import Admin, audit_rows, make_ready_admin, post

KEY = "c2VjcmV0LWVuY3J5cHRpb24ta2V5LTMyLWJ5dGVzISE="
SECRET = "s3-secret-access-key/with+chars=="
TOPIC = "my-long-random-topic-9876"
S3 = {
    "endpoint": "https://s3.example.invalid",
    "bucket": "my-bucket",
    "access_key_id": "AKIAEXAMPLE123",
    "secret_access_key": SECRET,
}


async def _post(admin: Admin, path: str, **data: str):  # noqa: ANN202
    token = await admin.harness.csrf_token(admin.browser)
    return await post(admin.browser, path, data, token=token)


async def _page(admin: Admin, path: str = "/admin/backups") -> str:
    return await (await admin.browser.get(path)).text()


def all_audit_text(admin: Admin) -> str:
    with session_scope(admin.harness.factory) as session:
        return json.dumps([[r.detail, r.target] for r in session.scalars(select(AdminAudit))])


async def test_a_non_admin_gets_404_everywhere(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    alice = harness.browser(harness.user)
    token = await harness.csrf_token(alice)
    assert (await alice.get("/admin/backups")).status == 404
    for tail in ("configure", "enable", "disable", "alerts", "alerts/test", "monitor/enable"):
        assert (await post(alice, f"/admin/backups/{tail}", {}, token=token)).status == 404


async def test_every_change_needs_the_step_up(make_web: WebFactory, helper: FakeHelper) -> None:
    helper.absent = False
    admin = await make_ready_admin(make_web, sudo=False)
    for tail in ("configure", "enable", "disable", "alerts", "alerts/test", "monitor/disable"):
        response = await _post(admin, f"/admin/backups/{tail}", **S3)
        assert response.status == 303 and response.headers["Location"].startswith("/admin/confirm")
    assert [c for c in helper.calls if c[0] != "status"] == []


async def test_the_helper_absent_is_said_and_nothing_is_offered(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    admin = await make_ready_admin(make_web)
    page = await _page(admin)
    assert "helper is not available" in page and "install-systemd" in page
    assert "Save the backup settings" not in page
    response = await _post(admin, "/admin/backups/configure", **S3)
    assert response.status == 422 and "not running" in await response.text()
    assert SECRET not in await response.text()


async def test_the_key_is_shown_once_and_never_logged_audited_or_redirected(
    make_web: WebFactory, helper: FakeHelper, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    helper.absent = False
    helper.secret["backup-configure"] = KEY
    admin = await make_ready_admin(make_web)
    response = await _post(admin, "/admin/backups/configure", **S3)
    assert response.status == 200
    page = await response.text()
    assert KEY in page and SECRET not in page
    assert "no-store" in response.headers["Cache-Control"]
    assert "data-key-saved" in page and "required" in page
    assert_clean_markup(page)
    assert helper.calls[-1][0] == "backup-configure"
    assert helper.calls[-1][1]["overwrite"] is False
    assert KEY not in all_audit_text(admin) and SECRET not in all_audit_text(admin)
    assert KEY not in caplog.text and SECRET not in caplog.text
    # not on the page again, not after a reload of the panel
    helper.configured = {"s3": True, "ssec_key": True, "ntfy": False, "rspamd_password": False}
    assert KEY not in await _page(admin)
    assert [r.action for r in audit_rows(admin.harness)] == ["backup-configure"]


async def test_backups_cannot_be_turned_on_without_the_saved_it_box(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    helper.configured = {"s3": True, "ssec_key": True, "ntfy": False, "rspamd_password": False}
    admin = await make_ready_admin(make_web)
    for data in ({}, {"saved": ""}):
        response = await _post(admin, "/admin/backups/enable", **data)
        assert response.status == 422 and "saved the encryption key" in await response.text()
    assert "backup-enable" not in helper.verbs()
    ok = await _post(admin, "/admin/backups/enable", saved="on")
    assert ok.status == 303 and "backup-enable" in helper.verbs()
    assert "backup-enable" in [r.action for r in audit_rows(admin.harness)]


async def test_a_configured_box_is_shown_and_not_overwritten_without_the_typed_word(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    helper.configured = {"s3": True, "ssec_key": True, "ntfy": True, "rspamd_password": False}
    helper.services["litestream"] = "active"
    helper.jobs = {
        "last_config_backup": {
            "ok": True,
            "last_attempt": "2026-11-06T03:00:00Z",
            "last_success": "2026-11-06T03:00:00Z<script>",
        },
        "last_restore_drill": {"ok": False, "last_attempt": "2026-11-02", "last_success": ""},
    }
    admin = await make_ready_admin(make_web)
    page = await _page(admin)
    assert "already set up" in page and "Turn backups off" in page
    assert "<script>" not in page and "&lt;script&gt;" in page
    assert "2026-11-06T03:00:00Z" in page and "failed" in page
    for typed in ("", "replace", "REPLACE "):
        response = await _post(admin, "/admin/backups/configure", replace=typed, **S3)
        assert response.status == 422 and "type REPLACE" in await response.text()
        response = await _post(
            admin,
            "/admin/backups/alerts",
            ntfy_server="https://ntfy.example.invalid",
            ntfy_topic=TOPIC,
            replace=typed,
        )
        assert response.status == 422
    assert "backup-configure" not in helper.verbs() and "alerts-configure" not in helper.verbs()
    done = await _post(admin, "/admin/backups/configure", replace="REPLACE", **S3)
    assert done.status == 303  # the existing key was kept: nothing to show
    assert helper.calls[-1][1]["overwrite"] is True


async def test_the_helper_refusing_is_shown_escaped_and_no_secret_comes_back(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    helper.refuse["backup-configure"] = ("bad_request", "endpoint: <script>x</script>")
    admin = await make_ready_admin(make_web)
    response = await _post(admin, "/admin/backups/configure", **S3)
    page = await response.text()
    assert response.status == 422 and "<script>x" not in page and "bad_request" in page
    assert SECRET not in page and "AKIAEXAMPLE123" not in page
    assert 'value="https://s3.example.invalid"' in page  # what is safe to keep stays typed


async def test_alerts_are_saved_the_topic_stays_out_of_the_audit_and_the_monitor_gets_own_names(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    cfg = dev_config(helo_name="mail.example.invalid")
    admin = await make_ready_admin(make_web, config=cfg)
    response = await _post(
        admin,
        "/admin/backups/alerts",
        ntfy_server="https://ntfy.example.invalid",
        ntfy_topic=TOPIC,
        healthcheck_url="",
    )
    assert response.status == 303
    verbs = helper.verbs()
    assert verbs.index("alerts-configure") < verbs.index("monitor-enable")
    enable = next(a for v, a in helper.calls if v == "monitor-enable")
    assert enable == {"public_host": "mail.example.invalid"}  # the dev origin is an IP: no name
    assert TOPIC not in all_audit_text(admin)
    test = await _post(admin, "/admin/backups/alerts/test")
    assert test.status == 303 and "alerts-test" in helper.verbs()


async def test_the_monitor_buttons_use_this_boxs_names(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    cfg = dev_config(helo_name="mail.example.invalid")
    admin = await make_ready_admin(make_web, config=cfg)
    assert (await _post(admin, "/admin/backups/monitor/enable")).status == 303
    assert next(a for v, a in helper.calls if v == "monitor-enable")["public_host"] == (
        "mail.example.invalid"
    )
    assert (await _post(admin, "/admin/backups/monitor/disable")).status == 303
    assert "monitor-disable" in helper.verbs()
    assert (await _post(admin, "/admin/backups/monitor/sideways")).status in (404, 405)


def test_own_hosts_come_from_the_config_and_hostile_values_are_dropped() -> None:
    assert own_hosts(
        Config(helo_name="Mail.Example.Invalid", web_origin="https://w.example.invalid")
    ) == (
        "mail.example.invalid",
        "w.example.invalid",
    )
    assert own_hosts(Config(dkim_domain="example.invalid")) == ("mail.example.invalid", "")
    assert own_hosts(Config(helo_name="a b;id")) == ("", "")
    assert own_hosts(Config(web_origin="https://203.0.113.9")) == ("", "")
    assert own_hosts(Config()) == ("", "")
