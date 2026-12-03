"""``pyx-deploy`` applies Alembic migrations before the restart, ``pyx-rollback`` warns when
the database is newer than the code, and ``pyxops.migrate`` reads the revision graph correctly."""

from __future__ import annotations

import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from pyxops import migrate
from pyxops.common import read_json

from .test_ops_deploy import DEPLOY, OPS, Lab, Result, spawn, wait_for

MIG = "revision = {rev!r}\ndown_revision = {down!r}\n"


def write_rev(app: Path, rev: str, down: object) -> None:
    versions = app / "migrations" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    (versions / f"{rev}_x.py").write_text(MIG.format(rev=rev, down=down), encoding="utf-8")


class MigLab(Lab):
    mig: str
    mig2: str
    alembic_fail: Path
    alembic_target: Path


@pytest.fixture
def lab(tmp_path: Path) -> MigLab:
    lab = MigLab(tmp_path)
    # branch "mig": main + revision r1; branch "mig2": r1 + r2
    lab.git("checkout", "-q", "-b", "mig", "main")
    write_rev(lab.app, "r1", None)
    lab.git("add", ".")
    lab.git("commit", "-q", "-m", "mig r1")
    lab.mig = lab.git("rev-parse", "HEAD")
    lab.git("checkout", "-q", "-b", "mig2")
    write_rev(lab.app, "r2", "r1")
    lab.git("add", ".")
    lab.git("commit", "-q", "-m", "mig r2")
    lab.mig2 = lab.git("rev-parse", "HEAD")
    lab.git("checkout", "-q", "main")
    # the fake alembic: logs, then stamps the revision in alembic_target unless told to fail
    shim = lab.bin / "alembic"
    shim.write_text(
        "#!/bin/bash\n"
        'echo "alembic $* in $(basename "$PWD") url=${PYEXCHANGE_DATABASE_URL:+set}'
        f' sha=$(git rev-parse HEAD)" >> "{lab.log}"\n'
        f'[ -s "{lab.root / "alembic_fail"}" ] && {{ echo "boom: migration failed"; exit 1; }}\n'
        f'{sys.executable} - "$(cat "{lab.root / "alembic_target"}")" "{lab.db}" <<\'PY\'\n'
        "import sqlite3, sys\n"
        "c = sqlite3.connect(sys.argv[2])\n"
        'c.execute("UPDATE alembic_version SET version_num=?", (sys.argv[1],))\n'
        "c.commit()\n"
        "PY\n",
        encoding="utf-8",
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    lab.alembic_fail = lab.root / "alembic_fail"
    lab.alembic_target = lab.root / "alembic_target"
    lab.alembic_fail.write_text("", encoding="utf-8")
    lab.alembic_target.write_text("r2", encoding="utf-8")
    return lab


def stamp(lab: MigLab, rev: str | None) -> None:
    con = sqlite3.connect(lab.db)
    con.execute("CREATE TABLE IF NOT EXISTS alembic_version(version_num VARCHAR(32) NOT NULL)")
    con.execute("DELETE FROM alembic_version")
    if rev:
        con.execute("INSERT INTO alembic_version VALUES (?)", (rev,))
    con.commit()
    con.close()


def revision(lab: MigLab) -> str:
    con = sqlite3.connect(lab.db)
    row = con.execute("SELECT version_num FROM alembic_version").fetchone()
    con.close()
    return row[0]


def run_deploy(lab: MigLab, *args: str, **env: str) -> Result:
    return lab.deploy(
        *args,
        PYX_ALEMBIC=str(lab.bin / "alembic"),
        **env,
    )


def run_rollback(lab: MigLab, *args: str) -> Result:
    return lab.rollback(*args, PYX_ALEMBIC=str(lab.bin / "alembic"))


# ---------------------------------------------------------------------------------------------
# the revision graph
# ---------------------------------------------------------------------------------------------


def test_graph_heads_and_merge_points(tmp_path: Path) -> None:
    write_rev(tmp_path, "a", None)
    write_rev(tmp_path, "b", "a")
    write_rev(tmp_path, "c", "a")
    write_rev(tmp_path, "m", ("b", "c"))
    graph = migrate.revision_graph(tmp_path / "migrations" / "versions")
    assert migrate.heads_of(graph) == ["m"]
    assert migrate.ancestors(graph, "m") == {"a", "b", "c"}
    del graph["m"]
    assert migrate.heads_of(graph) == ["b", "c"]


def test_graph_of_the_real_migrations_has_one_head() -> None:
    repo = Path(__file__).resolve().parents[2]
    heads = migrate.heads_of(migrate.revision_graph(repo / "migrations" / "versions"))
    assert len(heads) == 1


def test_plan_states(lab: MigLab) -> None:
    def state(ref: str = "") -> str:
        return migrate.plan(lab.app, lab.env_file, ref, "git")[0]

    assert state() == "current"  # main has no migrations at all
    assert state(lab.mig) == "unstamped"  # tables, no alembic_version
    stamp(lab, "r1")
    assert state(lab.mig) == "current"
    assert state(lab.mig2) == "pending"
    stamp(lab, "r2")
    assert state(lab.mig2) == "current"
    assert state(lab.mig) == "ahead"  # DB newer than that code
    assert state(lab.m2) == "ahead"  # ... and than code with no migrations at all
    assert migrate.plan(lab.app, lab.env_file, lab.mig2, "git") == ("current", "r2", "r2")


def test_plan_of_an_empty_database_is_pending(lab: MigLab) -> None:
    lab.db.unlink()
    sqlite3.connect(lab.db).close()
    assert migrate.plan(lab.app, lab.env_file, lab.mig, "git")[0] == "pending"
    lab.db.unlink()
    assert migrate.plan(lab.app, lab.env_file, lab.mig, "git")[0] == "unknown"


# ---------------------------------------------------------------------------------------------
# deploy
# ---------------------------------------------------------------------------------------------


def test_deploy_migrates_before_the_restart(lab: MigLab) -> None:
    stamp(lab, "r1")
    r = run_deploy(lab, "--merge", "mig2")
    assert r.code == 0, r.text
    assert revision(lab) == "r2"
    assert "database at r1" in r.out and "revision r1 -> r2" in r.out
    log = lab.shim_log()
    kinds = [ln.split()[0] for ln in log]
    assert kinds.index("alembic") > kinds.index("uv")  # after uv sync (new code + deps)
    assert kinds.index("alembic") < kinds.index("systemctl")  # before the restart
    alembic = next(ln for ln in log if ln.startswith("alembic"))
    assert alembic.startswith(
        "alembic upgrade head in app url=set"
    )  # the service's env, in the checkout
    assert sum(ln.startswith("alembic") for ln in log) == 1
    assert lab.restarts() == 1


def test_deploy_without_pending_revisions_does_not_call_alembic(lab: MigLab) -> None:
    stamp(lab, "r2")
    r = run_deploy(lab, "--merge", "mig2")
    assert r.code == 0, r.text
    assert "nothing to upgrade" in r.out
    assert not any(ln.startswith("alembic") for ln in lab.shim_log())


def test_a_code_only_deploy_needs_no_alembic_at_all(lab: MigLab) -> None:
    r = run_deploy(lab, "ff")
    assert r.code == 0 and not any(ln.startswith("alembic") for ln in lab.shim_log())


def test_failed_migration_rolls_the_code_back_without_a_restart(lab: MigLab) -> None:
    stamp(lab, "r1")
    lab.alembic_fail.write_text("x", encoding="utf-8")
    r = run_deploy(lab, "--merge", "mig2")
    assert r.code == 2, r.text
    assert (
        lab.head() == lab.m2 and lab.branch() == "main" and lab.git("status", "--porcelain") == ""
    )
    assert revision(lab) == "r1"
    assert lab.restarts() == 0  # the running (old) process was never restarted
    log = lab.shim_log()
    assert [ln.split(" @")[0] for ln in log if ln.startswith(("uv", "smoke"))] == [
        "uv sync --frozen",  # new code
        "uv sync --frozen",  # old code again
        "smoke",  # the still-running old process
    ]
    assert next(ln for ln in log if ln.startswith("smoke")).endswith(lab.m2)
    assert "migrate: alembic upgrade failed" in r.err and "NOT restarted" in r.err
    assert "ROLLED BACK" in r.err and "transactional per revision" in r.err
    (backup,) = lab.backups_made()
    assert (
        str(backup) in r.err and "pyexchange-admin reset-sync" in r.err
    )  # restore command printed
    prio, title, message = lab.notifications()[-1]
    assert prio == "high" and "rolled back" in title
    assert "migration failed" in message and str(backup) in message


def test_an_unstamped_database_stops_the_deploy_before_the_restart(lab: MigLab) -> None:
    # tables but no alembic_version, and the target has migrations: alembic would fail on "exists"
    r = run_deploy(lab, "--merge", "mig")
    assert r.code == 2, r.text
    assert "no alembic_version" in r.err and lab.restarts() == 0
    assert not any(ln.startswith("alembic") for ln in lab.shim_log())
    assert lab.head() == lab.m2


def test_smoke_failure_after_a_migration_warns_that_the_database_is_ahead(lab: MigLab) -> None:
    stamp(lab, "r1")
    smoke_calls = lab.root / "calls"
    smoke_calls.write_text("", encoding="utf-8")
    # the merge commit is unknown in advance: fail every smoke except on the original main commit
    smoke = lab.bin / "smoke"
    smoke.write_text(
        "#!/bin/bash\n"
        'sha=$(git -C "$PYX_APP_DIR" rev-parse HEAD)\necho "smoke @ $sha" >> "$SHIM_LOG"\n'
        f'[ "$sha" = "{lab.m2}" ] && exit 0\nexit 1\n',
        encoding="utf-8",
    )
    r = run_deploy(lab, "--merge", "mig2")
    assert r.code == 2, r.text
    assert revision(lab) == "r2"  # migrated, and left that way
    assert "WARNING: the database is at migration r2" in r.err
    assert "pyxops.migrate downgrade base" in r.err  # main (m2) has no migrations -> back to base
    assert "NOT downgraded automatically" in r.err


def test_dry_run_states_the_migration_and_calls_nothing(lab: MigLab) -> None:
    stamp(lab, "r1")
    r = run_deploy(lab, "--dry-run", "--merge", "mig2")
    assert r.code == 0, r.text
    assert "would: alembic upgrade r1 -> r2" in r.out
    assert not any(ln.startswith("alembic") for ln in lab.shim_log()) and lab.shim_log() == []
    assert revision(lab) == "r1"
    stamp(lab, "r2")
    assert (
        "no migration (database already at r2)"
        in run_deploy(lab, "--dry-run", "--merge", "mig2").out
    )
    assert "no migration" in run_deploy(lab, "--dry-run", "ff").out
    assert "WARNING: migration state 'unstamped'" in _dry_unstamped(lab)


def _dry_unstamped(lab: MigLab) -> str:
    stamp(lab, None)
    con = sqlite3.connect(lab.db)
    con.execute("DROP TABLE alembic_version")
    con.commit()
    con.close()
    return run_deploy(lab, "--dry-run", "--merge", "mig").out


# ---------------------------------------------------------------------------------------------
# rollback
# ---------------------------------------------------------------------------------------------


def test_rollback_warns_when_the_database_is_newer_than_the_code(lab: MigLab) -> None:
    stamp(lab, "r1")
    assert run_deploy(lab, "--merge", "mig2").code == 0
    before = revision(lab)
    r = run_rollback(lab, lab.mig)
    assert r.code == 0, r.text
    assert "WARNING: the database is at migration r2" in r.err
    assert "pyxops.migrate downgrade r1" in r.err and "worktree add" in r.err
    assert "NOT downgraded automatically" in r.err
    assert revision(lab) == before == "r2"  # never downgraded
    assert sum(ln.startswith("alembic") for ln in lab.shim_log()) == 1  # the deploy's upgrade only


def test_rollback_dry_run_warns_too(lab: MigLab) -> None:
    stamp(lab, "r2")
    r = run_rollback(lab, "--dry-run", lab.mig)
    assert r.code == 0 and "downgrade r1" in r.err and "Nothing was changed" in r.out


def test_rollback_is_silent_when_the_database_is_not_ahead(lab: MigLab) -> None:
    assert run_deploy(lab, "ff").code == 0
    r = run_rollback(lab)
    assert r.code == 0 and "WARNING" not in r.text


# ---------------------------------------------------------------------------------------------
# the real Alembic against a scratch project
# ---------------------------------------------------------------------------------------------

#: The production env.py: the scratch project must exercise the real transaction handling.
REAL_ENV_PY = Path(__file__).resolve().parents[2] / "migrations" / "env.py"

REV = """
from alembic import op
revision = {rev!r}
down_revision = {down!r}
def upgrade():
    {body}
def downgrade():
    pass
"""


def scratch_project(root: Path, second_ok: bool) -> tuple[Path, Path, Path, Path]:
    app = root / "proj"
    (app / "migrations" / "versions").mkdir(parents=True)
    (app / "alembic.ini").write_text("[alembic]\nscript_location = migrations\n", encoding="utf-8")
    (app / "migrations" / "env.py").write_text(
        REAL_ENV_PY.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (app / "migrations" / "script.py.mako").write_text("", encoding="utf-8")
    (app / "migrations" / "versions" / "a1.py").write_text(
        REV.format(rev="a1", down=None, body='op.execute("CREATE TABLE one(x)")'), encoding="utf-8"
    )
    # the failing revision does DDL FIRST and fails afterwards: it must leave nothing behind
    body = (
        'op.execute("CREATE TABLE two(x)")'
        if second_ok
        else 'op.execute("CREATE TABLE two(x)")\n    op.execute("ALTER TABLE one ADD COLUMN extra")'
        '\n    op.execute("SELECT * FROM nope")'
    )
    (app / "migrations" / "versions" / "a2.py").write_text(
        REV.format(rev="a2", down="a1", body=body), encoding="utf-8"
    )
    db = root / "real.db"
    env = root / "real.env"
    env.write_text(f"PYEXCHANGE_DATABASE_URL=sqlite:///{db}\nOTHER=1\n", encoding="utf-8")
    wrapper = root / "alembic"
    wrapper.write_text(f'#!/bin/bash\nexec "{sys.executable}" -m alembic "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return app, db, env, wrapper


def test_real_alembic_upgrades_a_fresh_then_a_stamped_database(tmp_path: Path) -> None:
    app, db, env, wrapper = scratch_project(tmp_path, second_ok=True)
    assert migrate.plan(app, env)[0] == "unknown"  # no database file yet
    sqlite3.connect(db).close()
    assert migrate.plan(app, env) == ("pending", "none", "a2")
    assert migrate.upgrade(app, env, str(wrapper)) == 0
    assert migrate.plan(app, env) == ("current", "a2", "a2")
    con = sqlite3.connect(db)
    assert {r[0] for r in con.execute("SELECT name FROM sqlite_master")} >= {"one", "two"}
    con.close()
    assert migrate.upgrade(app, env, str(wrapper)) == 0  # idempotent


def test_real_alembic_failure_leaves_the_last_completed_revision(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    app, db, env, wrapper = scratch_project(tmp_path, second_ok=False)
    sqlite3.connect(db).close()
    assert migrate.upgrade(app, env, str(wrapper)) == 1
    assert migrate.plan(app, env) == ("pending", "a1", "a2")  # a1 completed, a2 left no trace
    con = sqlite3.connect(db)
    assert "two" not in {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    assert [r[1] for r in con.execute("PRAGMA table_info(one)")] == ["x"]  # no half-added column
    con.close()
    assert migrate.upgrade(app, env, str(wrapper)) == 1  # and re-running fails the same, cleanly
    assert migrate.plan(app, env) == ("pending", "a1", "a2")
    assert "revision none -> a1" in capsys.readouterr().out


def test_the_cli_prints_one_parseable_line(lab: MigLab) -> None:
    stamp(lab, "r1")
    out = subprocess.run(
        [sys.executable, "-m", "pyxops.migrate", "plan", "--app-dir", str(lab.app),
         "--env-file", str(lab.env_file), "--ref", lab.mig2],
        capture_output=True, text=True, check=True, cwd=OPS,
        env={**os.environ, "PYTHONPATH": str(OPS)},
    )  # fmt: skip
    assert out.stdout.strip() == "state=pending current=r1 head=r2"


FAIL_REV = '''"""create a table, add a column, then fail"""
from alembic import op
import sqlalchemy as sa

revision = "failafterddl"
down_revision = {head!r}
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("half_done", sa.Column("id", sa.Integer(), primary_key=True))
    op.add_column("mailbox", sa.Column("half_col", sa.Integer(), nullable=True))
    op.execute("SELECT * FROM no_such_table")


def downgrade() -> None:
    pass
'''


def test_a_revision_that_fails_after_ddl_leaves_nothing_behind(tmp_path: Path) -> None:
    """The real deploy step, the real alembic, the repo's own env.py and every real revision: one
    more revision creates a table, adds a column and then fails. 'Never half of one' (deploy.sh,
    docs/operations.md, "Migrations: what a rollback can rely on") means the table and the column
    are gone and alembic_version still names the previous head -- not 'table already exists' on
    every later deploy."""
    app = tmp_path / "app"
    repo = REAL_ENV_PY.parents[1]
    shutil.copytree(
        repo / "migrations",
        app / "migrations",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copy(repo / "alembic.ini", app / "alembic.ini")
    db = tmp_path / "live.db"
    env = tmp_path / "pyexchange.env"
    env.write_text(f"PYEXCHANGE_DATABASE_URL=sqlite:///{db}\n", encoding="utf-8")
    sqlite3.connect(db).close()  # an empty file (a missing one is state "unknown")
    wrapper = tmp_path / "alembic"
    wrapper.write_text(f'#!/bin/bash\nexec "{sys.executable}" -m alembic "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)

    assert migrate.upgrade(app, env, str(wrapper)) == 0  # the real chain, to its head
    state, head, _ = migrate.plan(app, env)
    assert state == "current"
    (app / "migrations" / "versions" / "failafterddl_fail.py").write_text(
        FAIL_REV.format(head=head), encoding="utf-8"
    )
    assert migrate.upgrade(app, env, str(wrapper)) == 1

    con = sqlite3.connect(db)
    try:
        versions = [r[0] for r in con.execute("SELECT version_num FROM alembic_version")]
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        columns = {r[1] for r in con.execute("PRAGMA table_info(mailbox)")}
    finally:
        con.close()
    assert versions == [head]
    assert "half_done" not in tables and "half_col" not in columns
    assert migrate.plan(app, env)[0] == "pending"  # still cleanly retryable


# ---------------------------------------------------------------------------------------------
# a database revision the target does not know: ahead (newer release) vs diverged (a sibling)
# ---------------------------------------------------------------------------------------------


def branch_with_revision(lab: MigLab, branch: str, base: str, rev: str, down: object) -> str:
    """A branch off ``base`` that adds one revision file; leaves the checkout on main."""
    lab.git("checkout", "-q", "-b", branch, base)
    write_rev(lab.app, rev, down)
    lab.git("add", ".")
    lab.git("commit", "-q", "-m", f"{branch} {rev}")
    sha = lab.git("rev-parse", "HEAD")
    lab.git("checkout", "-q", "main")
    return sha


def test_a_revision_unknown_to_the_target_is_ahead_only_if_it_descends_from_the_target_head(
    lab: MigLab,
) -> None:
    def state(ref: str) -> str:
        return migrate.plan(lab.app, lab.env_file, ref, "git")[0]

    r3 = branch_with_revision(lab, "mig3", "mig2", "r3", "r2")  # a newer release: r1 -> r2 -> r3
    sib = branch_with_revision(lab, "sib", "mig", "s1", "r1")  # a sibling of r2: r1 -> s1
    stamp(lab, "r3")
    assert state(lab.mig) == "ahead"  # r3 descends from r1 and r2 (history says so)
    assert state(lab.mig2) == "ahead"
    assert state(r3) == "current"
    stamp(lab, "s1")
    assert state(lab.mig) == "ahead"  # s1 descends from r1: a rollback target
    assert state(lab.mig2) == "diverged"  # but r2 is not in s1's history: it would be skipped
    assert state(sib) == "current"
    assert state(lab.m2) == "ahead"  # code without migrations needs none
    stamp(lab, "nowhere")  # a revision no commit in the repository has ever had
    assert state(lab.mig) == "diverged" and state(lab.mig2) == "diverged"
    assert state(lab.m2) == "ahead"


def test_plan_without_a_usable_git_treats_an_unknown_revision_as_diverged(lab: MigLab) -> None:
    lab.git("checkout", "-q", "mig2")
    stamp(lab, "r3")
    assert migrate.plan(lab.app, lab.env_file, "", "/no/such/git")[0] == "diverged"
    assert migrate.plan(lab.app, lab.env_file, "", "git")[0] == "diverged"  # r3 is in no commit


def test_upgrade_refuses_a_diverged_database(
    lab: MigLab, capsys: pytest.CaptureFixture[str]
) -> None:
    lab.git("checkout", "-q", "mig2")
    stamp(lab, "s1")
    assert migrate.upgrade(lab.app, lab.env_file, str(lab.bin / "alembic")) == migrate.EXIT_DIVERGED
    err = capsys.readouterr().err
    assert "does not know" in err and "Refusing" in err and "nothing to upgrade" in err
    assert not any(ln.startswith("alembic") for ln in lab.shim_log())
    assert revision(lab) == "s1"


def test_a_forward_deploy_refuses_when_the_database_is_on_a_sibling_revision(lab: MigLab) -> None:
    """A feature branch's migration s1 was test-deployed with --checkout and rolled back (the
    database stays at s1); the next bundle brings r1 + r2. It used to read s1 as 'ahead', print
    'nothing to upgrade' and restart the new code WITHOUT its migrations (the smoke test passes)."""
    stamp(lab, "s1")
    r = run_deploy(lab, "--merge", "mig2")
    assert r.code == 2, r.text
    assert "DEPLOYED" not in r.out
    assert "migrate:" in r.out and "diverged" in r.err and "NOT restarted" in r.err
    assert not any(ln.startswith("alembic") for ln in lab.shim_log())
    assert lab.restarts() == 0  # the new code never ran
    assert lab.head() == lab.m2 and lab.branch() == "main" and revision(lab) == "s1"
    prio, title, message = lab.notifications()[-1]
    assert prio == "high" and "rolled back" in title and "diverged" in message


def test_dry_run_warns_about_a_diverged_database(lab: MigLab) -> None:
    stamp(lab, "s1")
    r = run_deploy(lab, "--dry-run", "--merge", "mig2")
    assert r.code == 0, r.text
    assert "DIVERGED" in r.out and "refuse" in r.out


def test_rollback_to_a_commit_on_the_database_lineage_is_a_plain_ahead_warning(
    lab: MigLab,
) -> None:
    branch_with_revision(lab, "mig3", "mig2", "r3", "r2")
    stamp(lab, "r3")
    r = run_rollback(lab, "--dry-run", lab.mig2)
    assert r.code == 0 and "WARNING: the database is at migration r3" in r.err
    assert "pyxops.migrate downgrade r2" in r.err and "DIVERGED" not in r.err


def test_rollback_onto_a_diverged_database_warns_and_proceeds(lab: MigLab) -> None:
    stamp(lab, "nowhere")  # rollback is the emergency exit: it must not be refused over this
    r = run_rollback(lab, lab.mig)
    assert r.code == 0, r.text
    assert "DIVERGED" in r.err and "Nothing was changed" in r.err
    assert revision(lab) == "nowhere"


# ---------------------------------------------------------------------------------------------
# rollback: a NEWER commit is not a rollback
# ---------------------------------------------------------------------------------------------


def test_rollback_refuses_a_commit_whose_migrations_were_never_applied(lab: MigLab) -> None:
    stamp(lab, "r1")  # the database is at r1; mig2 (r2) is newer
    for args in ((lab.mig2,), ("--dry-run", lab.mig2)):
        r = run_rollback(lab, *args)
        assert r.code == 1, r.text
        assert "roll FORWARD" in r.err and f"pyx-deploy --checkout {lab.mig2[:10]}" in r.err
        assert "r2" in r.err and "r1" in r.err
    assert lab.head() == lab.m2 and lab.shim_log() == []  # nothing ran, nothing moved
    # the right tool for it, and a real rollback afterwards works
    assert run_deploy(lab, "--checkout", lab.mig2).code == 0 and revision(lab) == "r2"
    assert run_rollback(lab, lab.mig).code == 0


# ---------------------------------------------------------------------------------------------
# the downgrade a human runs (printed by the rollback warning)
# ---------------------------------------------------------------------------------------------


def test_downgrade_reaches_alembic_through_its_environment_only(
    lab: MigLab, capsys: pytest.CaptureFixture[str]
) -> None:
    lab.env_file.write_text(
        f"PYEXCHANGE_DATABASE_URL=sqlite:///{lab.db}\n"
        "PYEXCHANGE_SRS_SECRET=has spaces \"and quotes\" 'x' $(touch pwned)\n"
        "OTHER=not-for-alembic\n",
        encoding="utf-8",
    )
    stamp(lab, "r2")
    argv_log = lab.root / "argv.log"
    spy = lab.bin / "spy-alembic"
    spy.write_text(
        f'#!/bin/bash\nprintf "%s\\n" "$@" > "{argv_log}"\n'
        f'env | grep -E "^(PYEXCHANGE_|OTHER)" | sort > "{argv_log}.env"\n',
        encoding="utf-8",
    )
    spy.chmod(0o755)
    assert migrate.downgrade(lab.app, lab.env_file, str(spy), "r1") == 0
    assert argv_log.read_text(encoding="utf-8").split() == ["downgrade", "r1"]  # no secret in argv
    env_lines = Path(f"{argv_log}.env").read_text(encoding="utf-8").splitlines()
    assert any(ln.startswith("PYEXCHANGE_SRS_SECRET=has spaces") for ln in env_lines)  # one value
    assert not any(ln.startswith("OTHER") for ln in env_lines)
    assert not (lab.app / "pwned").exists() and "revision r2 -> r2" in capsys.readouterr().out


def test_downgrade_validates_the_revision_and_reports_failure(
    lab: MigLab, capsys: pytest.CaptureFixture[str]
) -> None:
    stamp(lab, "r2")
    alembic = str(lab.bin / "alembic")
    for bad in ("", "r1; touch x", "--sql", "-1", "r1 r2"):
        assert migrate.downgrade(lab.app, lab.env_file, alembic, bad) == 2
    assert lab.shim_log() == []
    lab.alembic_fail.write_text("x", encoding="utf-8")
    assert migrate.downgrade(lab.app, lab.env_file, alembic, "base") == 1
    assert "downgrade failed" in capsys.readouterr().err


def test_real_alembic_downgrade_through_the_cli(tmp_path: Path) -> None:
    app, db, env, wrapper = scratch_project(tmp_path, second_ok=True)
    sqlite3.connect(db).close()
    assert migrate.upgrade(app, env, str(wrapper)) == 0
    done = subprocess.run(
        [sys.executable, "-m", "pyxops.migrate", "downgrade", "a1", "--app-dir", str(app),
         "--env-file", str(env), "--alembic", str(wrapper)],
        capture_output=True, text=True, check=False, cwd=OPS,
        env={**os.environ, "PYTHONPATH": str(OPS)},
    )  # fmt: skip
    assert done.returncode == 0, done.stdout + done.stderr
    assert "revision a2 -> a1" in done.stdout
    assert migrate.plan(app, env) == ("pending", "a1", "a2")


# ---------------------------------------------------------------------------------------------
# an interrupted migration step
# ---------------------------------------------------------------------------------------------


def test_a_signal_during_the_migration_puts_the_code_back_without_a_restart(lab: MigLab) -> None:
    """A tool timeout / SSH drop (SIGTERM to the whole process group) while Alembic runs: the old
    process is still serving, so only the code goes back; the record, the window and the alert are
    closed out."""
    stamp(lab, "r1")
    marker = lab.root / "migrating"
    slow = lab.bin / "slow-alembic"
    slow.write_text(
        f'#!/bin/bash\necho "alembic $* (blocking)" >> "$SHIM_LOG"\ntouch "{marker}"\nsleep 60\n',
        encoding="utf-8",
    )
    slow.chmod(0o755)
    proc = spawn(DEPLOY, lab, "--merge", "mig2", PYX_ALEMBIC=str(slow))
    wait_for(marker, proc)
    os.killpg(proc.pid, signal.SIGTERM)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 2, out + err
    assert "interrupted by SIGTERM during the migrate stage" in err
    assert (
        lab.head() == lab.m2 and lab.branch() == "main" and lab.git("status", "--porcelain") == ""
    )
    assert lab.restarts() == 0 and revision(lab) == "r1"
    rec = read_json(lab.state / "last_deploy.json")
    assert rec["result"] == "rolled-back" and "SIGTERM" in rec["note"] and "migrate" in rec["note"]
    assert not (lab.monitor_state / "maintenance.json").exists()
    prio, title, message = lab.notifications()[-1]
    assert prio == "urgent" and "INTERRUPTED" in title
    assert "migrate stage" in message and lab.m2[:7] in message
