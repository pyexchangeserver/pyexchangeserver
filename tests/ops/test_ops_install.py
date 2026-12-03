"""install.sh into a scratch --destdir, the committed config and unit files, and a scan that no
credential is committed under deployment/ops or docs."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pyxops import bundle

OPS = Path(__file__).resolve().parents[2] / "deployment" / "ops"
REPO = OPS.parents[1]
INSTALL = OPS / "install.sh"


def mini_yaml(text: str) -> dict[str, Any]:
    """The tiny YAML subset litestream.yml uses: nested maps, scalars, one list of maps."""
    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(-1, root)]
    for raw in text.splitlines():
        line = raw.split(" #")[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        body = line.strip()
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1]
        if body.startswith("- "):
            item: dict[str, Any] = {}
            assert isinstance(parent, list)
            parent.append(item)
            stack.append((indent, item))
            body = body[2:]
            indent += 2
            parent = item
            stack.append((indent - 1, item))
        key, _, value = body.partition(":")
        value = value.strip()
        assert isinstance(parent, dict), line
        if value == "":
            child: Any = [] if key == "dbs" else {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = value
    return root


@pytest.fixture(scope="module")
def litestream_yml() -> dict[str, Any]:
    return mini_yaml((OPS / "litestream.yml").read_text(encoding="utf-8"))


def test_litestream_template_points_at_the_encrypted_s3_replica(
    litestream_yml: dict[str, Any],
) -> None:
    (db,) = litestream_yml["dbs"]
    assert db["path"] == "${PYX_DB_FILE}"  # set by pyx-litestream, default in one place
    assert db["meta-path"].startswith("/var/lib/")  # outside the git checkout
    rep = db["replica"]
    assert rep["type"] == "s3" and rep["path"] == "pyexchange/db"
    assert rep["bucket"] == "${PYX_BACKUP_BUCKET}" and rep["endpoint"] == "${PYX_BACKUP_ENDPOINT}"
    assert rep["region"] == "hel1" and rep["force-path-style"] == "true"
    # SSE-C: BOTH keys must be at the replica level (a typo is silently ignored by Litestream)
    assert rep["sse-customer-algorithm"] == "AES256"
    assert rep["sse-customer-key-path"] == "/etc/pyexchangeserver/backup/ssec.key"
    assert (
        "access-key-id" not in rep and "secret-access-key" not in rep
    )  # credentials come from the env


def test_litestream_retention_gives_more_than_thirty_days_of_point_in_time_restore(
    litestream_yml: dict,
) -> None:
    snap = litestream_yml["snapshot"]
    interval_h = int(snap["interval"].rstrip("h"))
    retention_h = int(snap["retention"].rstrip("h"))
    # restore window = retention - one snapshot interval (a snapshot older than T must still exist)
    assert interval_h == 24
    assert (retention_h - interval_h) / 24 >= 30
    assert litestream_yml["socket"]["enabled"] == "true"
    assert litestream_yml["socket"]["path"] == "/run/litestream.sock"


def test_config_prefix_and_litestream_path_do_not_overlap() -> None:
    from pyxops.common import Settings

    assert Settings().config_prefix == "pyexchange/config/"
    assert "pyexchange/db".startswith(Settings().s3_prefix)
    assert not "pyexchange/db/".startswith(Settings().config_prefix)


def test_units_are_consistent_with_the_installed_layout() -> None:
    ls = (OPS / "litestream.service").read_text(encoding="utf-8")
    exec_start = "ExecStart=/usr/local/sbin/pyx-litestream replicate"
    assert f"{exec_start} -config /etc/pyexchangeserver/litestream.yml" in ls
    # the wrapper (not the unit) loads the bucket credentials now
    assert '. "$BACKUP_DIR/s3.env"' in (OPS / "pyx-litestream").read_text(encoding="utf-8")
    assert "Before=pyexchangeserver.service" in ls  # starts first, stops last
    assert "Restart=always" in ls
    assert not re.search(
        r"^(Requires|BindsTo)=", ls, re.M
    )  # a Litestream problem never takes mail down
    for name in ("config_backup", "drill", "monitor"):
        unit = {
            "config_backup": "pyx-config-backup",
            "drill": "pyx-restore-drill",
            "monitor": "pyx-monitor",
        }[name]
        text = (OPS / f"{unit}.service").read_text(encoding="utf-8")
        assert f"ExecStart=/usr/local/lib/pyx-ops/venv/bin/python -m pyxops.{name}" in text
        assert "WorkingDirectory=/usr/local/lib/pyx-ops" in text
        assert "Type=oneshot" in text
        assert (OPS / f"{unit}.timer").exists()
    assert "OnUnitActiveSec=5min" in (OPS / "pyx-monitor.timer").read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 03:15:00" in (OPS / "pyx-config-backup.timer").read_text(
        encoding="utf-8"
    )
    assert "OnCalendar=Sun" in (OPS / "pyx-restore-drill.timer").read_text(encoding="utf-8")
    for t in OPS.glob("*.timer"):
        assert "Persistent=true" in t.read_text(encoding="utf-8") or t.name == "pyx-monitor.timer"


def test_every_unit_installed_by_install_sh_is_in_the_bundle_selection_globs() -> None:
    # the nightly bundle must pick up exactly the units install.sh installs
    for unit in (
        "litestream.service",
        "pyx-monitor.service",
        "pyx-monitor.timer",
        "pyx-config-backup.timer",
        "pyx-restore-drill.timer",
        "pyx-restore-drill.service",
        "pyx-config-backup.service",
    ):
        assert unit in bundle.UNIT_NAMES or any(
            re.fullmatch(g.replace("*", ".*"), unit) for g in bundle.UNIT_GLOBS
        ), unit


def test_the_real_litestream_accepts_the_template(tmp_path: Path, litestream_bin: str) -> None:
    text = (OPS / "litestream.yml").read_text(encoding="utf-8")
    for src, dst in (
        ("${PYX_DB_FILE}", str(tmp_path / "x.db")),
        ("/var/lib/litestream/pyexchange", str(tmp_path / "meta")),
        ("/etc/pyexchangeserver/backup/ssec.key", str(tmp_path / "ssec.key")),
        ("/run/litestream.sock", str(tmp_path / "ls.sock")),
    ):
        assert src in text
        text = text.replace(src, dst)
    cfg = tmp_path / "ls.yml"
    cfg.write_text(text, encoding="utf-8")
    (tmp_path / "x.db").write_bytes(b"")
    (tmp_path / "ssec.key").write_text(
        "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU=\n", encoding="utf-8"
    )
    env = {**os.environ, "PYX_BACKUP_BUCKET": "b", "PYX_BACKUP_ENDPOINT": "https://s3.invalid"}
    done = subprocess.run(
        [litestream_bin, "databases", "-config", str(cfg)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    assert str(tmp_path / "x.db") in done.stdout and "s3" in done.stdout
    # a nonsense duration is rejected, so a mangled snapshot block cannot slip through
    cfg.write_text(text.replace("retention: 768h", "retention: banana"), encoding="utf-8")
    bad = subprocess.run(
        [litestream_bin, "databases", "-config", str(cfg)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert bad.returncode != 0


# ---------------------------------------------------------------------------------------------
# install.sh
# ---------------------------------------------------------------------------------------------


def fake_litestream(path: Path, version: str = "0.5.17") -> Path:
    path.write_text(f'#!/bin/sh\n[ "$1" = version ] && echo {version}\n', encoding="utf-8")
    path.chmod(0o755)
    return path


def run_install(dest: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(INSTALL), "--destdir", str(dest), *args],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_install_into_a_destdir_lays_everything_out(tmp_path: Path) -> None:
    dest = tmp_path / "root"
    done = run_install(dest, "--litestream-bin", str(fake_litestream(tmp_path / "ls")))
    assert done.returncode == 0, done.stderr
    lib = dest / "usr/local/lib/pyx-ops"
    for rel in (
        "pyxops/monitor.py",
        "pyxops/drill.py",
        "pyxops/config_backup.py",
        "deploy.sh",
        "rollback.sh",
        "lib.sh",
        "requirements-ops.txt",
    ):
        assert (lib / rel).is_file(), rel
    assert (dest / "usr/local/bin/litestream").stat().st_mode & 0o111
    assert (dest / "usr/local/sbin/pyx-deploy").is_symlink()
    assert (dest / "usr/local/sbin/pyx-litestream").stat().st_mode & 0o111
    assert (dest / "etc/pyexchangeserver/litestream.yml").is_file()
    for unit in (
        "litestream.service",
        "pyx-monitor.timer",
        "pyx-config-backup.service",
        "pyx-restore-drill.timer",
    ):
        assert (dest / "etc/systemd/system" / unit).is_file()
    for d in ("var/lib/litestream", "var/lib/pyx-monitor", "var/lib/pyx-deploy"):
        assert (dest / d).stat().st_mode & 0o777 == 0o700, d
    assert "Installed, nothing started" in done.stdout
    # no secret file is created or copied by the installer
    assert (
        not list(dest.rglob("ssec.key"))
        and not list(dest.rglob("s3.env"))
        and not list(dest.rglob("ntfy.env"))
    )


def test_install_is_idempotent_and_keeps_an_edited_litestream_config(tmp_path: Path) -> None:
    dest = tmp_path / "root"
    ls = str(fake_litestream(tmp_path / "ls"))
    assert run_install(dest, "--litestream-bin", ls).returncode == 0
    conf = dest / "etc/pyexchangeserver/litestream.yml"
    conf.write_text(conf.read_text(encoding="utf-8") + "# local edit\n", encoding="utf-8")
    done = run_install(dest, "--litestream-bin", ls)
    assert done.returncode == 0
    assert "# local edit" in conf.read_text(encoding="utf-8")
    assert (conf.parent / "litestream.yml.new").read_text(encoding="utf-8") == (
        OPS / "litestream.yml"
    ).read_text(encoding="utf-8")
    assert "kept your existing" in done.stdout
    # and without edits a re-run is quiet about it
    conf.write_text((OPS / "litestream.yml").read_text(encoding="utf-8"), encoding="utf-8")
    assert "kept your existing" not in run_install(dest, "--litestream-bin", ls).stdout


def test_install_dry_run_writes_nothing(tmp_path: Path) -> None:
    dest = tmp_path / "root"
    done = run_install(dest, "--dry-run", "--litestream-bin", str(fake_litestream(tmp_path / "ls")))
    assert done.returncode == 0 and "[dry-run]" in done.stdout
    assert not dest.exists()


def test_install_rejects_the_wrong_litestream_version_and_a_bad_checksum(tmp_path: Path) -> None:
    old = fake_litestream(tmp_path / "old", "0.3.13")
    done = run_install(tmp_path / "root", "--litestream-bin", str(old))
    assert done.returncode != 0 and "expected 0.5." in done.stderr
    good = fake_litestream(tmp_path / "good")
    done = run_install(
        tmp_path / "root2", "--litestream-bin", str(good), "--litestream-sha256", "0" * 64
    )
    assert done.returncode != 0 and "sha256" in done.stderr
    assert not (tmp_path / "root2/usr/local/bin/litestream").exists()


def test_install_without_a_litestream_binary_fails_clearly(tmp_path: Path) -> None:
    done = run_install(tmp_path / "root")
    assert done.returncode != 0 and "--litestream-bin" in done.stderr


def test_installed_tooling_imports_standalone(tmp_path: Path) -> None:
    """The installed copy is complete: every module imports from the install dir alone."""
    import sys

    dest = tmp_path / "root"
    assert (
        run_install(dest, "--litestream-bin", str(fake_litestream(tmp_path / "ls"))).returncode == 0
    )
    lib = dest / "usr/local/lib/pyx-ops"
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys, importlib; sys.path.insert(0, sys.argv[1]); "
            "[importlib.import_module('pyxops.' + m) for m in sys.argv[2:]]; print('ok')",
            str(lib),
            *("monitor", "drill", "config_backup", "smoke", "dbbackup", "notify"),
            *("deploystate", "maintenance", "fetch", "checks", "alerts", "bundle", "s3"),
        ],
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == "ok", done.stderr


# ---------------------------------------------------------------------------------------------
# hygiene
# ---------------------------------------------------------------------------------------------

SECRET_PATTERNS = [
    re.compile(r"ntfy\.sh/(?!<)[A-Za-z0-9_-]{8,}"),  # a real topic (placeholders use <topic>)
    re.compile(r"LITESTREAM_(ACCESS_KEY_ID|SECRET_ACCESS_KEY)=[A-Za-z0-9/+]{16,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{43}=(?![A-Za-z0-9+/=])"),  # a base64 32-byte key
    re.compile(r"hc-ping\.com/[0-9a-f-]{20,}|healthchecks\.io/ping/[0-9a-f-]{20,}"),
]


def committed_ops_files() -> list[Path]:
    files = [p for p in OPS.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    files.append(REPO / "docs" / "operations.md")
    return [p for p in files if p.exists()]


def test_no_credentials_in_the_committed_ops_files() -> None:
    for path in committed_ops_files():
        text = path.read_text(errors="replace", encoding="utf-8")
        for pat in SECRET_PATTERNS:
            m = pat.search(text)
            assert m is None, (
                f"{path.relative_to(REPO)} looks like it contains a secret: {m.group(0)[:20]}..."
            )


def test_ops_scripts_never_print_environment_or_secret_files() -> None:
    for path in list(OPS.glob("*.sh")) + [OPS / "pyx-litestream"]:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(env|printenv|set)\s*$", text, re.M), path.name
        assert "cat /etc/pyexchangeserver/backup" not in text
    for path in (OPS / "pyxops").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "print(secrets" not in text and "print(settings" not in text, path.name


def test_no_credentials_yet_installs_everything_and_enables_nothing(tmp_path: Path) -> None:
    dest = tmp_path / "root"
    done = run_install(dest, "--no-credentials-yet")
    assert done.returncode == 0, done.stderr
    assert "Installed, nothing enabled" in done.stdout and "enabled:" not in done.stdout
    assert "Litestream binary is not installed" in done.stdout
    for rel in (
        "usr/local/lib/pyx-ops/pyx_admin_helper.py",
        "etc/systemd/system/litestream.service",
    ):
        assert (dest / rel).is_file(), rel
    assert not list(dest.rglob("s3.env")) and not (dest / "usr/local/bin/litestream").exists()


def test_no_credentials_yet_refuses_to_enable_and_the_default_still_needs_them(
    tmp_path: Path,
) -> None:
    done = run_install(tmp_path / "root", "--no-credentials-yet", "--enable")
    assert done.returncode != 0 and "enables nothing" in done.stderr
    # without the flag a real (non-destdir, non-dry) run still dies on the missing files
    assert "--litestream-bin" in run_install(tmp_path / "root2").stderr


def test_install_refuses_a_system_python_older_than_3_11(tmp_path: Path) -> None:
    """The helper's unit and the ops venv run on the system python and need 3.11 (datetime.UTC):
    an older one is refused up front, not by an ImportError when the helper first starts."""
    old = tmp_path / "python3"
    old.write_text(
        "#!/bin/sh\nexit 1\n", encoding="utf-8"
    )  # `sys.version_info >= (3, 11)` is false
    old.chmod(0o755)
    done = subprocess.run(
        ["bash", str(INSTALL), "--dry-run", "--no-credentials-yet"],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYX_SYSTEM_PYTHON": str(old)},
    )
    assert done.returncode != 0
    assert "older than Python 3.11" in done.stderr
