"""Database migrations for ``pyx-deploy`` / ``pyx-rollback``.

    python -m pyxops.migrate plan      --app-dir D --env-file F [--ref SHA --git git]
    python -m pyxops.migrate upgrade   --app-dir D --env-file F --alembic PATH [--git git]
    python -m pyxops.migrate downgrade REV --app-dir D --env-file F --alembic PATH [--git git]

``plan`` compares the revision stamped in the live database (``alembic_version``, read-only) with
the Alembic head(s) of the code in ``D/migrations/versions`` -- or, with ``--ref``, of that git
commit's tree (so a dry run and a rollback can look at code that is not checked out). Heads are read
from the revision files with ``ast``; no Alembic, no app import and no database write is needed. It
prints one line and exits 0:

    state=<current|pending|ahead|diverged|unstamped|unknown> current=<rev,..|none> head=<rev,..>

* ``current``   the database is at the code's head: nothing to do.
* ``pending``   the database is at an older revision of this code's history (or has no tables yet):
                ``alembic upgrade head`` is needed.
* ``ahead``     the database is at a revision this code does not know, but that revision descends
                from every head this code has (a newer release's, found in the repository's
                history): never upgraded, and never downgraded automatically. A rollback onto older
                code lands here. Code with no migrations at all is always ``ahead`` of a stamped
                database.
* ``diverged``  the database is at a revision this code does not know AND this code has revisions
                that revision does not descend from (a sibling branch's migration left behind by a
                ``--checkout`` test deploy, a regenerated id, a revision found nowhere in the
                repository). ``alembic upgrade head`` would fail on it ("Can't locate revision"),
                and reading it as "ahead" would start the new code without its migrations, so
                ``upgrade`` refuses (exit 3).
* ``unstamped`` the database has tables but no ``alembic_version``: ``upgrade`` would fail on
                "table already exists"; stamp it by hand first.
* ``unknown``   the database cannot be read (not SQLite, missing file).

A revision the code does not know is looked up in the repository: the newest commit (any branch)
that mentions its id under ``migrations/versions`` and contains it supplies the graph that says
which revisions it descends from.

``upgrade`` runs ``alembic upgrade head`` with the server's ``PYEXCHANGE_*`` environment (the same
URL the service uses), and prints the revision before and after. Exit 0 = at head; 1 = failed;
3 = refused because the database has diverged. Each SQLite migration runs in its own transaction
(``migrations/env.py``), so a failing migration leaves the database at the last revision that
completed, never half of one.

``downgrade`` is the deliberate human step ``pyx-rollback`` points at: ``alembic downgrade REV`` in
``D`` (a scratch worktree of the newer commit, whose migration files the downgrade needs). The
``PYEXCHANGE_*`` values reach alembic only through the subprocess environment, never through argv.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from .common import db_path_from_url, read_env_file, run


def _rev_tuple(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (tuple, list)):
        return tuple(v for v in value if isinstance(v, str))
    return ()


def revision_graph(versions: Path) -> dict[str, tuple[str, ...]]:
    """revision -> its down_revision(s), from every ``*.py`` in a versions directory."""
    graph: dict[str, tuple[str, ...]] = {}
    for f in sorted(versions.glob("*.py")):
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        found: dict[str, object] = {}
        for node in tree.body:
            target, value = None, None
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            if (
                value is not None
                and isinstance(target, ast.Name)
                and target.id in ("revision", "down_revision")
            ):
                with contextlib.suppress(ValueError):
                    found[target.id] = ast.literal_eval(value)
        rev = found.get("revision")
        if isinstance(rev, str):
            graph[rev] = _rev_tuple(found.get("down_revision"))
    return graph


def heads_of(graph: dict[str, tuple[str, ...]]) -> list[str]:
    downs = {d for ds in graph.values() for d in ds}
    return sorted(r for r in graph if r not in downs)


def ancestors(graph: dict[str, tuple[str, ...]], rev: str) -> set[str]:
    seen: set[str] = set()
    todo = [rev]
    while todo:
        for d in graph.get(todo.pop(), ()):
            if d not in seen:
                seen.add(d)
                todo.append(d)
    return seen


def db_revisions(db: Path) -> tuple[list[str], bool] | None:
    """(stamped revisions, database has any non-alembic table); None when unreadable."""
    if not db.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
        try:
            tables = {
                r[0]
                for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
                if not r[0].startswith("sqlite_")
            }
            revs: list[str] = []
            if "alembic_version" in tables:
                revs = sorted(r[0] for r in con.execute("SELECT version_num FROM alembic_version"))
            return revs, bool(tables - {"alembic_version"})
        finally:
            con.close()
    except sqlite3.Error:
        return None


def _versions_dir(app_dir: Path, ref: str, git: str, scratch: Path) -> Path | None:
    if not ref:
        d = app_dir / "migrations" / "versions"
        return d if d.is_dir() else scratch
    archive = subprocess.run(
        [git, "-C", str(app_dir), "archive", ref, "migrations/versions"],
        capture_output=True,
        check=False,
    )
    if archive.returncode != 0:  # the commit has no migrations directory
        return scratch
    subprocess.run(["tar", "-x", "-C", str(scratch)], input=archive.stdout, check=True)
    return scratch / "migrations" / "versions"


#: Exit status of ``upgrade`` when the database has diverged from the code's history (``diverged``).
EXIT_DIVERGED = 3
#: Commits examined when looking a revision up in the repository's history.
_HISTORY_CANDIDATES = 30
_REVISION_ID = re.compile(r"[A-Za-z0-9_]+")


def graph_containing(
    app_dir: Path, git: str, rev: str, scratch: Path
) -> dict[str, tuple[str, ...]] | None:
    """The revision graph of the newest commit, on any branch, that contains revision ``rev``.

    ``git log -S<rev>`` over ``migrations/versions`` lists the commits that added or removed a
    mention of the id (the revision file itself, or a child's ``down_revision``); the first one
    whose tree actually holds the revision answers. None when the repository (or git) cannot say.
    """
    if not _REVISION_ID.fullmatch(rev):
        return None
    try:
        found = subprocess.run(
            [git, "-C", str(app_dir), "log", "--all", "--format=%H", "-S", rev]
            + ["--", "migrations/versions"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if found.returncode != 0:
        return None
    for n, commit in enumerate(found.stdout.split()[:_HISTORY_CANDIDATES]):
        sub = scratch / f"history-{n}"
        sub.mkdir()
        versions = _versions_dir(app_dir, commit, git, sub)
        graph = revision_graph(versions) if versions else {}
        if rev in graph:
            return graph
    return None


def classify_unknown(
    graph: dict[str, tuple[str, ...]],
    heads: list[str],
    revs: list[str],
    app_dir: Path,
    git: str,
    scratch: Path,
) -> str:
    """``ahead`` or ``diverged`` for a database stamped with a revision this code's graph lacks.

    Ahead when every head of this code is among the lineage (the revisions and their ancestors)
    of the database's revisions: the database is at, or beyond, everything the code would apply.
    """
    if not heads:  # code with no migrations needs none
        return "ahead"
    lineage: set[str] = set()
    for rev in revs:
        known = graph if rev in graph else graph_containing(app_dir, git, rev, scratch) or {}
        lineage.add(rev)
        lineage |= ancestors(known, rev)
    return "ahead" if set(heads) <= lineage else "diverged"


def plan(app_dir: Path, env_file: Path, ref: str = "", git: str = "git") -> tuple[str, str, str]:
    """-> (state, current, head), the last two as comma-joined revisions or ``none``."""
    env = read_env_file(env_file)
    db = db_path_from_url(env.get("PYEXCHANGE_DATABASE_URL", ""), app_dir)
    with tempfile.TemporaryDirectory(prefix="pyx-migrate-") as tmp:
        versions = _versions_dir(app_dir, ref, git, Path(tmp))
        graph = revision_graph(versions) if versions else {}
    heads = heads_of(graph)
    head = ",".join(heads) or "none"
    seen = db_revisions(db) if db is not None else None
    if seen is None:
        return "unknown", "unknown", head
    revs, has_tables = seen
    current = ",".join(revs) or "none"
    if not revs:
        if not heads:
            return "current", current, head
        return ("unstamped" if has_tables else "pending"), current, head
    if any(r not in graph for r in revs):
        with tempfile.TemporaryDirectory(prefix="pyx-migrate-history-") as tmp:
            state = classify_unknown(graph, heads, revs, app_dir, git, Path(tmp))
        return state, current, head
    if revs == heads:
        return "current", current, head
    # at an older revision of this code's history, or (multi-head) a subset of it
    return "pending", current, head


def alembic_env(app_dir: Path, env_file: Path) -> dict[str, str]:
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": os.environ.get("HOME") or str(Path.home()),
    }
    env.update({k: v for k, v in read_env_file(env_file).items() if k.startswith("PYEXCHANGE_")})
    return env


def upgrade(app_dir: Path, env_file: Path, alembic: str, git: str = "git") -> int:
    state, before, head = plan(app_dir, env_file, git=git)
    print(f"migrate: database at {before}; code head {head} (state {state})", flush=True)
    if state == "diverged":
        print(
            f"migrate: the database is at {before}, a revision this code does not know, and the "
            f"code needs {head}, which does not descend from it (a sibling branch's migration left "
            "by a test deploy, a regenerated revision id, or a database from somewhere else). "
            "Refusing: 'nothing to upgrade' would start this code without its migrations. Put the "
            "matching code back, or decide by hand (alembic stamp / a restore) -- "
            "docs/operations.md, Migrations: what a rollback can rely on.",
            file=sys.stderr,
        )
        return EXIT_DIVERGED
    if state == "unstamped":
        print(
            "migrate: the database has tables but no alembic_version row; refusing to guess. "
            "Stamp it by hand first (alembic stamp <revision>).",
            file=sys.stderr,
        )
        return 1
    if state == "unknown":
        print("migrate: cannot read the database revision", file=sys.stderr)
        return 1
    if state in ("current", "ahead"):
        print("migrate: nothing to upgrade", flush=True)
        return 0
    proc = run(
        [alembic, "upgrade", "head"], timeout=1800, env=alembic_env(app_dir, env_file), cwd=app_dir
    )
    out = (proc.stdout + proc.stderr).strip()
    if out:
        print(out[-4000:], flush=True)
    _, after, _ = plan(app_dir, env_file, git=git)
    print(f"migrate: revision {before} -> {after}", flush=True)
    if proc.ok and after == head:
        return 0
    print(
        f"migrate: alembic upgrade failed (exit {proc.returncode}); database left at {after}",
        file=sys.stderr,
    )
    return 1


def downgrade(app_dir: Path, env_file: Path, alembic: str, revision: str, git: str = "git") -> int:
    """``alembic downgrade <revision>`` with the server's environment, in ``app_dir``.

    The values of the env file reach alembic only through the subprocess environment (the old
    ``env $(grep ... | xargs)`` hint split them on spaces and put every secret in argv).
    """
    if not _REVISION_ID.fullmatch(revision):
        print(f"migrate: '{revision}' is not a revision id (or 'base')", file=sys.stderr)
        return 2
    _, before, _ = plan(app_dir, env_file, git=git)
    print(f"migrate: database at {before}; downgrading to {revision}", flush=True)
    proc = run(
        [alembic, "downgrade", revision],
        timeout=1800,
        env=alembic_env(app_dir, env_file),
        cwd=app_dir,
    )
    out = (proc.stdout + proc.stderr).strip()
    if out:
        print(out[-4000:], flush=True)
    _, after, _ = plan(app_dir, env_file, git=git)
    print(f"migrate: revision {before} -> {after}", flush=True)
    if proc.ok:
        return 0
    print(
        f"migrate: alembic downgrade failed (exit {proc.returncode}); database left at {after}",
        file=sys.stderr,
    )
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pyxops.migrate")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "upgrade", "downgrade"):
        p = sub.add_parser(name)
        if name == "downgrade":
            p.add_argument("revision")
        p.add_argument("--app-dir", type=Path, required=True)
        p.add_argument("--env-file", type=Path, required=True)
        p.add_argument("--git", default="git")
        if name == "plan":
            p.add_argument("--ref", default="")
        else:
            p.add_argument("--alembic", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "plan":
        state, current, head = plan(args.app_dir, args.env_file, args.ref, args.git)
        print(f"state={state} current={current} head={head}")
        return 0
    if args.cmd == "downgrade":
        return downgrade(args.app_dir, args.env_file, args.alembic, args.revision, args.git)
    return upgrade(args.app_dir, args.env_file, args.alembic, args.git)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
