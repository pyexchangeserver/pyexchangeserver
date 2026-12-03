"""The safe apply without the helper. The marker's lifecycle, then REAL
processes under a supervisor that restarts on every exit, as Docker's restart policy and systemd's
Restart=always do: a good apply is confirmed, a start that dies is reverted by the next one, and a
revert that cannot help ends as `failed`."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pyexchangeserver.adminops import selfrestart, settings
from pyexchangeserver.adminops.selfrestart import Marker
from pyexchangeserver.config import Config
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.models import ServerSetting

# ---- the marker ---------------------------------------------------------------------------


def test_a_good_restart_is_counted_then_confirmed(tmp_path: Path) -> None:
    selfrestart.request(tmp_path)
    reverted: list[int] = []
    outcome = selfrestart.on_start(tmp_path, lambda: reverted.append(1) or True)
    assert outcome.kind == "applying" and not reverted
    marker = selfrestart.read(tmp_path)
    assert marker is not None and (marker.state, marker.starts) == ("starting", 1)
    assert selfrestart.confirm(tmp_path) == "ok"
    done = selfrestart.read(tmp_path)
    assert done is not None and done.state == "ok" and done.finished_at and not done.reverted
    # a later ordinary start, or a second confirm, changes nothing
    assert selfrestart.on_start(tmp_path, lambda: True).kind == "none"
    assert selfrestart.confirm(tmp_path) is None


def test_a_start_that_never_confirmed_is_reverted_by_the_next_one(tmp_path: Path) -> None:
    selfrestart.request(tmp_path)
    selfrestart.on_start(tmp_path, lambda: True)  # start 1: the new settings; it dies
    calls: list[int] = []
    second = selfrestart.on_start(tmp_path, lambda: calls.append(1) or True)  # start 2
    assert second.kind == "reverted" and second.reload_settings and calls == [1]
    marker = selfrestart.read(tmp_path)
    assert marker is not None and (marker.state, marker.starts, marker.reverted) == (
        "reverting",
        2,
        True,
    )
    assert selfrestart.confirm(tmp_path) == "reverted"
    final = selfrestart.restart_state(selfrestart.read(tmp_path))
    assert final is not None and final.state == "reverted" and final.reverted and final.finished


def test_a_revert_that_does_not_help_ends_as_failed_and_stops_touching_anything(
    tmp_path: Path,
) -> None:
    selfrestart.request(tmp_path)
    selfrestart.on_start(tmp_path, lambda: True)
    selfrestart.on_start(tmp_path, lambda: True)
    third = selfrestart.on_start(tmp_path, lambda: pytest.fail("a second revert"))
    assert third.kind == "failed"
    assert selfrestart.on_start(tmp_path, lambda: pytest.fail("again")).kind == "none"
    state = selfrestart.restart_state(selfrestart.read(tmp_path))
    assert state is not None and state.state == "failed"


def test_a_revert_that_raises_does_not_stop_the_server_from_starting(tmp_path: Path) -> None:
    selfrestart.request(tmp_path)
    selfrestart.on_start(tmp_path, lambda: True)

    def broken() -> bool:
        raise RuntimeError("database locked")

    outcome = selfrestart.on_start(tmp_path, broken)
    assert outcome.kind == "reverted" and "no snapshot" in outcome.message


def test_no_state_directory_or_a_damaged_marker_changes_nothing(tmp_path: Path) -> None:
    assert selfrestart.on_start(None, lambda: pytest.fail("revert")).kind == "none"
    (tmp_path / selfrestart.MARKER_NAME).write_text("{not json", encoding="utf-8")
    assert selfrestart.read(tmp_path) is None
    assert selfrestart.on_start(tmp_path, lambda: pytest.fail("revert")).kind == "none"
    (tmp_path / selfrestart.MARKER_NAME).write_text(
        json.dumps({"state": "nonsense"}), encoding="utf-8"
    )
    assert selfrestart.on_start(tmp_path, lambda: pytest.fail("revert")).kind == "none"


def test_an_old_unfinished_restart_is_shown_as_interrupted(tmp_path: Path) -> None:
    long_ago = (datetime.now(UTC) - timedelta(minutes=20)).isoformat()
    marker = Marker("restarting", long_ago)
    state = selfrestart.restart_state(marker)
    assert state is not None and state.state == "interrupted"
    fresh = selfrestart.restart_state(Marker("restarting", datetime.now(UTC).isoformat()))
    assert fresh is not None and fresh.state == "running"
    assert selfrestart.restart_state(None) is None


def test_the_config_names_the_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PYEXCHANGE_DEPLOYMENT", "PYEXCHANGE_SELF_RESTART"):
        monkeypatch.delenv(name, raising=False)
    assert not Config.from_env().self_restart and not Config.from_env().in_docker
    monkeypatch.setenv("PYEXCHANGE_DEPLOYMENT", "Docker")
    assert Config.from_env().in_docker and Config.from_env().self_restart
    monkeypatch.setenv("PYEXCHANGE_DEPLOYMENT", "kubernetes")  # anything else is ignored
    assert not Config.from_env().in_docker
    monkeypatch.setenv("PYEXCHANGE_SELF_RESTART", "1")
    assert Config.from_env().self_restart and not Config.from_env().in_docker


# ---- real processes under a supervisor ----------------------------------------------------

# The child: the real entry point, with ONE seam: when the stored LOG_LEVEL is DEBUG the process
# dies right after it has read its settings, as a start that crashes on a bad setting would.
CHILD = """
import sys
from pyexchangeserver import __main__ as m
real = m.config_from_database
def faulty(bootstrap):
    config = real(bootstrap)
    if config.log_level == "DEBUG":
        raise SystemExit(3)
    return config
