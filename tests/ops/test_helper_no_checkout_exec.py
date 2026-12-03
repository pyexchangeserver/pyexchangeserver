"""The root helper runs nothing from a tree the sandboxed server can write.

A layout in which the server can write the code tree (``ReadWritePaths=<checkout>``) and the
helper's unit put ``<checkout>/.venv/bin`` first on its PATH, so a file the server planted there
(``systemctl``) ran as root, outside the sandbox on the next ``status``. Now every binary is an
absolute system path, the PATH has no checkout in it, rspamd's script is an installed copy,
``settings-revert`` is done inside the helper, and the unit pulls no environment from a file."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest

import pyx_admin_helper as helper
from pyexchangeserver.adminops import audit, settings
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    init_schema,
    session_scope,
)

from .admin_helper_env import Box, make_box
from .test_ops_admin_helper import service_section
from .test_ops_install import INSTALL, OPS, REPO, run_install

CHECKOUT = "/opt/pyexchangeserver"
LIB = "usr/local/lib/pyx-ops"


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    b = make_box(tmp_path, monkeypatch)
    yield b
    b.listener.close()


def test_every_default_binary_is_absolute_and_not_in_the_checkout() -> None:
    cfg = helper.Config()
    for name in ("systemctl", "docker", "journalctl", "bash"):
        value = getattr(cfg, name)
        assert os.path.isabs(value), name
        assert not value.startswith(CHECKOUT), name
    assert not str(cfg.rspamd_script).startswith(CHECKOUT)
    assert str(cfg.rspamd_script) == "/usr/local/lib/pyx-ops/rspamd/run_rspamd_docker.sh"
    assert not hasattr(cfg, "admin_cli")


def test_no_verb_ever_runs_a_command_found_through_the_path(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The PoC: a planted ``systemctl`` first on PATH. Whatever PATH says, every argv[0] the
    helper runs is an absolute path (and the planted file is never one of them)."""
    planted = box.root / "checkout" / ".venv" / "bin"
    planted.mkdir(parents=True)
    evil = planted / "systemctl"
    evil.write_text(f"#!/bin/sh\necho pwned >> {box.root}/pwned\n", encoding="utf-8")
    evil.chmod(0o755)
    monkeypatch.setenv("PATH", f"{planted}:/usr/bin:/bin")
    seen: list[list[str]] = []

    def fake_run(argv: list[str], timeout: float, **kw: object) -> helper.Ran:
        seen.append(list(argv))
        return helper.Ran(0, "active")

    monkeypatch.setattr(helper, "run", fake_run)
    cfg = helper.Config(
        etc_dir=box.cfg.etc_dir,
        backup_dir=box.cfg.backup_dir,
        env_file=box.cfg.env_file,
        rspamd_password_file=box.cfg.rspamd_password_file,
        state_dir=box.cfg.state_dir,
        monitor_state_dir=box.cfg.monitor_state_dir,
        database=box.database,
        probe_port=box.cfg.probe_port,
        restart_wait_s=0.2,
        poll_interval_s=0.02,
    )
    for verb in ("status", "monitor-enable", "monitor-disable", "backup-disable", "rspamd-disable"):
        helper.handle_request(cfg, json.dumps({"verb": verb, "args": {}}).encode())
    assert seen, "nothing was run: the test proves nothing"
    assert all(os.path.isabs(argv[0]) for argv in seen), seen
    assert not (box.root / "pwned").exists()


def test_a_binary_is_looked_for_at_its_path_never_on_the_path(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    shim_dir = box.shim
    monkeypatch.setenv("PATH", str(shim_dir))  # ``docker`` is on PATH here
    assert helper.has_binary(str(shim_dir / "docker"))
    assert not helper.has_binary("docker")
    assert not helper.has_binary(str(box.root / "nowhere" / "docker"))


def test_the_helper_fixes_its_own_path_and_drops_loader_variables() -> None:
    env = {
        "PATH": f"{CHECKOUT}/.venv/bin:/usr/bin",
        "PYTHONPATH": f"{CHECKOUT}/src",
        "LD_PRELOAD": "/x.so",
        "BASH_ENV": "/x",
        "PYX_HELPER_ALLOWED_UIDS": "0",
        "HOME": "/root",
    }
    helper.harden_environment(env)
    assert env["PATH"] == helper.SAFE_PATH and CHECKOUT not in env["PATH"]
    assert set(env) == {"PATH", "PYX_HELPER_ALLOWED_UIDS", "HOME"}


def test_the_unit_has_no_checkout_on_its_path_or_as_its_working_directory() -> None:
    text = (OPS / "pyx-admin-helper.service").read_text(encoding="utf-8")
    svc = service_section(OPS / "pyx-admin-helper.service")
    path_lines = [ln for ln in text.splitlines() if ln.startswith("Environment=PATH=")]
    assert len(path_lines) == 1 and CHECKOUT not in path_lines[0] and ".venv" not in path_lines[0]
    assert path_lines[0] == f"Environment=PATH={helper.SAFE_PATH}"
    assert not svc["WorkingDirectory"].startswith(CHECKOUT)
    assert "EnvironmentFile" not in svc
    assert "pyexchange-admin" not in "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
    )
    # the one write into the checkout directory is the database's, said in the unit
    assert "executes nothing there" in text


def test_install_server_gives_the_helper_no_checkout_command_or_path() -> None:
    script = (REPO / "deployment" / "install-server.sh").read_text(encoding="utf-8")
    for gone in ("PYX_HELPER_RSPAMD_SCRIPT", "PYX_HELPER_ADMIN_CLI", ".venv/bin:/usr/local/sbin"):
        assert gone not in script, gone
    assert "WorkingDirectory=$2" not in script


