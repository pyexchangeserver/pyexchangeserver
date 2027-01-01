"""In a container the panels name docker commands, never systemctl;
the helper's socket is never tried; Apply restarts the server by itself; the Health page warns
about rewritten client addresses."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from lxml import html as lxml_html

from pyexchangeserver import clientaddr
from pyexchangeserver.adminops import deployment, selfrestart, settings
from pyexchangeserver.adminops import healthchecks as hc
from pyexchangeserver.config import Config
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import ServerSetting
from pyexchangeserver.web.apps.admin import settings_panel

from ..harness import WebFactory, dev_config
from .fake_helper import FakeHelper
from .support import Admin, make_ready_admin, post
from .test_dashboard import items


@pytest.fixture(autouse=True)
def _restore_deployment() -> Iterator[None]:
    yield
    deployment.configure(Config())
    clientaddr.reset()


@pytest.fixture(autouse=True)
def _fast_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_panel, "RESTART_DELAY", 0.0)


async def _post(admin: Admin, path: str, **data: str):  # noqa: ANN202
    token = await admin.harness.csrf_token(admin.browser)
    return await post(admin.browser, path, data, token=token)


async def _page(admin: Admin, path: str) -> str:
    return await (await admin.browser.get(path)).text()


def container_config(tmp_path: Path, **extra: object) -> Config:
    return dev_config(deployment="docker", state_dir=tmp_path / "state", **extra)


async def test_the_logs_and_antispam_panels_give_docker_commands(
    make_web: WebFactory, helper: FakeHelper, tmp_path: Path
) -> None:
    admin = await make_ready_admin(make_web, config=container_config(tmp_path))
    logs = await _page(admin, "/admin/logs")
    assert "docker compose logs --tail 100 pyexchange" in logs
    assert "journalctl" not in logs and "systemctl" not in logs
    anti = await _page(admin, "/admin/antispam")
    assert "docker compose --profile rspamd up -d" in anti
    assert "run_rspamd_docker.sh" not in anti and "PYEXCHANGE_RSPAMD_URL" in anti
    # the helper's socket is not tried in a container
    assert helper.calls == []


TOPIC = "a-topic-nobody-can-guess"


@pytest.mark.parametrize(
    ("address", "state", "says"),
    [
        (f"https://ntfy.example.org/{TOPIC}", "Done", "Set up"),
        (None, "To do", "PYX_NTFY_URL is not set."),
        (f"ntfy.example.org/{TOPIC}", "To do", "PYX_NTFY_URL is not a web address."),
    ],
)
async def test_the_panel_knows_whether_a_container_has_an_address_for_its_alerts(
    make_web: WebFactory,
    helper: FakeHelper,
    tmp_path: Path,
    address: str | None,
    state: str,
    says: str,
) -> None:
    """It needs no helper to send them, so "needs the helper, which is not running" was wrong. The
    address is as good as a password: no page shows it."""
    admin = await make_ready_admin(make_web, config=container_config(tmp_path, ntfy_url=address))
    home = await _page(admin, "/admin")
    assert items(home)["Set up alerts"] == state
    assert items(home)["Turn on backups"] == "Not known" and "needs the helper" not in home
    page = await _page(admin, "/admin/backups")
    tree = lxml_html.fromstring(page)
    assert "No helper in a container" in page
    assert tree.xpath("string(//pre)") == "docker compose --profile backup up -d"
    [card] = [
        " ".join(card.text_content().split())
        for card in tree.xpath("//div[contains(@class, 'admin-card')]")
        if card.xpath("string(h2)") == "Alerts"
    ]
    assert says in card
    if state == "To do":
        assert "Not set up" in card and "docker compose up -d" in card
        # (whoever has the file already must not be told to add a second address to it)
        assert (">> secrets/monitor.env" in card) == (address is None)
        assert ("If the monitor already sends alerts" in card) == (address is None)
        assert ("“Give the containers read access”" in card) == (address is None)
        assert ("Correct the line in secrets/monitor.env" in card) == (address is not None)
    else:
        assert "The monitor, a container of its own" in card and "secrets/" not in card
    for text in (home, page):
        assert TOPIC not in text and "systemd" not in text
    assert helper.calls == []


def test_the_address_of_the_alerts_gets_a_line_of_its_own(tmp_path: Path) -> None:
    """The commands of the page, run as they are: beside a line that has no end, and in no file."""
    shell = shutil.which("sh")  # (on Windows it is that of Git, and not in /bin)
    if shell is None:
        pytest.skip("there is no shell to run the commands in")
    deployment.configure(Config(deployment="docker"))
    *commands, start = deployment.alerts_command().splitlines()
    assert start == "docker compose up -d"
    for name, before in (("used", "PYX_HEALTHCHECK_URL=https://ping.example/1"), ("new", None)):
        folder = tmp_path / name
        folder.mkdir()
        if before:
            (folder / "secrets").mkdir()
            (folder / "secrets" / "monitor.env").write_text(before)
        subprocess.run([shell, "-e"], input="\n".join(commands).encode(), cwd=folder, check=True)
        lines = (folder / "secrets" / "monitor.env").read_text().split("\n")
        assert [x for x in lines if x] == [
            *([before] if before else []),
            "PYX_NTFY_URL=https://ntfy.sh/YOUR-TOPIC",
        ]


async def test_apply_in_a_container_records_the_marker_and_ends_the_process(
    make_web: WebFactory, helper: FakeHelper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ended: list[int] = []
    monkeypatch.setattr(selfrestart, "end_process", lambda *_a: ended.append(1))
    admin = await make_ready_admin(make_web, config=container_config(tmp_path))
    await _post(admin, "/admin/settings", **{"s-LOG_LEVEL": "DEBUG"})
    page = await _page(admin, "/admin/settings")
    assert "Apply and restart" in page and "No helper in a container" not in page
    assert "systemctl" not in page
    response = await _post(admin, "/admin/settings/apply")
    assert response.status == 303 and "settings-applying" in response.headers["Location"]
    for _ in range(200):
        if ended:
            break
        await asyncio.sleep(0.01)
    assert ended == [1]
    marker = selfrestart.read(tmp_path / "state")
    assert marker is not None and marker.state == "restarting"
    with session_scope(admin.harness.factory) as session:
        snapshot = session.get(ServerSetting, settings.REVERT_KEY)
        assert snapshot is not None and json.loads(snapshot.value) == {}
    assert helper.calls == []
    # the panel shows the self-restart's outcome like the helper's
    assert "The server is restarting" in await _page(admin, "/admin/settings/outcome")
    selfrestart.confirm(tmp_path / "state")  # still "restarting": not a start yet, nothing to close
    marker = selfrestart.read(tmp_path / "state")
    assert marker is not None
    marker.state = "reverted"
    marker.reverted = True
    marker.message = "the server did not start with the new settings"
    selfrestart.write(tmp_path / "state", marker)
    assert "old ones were put back" in await _page(admin, "/admin/settings")


async def test_a_container_without_a_state_directory_says_it_cannot_restart_itself(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    admin = await make_ready_admin(make_web, config=dev_config(deployment="docker"))
    await _post(admin, "/admin/settings", **{"s-LOG_LEVEL": "DEBUG"})
    page = await _page(admin, "/admin/settings")
    assert "Apply and restart" not in page
    assert "docker compose restart pyexchange" in page
    assert "docker compose run --rm --no-deps pyexchange pyexchange-admin settings-revert" in page
    assert "systemctl" not in page


async def test_a_systemd_box_with_self_restart_uses_the_helper_when_there_is_one(
    make_web: WebFactory, helper: FakeHelper, tmp_path: Path
) -> None:
    helper.absent = False
    cfg = dev_config(self_restart_flag=True, state_dir=tmp_path / "state")
    admin = await make_ready_admin(make_web, config=cfg)
    await _post(admin, "/admin/settings", **{"s-LOG_LEVEL": "DEBUG"})
    assert "Apply and restart" in await _page(admin, "/admin/settings")
    await _post(admin, "/admin/settings/apply")
    for _ in range(200):
        if "restart-server" in helper.verbs():
            break
        await asyncio.sleep(0.01)
    assert helper.verbs().count("restart-server") == 1
    assert selfrestart.read(tmp_path / "state") is None


# ---- the Health check ----------------------------------------------------------------------


def test_every_client_from_one_internal_address_is_a_warning() -> None:
    config = Config(deployment="docker")
    assert hc.client_address_check(config) is not None
    first = hc.client_address_check(config)
    assert first is not None and first.status == hc.INFO  # nothing seen yet
    for _ in range(6):
        clientaddr.record("smtp", "172.17.0.1")
        clientaddr.record("web", "172.17.0.1")
    check = hc.client_address_check(config)
    assert check is not None and check.status == hc.WARN
    assert "172.17.0.1" in check.summary and "slirp4netns" in check.summary
    assert "pasta" in check.summary and "docs/install-docker.md" in check.summary


def test_varied_or_outside_addresses_are_fine_and_loopback_is_not_counted() -> None:
    config = Config(deployment="docker")
    for i in range(12):
        clientaddr.record("smtp", f"203.0.113.{i}")
    check = hc.client_address_check(config)
    assert check is not None and check.status == hc.OK
    clientaddr.reset()
    for _ in range(30):
        clientaddr.record("web", "8.8.4.4")  # one real outside client: not a rewrite
        clientaddr.record("smtp", "127.0.0.1")  # the container's own health check
        clientaddr.record("smtp", "::1")
    check = hc.client_address_check(config)
    assert check is not None and check.status == hc.OK
    clientaddr.record("smtp", "not an address")
    clientaddr.record("smtp", None)


def test_outside_a_container_there_is_no_such_check() -> None:
    for _ in range(30):
        clientaddr.record("smtp", "10.0.0.1")
    assert hc.client_address_check(Config()) is None


def test_old_connections_are_forgotten() -> None:
    for _ in range(30):
        clientaddr.record("smtp", "10.0.0.1", now=1000.0)
    assert clientaddr.looks_rewritten(now=1000.0 + clientaddr.WINDOW + 5) is None
    assert clientaddr.looks_rewritten(now=1000.0 + 5) == ("10.0.0.1", 30)


def test_the_smtp_listener_and_the_web_guard_feed_it() -> None:
    from typing import Any

    from pyexchangeserver.httpguard import HttpAuthGuard
    from pyexchangeserver.smtp.limits import SmtpGuard, admit_transport

    class Transport:
        def get_extra_info(self, name: str) -> tuple[str, int]:
            return ("172.18.0.1", 5555) if name == "peername" else ("172.18.0.2", 2525)

    guard = SmtpGuard.from_config(Config())
    assert guard is not None
    transport: Any = Transport()
    admit_transport(guard, transport)
    web_guard = HttpAuthGuard(trusted=(), direct=True)
    request: Any = type("Request", (), {"remote": "172.18.0.1"})()
    assert web_guard.client_address(request) == "172.18.0.1"
    for _ in range(10):
        clientaddr.record("web", "172.18.0.1")
    assert clientaddr.looks_rewritten() is not None
