"""The deploy lock lives in world-writable /run/lock: a local user can block deploys.

Attacker: a local unprivileged user (model 5), after a reboot and before the first deploy (the
box has been up since 2026-05-13, so today the lock file exists and belongs to root).

``deployment/ops/lib.sh`` takes the lock with ``exec {fd}<>"$PYX_LOCK_FILE"``, default
``/run/lock/pyx-deploy.lock``. ``/run/lock`` is a tmpfs directory, mode 1777, emptied at boot. With
``fs.protected_regular=2`` (the box's setting; Ubuntu's default) the kernel refuses an
``O_CREAT`` open of a file that someone else created first in a sticky world-writable directory,
and that applies to root too: once any user has run ``touch /run/lock/pyx-deploy.lock``,
``pyx-deploy`` and ``pyx-rollback`` stop with "cannot open the lock file" until root deletes the
file. An emergency rollback is blocked the same way.

Secure behaviour asserted here: the lock file's default location is in a directory that only root
can write to (``/run``, ``/var/lib/pyx-deploy``, ...), never in ``/tmp``, ``/var/tmp``,
``/dev/shm`` or ``/run/lock``. The docs' manual ``flock`` command and the comments that name the
path move with it (``docs/operations.md``, ``lib.sh``, ``deploy.sh``).

The first test shows the kernel behaviour the finding rests on (it passes today and after the fix);
the second reads the default out of ``lib.sh`` itself.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[3] / "deployment" / "ops" / "lib.sh"
#: Directories every local user can create files in.
SHARED = ("/tmp", "/var/tmp", "/dev/shm", "/run/lock", "/var/lock")


def _protected_regular() -> int:
    try:
        return int(Path("/proc/sys/fs/protected_regular").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0


def _default_lock_file() -> str:
    """``PYX_LOCK_FILE`` as ``lib.sh`` sets it when nothing overrides it."""
    env = {"PATH": os.environ["PATH"], "HOME": "/root"}
    proc = subprocess.run(
        ["bash", "-c", f'source "{LIB}" && printf %s "$PYX_LOCK_FILE"'],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("/"), proc.stdout
    return proc.stdout


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root to play both users")
@pytest.mark.skipif(_protected_regular() == 0, reason="fs.protected_regular is off on this kernel")
def test_ops9_premise_root_cannot_open_a_file_another_user_created_first_in_a_sticky_dir(
    tmp_path: Path,
) -> None:
    """The mechanism (passes today and after the fix): in a 1777 directory, a file owned by
    another user cannot be re-opened with O_CREAT, not even by root."""
    shared = tmp_path / "lock"
    shared.mkdir()
    shared.chmod(0o1777)
    lock = shared / "pyx-deploy.lock"
    lock.touch()
    os.chown(lock, 65534, 65534)  # "created first by another user"
    with pytest.raises(PermissionError):
        os.close(os.open(lock, os.O_RDWR | os.O_CREAT, 0o600))


def test_ops9_the_default_deploy_lock_is_not_in_a_directory_every_user_can_write() -> None:
    path = Path(_default_lock_file())
    shared = [d for d in SHARED if str(path) == d or str(path).startswith(d + "/")]
    assert not shared, (
        f"the deploy lock defaults to {path}, inside {shared[0]}: any local user who creates it "
        f"first (after a reboot) makes every pyx-deploy / pyx-rollback die with 'cannot open the "
        f"lock file' (fs.protected_regular={_protected_regular()})"
    )
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent  # e.g. /var/lib/pyx-deploy does not exist on a development machine
    mode = parent.stat().st_mode
    assert not mode & 0o002, f"{parent} (holding the lock {path}) is writable by every user"
