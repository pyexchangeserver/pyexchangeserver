"""Later additions to the helper: ``monitor-enable`` carries the box's own host names to the
monitor, ``alerts-send`` pushes a notice. Hostile requests first."""

from __future__ import annotations

import http.server
import stat
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from pyexchangeserver.admin import cli
from pyexchangeserver.adminops import helperclient as hc
from pyexchangeserver.adminops import pushhook

from .admin_helper_env import Box, call, make_box, running
from .test_ops_admin_helper_verbs import SCRIPT, _Ntfy

HOSTILE = [
    "mail.example.invalid\nPYX_OPS_X=1",
    "a b",
    "a;id",
    "$(id)",
    "../etc",
    "-rf",
    "mail_example.invalid",
    "é.invalid",
    "a" * 300,
    "https://mail.example.invalid",
    "mail.example.invalid/x",
    123,
    None,
    ["a"],
]


@pytest.fixture
def ntfy_port() -> Iterator[int]:
    _Ntfy.seen = []
    _Ntfy.status = 200
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Ntfy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Box]:
    b = make_box(tmp_path, monkeypatch)
    yield b
    b.listener.close()


@pytest.fixture
def sock_path(tmp_path: Path) -> Path:
    return tmp_path / "h.sock"


@pytest.fixture
def served(box: Box, sock_path: Path) -> Iterator[Box]:
    with running(box.cfg, sock_path):
        yield box


@pytest.mark.parametrize("field", ["public_host", "webmail_host"])
def test_hostile_host_names_are_refused_and_write_nothing(
    served: Box, sock_path: Path, field: str
) -> None:
    for bad in HOSTILE:
        reply = call(sock_path, "monitor-enable", {field: bad})
        assert reply["ok"] is False and reply["error"] == "bad_request", bad
    assert not served.cfg.monitor_env.exists()
    assert not any(line.startswith("systemctl enable") for line in served.log)


def test_monitor_enable_without_names_changes_nothing_but_the_timer(
    served: Box, sock_path: Path
) -> None:
    assert call(sock_path, "monitor-enable")["ok"]
    assert not served.cfg.monitor_env.exists()
    assert "systemctl enable --now pyx-monitor.timer" in served.log


def test_monitor_enable_keeps_the_boxs_own_names_for_the_monitor(
    served: Box, sock_path: Path
) -> None:
    args = {"public_host": "mail.example.invalid", "webmail_host": "webmail.example.invalid"}
    assert call(sock_path, "monitor-enable", args)["ok"]
    path = served.cfg.monitor_env
    assert path.read_text(encoding="utf-8") == (
        "PYX_OPS_PUBLIC_HOST=mail.example.invalid\nPYX_OPS_WEBMAIL_HOST=webmail.example.invalid\n"
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # a later call with one name replaces that name and keeps the other
    assert call(sock_path, "monitor-enable", {"public_host": "mx.example.invalid"})["ok"]
    assert path.read_text(encoding="utf-8") == (
        "PYX_OPS_PUBLIC_HOST=mx.example.invalid\nPYX_OPS_WEBMAIL_HOST=webmail.example.invalid\n"
    )


def test_the_names_are_what_the_monitor_reads(served: Box, sock_path: Path) -> None:
    from pyxops.common import Settings, read_env_file

    call(sock_path, "monitor-enable", {"public_host": "mail.example.invalid"})
    env = read_env_file(served.cfg.monitor_env)
    assert Settings.from_env(env).public_host == "mail.example.invalid"


def test_the_monitor_unit_reads_that_file() -> None:
    unit = (SCRIPT.parent / "pyx-monitor.service").read_text(encoding="utf-8")
    assert "EnvironmentFile=-/etc/pyexchangeserver/backup/monitor.env" in unit


@pytest.mark.parametrize("field", ["title", "message"])
def test_alerts_send_refuses_hostile_text_and_sends_nothing(
    served: Box,
    sock_path: Path,
    ntfy_port: int,
    field: str,
) -> None:
    served.cfg.backup_dir.mkdir(parents=True)
    served.cfg.ntfy_env.write_text(
        f"PYX_NTFY_URL=http://127.0.0.1:{ntfy_port}/t-opic\n", encoding="utf-8"
    )
    good = {"title": "Admin notice", "message": "An admin was added"}
    for bad in ("a\nb", "a\r\nTitle: x", "é", "\x00", "", "x" * 400, 5, None):
        reply = call(sock_path, "alerts-send", {**good, field: bad})
        assert reply["ok"] is False and reply["error"] == "bad_request", repr(bad)
    assert call(sock_path, "alerts-send", {**good, "priority": "loud"})["ok"] is False
    assert _Ntfy.seen == []


def test_alerts_send_posts_the_notice_and_without_config_says_so(
    served: Box,
    sock_path: Path,
    ntfy_port: int,
) -> None:
    args = {"title": "Admin notice", "message": "An admin was added"}
    assert call(sock_path, "alerts-send", args)["error"] == "not_configured"
    served.cfg.backup_dir.mkdir(parents=True)
    served.cfg.ntfy_env.write_text(
        f"PYX_NTFY_URL=http://127.0.0.1:{ntfy_port}/t-opic\n", encoding="utf-8"
    )
    reply = call(sock_path, "alerts-send", {**args, "priority": "high"})
    assert reply["ok"] and reply["data"]["sent"] is True
    assert _Ntfy.seen == [("/t-opic", b"An admin was added")]


def test_a_role_changed_on_the_command_line_reaches_the_phone_through_the_helper(
    served: Box,
    sock_path: Path,
    ntfy_port: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``pyexchange-admin`` is a process of its own, and the hook used to be the server's alone."""
    monkeypatch.setattr(pushhook, "HelperClient", lambda: hc.HelperClient(str(sock_path)))
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{tmp_path / 'cli.db'}")
    for address in ("alex@example.org", "sam@example.org"):
        assert cli.main(["add-user", address, "--password", "pw"]) == 0
    assert cli.main(["grant-admin", "sam@example.org"]) == 0
    assert _Ntfy.seen == []  # no alerts are set up ...
    assert [r for r in caplog.records if r.name == pushhook.__name__] == []  # ... so none failed
    served.cfg.backup_dir.mkdir(parents=True)
    served.cfg.ntfy_env.write_text(
        f"PYX_NTFY_URL=http://127.0.0.1:{ntfy_port}/t-opic\n", encoding="utf-8"
    )
    assert cli.main(["revoke-admin", "sam@example.org"]) == 0
    assert _Ntfy.seen == [("/t-opic", b"An admin role was taken away.")]


def test_the_client_makes_any_text_acceptable_to_the_schema() -> None:
    assert hc.printable("a\r\nbé\x00", 80) == "a??b??"
    assert hc.printable("x" * 500, 80) == "x" * 80
    assert hc.printable("", 80) == "?"
    assert hc.JOURNAL_UNITS and hc.JOURNAL_MAX_LINES == 500


def test_the_journal_lists_match_the_helpers() -> None:
    import pyx_admin_helper as helper

    assert hc.JOURNAL_UNITS == helper.JOURNAL_UNITS
    assert hc.JOURNAL_LEVELS == helper.JOURNAL_LEVELS
    assert hc.JOURNAL_MAX_LINES == helper.JOURNAL_MAX_LINES
