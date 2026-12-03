"""The deploy lock is named the same everywhere: the default in ``lib.sh``, the comments beside it
and in ``deploy.sh``, and the ``flock`` command docs/operations.md has an operator run by hand. A
command that names another file would not keep a running deploy from moving the checkout."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
OPS = REPO / "deployment" / "ops"


def default_lock_file() -> str:
    done = subprocess.run(
        ["bash", "-c", f'source "{OPS / "lib.sh"}" && printf %s "$PYX_LOCK_FILE"'],
        env={"PATH": os.environ["PATH"], "HOME": "/root"},
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


@pytest.mark.parametrize(
    "path",
    [OPS / "lib.sh", OPS / "deploy.sh", REPO / "docs" / "operations.md"],
    ids=lambda path: path.name,
)
def test_every_mention_of_the_lock_file_is_the_default(path: Path) -> None:
    mentions = re.findall(r"/[\w./-]*pyx-deploy\.lock", path.read_text(encoding="utf-8"))
    assert mentions, f"{path.name} no longer names the lock file"
    assert set(mentions) == {default_lock_file()}
