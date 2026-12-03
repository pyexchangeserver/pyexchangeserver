"""deploy.sh / rollback.sh against a scratch git repo with shim `systemctl`, `uv`, smoke test and
notifier: dry run, refusals, the happy path, and every way a deploy can fail -- which must end with
the PREVIOUS code running again, the database untouched, and an alert."""

from __future__ import annotations

import hashlib
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from pyxops.common import read_json

OPS = Path(__file__).resolve().parents[2] / "deployment" / "ops"
DEPLOY = OPS / "deploy.sh"
ROLLBACK = OPS / "rollback.sh"
#: The file whose presence in a commit's tree says the code writes the blob store's new form (the
#: accessor); ``lib.sh``'s ``PYX_NEW_FORM_MARKER`` names the same path.
NEW_FORM_MARKER = "src/pyexchangeserver/store/accessor.py"


def sh(cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> str:
    done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=env, check=False)
    assert done.returncode == 0, f"{cmd}: {done.stdout}{done.stderr}"
    return done.stdout.strip()


@dataclass
class Result:
    code: int
    out: str
    err: str

    @property
    def text(self) -> str:
        return self.out + self.err


class Lab:
    """A fake production box: a git checkout, a SQLite 'live' database, shims, state directories."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.app = root / "app"
        self.bin = root / "bin"
        self.log = root / "shim.log"
        self.notes = root / "notify.log"
        self.bad_smoke = root / "bad_smoke"
        self.bad_uv = root / "bad_uv"
        self.bad_restart = root / "bad_restart"
        self.db = root / "live.db"
        self.backups = root / "backups"
        self.state = root / "deploy-state"
        self.monitor_state = root / "monitor-state"
        self.env_file = root / "pyexchange.env"
        for f in (self.log, self.notes, self.bad_smoke, self.bad_uv, self.bad_restart):
            f.write_text("", encoding="utf-8")
        self.bin.mkdir()
        self._shims()
        self._repo()
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE t(x)")
        con.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(50)])
        con.commit()
        con.close()
        self.env_file.write_text(f"PYEXCHANGE_DATABASE_URL=sqlite:///{self.db}\n", encoding="utf-8")

    # -- construction ------------------------------------------------------------------------

    def _shim(self, name: str, body: str) -> Path:
        p = self.bin / name
        p.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
        return p

    def _shims(self) -> None:
        self._shim(
            "systemctl",
            'echo "systemctl $*" >> "$SHIM_LOG"\n'
            'case "$1" in\n'
            "  is-active) echo active; exit 0;;\n"
            '  restart) sha=$(git -C "$PYX_APP_DIR" rev-parse HEAD)\n'
            '           grep -qx "$sha" "$SHIM_BAD_RESTART" && exit 1; exit 0;;\n'
            "esac\nexit 0\n",
        )
        self._shim(
            "uv",
            'sha=$(git rev-parse HEAD)\necho "uv $* @ $sha" >> "$SHIM_LOG"\n'
            'grep -qx "$sha" "$SHIM_BAD_UV" && exit 1\nexit 0\n',
        )
        self._shim(
            "smoke",
            'sha=$(git -C "$PYX_APP_DIR" rev-parse HEAD)\necho "smoke @ $sha" >> "$SHIM_LOG"\n'
            'grep -qx "$sha" "$SHIM_BAD_SMOKE" && exit 1\nexit 0\n',
        )
        self._shim("notify", 'echo "$1|$2|$3" >> "$SHIM_NOTES"\n')

    def git(self, *args: str) -> str:
        return sh(["git", *args], self.app)

    def _repo(self) -> None:
        self.app.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.test")
        self.git("config", "user.name", "Test")
        (self.app / ".gitignore").write_text("*.db\n.venv\n", encoding="utf-8")
        (self.app / "app.txt").write_text("base\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "c1 base")
        self.c1 = self.git("rev-parse", "HEAD")
        (self.app / "app.txt").write_text("main change\n", encoding="utf-8")
        self.git("commit", "-q", "-am", "m2 main change")
        self.m2 = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", "ff")
        (self.app / "new.txt").write_text("feature\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "f3 feature")
        self.f3 = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", "side", self.c1)
        (self.app / "side.txt").write_text("side\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "s2 side")
        self.s2 = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", "clash", self.c1)
        (self.app / "app.txt").write_text("clash\n", encoding="utf-8")
        self.git("commit", "-q", "-am", "x2 clash")
        self.git("checkout", "-q", "main")

    # -- running ----------------------------------------------------------------------------

    def env(self, **extra: str) -> dict[str, str]:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "PYX_APP_DIR": str(self.app),
            "PYX_BACKUP_DIR": str(self.backups),
            "PYX_ENV_FILE": str(self.env_file),
            "PYX_DEPLOY_STATE_DIR": str(self.state),
            "PYX_SYSTEMCTL": str(self.bin / "systemctl"),
            "PYX_UV": str(self.bin / "uv"),
            "PYX_SMOKE_CMD": str(self.bin / "smoke"),
            "PYX_NOTIFY_CMD": str(self.bin / "notify"),
            "PYX_PYTHON": sys.executable,
            "PYX_OPS_LIB": str(OPS),
            "PYX_ALLOW_NONROOT": "1",
            "PYX_LOCK_FILE": str(self.root / "deploy.lock"),
            "PYX_START_TIMEOUT": "3",
            "PYX_OPS_STATE_DIR": str(self.monitor_state),
            "PYX_OPS_DEPLOY_STATE_DIR": str(self.state),
            "PYX_OPS_APP_DIR": str(self.app),
            "PYX_OPS_BACKUP_DIR": str(self.root / "nobackupenv"),
            "SHIM_LOG": str(self.log),
            "SHIM_NOTES": str(self.notes),
            "SHIM_BAD_SMOKE": str(self.bad_smoke),
            "SHIM_BAD_UV": str(self.bad_uv),
            "SHIM_BAD_RESTART": str(self.bad_restart),
        }
        env.update(extra)
        return env

    def deploy(self, *args: str, **env: str) -> Result:
        done = subprocess.run(
            ["bash", str(DEPLOY), *args],
            capture_output=True,
            text=True,
            env=self.env(**env),
            timeout=120,
        )
        return Result(done.returncode, done.stdout, done.stderr)

    def rollback(self, *args: str, **env: str) -> Result:
        done = subprocess.run(
            ["bash", str(ROLLBACK), *args],
            capture_output=True,
            text=True,
            env=self.env(**env),
            timeout=120,
        )
        return Result(done.returncode, done.stdout, done.stderr)

    def rollback_answering(self, answer: str, *args: str, **env: str) -> Result:
        """A rollback with ``answer`` on its standard input (what the operator types)."""
        done = subprocess.run(
            ["bash", str(ROLLBACK), *args],
            capture_output=True,
            text=True,
            input=answer,
            env=self.env(**env),
            timeout=120,
        )
        return Result(done.returncode, done.stdout, done.stderr)

    def hold_new_form_rows(self, items: int = 2, attachments: int = 1, outbound: int = 0) -> Path:
        """Point the box at a database that holds rows in the blob store's new form (only the
        columns the count reads), as a release that writes them leaves it."""
        path = self.root / "newform.db"
        con = sqlite3.connect(path)
        con.executescript(
            "CREATE TABLE item (id INTEGER PRIMARY KEY, mime_head BLOB, mime_body_id INTEGER);"
            "CREATE TABLE attachment (id INTEGER PRIMARY KEY, blob_id INTEGER);"
            "CREATE TABLE outbound_message (id INTEGER PRIMARY KEY, mime_head BLOB, body_id INT);"
        )
        con.executemany("INSERT INTO item (mime_head) VALUES (?)", [(b"",)] * items)
        con.executemany("INSERT INTO item (mime_head) VALUES (NULL)", [()] * 3)  # (legacy rows)
        con.executemany("INSERT INTO attachment (blob_id) VALUES (?)", [(1,)] * attachments)
        con.executemany("INSERT INTO outbound_message (mime_head) VALUES (?)", [(b"",)] * outbound)
        con.commit()
        con.close()
        self.env_file.write_text(f"PYEXCHANGE_DATABASE_URL=sqlite:///{path}\n", encoding="utf-8")
        return path

    def commit_writing_the_new_form(self, branch: str, base: str) -> str:
        """A commit on ``branch`` (from ``base``) whose tree has the accessor, the file that says
        the code writes the blob store's new form (the release that leaves rows in it, which
        ``deploy.sh`` asks git for); the work tree is left on ``main``."""
        self.git("checkout", "-q", "-b", branch, base)
        (self.app / NEW_FORM_MARKER).parent.mkdir(parents=True, exist_ok=True)
        (self.app / NEW_FORM_MARKER).write_text(f"# the accessor, {branch}\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", f"{branch}: writes the new form")
        sha = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        return sha

    # -- inspection ---------------------------------------------------------------------------

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def branch(self) -> str:
        return self.git("rev-parse", "--abbrev-ref", "HEAD")

    def shim_log(self) -> list[str]:
        return [ln for ln in self.log.read_text(encoding="utf-8").splitlines() if ln]

    def notifications(self) -> list[tuple[str, str, str]]:
        out = []
        for ln in self.notes.read_text(encoding="utf-8").splitlines():
            if ln:
                prio, title, message = ln.split("|", 2)
                out.append((prio, title, message))
        return out

    def restarts(self) -> int:
        return sum(1 for ln in self.shim_log() if ln.startswith("systemctl restart"))

    def db_digest(self) -> str:
        con = sqlite3.connect(self.db)
        rows = con.execute("SELECT x FROM t ORDER BY x").fetchall()
        con.close()
        return hashlib.sha256(repr(rows).encode()).hexdigest()

    def make_bad(self, which: Path, sha: str) -> None:
        which.write_text(which.read_text(encoding="utf-8") + sha + "\n", encoding="utf-8")

    def backups_made(self) -> list[Path]:
        return sorted(self.backups.glob("*.db")) if self.backups.exists() else []


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


# ---------------------------------------------------------------------------------------------
# dry run and refusals: nothing may change
# ---------------------------------------------------------------------------------------------


def test_dry_run_prints_the_plan_and_changes_nothing(lab: Lab) -> None:
    head = lab.head()
    r = lab.deploy("--dry-run", "ff")
    assert r.code == 0, r.text
    assert "fast-forward main" in r.out and lab.f3[:10] in r.out
    for step in ("backup API", "uv sync --frozen", "restart", "smoke", "git back to"):
        assert step in r.out, step
    assert "nothing was changed" in r.out
    assert lab.head() == head
    assert lab.shim_log() == []  # no systemctl, no uv, no smoke
    assert lab.backups_made() == []
    assert not lab.state.exists() and not lab.monitor_state.exists()
    assert lab.notifications() == []


def test_rollback_dry_run_changes_nothing(lab: Lab) -> None:
    lab.deploy("ff")
    after = lab.head()
    calls = len(lab.shim_log())
    r = lab.rollback("--dry-run")
    assert r.code == 0 and "would: move branch main back to " in r.out and lab.m2[:10] in r.out
    assert lab.head() == after and len(lab.shim_log()) == calls


def test_dirty_tree_is_refused(lab: Lab) -> None:
    (lab.app / "app.txt").write_text("local edit\n", encoding="utf-8")
    r = lab.deploy("ff")
    assert r.code == 1 and "not clean" in r.text and "refusing" in r.text
    assert lab.head() == lab.m2 and lab.shim_log() == [] and lab.backups_made() == []
    # an untracked, non-ignored file counts too (a stray file would be lost by a later checkout)
    (lab.app / "app.txt").write_text("main change\n", encoding="utf-8")
    (lab.app / "stray.txt").write_text("x", encoding="utf-8")
    assert lab.deploy("ff").code == 1
    # ignored files (the database, .venv) do not
    (lab.app / "stray.txt").unlink()
    (lab.app / "x.db").write_text("ignored", encoding="utf-8")
    assert lab.deploy("--dry-run", "ff").code == 0


def test_unknown_ref_and_missing_ref_are_refused(lab: Lab) -> None:
    r = lab.deploy("no-such-branch")
    assert r.code == 1 and "unknown ref" in r.text
    assert lab.deploy().code == 1
    assert lab.shim_log() == [] and lab.backups_made() == []


def test_non_fast_forward_needs_an_explicit_flag(lab: Lab) -> None:
    r = lab.deploy("side")
    assert r.code == 1 and "not a fast-forward" in r.text and "--merge" in r.text
    assert lab.head() == lab.m2 and lab.shim_log() == [] and lab.backups_made() == []


def test_an_older_ref_is_pointed_at_rollback(lab: Lab) -> None:
    r = lab.deploy(lab.c1)
    assert r.code == 1 and "OLDER" in r.text and "pyx-rollback" in r.text
    assert lab.head() == lab.m2 and lab.shim_log() == []


def test_a_failing_database_backup_stops_before_any_change(lab: Lab) -> None:
    lab.env_file.write_text(
        f"PYEXCHANGE_DATABASE_URL=sqlite:///{lab.root / 'missing.db'}\n", encoding="utf-8"
    )
    r = lab.deploy("ff")
    assert r.code == 1 and "backup failed" in r.text
    assert lab.head() == lab.m2 and lab.restarts() == 0 and lab.backups_made() == []


# ---------------------------------------------------------------------------------------------
# the happy path
# ---------------------------------------------------------------------------------------------


def test_fast_forward_deploy(lab: Lab) -> None:
    r = lab.deploy("ff")
    assert r.code == 0, r.text
    assert lab.head() == lab.f3 and lab.branch() == "main"
    log = lab.shim_log()
    assert [ln.split(" @")[0] for ln in log if ln.startswith(("uv", "smoke"))] == [
        "uv sync --frozen",
        "smoke",
    ]
    assert any(
        ln.startswith("uv") and ln.endswith(lab.f3) for ln in log
    )  # synced AFTER the code moved
    assert lab.restarts() == 1
    # a consistent, private, verified database copy was taken first
    (backup,) = lab.backups_made()
    assert backup.stat().st_mode & 0o777 == 0o600
    con = sqlite3.connect(backup)
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert con.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 50
    con.close()
    assert not list(lab.backups.glob("*-wal")) and not list(lab.backups.glob("*-shm"))
    # the record names the rollback target
    rec = read_json(lab.state / "last_deploy.json")
    assert rec["previous_sha"] == lab.m2 and rec["previous_branch"] == "main"
    assert rec["target_sha"] == lab.f3 and rec["result"] == "ok" and rec["db_backup"] == str(backup)
    assert (lab.state / "history.log").read_text(encoding="utf-8").count("deploy") >= 2
    # the monitor's maintenance window is closed again, and the owner was told
    assert not (lab.monitor_state / "maintenance.json").exists()
    notes = lab.notifications()
    assert len(notes) == 1 and notes[0][0] == "low" and "deployed" in notes[0][1]
    assert "pyx-rollback" in r.out


def test_the_maintenance_window_is_open_while_the_deploy_runs_and_closed_after(lab: Lab) -> None:
    smoke = lab.bin / "smoke"
    smoke.write_text(
        "#!/bin/bash\n"
        'if [ -f "$PYX_OPS_STATE_DIR/maintenance.json" ]; then echo window-open; '
        "else echo window-closed; fi"
        ' >> "$SHIM_LOG"\nexit 0\n',
        encoding="utf-8",
    )
    lab.deploy("ff")
    assert "window-open" in lab.shim_log()
    assert not (lab.monitor_state / "maintenance.json").exists()


def test_redeploy_of_the_current_commit_restarts_without_moving_code(lab: Lab) -> None:
    r = lab.deploy("HEAD")
    assert r.code == 0 and "redeploy" in r.out
    assert lab.head() == lab.m2 and lab.restarts() == 1


def test_merge_flag_creates_a_merge_commit(lab: Lab) -> None:
    r = lab.deploy("--merge", "side")
    assert r.code == 0, r.text
    assert lab.git("rev-list", "--parents", "-n1", "HEAD").split()[1:] == [lab.m2, lab.s2]
    assert lab.branch() == "main"


def test_merge_conflict_aborts_cleanly_without_touching_the_service(lab: Lab) -> None:
    r = lab.deploy("--merge", "clash")
    assert r.code == 1 and "conflicted and was aborted" in r.text
    assert lab.head() == lab.m2
    assert lab.git("status", "--porcelain") == ""
    assert lab.restarts() == 0
    assert not (lab.monitor_state / "maintenance.json").exists()


def test_checkout_mode_detaches(lab: Lab) -> None:
    r = lab.deploy("--checkout", "side")
    assert r.code == 0, r.text
    assert lab.head() == lab.s2 and lab.branch() == "HEAD"


def test_no_db_backup_flag(lab: Lab) -> None:
    r = lab.deploy("--no-db-backup", "ff")
    assert r.code == 0 and lab.backups_made() == []


# ---------------------------------------------------------------------------------------------
# failures: automatic CODE rollback, never a database restore
# ---------------------------------------------------------------------------------------------


def assert_rolled_back(lab: Lab, r: Result, db_before: str, reason: str) -> None:
    assert r.code == 2, r.text
    assert lab.head() == lab.m2 and lab.branch() == "main"  # the branch is back where it was
    assert lab.git("status", "--porcelain") == ""
    assert lab.db_digest() == db_before  # the database was never touched by the rollback
    assert "ROLLED BACK" in r.err and reason in r.err
    # the exact manual DB restore command is printed, naming the pre-deploy copy
    (backup,) = lab.backups_made()
    assert str(backup) in r.err and "pyexchange-admin reset-sync" in r.err
    assert "was NOT touched by the rollback" in r.err
    notes = lab.notifications()
    assert notes[-1][0] == "high" and "rolled back" in notes[-1][1] and str(backup) in notes[-1][2]
    rec = read_json(lab.state / "last_deploy.json")
    assert rec["result"] == "rolled-back"
    assert not (lab.monitor_state / "maintenance.json").exists()


def test_smoke_failure_rolls_the_code_back(lab: Lab) -> None:
    lab.make_bad(lab.bad_smoke, lab.f3)
    db_before = lab.db_digest()
    r = lab.deploy("ff")
    assert_rolled_back(lab, r, db_before, "smoke test failed")
    log = lab.shim_log()
    smokes = [ln for ln in log if ln.startswith("smoke")]
    assert smokes == [
        f"smoke @ {lab.f3}",
        f"smoke @ {lab.m2}",
    ]  # new code failed, old code verified
    assert lab.restarts() == 2
    uvs = [ln for ln in log if ln.startswith("uv")]
    assert uvs[-1].endswith(lab.m2)  # dependencies re-synced for the OLD code


def test_uv_sync_failure_rolls_back(lab: Lab) -> None:
    lab.make_bad(lab.bad_uv, lab.f3)
    db_before = lab.db_digest()
    r = lab.deploy("ff")
    assert_rolled_back(lab, r, db_before, "uv sync --frozen failed")
    assert (
        lab.restarts() == 1
    )  # never restarted on the half-installed new code; once for the rollback


def test_service_that_will_not_start_rolls_back(lab: Lab) -> None:
    lab.make_bad(lab.bad_restart, lab.f3)
    db_before = lab.db_digest()
    r = lab.deploy("ff")
    assert_rolled_back(lab, r, db_before, "did not become active")


def test_a_failed_rollback_is_reported_loudly(lab: Lab) -> None:
    lab.make_bad(lab.bad_smoke, lab.f3)
    lab.make_bad(lab.bad_smoke, lab.m2)  # the old code is broken too
    r = lab.deploy("ff")
    assert r.code == 3, r.text
    assert "ROLLBACK FAILED" in r.err and "needs a human" in r.err
    notes = lab.notifications()
    assert notes[-1][0] == "urgent" and "ROLLBACK FAILED" in notes[-1][1]
    assert read_json(lab.state / "last_deploy.json")["result"] == "rollback-failed"
    assert not (lab.monitor_state / "maintenance.json").exists()  # alerts must be free to fire


def test_failed_checkout_deploy_returns_to_the_branch(lab: Lab) -> None:
    lab.make_bad(lab.bad_smoke, lab.s2)
    r = lab.deploy("--checkout", "side")
    assert r.code == 2
    assert lab.head() == lab.m2 and lab.branch() == "main"


def test_failed_merge_deploy_puts_main_back(lab: Lab) -> None:
    merged_parent = lab.m2
    # the merge commit does not exist yet; make EVERY new commit bad except the starting one
    smoke = lab.bin / "smoke"
    smoke.write_text(
        "#!/bin/bash\n"
        'sha=$(git -C "$PYX_APP_DIR" rev-parse HEAD)\necho "smoke @ $sha" >> "$SHIM_LOG"\n'
        f'[ "$sha" = "{merged_parent}" ] && exit 0\nexit 1\n',
        encoding="utf-8",
    )
    r = lab.deploy("--merge", "side")
    assert r.code == 2
    assert lab.head() == merged_parent and lab.branch() == "main"


# ---------------------------------------------------------------------------------------------
# manual rollback
# ---------------------------------------------------------------------------------------------


def test_rollback_defaults_to_the_commit_before_the_last_deploy(lab: Lab) -> None:
    assert lab.deploy("ff").code == 0
    assert lab.head() == lab.f3
    r = lab.rollback()
    assert r.code == 0, r.text
    assert lab.head() == lab.m2 and lab.branch() == "main"
    assert lab.restarts() == 2
    assert lab.notifications()[-1][1].startswith("[pyx] rolled back")
    assert read_json(lab.state / "last_deploy.json")["result"] == "rolled-back"
    assert not (lab.monitor_state / "maintenance.json").exists()


def test_rollback_to_a_named_commit(lab: Lab) -> None:
    lab.deploy("ff")
    r = lab.rollback(lab.c1)
    assert r.code == 0 and lab.head() == lab.c1


def test_rollback_without_a_record_or_a_commit_is_refused(lab: Lab) -> None:
    r = lab.rollback()
    assert r.code == 1 and "no deploy record" in r.text
    assert lab.rollback("deadbeef").code == 1
    assert lab.restarts() == 0


def test_rollback_refuses_a_dirty_tree(lab: Lab) -> None:
    lab.deploy("ff")
    (lab.app / "app.txt").write_text("edit\n", encoding="utf-8")
    assert lab.rollback().code == 1
    assert lab.head() == lab.f3


def test_rollback_failure_exits_3(lab: Lab) -> None:
    lab.deploy("ff")
    lab.make_bad(lab.bad_smoke, lab.m2)
    r = lab.rollback()
    assert r.code == 3 and "ROLLBACK FAILED" in r.err
    assert lab.notifications()[-1][0] == "urgent"


def test_rollback_never_touches_the_database(lab: Lab) -> None:
    lab.deploy("ff")
    before = lab.db_digest()
    n_backups = len(lab.backups_made())
    lab.rollback()
    assert lab.db_digest() == before and len(lab.backups_made()) == n_backups


# ---------------------------------------------------------------------------------------------
# a rollback across rows in the blob store's new form
# ---------------------------------------------------------------------------------------------


def test_rollback_across_new_form_rows_warns_names_unshare_blobs_and_stops_without_an_answer(
    lab: Lab,
) -> None:
    lab.deploy("ff")
    path = lab.hold_new_form_rows(items=2, attachments=1, outbound=1)
    digest = path.read_bytes()
    r = lab.rollback()  # (nobody answers: standard input is empty)
    assert r.code == 1, r.text
    assert "4 rows in the blob store's new form" in r.err
    assert "2 items, 1 attachments, 1 queued sends" in r.err
    assert "pyexchange-admin unshare-blobs" in r.err and "not confirmed" in r.err
    assert lab.head() == lab.f3 and lab.restarts() == 1  # nothing was changed
    assert path.read_bytes() == digest and lab.notifications()[-1][0] == "low"


@pytest.mark.parametrize("answer", ["", "no\n", "n\n", "\n", "yess\n", "unshare\n"])
def test_rollback_across_new_form_rows_takes_anything_but_yes_for_no(lab: Lab, answer: str) -> None:
    lab.deploy("ff")
    lab.hold_new_form_rows()
    r = lab.rollback_answering(answer)
    assert r.code == 1 and "not confirmed" in r.err and lab.head() == lab.f3


@pytest.mark.parametrize("answer", ["yes\n", "y\n", "YES\n", "Yes\n"])
def test_rollback_across_new_form_rows_goes_on_when_the_operator_says_yes(
    lab: Lab, answer: str
) -> None:
    lab.deploy("ff")
    lab.hold_new_form_rows()
    r = lab.rollback_answering(answer)
    assert r.code == 0, r.text
    assert "unshare-blobs" in r.err  # (the warning was given)
    assert lab.head() == lab.m2 and lab.restarts() == 2


def test_rollback_force_goes_on_without_asking(lab: Lab) -> None:
    lab.deploy("ff")
    lab.hold_new_form_rows()
    r = lab.rollback("--force")
    assert r.code == 0, r.text
    assert "unshare-blobs" in r.err and "--force" in r.out
    assert lab.head() == lab.m2


def test_rollback_dry_run_warns_asks_nothing_and_changes_nothing(lab: Lab) -> None:
    lab.deploy("ff")
    lab.hold_new_form_rows()
    r = lab.rollback("--dry-run")
    assert r.code == 0, r.text
    assert "unshare-blobs" in r.err and "would ask for a confirmation" in r.out
    assert lab.head() == lab.f3 and lab.restarts() == 1


@pytest.mark.parametrize("what", ["nothing", "old schema", "unreadable"])
def test_rollback_says_nothing_and_asks_nothing_when_there_are_no_such_rows_or_it_cannot_tell(
    lab: Lab, what: str
) -> None:
    lab.deploy("ff")
    if what == "nothing":
        lab.hold_new_form_rows(items=0, attachments=0, outbound=0)  # (legacy rows only)
    elif what == "unreadable":  # a rollback is the emergency exit: a counter that fails is no stop
        garbage = lab.root / "garbage.db"
        garbage.write_bytes(b"this is not a database" * 100)
        lab.env_file.write_text(f"PYEXCHANGE_DATABASE_URL=sqlite:///{garbage}\n", encoding="utf-8")
    r = lab.rollback()  # ("old schema": the box's own database has only the table "t")
    assert r.code == 0, r.text
    assert "unshare-blobs" not in r.text and lab.head() == lab.m2


def test_a_failed_deploy_that_wrote_new_form_rows_says_what_the_old_code_cannot_read(
    lab: Lab,
) -> None:
    """The new release (one that writes the new form) served for the minutes before its smoke test
    failed: the code goes back by itself (as ever), and the operator is told what to do about the
    rows it wrote. (Code that does not write the form, deployed onto rows in it, is refused before
    it changes anything: ``test_ops_rehearsal.py`` pins that.)"""
    release_n = lab.commit_writing_the_new_form("release-n", lab.m2)
    lab.hold_new_form_rows(items=3, attachments=0, outbound=0)
    lab.make_bad(lab.bad_smoke, release_n)
    r = lab.deploy("release-n")
    assert r.code == 2, r.text
    assert "3 rows in the blob store's new form" in r.err and "unshare-blobs" in r.err
    assert lab.head() == lab.m2


def test_scripts_resolve_lib_through_a_symlink(lab: Lab, tmp_path: Path) -> None:
    link = tmp_path / "sbin" / "pyx-deploy"
    link.parent.mkdir()
    link.symlink_to(DEPLOY)
    done = subprocess.run(
        ["bash", str(link), "--dry-run", "ff"], capture_output=True, text=True, env=lab.env()
    )
    assert done.returncode == 0, done.stderr
    assert "fast-forward" in done.stdout


# ---------------------------------------------------------------------------------------------
# one at a time (a shared lock), and a signal mid-deploy
# ---------------------------------------------------------------------------------------------


def _default_signals() -> None:
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, signal.SIG_DFL)


def spawn(script: Path, lab: Lab, *args: str, **env: str) -> subprocess.Popen[str]:
    """Start a script in its own process group, so a test can signal the whole group the way a tty
    hangup or a tool timeout does. The default signal dispositions are restored first: a runner
    started under nohup or in the background would hand SIG_IGN down, and bash cannot trap what it
    inherits ignored."""
    return subprocess.Popen(
        ["bash", str(script), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=lab.env(**env),
        start_new_session=True,
        preexec_fn=_default_signals,  # noqa: PLW1509
    )


def wait_for(marker: Path, proc: subprocess.Popen[str], timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while not marker.exists():
        assert proc.poll() is None, proc.communicate()
        assert time.monotonic() < deadline, f"{marker.name} never appeared"
        time.sleep(0.05)


def block_once(marker: Path, release: Path | None = None) -> str:
    """Shell lines: the first caller creates ``marker`` and waits until ``release`` exists (forever
    if None -- a test signal ends it); later callers pass straight through.

    The wait without a ``release`` is ``exec sleep infinity``, so a signal meets nothing but
    ``sleep``. A bash loop of ``sleep 0.05`` can lose an interrupt that lands just after one sleep
    ended (bash waits for its foreground child and exits only if that child was killed by the
    signal) and the script that started it would wait for ever; ``touch`` is a child to wait for
    too, so the shell writes the marker itself."""
    if release is None:
        wait = "exec sleep infinity"
    else:
        wait = f'while [ ! -e "{release}" ]; do sleep 0.05; done'
    return f'if [ ! -e "{marker}" ]; then : > "{marker}"; {wait}; fi\n'


def test_a_second_deploy_or_rollback_is_refused_while_one_runs(lab: Lab) -> None:
    """Both scripts move the same checkout and write the one deploy record: a rollback started
    during a deploy's smoke step used to be accepted, and the deploy then reported DEPLOYED (and
    recorded ok) while HEAD was the rollback's."""
    marker, release, fdlog = lab.root / "smoking", lab.root / "release", lab.root / "fds.log"
    smoke = lab.bin / "slowsmoke"
    smoke.write_text(
        "#!/bin/bash\n"
        'echo "smoke @ $(git -C "$PYX_APP_DIR" rev-parse HEAD)" >> "$SHIM_LOG"\n'
        + block_once(marker, release),
        encoding="utf-8",
    )
    smoke.chmod(0o755)
    git = lab.bin / "gitspy"  # which descriptors does git inherit from the script?
    git.write_text(
        f'#!/bin/bash\nls -l /proc/$$/fd >> "{fdlog}"\nexec git "$@"\n', encoding="utf-8"
    )
    git.chmod(0o755)
    first = spawn(DEPLOY, lab, "ff", PYX_SMOKE_CMD=str(smoke), PYX_GIT=str(git))
    try:
        wait_for(marker, first)
        second = lab.rollback(lab.m2)  # deploy #1 is mid-smoke on f3
        third = lab.deploy("ff")
        dry = lab.deploy("--dry-run", "ff")  # read-only: never needs the lock
        assert lab.head() == lab.f3 and lab.restarts() == 1
    finally:
        release.write_text("", encoding="utf-8")
    out, err = first.communicate(timeout=60)
    for refused in (second, third):
        assert refused.code == 1, refused.text
        assert "another pyx-deploy / pyx-rollback is running" in refused.err
        assert "pyx-deploy ff since" in refused.err  # who holds it
    assert dry.code == 0, dry.text
    assert first.returncode == 0 and "DEPLOYED" in out, out + err
    assert lab.head() == lab.f3
    assert read_json(lab.state / "last_deploy.json")["result"] == "ok"
    assert "deploy.lock" not in fdlog.read_text(
        encoding="utf-8"
    )  # git (gc --auto detaches) must not keep the lock
    assert lab.rollback().code == 0 and lab.head() == lab.m2  # released with the script


