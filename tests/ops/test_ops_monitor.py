"""One monitor pass end to end: checks -> state machine -> ONE ntfy message -> state file ->
dead-man ping, with delivery failures, maintenance windows and secret hygiene."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from pyxops import checks, maintenance, monitor
from pyxops.alerts import Result
from pyxops.checks import Deps
from pyxops.common import Settings, load_secrets, read_json

T0 = 1_800_000_000.0


class Rig:
    """Scripted checks + recording fakes for ntfy and the ping."""

    def __init__(self, box: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
        self.box = box
        self.now = T0
        self.verdicts: dict[str, tuple[bool, str]] = {
            "service.pyexchange": (True, "active"),
            "http.ews.v4": (True, "405"),
            "disk.root": (True, "50% used"),
            "backup.config": (True, "fresh"),
        }
        self.sent: list[tuple[str, str, str, str]] = []
        self.pings: list[str] = []
        self.deliver = True
        self.executed: list[str] = []
        monkeypatch.setattr(checks, "all_checks", self._all_checks)
        monkeypatch.setattr(monitor, "all_checks", self._all_checks)

    def _all_checks(self, deps: Deps) -> list[tuple[str, Callable[[], Result]]]:
        def make(key: str) -> Callable[[], Result]:
            def fn() -> Result:
                self.executed.append(key)
                ok, detail = self.verdicts[key]
                return Result(key, ok, detail, key.upper())

            return fn

        return [(k, make(k)) for k in self.verdicts]

    def send(self, url: str, title: str, message: str, **kw: Any) -> bool:
        if not self.deliver:
            return False
        self.sent.append((url, title, message, str(kw.get("priority"))))
        return True

    def ping(self, url: str, **kw: Any) -> bool:
        self.pings.append(url)
        return True

    def run(self, **kw: Any):  # noqa: ANN202
        self.executed.clear()
        deps = Deps(settings=self.box, secrets=load_secrets(self.box), now=lambda: self.now)
        out = monitor.run_once(self.box, deps, send=self.send, ping=self.ping, **kw)
        self.now += 300
        return out


@pytest.fixture
def rig(box: Settings, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(box, monkeypatch)


def test_all_healthy_pings_the_dead_man_url_and_sends_nothing(rig: Rig) -> None:
    rig.run()
    assert rig.sent == []
    assert rig.pings == ["https://hc.invalid/ping/hc-secret-uuid-999"]


def test_failure_is_confirmed_alerted_once_then_recovered(rig: Rig) -> None:
    rig.verdicts["disk.root"] = (False, "98% used (limit 85%)")
    rig.run()
    assert rig.sent == [] and rig.pings == []  # one failing run: no alert, but also no ping
    rig.run()
    assert len(rig.sent) == 1 and rig.pings == []
    url, title, body, priority = rig.sent[0]
    assert url == "https://ntfy.invalid/very-secret-topic-xyz"
    assert title == "[pyx] ALERT: DISK.ROOT" and "98% used" in body and priority == "high"
    for _ in range(5):
        rig.run()
    assert len(rig.sent) == 1  # deduplicated while it keeps failing
    rig.verdicts["disk.root"] = (True, "60% used")
    rig.run()
    assert len(rig.sent) == 2 and rig.sent[1][1] == "[pyx] OK: DISK.ROOT"
    assert rig.pings  # healthy again -> ping resumes


def test_no_ping_while_anything_fails(rig: Rig) -> None:
    rig.verdicts["http.ews.v4"] = (False, "502")
    for _ in range(4):
        rig.run()
    assert rig.pings == []


def test_one_message_per_run_even_for_several_changes(rig: Rig) -> None:
    rig.verdicts["disk.root"] = (False, "98%")
    rig.verdicts["service.pyexchange"] = (False, "systemd reports 'failed'")
    rig.run()
    rig.run()
    assert len(rig.sent) == 1
    assert rig.sent[0][1] == "[pyx] 2 problem(s)"
    assert rig.sent[0][2].count("\n") == 1


def test_realert_after_six_hours(rig: Rig) -> None:
    rig.verdicts["disk.root"] = (False, "98%")
    rig.run()
    rig.run()
    for _ in range(70):  # 70 * 5 min = 5.8 h
        rig.run()
    assert len(rig.sent) == 1
    for _ in range(5):
        rig.run()
    assert len(rig.sent) == 2 and "STILL FAILING" in rig.sent[1][1]


def test_undeliverable_alert_is_retried_not_lost(rig: Rig) -> None:
    rig.verdicts["disk.root"] = (False, "98%")
    rig.deliver = False
    rig.run()
    rig.run()
    rig.run()
    assert rig.sent == []
    rig.deliver = True
    rig.run()
    assert len(rig.sent) == 1 and rig.sent[0][1].startswith("[pyx] ALERT")


def test_state_survives_between_runs_and_is_private(rig: Rig) -> None:
    rig.verdicts["disk.root"] = (False, "98%")
    rig.run()
    state_file = rig.box.state_dir / "monitor_state.json"
    data = read_json(state_file)
    assert data["checks"]["disk.root"]["fails"] == 1
    assert data["first_seen"] == T0
    assert state_file.stat().st_mode & 0o777 == 0o600
    rig.run()  # a fresh Deps/process: the second run still alerts, i.e. it read the state
    assert len(rig.sent) == 1


def test_maintenance_window_suppresses_the_deploy_checks_only(rig: Rig) -> None:
    rig.verdicts["http.ews.v4"] = (False, "502")
    rig.verdicts["disk.root"] = (False, "98%")
    maintenance.turn_on(rig.box, 15, "deploy abc1234", now=rig.now)
    rig.run()
    rig.run()
    assert "http.ews.v4" not in rig.executed and "service.pyexchange" not in rig.executed
    assert "disk.root" in rig.executed
    assert len(rig.sent) == 1 and "DISK.ROOT" in rig.sent[0][1]  # only the unrelated check alerts
    # window expires: the suppressed checks run again and (still failing) confirm normally
    rig.now += 3600
    rig.run()
    assert "http.ews.v4" in rig.executed
    rig.run()
    assert any("HTTP.EWS.V4" in s[1] or "problem" in s[1] for s in rig.sent[1:])


def test_maintenance_window_helpers(box: Settings) -> None:
    assert maintenance.active(box, now=100) is None
    maintenance.turn_on(box, 10, "deploy x", now=100)
    assert maintenance.active(box, now=100 + 599) == "deploy x"
    assert maintenance.active(box, now=100 + 601) is None
    maintenance.turn_off(box)
    assert maintenance.active(box, now=100) is None
    (box.state_dir / "maintenance.json").write_text("not json", encoding="utf-8")
    assert maintenance.active(box, now=100) is None


def test_dry_run_notifies_and_saves_nothing(rig: Rig) -> None:
    rig.verdicts["disk.root"] = (False, "98%")
    rig.run(dry_run=True)
    rig.run(dry_run=True)
    assert rig.sent == [] and rig.pings == []
    assert read_json(rig.box.state_dir / "monitor_state.json") is None


def test_real_send_path_redacts_secrets_in_details(
    box: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the real send_ntfy: a secret that sneaks into a check's detail is scrubbed."""
    import http.server
    import threading

    got: list[bytes] = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            got.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        topic = "hidden-topic-0123456789"
        ntfy = box.backup_dir / "ntfy.env"
        ntfy.write_text(
            f"PYX_NTFY_URL=http://127.0.0.1:{srv.server_address[1]}/{topic}\n", encoding="utf-8"
        )
        rig = Rig(box, monkeypatch)
        rig.verdicts["disk.root"] = (False, f"leak {topic} and test-secret-access-key-abcdef")
        deps = Deps(settings=box, secrets=load_secrets(box), now=lambda: T0)
        for i in range(2):
            deps.now = lambda i=i: T0 + 300 * i  # type: ignore[misc]
            monitor.run_once(box, deps)
    finally:
        srv.shutdown()
    assert len(got) == 1
    assert topic.encode() not in got[0] and b"test-secret-access-key-abcdef" not in got[0]
    assert b"***" in got[0]


def test_main_dry_run_prints_a_line_per_check(
    box: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    Rig(box, monkeypatch)
    for name in ("etc_dir", "backup_dir", "state_dir", "app_env_file"):
        monkeypatch.setenv(f"PYX_OPS_{name.upper()}", str(getattr(box, name)))
    assert monitor.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "ok   service.pyexchange" in out and "monitor: 4 ok, 0 failing" in out
    for secret in ("hc-secret-uuid-999", "very-secret-topic-xyz"):
        assert secret not in out


def test_main_skips_when_another_run_holds_the_lock(
    box: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import fcntl

    Rig(box, monkeypatch)
    for name in ("etc_dir", "backup_dir", "state_dir", "app_env_file"):
        monkeypatch.setenv(f"PYX_OPS_{name.upper()}", str(getattr(box, name)))
    box.state_dir.mkdir(parents=True)
    held = (box.state_dir / "monitor.lock").open("w")
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        assert monitor.main([]) == 0
    finally:
        held.close()
    assert "another monitor run is still going" in capsys.readouterr().out
    assert not (box.state_dir / "monitor_state.json").exists()
