"""The Settings panel. Hostile first: markup in a stored value, a secret that must never
come back out (page, audit, log), the step-up, the env file winning, the helper absent."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from sqlalchemy import select

from pyexchangeserver.adminops import settings
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import AdminAudit, ServerSetting
from pyexchangeserver.web.apps.admin import settings_panel

from ..harness import WebFactory, dev_config
from ..helpers import assert_clean_markup
from .fake_helper import FakeHelper, restart_state
from .support import Admin, audit_rows, make_ready_admin, post

SECRET = "sekrit-relay-pw-4711"
HOSTILE = "<script>alert(1)</script>"


async def _post(admin: Admin, path: str, **data: str):  # noqa: ANN202
    token = await admin.harness.csrf_token(admin.browser)
    return await post(admin.browser, path, data, token=token)


async def _page(admin: Admin, path: str = "/admin/settings") -> str:
    return await (await admin.browser.get(path)).text()


def stored(admin: Admin) -> dict[str, str]:
    with session_scope(admin.harness.factory) as session:
        return {r.key: r.value for r in session.scalars(select(ServerSetting))}


@pytest.fixture(autouse=True)
def _fast_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_panel, "RESTART_DELAY", 0.0)


async def test_a_non_admin_gets_404_everywhere(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    alice = harness.browser(harness.user)
    token = await harness.csrf_token(alice)
    assert (await alice.get("/admin/settings")).status == 404
    assert (await alice.get("/admin/settings/outcome")).status == 404
    for tail in ("", "/apply", "/discard", "/allow-list"):
        assert (await post(alice, f"/admin/settings{tail}", {}, token=token)).status == 404


async def test_every_change_needs_the_step_up(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web, sudo=False)
    for tail in ("", "/apply", "/discard", "/allow-list"):
        response = await _post(admin, f"/admin/settings{tail}", **{"s-LOG_LEVEL": "DEBUG"})
        assert response.status == 303 and response.headers["Location"].startswith("/admin/confirm")
    assert stored(admin) == {} and not audit_rows(admin.harness)


async def test_a_stored_value_with_markup_is_escaped_and_the_page_is_clean(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    response = await _post(admin, "/admin/settings", **{"s-SMARTHOST_USER": HOSTILE})
    assert response.status == 303
    page = await _page(admin)
    assert HOSTILE not in page and "&lt;script&gt;" in page
    assert_clean_markup(page)


async def test_a_secret_is_write_only_page_audit_and_log(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    admin = await make_ready_admin(make_web)
    response = await _post(admin, "/admin/settings", **{"s-SMARTHOST_PASSWORD": SECRET})
    assert response.status == 303
    assert stored(admin)["SMARTHOST_PASSWORD"] == SECRET
    page = await _page(admin)
    assert SECRET not in page and 'name="s-SMARTHOST_PASSWORD"' in page
    assert 'value=""' in page
    with session_scope(admin.harness.factory) as session:
        for row in session.scalars(select(AdminAudit)):
            assert SECRET not in json.dumps([row.detail, row.target])
    assert SECRET not in caplog.text
    # left empty it stays; the remove box clears it
    await _post(admin, "/admin/settings", **{"s-SMARTHOST_PASSWORD": ""})
    assert stored(admin)["SMARTHOST_PASSWORD"] == SECRET
    await _post(admin, "/admin/settings", **{"clear-SMARTHOST_PASSWORD": "on"})
    assert "SMARTHOST_PASSWORD" not in stored(admin)


async def test_the_env_file_wins_and_the_row_is_read_only(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYEXCHANGE_LOG_LEVEL", "WARNING")
    monkeypatch.setenv("PYEXCHANGE_SMARTHOST_PASSWORD", SECRET)
    admin = await make_ready_admin(make_web)
    page = await _page(admin)
    assert "Set in the env file" in page and "WARNING" in page and SECRET not in page
    assert 'name="s-LOG_LEVEL"' not in page
    await _post(admin, "/admin/settings", **{"s-LOG_LEVEL": "DEBUG", "s-SMARTHOST_PASSWORD": "x"})
    assert stored(admin) == {}


async def test_a_bad_value_saves_nothing_and_says_which(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    response = await _post(
        admin,
        "/admin/settings",
        **{"s-LOG_LEVEL": "DEBUG", "s-SMTP_MAX_CONNECTIONS": "lots", "s-SMARTHOST": "a b"},
    )
    assert response.status == 422
    page = await response.text()
    assert "whole number" in page and "host or host:port" in page
    assert "lots" in page  # what was typed stays
    assert stored(admin) == {} and not audit_rows(admin.harness)


async def test_a_saved_value_is_pending_until_the_server_uses_it(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    await _post(admin, "/admin/settings", **{"s-LOG_LEVEL": "DEBUG", "s-GREYLIST": "off"})
    page = await _page(admin)
    assert "Waiting to be applied" in page and "Log level" in page
    assert "Greylisting" not in page  # that one lives on the Anti-spam page
    assert stored(admin) == {"LOG_LEVEL": "DEBUG"}
    # a process started with it has nothing pending
    cfg = dev_config(overlay_in_force=(("LOG_LEVEL", "DEBUG"),))
    other = await make_ready_admin(make_web, config=cfg, address="b@example.invalid")
    with session_scope(other.harness.factory) as session:
        settings.put(session, "LOG_LEVEL", "DEBUG")
        assert settings.pending_changes(session, cfg) == []


async def test_apply_without_the_helper_says_so_and_shows_the_command(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    admin = await make_ready_admin(make_web)
    await _post(admin, "/admin/settings", **{"s-LOG_LEVEL": "DEBUG"})
    page = await _page(admin)
    assert "helper is not available" in page and "sudo systemctl restart pyexchangeserver" in page
    assert "pyexchange-admin settings-revert" in page and "Apply and restart" not in page
    response = await _post(admin, "/admin/settings/apply")
    assert response.status == 422 and "not running" in await response.text()
    assert settings.REVERT_KEY not in stored(admin) and "restart-server" not in helper.verbs()


async def test_apply_stores_the_old_values_and_asks_the_helper_to_restart(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    cfg = dev_config(overlay_in_force=(("LOG_LEVEL", "INFO"), ("SMARTHOST_PASSWORD", SECRET)))
    admin = await make_ready_admin(make_web, config=cfg)
    with session_scope(admin.harness.factory) as session:
        settings.put(session, "LOG_LEVEL", "INFO")
        settings.put(session, "SMARTHOST_PASSWORD", SECRET)
    await _post(
        admin, "/admin/settings", **{"s-LOG_LEVEL": "DEBUG", "s-SMARTHOST": "relay.example"}
    )
    assert "Apply and restart" in await _page(admin)
    response = await _post(admin, "/admin/settings/apply")
    assert response.status == 303 and "settings-applying" in response.headers["Location"]
    for _ in range(100):
        if "restart-server" in helper.verbs():
            break
        await asyncio.sleep(0.01)
    assert helper.verbs().count("restart-server") == 1
    held = stored(admin)
    # the revert row holds what the process runs on, not the pending proposal
    assert json.loads(held[settings.REVERT_KEY]) == {
        "LOG_LEVEL": "INFO",
        "SMARTHOST_PASSWORD": SECRET,
    }
    applied = [r for r in audit_rows(admin.harness) if r.action == "settings-apply"]
    assert len(applied) == 1
    assert json.loads(applied[0].detail)["settings"] == ["LOG_LEVEL", "SMARTHOST"]
    with session_scope(admin.harness.factory) as session:
        for row in session.scalars(select(AdminAudit)):
            assert SECRET not in json.dumps([row.detail, row.target])


async def test_the_outcome_is_shown_from_the_helper_status_a_revert_included(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    admin = await make_ready_admin(make_web)
    helper.restart = restart_state("ok", "answered after 4 s")
    page = await _page(admin)
    assert "settings are in use" in page and "answered after 4 s" in page
    helper.restart = restart_state(
        "reverted", "no answer in 60 s <script>x</script>", reverted=True
    )
    page = await _page(admin)
    assert "old ones were put back" in page and "<script>x" not in page
    helper.restart = restart_state("running")
    fragment = await _page(admin, "/admin/settings/outcome")
    assert "restarting" in fragment and "hx-get" in fragment and "<html" not in fragment
    helper.restart = restart_state("failed", "")
    assert "did not help" in await _page(admin, "/admin/settings/outcome")


async def test_discard_puts_the_stored_values_back_to_the_ones_in_force(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    await _post(admin, "/admin/settings", **{"s-LOG_LEVEL": "DEBUG"})
    response = await _post(admin, "/admin/settings/discard")
    assert response.status == 303 and stored(admin) == {}
    assert "settings-discard" in [r.action for r in audit_rows(admin.harness)]


async def test_the_allow_list_refuses_one_that_excludes_the_client_and_is_hot(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    refused = await _post(admin, "/admin/settings/allow-list", allow="10.0.0.0/8")
    assert refused.status == 422 and "lock you out" in await refused.text()
    assert "ADMIN_ALLOW_IPS" not in stored(admin)
    bad = await _post(admin, "/admin/settings/allow-list", allow="not-an-ip")
    assert bad.status == 422 and "ADMIN_ALLOW_IPS" not in stored(admin)
    saved = await _post(admin, "/admin/settings/allow-list", allow="127.0.0.1")
    assert saved.status == 303 and stored(admin)["ADMIN_ALLOW_IPS"] == "127.0.0.1/32"
    assert (await admin.browser.get("/admin/settings")).status == 200  # still in
    cleared = await _post(admin, "/admin/settings/allow-list", allow="")
    assert cleared.status == 303 and "ADMIN_ALLOW_IPS" not in stored(admin)
