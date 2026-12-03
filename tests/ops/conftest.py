"""Shared fixtures for the ops tooling tests (``deployment/ops/pyxops``).

Nothing here touches the network, /etc, systemd or the live database: every path is a ``PYX_OPS_*``
override or a ``Settings`` field pointing into ``tmp_path``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import cast

import pytest

OPS_DIR = Path(__file__).resolve().parents[2] / "deployment" / "ops"
if str(OPS_DIR) not in sys.path:
    sys.path.insert(0, str(OPS_DIR))

from pyxops.common import Settings  # noqa: E402

REPO = OPS_DIR.parents[1]


@pytest.fixture(autouse=True)
def _no_real_notifications(monkeypatch: pytest.MonkeyPatch) -> None:
    """The box's real ntfy topic and Healthchecks.io check are live: no test may ever reach them.

    ``send_ntfy`` / ``ping_healthcheck`` go through ``urllib.request.urlopen``; refuse every URL
    whose host is not loopback (the tests use local fake servers, or ``*.invalid`` names that never
    resolve)."""
    import urllib.parse
    import urllib.request

    real = urllib.request.urlopen

    def guarded(url, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        target = url.full_url if hasattr(url, "full_url") else str(url)
        host = urllib.parse.urlsplit(target).hostname or ""
        if host not in ("127.0.0.1", "localhost", "::1") and not host.endswith(".invalid"):
            raise AssertionError(f"a test tried to reach a real host: {host}")
        return real(url, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", guarded)


_REAL_HELPER_DIRS = ("/var/lib/pyx-admin-helper", "/var/lib/pyx-monitor")


@pytest.fixture(autouse=True)
def _no_real_helper_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """The admin helper's defaults point at the box's real state directories (the audit-anchor
    log lives there). No test may open, create or write under them: fail loudly, never redirect.
    A test builds ``Config(state_dir=tmp, monitor_state_dir=tmp, ...)`` instead."""
    import builtins
    import os

    def check(path: object) -> None:
        if not isinstance(path, (str, bytes, os.PathLike)):
            return  # a file descriptor
        text = os.path.abspath(os.fsdecode(cast("str", path)))
        for real in _REAL_HELPER_DIRS:
            if text == real or text.startswith(real + "/"):
                raise AssertionError(f"a test touched the real helper state path: {text}")

    real_open, real_os_open, real_mkdir = builtins.open, os.open, os.mkdir

    def guarded_open(file, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        check(file)
        return real_open(file, *args, **kwargs)

    def guarded_os_open(path, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        check(path)
        return real_os_open(path, *args, **kwargs)

    def guarded_mkdir(path, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        check(path)
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(os, "open", guarded_os_open)
    monkeypatch.setattr(os, "mkdir", guarded_mkdir)


@pytest.fixture
def box(tmp_path: Path) -> Settings:
    """A fake box under tmp_path: /etc/pyexchangeserver (env, dkim, backup/ with the secret files),
    a systemd dir with the server unit, one extra file for the bundle, and empty state dirs."""
    etc = tmp_path / "etc" / "pyexchangeserver"
    (etc / "dkim").mkdir(parents=True)
    (etc / "backup").mkdir()
    (tmp_path / "systemd").mkdir()
    (tmp_path / "extra").mkdir()
    (etc / "pyexchange.env").write_text(
        f"PYEXCHANGE_DATABASE_URL=sqlite:///{tmp_path / 'live.db'}\n"
        "PYEXCHANGE_SRS_SECRET=srs-secret-value-123456\n",
        encoding="utf-8",
    )
    (etc / "dkim" / "default.private").write_text(
        "-----BEGIN PRIVATE KEY-----\nabc\n", encoding="utf-8"
    )
    (etc / "backup" / "s3.env").write_text(
        "LITESTREAM_ACCESS_KEY_ID=AKIATESTACCESSKEY123\n"
        "LITESTREAM_SECRET_ACCESS_KEY=test-secret-access-key-abcdef\n"
        "PYX_BACKUP_BUCKET=testbucket\n"
        "PYX_BACKUP_ENDPOINT=https://s3.invalid\n",
        encoding="utf-8",
    )
    # a 32-byte key, base64
    (etc / "backup" / "ssec.key").write_text(
        "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU=\n", encoding="utf-8"
    )
    (etc / "backup" / "ntfy.env").write_text(
        "PYX_NTFY_URL=https://ntfy.invalid/very-secret-topic-xyz\n"
        "PYX_HEALTHCHECK_URL=https://hc.invalid/ping/hc-secret-uuid-999\n",
        encoding="utf-8",
    )
    (etc / "rspamd-controller.password").write_text("controller-pass\n", encoding="utf-8")
    systemd = tmp_path / "systemd"
    (systemd / "pyexchangeserver.service").write_text(
        "[Service]\nExecStart=/bin/true\n", encoding="utf-8"
    )
    (systemd / "litestream.service").write_text(
        "[Service]\nExecStart=/bin/true\n", encoding="utf-8"
    )
    (systemd / "pyx-monitor.service").write_text(
        "[Service]\nExecStart=/bin/true\n", encoding="utf-8"
    )
    (systemd / "pyx-monitor.timer").write_text("[Timer]\nOnBootSec=1\n", encoding="utf-8")
    (tmp_path / "extra" / "front-door.sh").write_text("#!/bin/bash\necho extra\n", encoding="utf-8")
    return Settings(
        etc_dir=etc,
        backup_dir=etc / "backup",
        app_dir=REPO,
        app_env_file=etc / "pyexchange.env",
        systemd_dir=systemd,
        bundle_extra_files=str(tmp_path / "extra" / "front-door.sh"),
        state_dir=tmp_path / "state",
        deploy_state_dir=tmp_path / "deploy-state",
        drill_tmp=tmp_path / "drilltmp",
        litestream_config=tmp_path / "litestream.yml",
        litestream_socket=tmp_path / "ls.sock",
    )


def find_litestream() -> str | None:
    """The Litestream 0.5.x binary for the opt-in real-replication tests: ``PYX_LITESTREAM_BIN``,
    else ``litestream`` on PATH, else the production path. None -> those tests skip."""
    import os
    import shutil

    for cand in (
        os.environ.get("PYX_LITESTREAM_BIN"),
        shutil.which("litestream"),
        "/usr/local/bin/litestream",
    ):
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    return None


@pytest.fixture
def litestream_bin() -> str:
    found = find_litestream()
    if found is None:
        pytest.skip("no litestream binary (set PYX_LITESTREAM_BIN to a 0.5.x binary)")
    return found