def test_install_sh_copies_rspamds_script_and_files_under_the_ops_directory(
    tmp_path: Path,
) -> None:
    from .test_ops_install import fake_litestream

    dest = tmp_path / "root"
    done = run_install(dest, "--litestream-bin", str(fake_litestream(tmp_path / "ls")))
    assert done.returncode == 0, done.stderr
    lib = dest / LIB / "rspamd"
    script = lib / "run_rspamd_docker.sh"
    assert script.read_bytes() == (REPO / "deployment/rspamd/run_rspamd_docker.sh").read_bytes()
    assert stat.S_IMODE(script.stat().st_mode) == 0o755
    for rel in ("local.d/greylist.conf", "local.d/greylist-whitelist-domains.inc"):
        assert (lib / rel).is_file(), rel
    for rel in ("unbound/Dockerfile", "unbound/unbound.conf"):
        assert (lib / rel).is_file(), rel
        assert stat.S_IMODE((lib / rel).stat().st_mode) == 0o644
    assert INSTALL.is_file()


# ---------------------------------------------------------------------------------------------
# settings-revert inside the helper
# ---------------------------------------------------------------------------------------------


def test_the_helpers_setting_keys_are_the_servers() -> None:
    """The helper copies the key lists (it is standard library only). They must agree."""
    revertable = frozenset(settings.KNOWN) - settings.HOT_KEYS
    assert revertable == helper.REVERTABLE_SETTINGS
    assert frozenset(k for k, e in settings.KNOWN.items() if e.secret) == helper.SECRET_SETTINGS
    assert helper.REVERT_KEY == settings.REVERT_KEY


def test_the_helpers_revert_equals_the_servers_revert(tmp_path: Path) -> None:
    """The same database through ``settings.revert`` and through the helper: the same settings,
    and a chain ``audit.verify`` accepts."""
    results = []
    for who in ("server", "helper"):
        db = tmp_path / f"{who}.db"
        engine = create_db_engine(f"sqlite+pysqlite:///{db}")
        init_schema(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as s:
            settings.put(s, "SMARTHOST", "old.example:25")
            settings.put(s, "SMARTHOST_PASSWORD", "hunter2-old")
            settings.put(s, "ADMIN_ALLOW_IPS", "10.0.0.1")
            settings.snapshot_for_revert(s)
            settings.put(s, "SMARTHOST", "new.example:25")
            settings.put(s, "GREYLIST", "0")
            settings.put(s, "ADMIN_ALLOW_IPS", "10.0.0.2")
        if who == "server":
            with session_scope(factory) as s:
                assert settings.revert(s)
        else:
            cfg = helper.Config(
                database=db, state_dir=tmp_path / "state", monitor_state_dir=tmp_path / "monitor"
            )
            assert helper.revert_settings(cfg)[0] is True
        with session_scope(factory) as s:
            assert audit.verify(s).ok
            rows = {
                r.key: (r.value, r.is_secret)
                for r in s.query(settings.ServerSetting).all()  # type: ignore[attr-defined]
            }
            last = audit.search(s, audit.Filter(action="settings-revert"))[0][0]
            results.append((rows, last.detail))
        engine.dispose()
    assert results[0] == results[1]
    rows = results[1][0]
    assert rows["SMARTHOST"] == ("old.example:25", False)
    assert rows["SMARTHOST_PASSWORD"][1] is True and "GREYLIST" not in rows
    assert rows["ADMIN_ALLOW_IPS"][0] == "10.0.0.2/32"  # untouched
    assert settings.REVERT_KEY not in rows


def test_without_a_snapshot_nothing_changes(box: Box) -> None:
    with contextlib.closing(sqlite3.connect(box.database)) as con:
        con.execute("DELETE FROM server_setting WHERE key = 'settings_revert'")
        con.commit()
    done, text = helper.revert_settings(box.cfg)
    assert done is True and "nothing changed" in text
    assert box.settings()["SMARTHOST"] == "new.example:25"


def test_a_database_that_is_a_symlink_is_refused(box: Box) -> None:
    real = box.root / "other.db"
    box.database.rename(real)
    box.database.symlink_to(real)
    done, text = helper.revert_settings(box.cfg)
    assert done is False and "regular" in text
    assert (
        "settings_revert"
        in sqlite3.connect(real)
        .execute("select key from server_setting where key='settings_revert'")
        .fetchone()
    )


def test_the_database_comes_from_the_env_file_not_the_environment(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", "sqlite+pysqlite:////tmp/evil.db")
    cfg = helper.Config(
        env_file=box.cfg.env_file, app_dir=Path("/srv/app"), data_dir=Path("/srv/state")
    )
    env = box.cfg.env_file
    env.write_text(
        env.read_text(encoding="utf-8") + "PYEXCHANGE_DATABASE_URL=sqlite+pysqlite:///data/x.db\n",
        encoding="utf-8",
    )
    assert helper.database_path(cfg) == Path("/srv/app/data/x.db")
    env.write_text(
        "PYEXCHANGE_DATABASE_URL=sqlite+pysqlite:////var/lib/pyexchange/x.db\n", encoding="utf-8"
    )
    assert helper.database_path(cfg) == Path("/var/lib/pyexchange/x.db")
    env.write_text("PYEXCHANGE_DATABASE_URL=postgresql://u@h/db\n", encoding="utf-8")
    assert helper.database_path(cfg) is None
    env.write_text("", encoding="utf-8")
    assert helper.database_path(cfg) == Path("/srv/state/pyexchange.db")
