"""The database-restore commands ``lib.sh`` prints after a failed deploy or rollback keep the live
file's owner and run the admin CLI the way the server runs it (its env file, its account)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

LIB = Path(__file__).resolve().parents[2] / "deployment" / "ops" / "lib.sh"


def test_the_printed_restore_keeps_the_owner_and_runs_reset_sync_as_the_server(
    tmp_path: Path,
) -> None:
    db = tmp_path / "pyexchange.db"
    db.write_bytes(b"live")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "PYX_OPS_LIB": str(LIB.parent),
        "PYX_ENV_FILE": "/etc/pyexchangeserver/pyexchange.env",
        "PYX_APP_DIR": "/opt/pyexchangeserver",
    }
    script = (
        f'source "{LIB}"\n'
        f'pyx() {{ echo "{db}"; }}\n'
        "print_db_restore_hint /var/backups/pre-deploy.db\n"
    )
    done = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, check=True
    )
    out = done.stdout
    # cp -p would copy the backup's root:root 0600 over the file the server's account must open
    assert "cp -p" not in out
    assert 'cp "/var/backups/pre-deploy.db"' in out
    # the CLI reads no env file by itself: without it, it opens an empty database in the checkout
    assert "pyexchange.env" in out and "reset-sync --all" in out
    assert "runuser -u" in out