def test_the_lock_is_taken_by_whichever_script_runs_first(lab: Lab) -> None:
    marker, release = lab.root / "smoking", lab.root / "release"
    lab.deploy("ff")
    smoke = lab.bin / "slowsmoke"
    smoke.write_text("#!/bin/bash\n" + block_once(marker, release), encoding="utf-8")
    smoke.chmod(0o755)
    first = spawn(ROLLBACK, lab, PYX_SMOKE_CMD=str(smoke))  # a rollback holds it ...
    try:
        wait_for(marker, first)
        second = lab.deploy("--checkout", lab.s2)  # ... a deploy is refused
        assert second.code == 1 and "another pyx-deploy / pyx-rollback" in second.err
        assert "pyx-rollback" in second.err
    finally:
        release.write_text("", encoding="utf-8")
    first.communicate(timeout=60)
    assert first.returncode == 0 and lab.head() == lab.m2


@pytest.mark.parametrize(
    ("stage", "sig", "restarts"),
    [("deps", signal.SIGINT, 0), ("restart", signal.SIGHUP, 2), ("smoke", signal.SIGTERM, 2)],
)
def test_a_signal_mid_deploy_rolls_the_code_back_and_alerts(
    lab: Lab, stage: str, sig: signal.Signals, restarts: int
) -> None:
    """An SSH drop or a tool timeout used to leave the code moved (maybe restarted, never
    smoke-tested), the record 'in-progress', the maintenance window open and nobody told."""
    marker = lab.root / "blocked"
    shims: dict[str, str] = {}
    if stage == "deps":
        shims["PYX_UV"] = (
            '#!/bin/bash\necho "uv $* @ $(git rev-parse HEAD)" >> "$SHIM_LOG"\n'
            + block_once(marker)
        )
    elif stage == "restart":
        shims["PYX_SYSTEMCTL"] = (
            '#!/bin/bash\necho "systemctl $*" >> "$SHIM_LOG"\n'
            'if [ "$1" = is-active ]; then echo active; exit 0; fi\n' + block_once(marker)
        )
    else:
        shims["PYX_SMOKE_CMD"] = (
            '#!/bin/bash\necho "smoke @ $(git -C "$PYX_APP_DIR" rev-parse HEAD)" >> "$SHIM_LOG"\n'
            + block_once(marker)
        )
    env = {}
    for var, text in shims.items():
        path = lab.bin / f"blocking-{stage}"
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
        env[var] = str(path)
    db_before = lab.db_digest()
    proc = spawn(DEPLOY, lab, "ff", **env)
    wait_for(marker, proc)
    os.killpg(proc.pid, sig)
    out, err = proc.communicate(timeout=60)

    assert proc.returncode == 2, out + err
    assert f"interrupted by SIG{sig.name[3:]} during the {stage} stage" in err
    assert "ROLLED BACK" in err
    assert lab.head() == lab.m2 and lab.branch() == "main"
    assert lab.git("status", "--porcelain") == "" and lab.db_digest() == db_before
    assert lab.restarts() == restarts
    log = lab.shim_log()
    assert [ln for ln in log if ln.startswith("smoke")][
        -1
    ] == f"smoke @ {lab.m2}"  # old code verified
    assert [ln for ln in log if ln.startswith("uv")][-1].endswith(lab.m2)  # and its dependencies
    rec = read_json(lab.state / "last_deploy.json")
    assert rec["result"] == "rolled-back" and f"during the {stage} stage" in rec["note"]
    assert "rolled-back" in (lab.state / "history.log").read_text(encoding="utf-8").splitlines()[-1]
    assert not (lab.monitor_state / "maintenance.json").exists()
    prio, title, message = lab.notifications()[-1]
    assert prio == "urgent" and "INTERRUPTED" in title and lab.f3[:7] in title
    assert (
        f"{stage} stage" in message and lab.m2[:7] in message
    )  # names the stage + the previous commit
    assert lab.rollback("--dry-run").code == 0 and lab.deploy("--dry-run", "ff").code == 0


def test_a_rollback_in_progress_cannot_be_interrupted(lab: Lab) -> None:
    """Half a rollback is the worst state (checkout on one commit, service on another): SIGHUP
    from a dropped SSH session must not stop it."""
    lab.deploy("ff")
    marker, release = lab.root / "smoking", lab.root / "release"
    smoke = lab.bin / "slowsmoke"
    smoke.write_text("#!/bin/bash\n" + block_once(marker, release), encoding="utf-8")
    smoke.chmod(0o755)
    proc = spawn(ROLLBACK, lab, PYX_SMOKE_CMD=str(smoke))
    wait_for(marker, proc)
    os.killpg(proc.pid, signal.SIGHUP)
    os.killpg(proc.pid, signal.SIGTERM)
    time.sleep(0.3)
    assert proc.poll() is None  # still going
    release.write_text("", encoding="utf-8")
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 0 and "ROLLED BACK" in out, out + err
    assert lab.head() == lab.m2
    assert read_json(lab.state / "last_deploy.json")["result"] == "rolled-back"
    assert not (lab.monitor_state / "maintenance.json").exists()
