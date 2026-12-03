"""The Anti-spam panel. Hostile first: ``<script>`` in the rspamd answer, a password
that must never leave the database, an env-set rspamd that cannot be touched, Docker or the helper
missing."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from sqlalchemy import select

from pyexchangeserver.adminops import settings
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import AdminAudit, ServerSetting
from pyexchangeserver.web.apps.admin import settings_panel

from ..harness import WebFactory, dev_config
from ..helpers import assert_clean_markup
from .fake_helper import FakeHelper
from .support import Admin, audit_rows, make_ready_admin, post

PASSWORD = "ctl-pass-4711"
HOSTILE = "<script>alert(1)</script>"


class FakeController:
    """The controller's ``/stat``: whatever the test puts in ``reply``."""

    def __init__(self) -> None:
        self.reply: object = {
            "version": "3.9.1",
            "scanned": 1234,
            "spam_count": 100,
            "ham_count": 1100,
            "learned": 7,
            "uptime": 90000,
            "actions": {"reject": 3, "no action": 1100},
        }
        self.status = 200
        self.passwords: list[str] = []
        self.server = TestServer(self._app())

    def _app(self) -> web.Application:
        async def stat(request: web.Request) -> web.Response:
            self.passwords.append(request.headers.get("Password", ""))
            return web.json_response(self.reply, status=self.status)

        app = web.Application()
        app.router.add_get("/stat", stat)
        return app

    @property
    def url(self) -> str:
        return str(self.server.make_url("")).rstrip("/")


@pytest_asyncio.fixture
async def controller() -> AsyncIterator[FakeController]:
    fake = FakeController()
    await fake.server.start_server()
    yield fake
    await fake.server.close()


@pytest.fixture(autouse=True)
def _fast_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_panel, "RESTART_DELAY", 0.0)


async def _post(admin: Admin, path: str, **data: str):  # noqa: ANN202
    token = await admin.harness.csrf_token(admin.browser)
    return await post(admin.browser, path, data, token=token)


async def _page(admin: Admin, path: str = "/admin/antispam") -> str:
    return await (await admin.browser.get(path)).text()


def stored(admin: Admin) -> dict[str, str]:
    with session_scope(admin.harness.factory) as session:
        return {r.key: r.value for r in session.scalars(select(ServerSetting))}


async def _until(check) -> None:  # noqa: ANN001
    for _ in range(300):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it did not happen")


