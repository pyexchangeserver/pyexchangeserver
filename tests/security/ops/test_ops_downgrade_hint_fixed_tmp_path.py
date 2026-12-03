"""The printed downgrade recipe builds a root-run checkout at a fixed /tmp path.

Attacker: a local unprivileged user (model 5); it needs root to follow the hint, which
``deployment/ops/lib.sh`` ``warn_if_db_ahead`` prints after a rollback or a failed deploy when the
database is ahead of the code.

The recipe is ``git worktree add /tmp/pyx-downgrade <rev>``, then ``pyxops.migrate downgrade ...
--app-dir /tmp/pyx-downgrade``, which runs ``alembic downgrade`` as root with the working
directory set to that checkout (``alembic.ini``: ``script_location = migrations``,
``prepend_sys_path = .``) and every ``PYEXCHANGE_*`` value in its environment. Anyone can create
``/tmp/pyx-downgrade`` first (``mkdir -m 777``): ``git worktree add`` accepts an existing empty
directory owned by someone else and fills it, the owner of the directory then replaces
``migrations/`` (or ``alembic.ini``), and root executes the replaced ``env.py``. Checked on a
throwaway repository on 2026-10-24: root's ``git worktree add`` into an empty directory owned by
``nobody`` succeeded, ``nobody`` swapped ``migrations/``, and the swapped ``env.py`` ran as uid 0.

Secure behaviour asserted here: the recipe that is printed does not name a fixed path in a
directory every local user can write to (``/tmp``, ``/var/tmp``, ``/dev/shm``, ``/run/lock``,
``/var/lock``). A path made by ``mktemp -d`` (a fresh random name, mode 0700, created by root), or
a fixed path in a root-only directory such as ``/var/lib/pyx-deploy``, is fine.

The hint is produced by sourcing ``lib.sh`` and calling ``warn_if_db_ahead`` with the migration
plan stubbed to ``state=ahead``; nothing touches a database, git or the box.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

LIB = Path(__file__).resolve().parents[3] / "deployment" / "ops" / "lib.sh"

#: Directories every local user can create entries in.
SHARED = r"(?:/tmp|/var/tmp|/dev/shm|/run/lock|/var/lock)"
FIXED_SHARED_PATH = re.compile(rf"(?<![\w$./-]){SHARED}/[\w.@%+=:,-]+")


def _printed_hint() -> str:
    """The recipe ``warn_if_db_ahead`` prints (stderr) when the database is ahead of the code."""
    script = (
        f'source "{LIB}"\n'
        'migrate_plan() { echo "state=ahead current=aaaaaaaaaaaa head=bbbbbbbbbbbb"; }\n'
        "warn_if_db_ahead 1111111111111111 2222222222222222\n"
    )
    env = {
        "PATH": os.environ["PATH"],
        # pin everything the hint prints, so a checkout that itself lives under /tmp cannot
        # make the output depend on where the tests run
        "PYX_APP_DIR": "/srv/app",
        "PYX_ALEMBIC": "/srv/app/.venv/bin/alembic",
        "PYX_ENV_FILE": "/etc/pyexchangeserver/pyexchange.env",
        "PYX_OPS_LIB": "/usr/local/lib/pyx-ops",
        "PYX_PYTHON": "/usr/local/lib/pyx-ops/venv/bin/python",
        "HOME": "/root",
    }
    proc = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stderr


def test_ops6_the_printed_hint_is_the_downgrade_recipe() -> None:
    """Harness check (passes today and after any fix): the stub reaches the 'ahead' branch, so a
    recipe is being judged, and the recipe still builds a worktree of the newer commit."""
    hint = _printed_hint()
    assert "NEWER than the code" in hint, hint
    assert "pyxops.migrate downgrade bbbbbbbbbbbb" in hint, hint
    assert "worktree add" in hint and "--app-dir" in hint, hint


def test_ops6_the_downgrade_hint_names_no_fixed_path_in_a_world_writable_directory() -> None:
    """Every line of the printed recipe: no literal path in /tmp, /var/tmp, /dev/shm, /run/lock or
    /var/lock, except on a ``mktemp`` line (which makes a fresh private directory)."""
    offenders = [
        line.strip()
        for line in _printed_hint().splitlines()
        if "mktemp" not in line and FIXED_SHARED_PATH.search(line)
    ]
    assert not offenders, (
        "the hint tells root to build a checkout at a fixed path any local user can create first "
        "(git worktree add accepts the existing directory, its owner swaps migrations/ or "
        "alembic.ini, and `pyxops.migrate downgrade --app-dir <it>` runs that code as root):\n  "
        + "\n  ".join(offenders)
    )