m.config_from_database = faulty
raise SystemExit(m.main())
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Rig:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.state = root / "state"
        self.state.mkdir()
        self.url = f"sqlite+pysqlite:///{root / 'rig.db'}"
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(root),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYEXCHANGE_DATABASE_URL": self.url,
            "PYEXCHANGE_STATE_DIR": str(self.state),
            "PYEXCHANGE_DKIM_DIR": str(root / "dkim"),
            "PYEXCHANGE_SELF_RESTART": "1",
            "PYEXCHANGE_SMTP_HOST": "127.0.0.1",
            "PYEXCHANGE_SMTP_PORT": str(free_port()),
            "PYEXCHANGE_HTTP_HOST": "127.0.0.1",
            "PYEXCHANGE_HTTP_PORT": str(free_port()),
        }
        engine = create_db_engine(self.url)
        init_schema(engine)
        self.factory = create_session_factory(engine)

    def prepare_apply(self, *, new_log_level: str, old: dict[str, str] | None = None) -> None:
        """What the panel does at Apply: the snapshot, the new value, the marker."""
        with session_scope(self.factory) as session:
            settings.snapshot_for_revert(session, old or {})
            settings.put(session, "LOG_LEVEL", new_log_level)
        selfrestart.request(self.state)

    def stored(self) -> dict[str, str]:
        with session_scope(self.factory) as session:
            return {r.key: r.value for r in session.query(ServerSetting)}

    def supervise(self, finished: set[str], *, limit: float = 90.0) -> tuple[int, list[int]]:
        """Start the server, and again at every exit (a clean one too) until the marker is in one of
        ``finished`` states. Returns the number of starts and the exit codes seen."""
        deadline = time.monotonic() + limit
        starts, codes = 0, []
        while time.monotonic() < deadline:
            starts += 1
            proc = subprocess.Popen(  # noqa: S603 - the interpreter running this test, fixed code
                [sys.executable, "-I", "-c", CHILD],
                env=self.env,
                stdout=open(self.root / f"out{starts}.log", "wb"),  # noqa: SIM115
                stderr=subprocess.STDOUT,
                cwd=self.root,
            )
            try:
                while time.monotonic() < deadline:
                    marker = selfrestart.read(self.state)
                    if marker is not None and marker.state in finished:
                        proc.terminate()
                        codes.append(proc.wait(30))
                        return starts, codes
                    if proc.poll() is not None:
                        codes.append(proc.returncode)
                        # The marker may have been written just before this exit, after the read
                        # above: look again before starting another server (a busy box opens
                        # that window wide enough to count a fourth start).
                        marker = selfrestart.read(self.state)
                        if marker is not None and marker.state in finished:
                            return starts, codes
                        break
                    time.sleep(0.2)
                else:
                    break
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            if starts >= 6:
                break
        raise AssertionError(f"not finished after {starts} starts, exit codes {codes}")


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def test_a_good_apply_is_confirmed_once_the_listeners_are_open(rig: Rig) -> None:
    rig.prepare_apply(new_log_level="WARNING")
    starts, codes = rig.supervise({"ok"})
    assert starts == 1 and codes == [0]  # stopped by SIGTERM: a clean exit
    marker = selfrestart.read(rig.state)
    assert marker is not None and (marker.state, marker.starts, marker.reverted) == ("ok", 1, False)
    assert rig.stored()["LOG_LEVEL"] == "WARNING"


def test_a_start_that_dies_with_the_new_settings_is_reverted_by_the_next_start(rig: Rig) -> None:
    rig.prepare_apply(new_log_level="DEBUG", old={"LOG_LEVEL": "WARNING"})
    starts, codes = rig.supervise({"reverted"})
    assert starts == 2 and codes[0] == 3 and codes[1] == 0
    marker = selfrestart.read(rig.state)
    assert marker is not None and marker.reverted and marker.starts == 2
    assert rig.stored()["LOG_LEVEL"] == "WARNING"  # the old value is back
    assert settings.REVERT_KEY not in rig.stored()
    state = selfrestart.current_state(rig.state)
    assert state is not None and state.state == "reverted"
    assert "settings restart: reverted" in (rig.root / "out2.log").read_text(encoding="utf-8")


def test_a_start_that_dies_for_a_reason_a_revert_cannot_fix_ends_as_failed(rig: Rig) -> None:
    rig.env["PYEXCHANGE_HTTP_HOST"] = "192.0.2.1"  # not an address of this machine: the bind fails
    rig.prepare_apply(new_log_level="WARNING")
    starts, codes = rig.supervise({"failed"})
    assert starts == 3 and all(code != 0 for code in codes)
    final = selfrestart.current_state(rig.state)
    assert final is not None and final.state == "failed"
