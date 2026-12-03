"""The ops tooling takes the public systemd layout (docs/decisions.md PD-5): every default lives in
``lib.sh`` and ``pyxops/common.py`` and nowhere else, ``ops.env`` and the ``PYX_*`` names override
it, and no path of the one box the tooling was written for remains."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from pyxops.common import Settings

from .test_ops_install import OPS

LIB = OPS / "lib.sh"
TEXT_SUFFIXES = {".sh", ".py", ".service", ".timer", ".socket", ".yml", ".txt", ""}
EXPECTED = {
    "app_dir": "/opt/pyexchangeserver",
    "data_dir": "/var/lib/pyexchange",
    "db_backup_dir": "/var/backups/pyexchangeserver",
    "etc_dir": "/etc/pyexchangeserver",
}


def ops_files() -> list[Path]:
    return [
        p
        for p in sorted(OPS.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts and p.suffix in TEXT_SUFFIXES
    ]


def test_no_path_of_the_original_box_remains_in_the_ops_tooling() -> None:
    offenders = [
        f"{p.relative_to(OPS)}:{n}: {line.strip()[:80]}"
        for p in ops_files()
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if re.search(r"/root\b|bunkerweb|run_bw_docker", line, re.I)
    ]
    assert offenders == []


def test_the_settings_defaults_are_the_public_layout() -> None:
    s = Settings.from_env({})
    for name, want in EXPECTED.items():
        assert str(getattr(s, name)) == want, name
    assert s.database == Path("/var/lib/pyexchange/pyexchange.db")
    assert s.extra_files == []
    assert s.front_door_container == ""


def test_lib_sh_has_the_same_defaults(tmp_path: Path) -> None:
    done = subprocess.run(
        [
            "bash",
            "-c",
            f"PYX_OPS_ENV={tmp_path}/none . {LIB}; "
            'echo "$PYX_APP_DIR|$PYX_STATE_DIR|$PYX_DB_FILE|$PYX_BACKUP_DIR|$PYX_SERVICE"',
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == (
        "/opt/pyexchangeserver|/var/lib/pyexchange|/var/lib/pyexchange/pyexchange.db|"
        "/var/backups/pyexchangeserver|pyexchangeserver"
    )


def test_ops_env_moves_both_the_shell_and_the_python_defaults(tmp_path: Path) -> None:
    ops_env = tmp_path / "ops.env"
    ops_env.write_text(
        "PYX_APP_DIR=/srv/app\nPYX_STATE_DIR=/srv/state\nPYX_BACKUP_DIR=/srv/copies\n"
        "PYX_BUNDLE_EXTRA_FILES=/etc/one.conf:/etc/two.conf\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        [
            "bash",
            "-c",
            f'. {LIB}; echo "$PYX_APP_DIR|$PYX_DB_FILE|$PYX_BACKUP_DIR"',
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYX_OPS_ENV": str(ops_env)},
    )
    assert done.stdout.strip() == "/srv/app|/srv/state/pyexchange.db|/srv/copies"
    s = Settings.from_env({"PYX_OPS_ENV": str(ops_env)})
    assert (s.app_dir, s.data_dir, s.db_backup_dir) == (
        Path("/srv/app"),
        Path("/srv/state"),
        Path("/srv/copies"),
    )
    assert s.database == Path("/srv/state/pyexchange.db")
    assert s.extra_files == [Path("/etc/one.conf"), Path("/etc/two.conf")]
    # the environment wins over the file, and PYX_OPS_<FIELD> over the shared name
    s = Settings.from_env(
        {"PYX_OPS_ENV": str(ops_env), "PYX_APP_DIR": "/e/app", "PYX_OPS_APP_DIR": "/e/ops"}
    )
    assert s.app_dir == Path("/e/ops")
    assert Settings.from_env({"PYX_DB_FILE": "/x/y.db"}).database == Path("/x/y.db")


def test_every_default_path_lives_in_lib_sh_and_common_py_only() -> None:
    """Other scripts and modules name the layout through the settings, not through literals. The
    exceptions are separate processes that cannot import the settings: the root helper's own
    ``Config``, the ``pyx-litestream`` wrapper (it must work without git or Python), and the unit
    files, which are static text."""
    literals = ("/opt/pyexchangeserver", "/var/lib/pyexchange/", "/var/backups/pyexchangeserver")
    elsewhere = {"lib.sh", "common.py", "pyx_admin_helper.py", "pyx-litestream"}
    for p in ops_files():
        if p.name in elsewhere or p.suffix in {".service", ".timer", ".socket", ".yml"}:
            continue
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0] if p.suffix != ".py" else line
            if p.suffix == ".py" and (
                line.lstrip().startswith(("#", "python3 ", "--")) or "dest-dir" in line
            ):
                continue
            assert not any(lit in code for lit in literals), f"{p.name}:{n}: {line.strip()}"


def test_litestream_database_comes_from_the_same_setting() -> None:
    assert re.search(r"path:\s*\$\{PYX_DB_FILE\}", (OPS / "litestream.yml").read_text())
    wrapper = (OPS / "pyx-litestream").read_text()
    assert 'PYX_DB_FILE="${PYX_DB_FILE:-$PYX_STATE_DIR/pyexchange.db}"' in wrapper
    unit = (OPS / "litestream.service").read_text()
    assert "ExecStart=/usr/local/sbin/pyx-litestream replicate" in unit


def test_units_point_at_the_public_repository() -> None:
    for p in sorted(OPS.glob("*.service")) + sorted(OPS.glob("*.timer")):
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.startswith("Documentation="):
                assert "file://" not in line
                assert "https://github.com/pyexchangeserver/pyexchangeserver" in line
