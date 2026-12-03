"""A scratch box for the admin helper tests: shims for systemctl, docker, journalctl and scripts,
scratch directories for every path, a scratch SQLite database for settings-revert, and an
in-process helper on a scratch socket.

Nothing here touches /etc, /var, /run, a real service or container, or a real database."""

from __future__ import annotations

import contextlib
import json
import socket
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pyx_admin_helper as helper
from pyexchangeserver.store import create_db_engine, init_schema

SYSTEMCTL = r"""#!/bin/bash
echo "systemctl $*" >> "$SHIM_DIR/log"
active_of() { cat "$SHIM_DIR/active.$1" 2>/dev/null || echo active; }
case "$1" in
  is-active) v="$(active_of "$2")"; echo "$v"; [ "$v" = active ] ;;
  is-enabled) echo enabled ;;
  restart)
    [ -f "$SHIM_DIR/restart_sleep" ] && sleep "$(cat "$SHIM_DIR/restart_sleep")"
    mode="$(cat "$SHIM_DIR/restart_mode" 2>/dev/null || echo ok)"
    case "$mode" in
      ok) echo active > "$SHIM_DIR/active.$2" ;;
      never) echo inactive > "$SHIM_DIR/active.$2" ;;
      after-revert) st=inactive
        # the helper reverted when the snapshot row is gone from the scratch database
        python3 "$SHIM_DIR/snapshot_gone.py" "$SHIM_DB" 2>/dev/null && st=active
        echo $st > "$SHIM_DIR/active.$2" ;;
      rc1) echo "Job failed" >&2; exit 1 ;;
    esac ;;
  enable|disable) if [ -f "$SHIM_DIR/fail_units" ]; then echo "Failed to $1" >&2; exit 1; fi ;;
esac
exit 0
"""
SNAPSHOT_GONE = """import sqlite3, sys
con = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True)
row = con.execute("select 1 from server_setting where key = 'settings_revert'").fetchone()
sys.exit(1 if row else 0)
"""
DOCKER = r"""#!/bin/bash
echo "docker $*" >> "$SHIM_DIR/log"
case "$1" in
  ps) printf 'rspamd\tUp 3 hours (healthy)\nrspamd-redis\tUp 3 hours\nbunkerweb\tUp 9 days\n' ;;
  stop) [ -f "$SHIM_DIR/fail_docker" ] && { echo "Error" >&2; exit 1; } ;;
esac
exit 0
"""
JOURNALCTL = r"""#!/bin/bash
echo "journalctl $*" >> "$SHIM_DIR/log"
cat "$SHIM_DIR/journal.txt" 2>/dev/null
exit 0
"""
RSPAMD_SCRIPT = r"""#!/bin/bash
echo "rspamd-script" >> "$SHIM_DIR/log"
[ -f "$SHIM_DIR/script_fails" ] && { echo "docker build failed" >&2; exit 1; }
printf 'rspamd-controller-pass-123\n' > "$SHIM_PWFILE"
exit 0
"""


@dataclass
class Box:
    root: Path
    shim: Path
    cfg: helper.Config
    listener: socket.socket

    @property
    def log(self) -> list[str]:
        path = self.shim / "log"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def set(self, name: str, value: str = "1") -> None:
        (self.shim / name).write_text(value, encoding="utf-8")

    @property
    def database(self) -> Path:
        return self.root / "server.db"

    def settings(self) -> dict[str, str]:
        with contextlib.closing(sqlite3.connect(self.database)) as con:
            return dict(con.execute("SELECT key, value FROM server_setting").fetchall())

    def break_database(self) -> None:
        self.database.unlink()


def make_box(root: Path, monkeypatch) -> Box:  # noqa: ANN001
    shim = root / "shim"
    shim.mkdir()
    for name, body in (
        ("systemctl", SYSTEMCTL),
        ("docker", DOCKER),
        ("journalctl", JOURNALCTL),
        ("run_rspamd.sh", RSPAMD_SCRIPT),
        ("litestream", "exit 0"),
    ):
        path = shim / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
    (shim / "snapshot_gone.py").write_text(SNAPSHOT_GONE, encoding="utf-8")
    etc = root / "etc" / "pyexchangeserver"
    etc.mkdir(parents=True)
    (root / "etc" / "pyexchangeserver" / "pyexchange.env").write_text(
        "PYEXCHANGE_SRS_SECRET=srs-secret-value-123456\nPYEXCHANGE_DOMAIN=example.invalid\n",
        encoding="utf-8",
    )
    database = root / "server.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{database}")
    init_schema(engine)
    engine.dispose()
    with contextlib.closing(sqlite3.connect(database)) as con:
        con.executemany(
            "INSERT INTO server_setting (key, value, is_secret, updated_at, updated_by) "
            "VALUES (?, ?, 0, '2026-11-06 10:00:00.000000', 'admin')",
            [
                ("SMARTHOST", "new.example:25"),
                ("ADMIN_ALLOW_IPS", "10.0.0.1/32"),
                ("settings_revert", json.dumps({"SMARTHOST": "old.example:25"})),
            ],
        )
        con.commit()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    pwfile = etc / "rspamd-controller.password"
    monkeypatch.setenv("SHIM_DIR", str(shim))
    monkeypatch.setenv("SHIM_PWFILE", str(pwfile))
    monkeypatch.setenv("SHIM_DB", str(database))
    cfg = helper.Config(
        etc_dir=etc,
        backup_dir=etc / "backup",
        litestream_bin=shim / "litestream",
        env_file=etc / "pyexchange.env",
        rspamd_password_file=pwfile,
        rspamd_script=shim / "run_rspamd.sh",
        state_dir=root / "state",
        monitor_state_dir=root / "monitor",
        systemctl=str(shim / "systemctl"),
        docker=str(shim / "docker"),
        journalctl=str(shim / "journalctl"),
        database=database,
        probe_port=listener.getsockname()[1],
        restart_wait_s=1.0,
        poll_interval_s=0.05,
        allowed_uids=(__import__("os").getuid(),),
        http_timeout_s=3.0,
    )
    return Box(root, shim, cfg, listener)


@contextlib.contextmanager
def running(cfg: helper.Config, path: Path) -> Iterator[helper.Server]:
    sock = helper.listen_socket(str(path))
    server = helper.Server(cfg, sock)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.stop.set()
        thread.join(5)
        sock.close()


def raw_call(path: Path, payload: bytes, *, eof: bool = True, timeout: float = 15.0) -> dict:
    """Send bytes, read the one reply."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        s.connect(str(path))
        with contextlib.suppress(OSError):
            s.sendall(payload)
        if eof:
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_WR)
        buf = b""
        while True:
            try:
                chunk = s.recv(65536)
            except (ConnectionResetError, TimeoutError):
                break
            if not chunk:
                break
            buf += chunk
    return json.loads(buf) if buf else {}


def call(path: Path, verb: str, args: dict | None = None) -> dict:
    return raw_call(path, json.dumps({"verb": verb, "args": args or {}}).encode() + b"\n")