async def test_a_non_admin_gets_404_everywhere(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    alice = harness.browser(harness.user)
    token = await harness.csrf_token(alice)
    assert (await alice.get("/admin/antispam")).status == 404
    assert (await alice.get("/admin/antispam/progress")).status == 404
    for tail in ("/enable", "/disable", "/settings"):
        assert (await post(alice, f"/admin/antispam{tail}", {}, token=token)).status == 404


async def test_every_change_needs_the_step_up(make_web: WebFactory, helper: FakeHelper) -> None:
    helper.absent = False
    admin = await make_ready_admin(make_web, sudo=False)
    for tail in ("/enable", "/disable", "/settings"):
        response = await _post(admin, f"/admin/antispam{tail}")
        assert response.status == 303 and response.headers["Location"].startswith("/admin/confirm")
    assert stored(admin) == {} and "rspamd-enable" not in helper.verbs()


async def test_the_rspamd_answer_is_escaped_and_only_numbers_and_short_text_survive(
    make_web: WebFactory, controller: FakeController
) -> None:
    controller.reply = {
        "version": HOSTILE,
        "scanned": "<b>many</b>",
        "spam_count": 5,
        "actions": {HOSTILE: 2, "ok": HOSTILE},
        "extra": HOSTILE,
    }
    cfg = dev_config(
        rspamd_url=controller.url,
        rspamd_controller_url=controller.url,
        rspamd_password="learn-pw",
    )
    admin = await make_ready_admin(make_web, config=cfg)
    page = await _page(admin)
    assert HOSTILE not in page and "<b>many" not in page
    assert "&lt;script&gt;" in page
    assert_clean_markup(page)
    assert controller.passwords == ["learn-pw"] and "learn-pw" not in page


async def test_statistics_are_shown_and_an_unreachable_rspamd_is_said_plainly(
    make_web: WebFactory, controller: FakeController
) -> None:
    cfg = dev_config(rspamd_url=controller.url, rspamd_controller_url=controller.url)
    admin = await make_ready_admin(make_web, config=cfg)
    page = await _page(admin)
    assert "1,234" in page and "messages checked" in page and "3.9.1" in page
    controller.status = 500
    assert "did not answer the statistics request" in await _page(admin)
    off = await make_ready_admin(make_web, address="b@example.invalid")
    assert "not filtered for spam" in await _page(off)


async def test_an_env_set_rspamd_is_running_and_read_only(
    make_web: WebFactory, helper: FakeHelper, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper.absent = False
    helper.containers = {"rspamd": "Up 3 days"}
    monkeypatch.setenv("PYEXCHANGE_RSPAMD_URL", "http://127.0.0.1:11333")
    cfg = dev_config(rspamd_url="http://127.0.0.1:1", rspamd_controller_url="http://127.0.0.1:1")
    admin = await make_ready_admin(make_web, config=cfg)
    page = await _page(admin)
    assert "env file" in page and "Up 3 days" in page
    assert "Turn spam filtering" not in page
    for tail in ("/enable", "/disable"):
        response = await _post(admin, f"/admin/antispam{tail}")
        assert response.status == 422 and "env file" in await response.text()
    assert stored(admin) == {} and not {"rspamd-enable", "rspamd-disable"} & set(helper.verbs())


async def test_without_the_helper_it_says_so_and_shows_the_command(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    admin = await make_ready_admin(make_web)
    page = await _page(admin)
    assert "not running" in page and "run_rspamd_docker.sh" in page
    assert "Turn spam filtering on" not in page
    response = await _post(admin, "/admin/antispam/enable")
    assert response.status == 422 and stored(admin) == {}
    assert "rspamd-enable" not in helper.verbs()


async def test_docker_missing_is_said_in_plain_words(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    helper.docker = False
    admin = await make_ready_admin(make_web)
    page = await _page(admin)
    assert "Docker is not installed" in page and "Turn spam filtering on" not in page
    response = await _post(admin, "/admin/antispam/enable")
    assert response.status == 422 and "Docker is not installed" in await response.text()
    assert "rspamd-enable" not in helper.verbs()
    # the helper itself may find Docker gone after the status looked fine
    helper.docker = True
    helper.data["rspamd-enable"] = {"docker": False, "enabled": False}
    assert (await _post(admin, "/admin/antispam/enable")).status == 303
    await asyncio.sleep(0.1)
    assert "Docker is not installed" in await _page(admin) and stored(admin) == {}


async def test_turning_it_on_stores_the_loopback_url_and_the_password_then_applies_safely(
    make_web: WebFactory, helper: FakeHelper, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    helper.absent = False
    helper.secret["rspamd-enable"] = PASSWORD
    helper.data["rspamd-enable"] = {"docker": True, "enabled": True}
    admin = await make_ready_admin(make_web)
    response = await _post(admin, "/admin/antispam/enable")
    assert response.status == 303
    await _until(lambda: "restart-server" in helper.verbs())
    held = stored(admin)
    assert held["RSPAMD_URL"] == "http://127.0.0.1:11333" and held["RSPAMD_PASSWORD"] == PASSWORD
    assert json.loads(held[settings.REVERT_KEY]) == {}  # nothing was in force before
    with session_scope(admin.harness.factory) as session:
        secret_row = session.get(ServerSetting, "RSPAMD_PASSWORD")
        assert secret_row is not None and secret_row.is_secret
        for row in session.scalars(select(AdminAudit)):
            assert PASSWORD not in json.dumps([row.detail, row.target])
    actions = [r.action for r in audit_rows(admin.harness)]
    assert "settings-apply" in actions
    page = await _page(admin)
    assert PASSWORD not in page and PASSWORD not in caplog.text
    assert "rspamd is running" in page


async def test_turning_it_off_stops_it_and_removes_the_settings_with_a_revert_point(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    cfg = dev_config(
        rspamd_url="http://127.0.0.1:11333",
        rspamd_controller_url="http://127.0.0.1:1",
        overlay_in_force=(("RSPAMD_PASSWORD", PASSWORD), ("RSPAMD_URL", "http://127.0.0.1:11333")),
    )
    admin = await make_ready_admin(make_web, config=cfg)
    with session_scope(admin.harness.factory) as session:
        settings.put_managed(session, "RSPAMD_URL", "http://127.0.0.1:11333")
        settings.put_managed(session, "RSPAMD_PASSWORD", PASSWORD)
    assert "Turn spam filtering off" in await _page(admin)
    assert (await _post(admin, "/admin/antispam/disable")).status == 303
    await _until(lambda: "restart-server" in helper.verbs())
    held = stored(admin)
    assert "RSPAMD_URL" not in held and "RSPAMD_PASSWORD" not in held
    assert json.loads(held[settings.REVERT_KEY]) == {
        "RSPAMD_PASSWORD": PASSWORD,
        "RSPAMD_URL": "http://127.0.0.1:11333",
    }
    assert helper.verbs().index("rspamd-disable") < helper.verbs().index("restart-server")


async def test_the_helper_refusing_leaves_the_settings_alone_and_says_why(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    helper.refuse["rspamd-enable"] = ("failed", "the rspamd script failed: <script>x</script>")
    admin = await make_ready_admin(make_web)
    assert (await _post(admin, "/admin/antispam/enable")).status == 303
    await asyncio.sleep(0.1)
    page = await _page(admin)
    assert "The helper said no" in page and "<script>x" not in page
    assert stored(admin) == {} and "restart-server" not in helper.verbs()


async def test_greylisting_and_helo_save_as_pending_and_a_bad_value_saves_nothing(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    bad = await _post(
        admin,
        "/admin/antispam/settings",
        **{"s-GREYLIST": "on", "s-GREYLIST_MIN_WAIT": "soon", "s-HELO_FORGERY_REJECT": "off"},
    )
    assert bad.status == 422 and "number of seconds" in await bad.text()
    assert stored(admin) == {}
    ok = await _post(
        admin,
        "/admin/antispam/settings",
        **{"s-GREYLIST": "off", "s-GREYLIST_MIN_WAIT": "600", "s-HELO_FORGERY_REJECT": ""},
    )
    assert ok.status == 303
    assert stored(admin) == {"GREYLIST": "0", "GREYLIST_MIN_WAIT": "600"}
    page = await _page(admin)
    assert "Waiting to be applied" in page and "Greylisting" in page
