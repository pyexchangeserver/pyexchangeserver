"""deployment/install-server.sh and the non-root unit.

Nothing here touches the machine: every path is a scratch directory, every binary is a shim that
only writes its arguments to a log, and ``--dry-run`` / ``--destdir`` change nothing outside it.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest

from .test_ops_unit_sandbox import (
    MISTAKES,
    needs_systemd_analyze,
    runnable_copy,
    service_section,
    verify_complaints,
)

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "deployment" / "install-server.sh"
UNIT = REPO / "deployment" / "ops" / "pyexchangeserver-nonroot.service"

SHIMS = {
    "useradd": 'echo "useradd $*" >> "$SHIM_LOG"',
    "getent": 'echo "getent $*" >> "$SHIM_LOG"; [ -f "$SHIM_DIR/user-exists" ]',
    "id": 'echo "id $*" >> "$SHIM_LOG"; echo 4242',
    "chown": 'echo "chown $*" >> "$SHIM_LOG"',
    "systemctl": 'echo "systemctl $*" >> "$SHIM_LOG"',
    "curl": 'echo "curl $*" >> "$SHIM_LOG"',
    "runuser": (
        'echo "runuser $*" >> "$SHIM_LOG"; '
        'echo "  Open:        https://203.0.113.5:8445/"; echo "  Token:       SHIM-TOKEN"; '
        'echo "  Certificate: SHA-256 AA:BB"'
    ),
    "ops-install": 'echo "ops-install $*" >> "$SHIM_LOG"',
    "uv": (
        'echo "uv $* (in $PWD)" >> "$SHIM_LOG"; '
        'if [ "$1" = sync ]; then mkdir -p .venv/bin; '
        "printf '#!/bin/sh\\n' > .venv/bin/pyexchange; chmod +x .venv/bin/pyexchange; fi"
    ),
}


class Box:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.shims = root / "shims"
        self.shims.mkdir()
        self.log = root / "shim.log"
        self.log.write_text("", encoding="utf-8")
        for name, body in SHIMS.items():
            shim = self.shims / f"shim-{name}"
            shim.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
            shim.chmod(0o755)
        self.os_release = root / "os-release"
        self.os_release.write_text("ID=debian\nVERSION_ID=12\n", encoding="utf-8")
        (root / "run-systemd").mkdir()
        self.paths = {
            "PYX_APP_DIR": root / "opt" / "pyexchangeserver",
            "PYX_STATE_DIR": root / "var" / "pyexchange",
            "PYX_ETC_DIR": root / "etc" / "pyexchangeserver",
            "PYX_UNIT_DIR": root / "etc" / "systemd" / "system",
            "PYX_HELPER_DIR": root / "usr" / "lib" / "pyx-ops",
            "PYX_HELPER_STATE": root / "var" / "pyx-admin-helper",
            "PYX_RSPAMD_ETC": root / "etc" / "rspamd-docker",
            "PYX_SYSTEMD_RUN_DIR": root / "run-systemd",
        }

    @property
    def env(self) -> dict[str, str]:
        env = {k: str(v) for k, v in self.paths.items()}
        env.update(
            PATH=f"{self.shims}:/usr/bin:/bin",
            HOME=str(self.root),
            SHIM_LOG=str(self.log),
            SHIM_DIR=str(self.root),
            PYX_USERADD=str(self.shims / "shim-useradd"),
            PYX_GETENT=str(self.shims / "shim-getent"),
            PYX_ID=str(self.shims / "shim-id"),
            PYX_CHOWN=str(self.shims / "shim-chown"),
            PYX_SYSTEMCTL=str(self.shims / "shim-systemctl"),
            PYX_CURL=str(self.shims / "shim-curl"),
            PYX_RUNUSER=str(self.shims / "shim-runuser"),
            PYX_UV=str(self.shims / "shim-uv"),
            PYX_OPS_INSTALL=str(self.shims / "shim-ops-install"),
            PYX_OS_RELEASE=str(self.os_release),
            PYX_WAIT_SECONDS="1",
            PYX_ALLOW_NONROOT="1",
        )
        return env

    def run(
        self, *args: str, source: Path = REPO, **extra: str
    ) -> subprocess.CompletedProcess[str]:
        env = {**self.env, **extra}
        return subprocess.run(
            ["bash", str(SCRIPT), "--source", str(source), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
            check=False,
        )

    def calls(self) -> list[str]:
        return [line for line in self.log.read_text(encoding="utf-8").splitlines() if line]


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def _git(repo: Path, *args: str, check: bool = True) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=check, timeout=60
    )
    return done.stdout.strip()


def _snapshot(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if "shims" not in p.parts}


def test_dry_run_prints_the_steps_and_changes_nothing(box: Box) -> None:
    before = _snapshot(box.root)
    done = box.run("--dry-run")
    assert done.returncode == 0, done.stderr
    out = done.stdout
    for fragment in (
        "make the account pyexchange",
        "clone the code (",
        "install the dependencies",
        "write ",
        "install the ops tooling and units",
        "install the server unit",
        "install the admin helper",
        "set the helper's socket group to pyexchange",
        "enable and start the helper socket and the server",
        "print the setup URL, the token and the certificate fingerprint",
    ):
        assert fragment in out, fragment
    assert _snapshot(box.root) == before
    assert not any(
        c.split()[0] in ("useradd", "chown", "systemctl", "runuser") for c in box.calls()
    )


def test_destdir_stages_every_file_and_runs_no_process(box: Box) -> None:
    stage = box.root / "stage"
    done = box.run("--destdir", str(stage))
    assert done.returncode == 0, done.stderr
    s = lambda p: stage / str(p).lstrip("/")  # noqa: E731
    unit = s(box.paths["PYX_UNIT_DIR"] / "pyexchangeserver.service")
    assert unit.read_text(encoding="utf-8") == UNIT.read_text(encoding="utf-8")
    app = s(box.paths["PYX_APP_DIR"])
    assert (app / "pyproject.toml").is_file()
    # A git checkout of the source's commit, detached, so that pyx-deploy can move it later
    head = _git(REPO, "rev-parse", "HEAD")
    assert (app / ".git").is_dir() and _git(app, "rev-parse", "HEAD") == head
    assert _git(app, "status", "--porcelain", "--untracked-files=no") == ""
    assert _git(app, "symbolic-ref", "-q", "HEAD", check=False) == ""
    assert not list(app.rglob("__pycache__"))
    helper = s(box.paths["PYX_HELPER_DIR"]) / "pyx_admin_helper.py"
    assert helper.is_file() and os.access(helper, os.X_OK)
    sock = s(box.paths["PYX_UNIT_DIR"]) / "pyx-admin-helper.socket.d" / "nonroot.conf"
    assert "SocketGroup=pyexchange" in sock.read_text(encoding="utf-8")
    helper_conf = (
        s(box.paths["PYX_UNIT_DIR"]) / "pyx-admin-helper.service.d" / "nonroot.conf"
    ).read_text(encoding="utf-8")
    # The helper is told where the database is, and nothing else of the code tree
    assert "PYX_HELPER_APP_DIR=" + str(box.paths["PYX_APP_DIR"]) in helper_conf
    assert "RSPAMD_SCRIPT" not in helper_conf and "ADMIN_CLI" not in helper_conf
    assert ".venv" not in helper_conf and "WorkingDirectory" not in helper_conf
    assert "ReadWritePaths=\n" in helper_conf and "/root" not in helper_conf
    assert "PYX_HELPER_ALLOWED_UIDS=0\n" in helper_conf
    env_file = s(box.paths["PYX_ETC_DIR"] / "pyexchange.env")
    text = env_file.read_text(encoding="utf-8")
    assert f"PYEXCHANGE_DATABASE_URL=sqlite+pysqlite:///{box.paths['PYX_STATE_DIR']}/" in text
    assert "PYEXCHANGE_SETUP_PORT=8445" in text
    assert f"PYEXCHANGE_DKIM_DIR={box.paths['PYX_ETC_DIR']}/dkim" in text
    assert f"PYEXCHANGE_STATE_DIR={box.paths['PYX_STATE_DIR']}" in text
    # the mail listeners take the standard ports, not the development defaults (8025, 1587, 1465)
    assert "PYEXCHANGE_SMTP_PORT=25\n" in text
    assert "PYEXCHANGE_MSA_SUBMISSION_PORT=587\n" in text
    assert "PYEXCHANGE_MSA_SMTPS_PORT=465\n" in text
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o640
    assert stat.S_IMODE(s(box.paths["PYX_ETC_DIR"] / "dkim").stat().st_mode) == 0o700
    assert box.calls() == []  # no useradd, uv, systemctl, chown


def test_the_env_file_and_the_state_survive_a_second_run(box: Box) -> None:
    stage = box.root / "stage"
    assert box.run("--destdir", str(stage)).returncode == 0
    env_file = stage / str(box.paths["PYX_ETC_DIR"] / "pyexchange.env").lstrip("/")
    env_file.write_text(
        env_file.read_text(encoding="utf-8") + "PYEXCHANGE_SRS_SECRET=keep-me\n", encoding="utf-8"
    )
    db = stage / str(box.paths["PYX_STATE_DIR"]).lstrip("/") / "pyexchange.db"
    db.write_text("a database", encoding="utf-8")
    key = stage / str(box.paths["PYX_ETC_DIR"]).lstrip("/") / "dkim" / "example.com.mail.pem"
    key.write_text("a key", encoding="utf-8")
    done = box.run("--destdir", str(stage))
    assert done.returncode == 0 and "left as it is" in done.stdout
    assert "keep-me" in env_file.read_text(encoding="utf-8")
    assert (
        db.read_text(encoding="utf-8") == "a database"
        and key.read_text(encoding="utf-8") == "a key"
    )
    app = stage / str(box.paths["PYX_APP_DIR"]).lstrip("/")
    assert not list(app.rglob("*.db"))  # a database in the source is never copied


def test_a_live_run_with_shims_does_each_step_once_in_order(box: Box) -> None:
    done = box.run()
    assert done.returncode == 0, done.stderr + done.stdout
    calls = box.calls()
    order = [c.split()[0] for c in calls]
    assert order.index("getent") < order.index("useradd") < order.index("uv")
    assert any(c.startswith("useradd --system --user-group") and "nologin" in c for c in calls)
    assert any(c.startswith("uv sync --frozen --no-dev") for c in calls)
    assert "ops-install --no-credentials-yet" in calls  # the ops units, enabled by nothing
    assert order.index("ops-install") < calls.index("systemctl daemon-reload")
    assert "systemctl daemon-reload" in calls
    assert "systemctl enable --now pyx-admin-helper.socket pyexchangeserver.service" in calls
    assert any("chown" in c and "pyexchange:pyexchange" in c for c in calls)
    assert any(c.startswith("chown root:pyexchange") for c in calls)
    helper_conf = (
        box.paths["PYX_UNIT_DIR"] / "pyx-admin-helper.service.d" / "nonroot.conf"
    ).read_text(encoding="utf-8")
    assert "PYX_HELPER_ALLOWED_UIDS=0,4242" in helper_conf  # the uid `id -u` gave
    # it ends by printing the token the CLI minted
    assert "SHIM-TOKEN" in done.stdout and "https://203.0.113.5:8445/" in done.stdout
    # the venv exists where the unit's ExecStart expects it
    assert (box.paths["PYX_APP_DIR"] / ".venv" / "bin" / "pyexchange").exists()


def test_an_existing_account_is_not_made_again(box: Box) -> None:
    (box.root / "user-exists").write_text("", encoding="utf-8")
    done = box.run()
    assert done.returncode == 0, done.stderr
    assert not any(c.startswith("useradd") for c in box.calls())
    assert "exists" in done.stdout


def test_no_start_installs_but_starts_nothing(box: Box) -> None:
    done = box.run("--no-start")
    assert done.returncode == 0, done.stderr
    assert not any(c.startswith("systemctl enable") for c in box.calls())
    assert not any(c.startswith("runuser") for c in box.calls())


def test_a_source_that_is_not_the_code_is_refused(box: Box, tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    done = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run", "--source", str(empty)],
        capture_output=True,
        text=True,
        env=box.env,
        check=False,
    )
    assert done.returncode == 1 and "not a checkout" in done.stderr


def _unprivileged(command: list[str], readable: Path) -> list[str]:
    """``command`` as an unprivileged user, when this process is root (CI containers and the test
    image run as root, where "not root" is otherwise untestable): ``nobody``, through ``setpriv``
    (util-linux, as ``runuser`` is), after a check that it really is not uid 0. The script is run
    from a copy in ``readable``, a directory ``nobody`` can read (pytest's own temporary
    directories, and a checkout under ``/root``, are closed to it)."""
    import pwd

    nobody = pwd.getpwnam("nobody")
    assert nobody.pw_uid != 0
    setpriv = shutil.which("setpriv")
    assert setpriv is not None, "setpriv (util-linux) is needed to run as an unprivileged user"
    drop = [setpriv, f"--reuid={nobody.pw_uid}", f"--regid={nobody.pw_gid}", "--clear-groups"]
    who = subprocess.run([*drop, "id", "-u"], capture_output=True, text=True, check=True)
    assert who.stdout.strip() == str(nobody.pw_uid), who
    readable.chmod(0o755)
    copy = readable / SCRIPT.name
    shutil.copyfile(SCRIPT, copy)
    copy.chmod(0o755)
    return [*drop, *(str(copy) if part == str(SCRIPT) else part for part in command)]


def test_not_root_without_the_test_switch_is_refused(box: Box) -> None:
    """The live path of the installer refuses to run unless it is root (or the test switch is
    set). Run as root, the test drops to ``nobody`` first, so the refusal is exercised in both
    cases and never skipped."""
    env = {k: v for k, v in box.env.items() if k != "PYX_ALLOW_NONROOT"}
    command = ["bash", str(SCRIPT), "--source", str(REPO)]
    with tempfile.TemporaryDirectory() as scratch:
        if os.geteuid() == 0:
            env["HOME"] = "/nonexistent"
            env["PATH"] = "/usr/bin:/bin"
            command = _unprivileged(command, Path(scratch))
        done = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert done.returncode == 1 and "run as root" in done.stderr, done
    assert "systemd is not running" not in done.stderr  # it stopped at the root check


def test_uv_is_installed_from_a_given_binary_or_the_official_installer(box: Box) -> None:
    # no uv on the PATH: the official installer is used (through the curl shim), never run for real
    nouv = box.run("--dry-run", PYX_UV="no-such-uv-binary")
    assert nouv.returncode == 0 and "install uv with the official installer" in nouv.stdout
    given = box.root / "my-uv"
    given.write_text("#!/bin/sh\n", encoding="utf-8")
    given.chmod(0o755)
    dry = box.run("--dry-run", "--uv-bin", str(given), PYX_UV="no-such-uv-binary")
    assert dry.returncode == 0 and f"install {given} as /usr/local/bin/uv" in dry.stdout
    bad = box.run("--dry-run", "--uv-bin", str(box.root / "absent"), PYX_UV="no-such-uv-binary")
    assert bad.returncode == 1 and "not an executable" in bad.stderr


def test_the_script_is_executable_and_syntactically_valid() -> None:
    assert os.access(SCRIPT, os.X_OK)
    assert subprocess.run(["bash", "-n", str(SCRIPT)], check=False).returncode == 0
    assert shutil.which("bash")


# ---- the unit ------------------------------------------------------------------------------


def test_the_unit_has_no_root_assumption_and_the_sandbox() -> None:
    text = UNIT.read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "/root" not in code
    svc = service_section(UNIT)
    assert svc["User"] == "pyexchange" and svc["Group"] == "pyexchange"
    assert svc["AmbientCapabilities"] == "CAP_NET_BIND_SERVICE"
    assert svc["CapabilityBoundingSet"] == "CAP_NET_BIND_SERVICE"
    assert svc["NoNewPrivileges"] == "yes" and svc["PrivateTmp"] == "yes"
    assert svc["ProtectSystem"] == "strict" and svc["ProtectHome"] == "yes"
    assert svc["ExecStart"] == "/opt/pyexchangeserver/.venv/bin/pyexchange"
    assert svc["EnvironmentFile"] == "/etc/pyexchangeserver/pyexchange.env"
    assert svc["StateDirectory"] == "pyexchange"
    # the one writable place under /etc is the DKIM directory
    assert svc["ReadWritePaths"] == "/etc/pyexchangeserver/dkim"
    assert svc["Restart"] == "always"  # the wizard exits 0 and the server must come up again


@needs_systemd_analyze
def test_systemd_analyze_accepts_the_unit(tmp_path: Path) -> None:
    assert verify_complaints(runnable_copy(UNIT, tmp_path)) == []
    assert MISTAKES  # the pattern the shared helper uses is the one applied above


@needs_systemd_analyze
def test_systemd_analyze_accepts_the_units_the_installer_writes(box: Box, tmp_path: Path) -> None:
    stage = box.root / "stage"
    assert box.run("--destdir", str(stage)).returncode == 0
    unit_dir = stage / str(box.paths["PYX_UNIT_DIR"]).lstrip("/")
    for conf in sorted(unit_dir.rglob("nonroot.conf")):
        copy = tmp_path / f"{conf.parent.name}.service"
        if conf.parent.name.endswith(".socket.d"):
            copy = tmp_path / "pyx-admin-helper.socket"
            copy.write_text(
                "[Socket]\nListenStream=/run/x.sock\n"
                + conf.read_text(encoding="utf-8").split("[Socket]\n", 1)[1],
                encoding="utf-8",
            )
        else:
            lines = ["[Service]", "ExecStart=/bin/true"] + [
                ln
                for ln in conf.read_text(encoding="utf-8").splitlines()
                if ln and not ln.startswith(("#", "[Service]", "WorkingDirectory="))
            ]
            copy.write_text("\n".join(lines) + "\n", encoding="utf-8")
        assert verify_complaints(copy) == [], conf


def test_destdir_stages_the_ops_units_and_points_them_at_the_code(box: Box) -> None:
    stage = box.root / "stage"
    done = box.run("--destdir", str(stage))
    assert done.returncode == 0, done.stderr
    units = stage / str(box.paths["PYX_UNIT_DIR"]).lstrip("/")
    # install.sh wrote to the real default unit dir under the stage, not to PYX_UNIT_DIR
    real = stage / "etc" / "systemd" / "system"
    for name in ("pyx-monitor.timer", "pyx-config-backup.service", "litestream.service"):
        assert (real / name).is_file(), name
    for u in ("pyx-monitor", "pyx-config-backup", "pyx-restore-drill"):
        conf = (units / f"{u}.service.d" / "nonroot.conf").read_text(encoding="utf-8")
        assert f"PYX_OPS_APP_DIR={box.paths['PYX_APP_DIR']}" in conf
    # nothing enabled, no credentials made, no Litestream binary required
    assert "Installed, nothing enabled" in done.stdout
    assert not list(stage.rglob("s3.env")) and not list(stage.rglob("ssec.key"))
    assert not (stage / "usr/local/bin/litestream").exists()
    assert "Litestream binary is not installed" in done.stdout


def test_a_second_run_leaves_the_checkout_for_pyx_deploy(box: Box) -> None:
    stage = box.root / "stage"
    assert box.run("--destdir", str(stage)).returncode == 0
    app = stage / str(box.paths["PYX_APP_DIR"]).lstrip("/")
    first = _git(app, "rev-parse", "HEAD")
    again = box.run("--destdir", str(stage))
    assert again.returncode == 0, again.stderr
    assert "is a git checkout; move it to a release with: pyx-deploy" in again.stdout
    assert _git(app, "rev-parse", "HEAD") == first


def test_a_source_that_is_not_a_checkout_is_copied(box: Box, tmp_path: Path) -> None:
    """A release tarball unpacked somewhere: the code is copied, without a .git."""
    source = tmp_path / "release"
    source.mkdir()
    archive = subprocess.run(
        ["git", "-C", str(REPO), "archive", "HEAD"], capture_output=True, check=True, timeout=120
    )
    subprocess.run(["tar", "-x", "-C", str(source)], input=archive.stdout, check=True)
    stage = box.root / "stage"
    done = box.run("--destdir", str(stage), source=source)
    assert done.returncode == 0, done.stderr
    app = stage / str(box.paths["PYX_APP_DIR"]).lstrip("/")
    assert (app / "pyproject.toml").is_file() and not (app / ".git").exists()
