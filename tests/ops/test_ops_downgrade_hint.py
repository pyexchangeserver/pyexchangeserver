"""The downgrade recipe ``lib.sh`` prints when the database is ahead of the code
(``warn_if_db_ahead``) works as printed, in a directory made for it."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

LIB = Path(__file__).resolve().parents[2] / "deployment" / "ops" / "lib.sh"


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def test_the_printed_downgrade_recipe_runs_as_printed_in_a_private_directory(
    tmp_path: Path,
) -> None:
    app, state, seen = tmp_path / "app", tmp_path / "state", tmp_path / "seen"
    app.mkdir()
    state.mkdir()
    state.chmod(0o700)
    git(app, "init", "-q", "-b", "main")
    git(app, "config", "user.email", "t@example.test")
    git(app, "config", "user.name", "Test")
    (app / "old.txt").write_text("older code\n", encoding="utf-8")
    git(app, "add", ".")
    git(app, "commit", "-q", "-m", "older")
    older = git(app, "rev-parse", "HEAD")
    (app / "new.txt").write_text("newer code, with the newer migrations\n", encoding="utf-8")
    git(app, "add", ".")
    git(app, "commit", "-q", "-m", "newer")
    newer = git(app, "rev-parse", "HEAD")
    # stands in for the ops venv's python: what does it find at --app-dir?
    python = tmp_path / "python"
    python.write_text(
        "#!/bin/bash\n"
        'while [ $# -gt 0 ]; do [ "$1" = --app-dir ] && dir="$2"; shift; done\n'
        '{ echo "$dir"; stat -c %a "$dir"; ls "$dir"; } > "$SEEN"\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "PYX_APP_DIR": str(app),
        "PYX_DEPLOY_STATE_DIR": str(state),
        "PYX_PYTHON": str(python),
        "PYX_OPS_LIB": str(LIB.parent),
        "SEEN": str(seen),
    }
    script = (
        f'source "{LIB}"\n'
        'migrate_plan() { echo "state=ahead current=aaaaaaaaaaaa head=bbbbbbbbbbbb"; }\n'
        f"warn_if_db_ahead {older} {newer}\n"
    )
    hint = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, check=True
    ).stderr
    recipe = [ln[2:] for ln in hint.splitlines() if ln.startswith("  ") and ln[2:3] != "#"]
    assert len(recipe) == 4, hint

    done = subprocess.run(
        ["bash", "-e", "-c", "\n".join(recipe)], env=env, capture_output=True, text=True
    )

    assert done.returncode == 0, done.stdout + done.stderr
    where, mode, *files = seen.read_text(encoding="utf-8").split()
    assert Path(where).parent == state  # a directory of its own under the root-only state directory
    assert mode == "700"
    assert "new.txt" in files  # the newer commit was checked out there
    assert list(state.iterdir()) == []  # `worktree remove --force` took the directory with it
    assert len(git(app, "worktree", "list").splitlines()) == 1
