"""The restore tools write full mail copies and the secrets bundle world-readable.

Attacker: a local unprivileged process on the box (model 5) that watches the documented restore
paths while root runs a restore or a disaster-recovery fetch. A home directory of mode 0711 lets
anyone open a file in it whose name they know, and ``docs/operations.md`` names them:
``restore-test.db`` and ``restored.db`` (a point-in-time copy of the whole mail database) and
``config-bundle.tar.gz`` (the env files, both DKIM private keys, ``s3.env``, ``ntfy.env``), in the
directory the restore runs in.

Two writers leave those files group/other readable, because neither sets a mode of its own and
root's shell umask is 0022 (``bash -lc umask`` on the box):

* ``deployment/ops/pyx-litestream`` ``exec``s the Litestream binary, which creates the ``-o`` file
  with the process umask whatever the source file's mode was (checked 2026-10-24 with the box's
  Litestream 0.5.17 on a scratch database and a local file replica: a 0600 source restored as 0644
  under umask 022 and as 0600 under 077);
* ``pyxops.s3.Bucket.get_file`` opens its destination with ``dest.open("wb")`` (0666 minus the
  umask) and ``pyxops.fetch.fetch_bundle`` chmods it 0600 only after the whole download, so the
  bundle is 0644 for as long as the download takes, and a handle opened in that window survives
  the chmod.

Secure behaviour asserted here: no file these tools create is ever group/other accessible, not
even while it is being written, whatever umask the operator's shell has.

* the files ``Bucket.get_file`` and ``fetch_bundle`` create, looked at on every chunk of the
  download (every entry in the destination directory, so a temp-file-then-rename fix is judged
  the same way) and when finished;
* the file ``pyx-litestream restore -o <file>`` leaves behind, run under umask 022 with a stand-in
  ``litestream`` that creates the output the way the real one does (honouring the umask).

Nothing here touches the box: a fake S3 client, throwaway directories, no network.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

OPS_DIR = Path(__file__).resolve().parents[3] / "deployment" / "ops"
if str(OPS_DIR) not in sys.path:
    sys.path.insert(0, str(OPS_DIR))

from pyxops import fetch  # noqa: E402
from pyxops.common import Settings  # noqa: E402
from pyxops.s3 import Bucket  # noqa: E402

#: ``bash -lc umask`` on the box, and ``UMask=`` of every unit there.
OPERATOR_UMASK = 0o022
KEY = "pyexchange/config/2026-10-23.tar.gz"
PAYLOAD = b"SECRET-BUNDLE-BYTES-" * 8


class _Body:
    """An S3 response body whose chunks are handed out one at a time; before each one the test
    looks at every file that exists in the destination directory."""

    def __init__(self, data: bytes, watch: Path, seen: list[tuple[str, int]]) -> None:
        self._data = data
        self._watch = watch
        self._seen = seen

    def iter_chunks(self, _size: int):  # noqa: ANN201
        for start in range(0, len(self._data), 16):
            for entry in self._watch.iterdir():
                self._seen.append((entry.name, stat.S_IMODE(entry.stat().st_mode)))
            yield self._data[start : start + 16]


def _bucket(watch: Path, seen: list[tuple[str, int]]) -> Bucket:
    client: Any = SimpleNamespace(
        list_objects_v2=lambda **_kw: {
            "Contents": [{"Key": KEY, "Size": len(PAYLOAD), "LastModified": datetime.now(UTC)}],
            "IsTruncated": False,
        },
        get_object=lambda **_kw: {"Body": _Body(PAYLOAD, watch, seen)},
    )
    return Bucket(client, "bucket", b"k" * 32)


def _loose(seen: list[tuple[str, int]]) -> dict[str, str]:
    return {name: oct(mode) for name, mode in seen if mode & 0o077}


def test_ops5_bucket_get_file_never_leaves_a_group_or_other_readable_file(tmp_path: Path) -> None:
    """``Bucket.get_file`` (the writer the restore drill and ``fetch`` share): the destination is
    owner-only from the moment it exists, and when the download is done."""
    watch = tmp_path / "restore"
    watch.mkdir()
    seen: list[tuple[str, int]] = []
    dest = watch / "restored.bin"
    previous = os.umask(OPERATOR_UMASK)
    try:
        _bucket(watch, seen).get_file(KEY, dest)
    finally:
        os.umask(previous)
    seen.append((dest.name, stat.S_IMODE(dest.stat().st_mode)))
    assert dest.read_bytes() == PAYLOAD
    assert len(seen) > 1, "the fake download never observed the destination"
    assert not _loose(seen), (
        f"files written by Bucket.get_file under umask {OPERATOR_UMASK:04o} were group/other "
        f"readable while or after downloading: {_loose(seen)} (a local process that opens the "
        f"documented path in that window keeps its handle after any later chmod)"
    )


def test_ops5_fetched_config_bundle_is_never_group_or_other_readable_while_downloading(
    tmp_path: Path,
) -> None:
    """``pyxops.fetch.fetch_bundle`` to its documented default name: the plaintext secrets bundle is
    owner-only for the whole download, not only after the final chmod."""
    watch = tmp_path / "root"
    watch.mkdir()
    seen: list[tuple[str, int]] = []
    out = watch / "config-bundle.tar.gz"  # stands in for the documented config-bundle.tar.gz
    previous = os.umask(OPERATOR_UMASK)
    try:
        fetch.fetch_bundle(Settings(), _bucket(watch, seen), out)
    finally:
        os.umask(previous)
    seen.append((out.name, stat.S_IMODE(out.stat().st_mode)))
    assert len(seen) > 1, "the fake download never observed the destination"
    assert not _loose(seen), (
        f"the config bundle (env files, DKIM keys, S3 credentials) was group/other readable while "
        f"it downloaded: {_loose(seen)}"
    )
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_ops5_pyx_litestream_restore_output_is_owner_only_under_the_operators_umask(
    tmp_path: Path,
) -> None:
    """``pyx-litestream restore -o <file> <db>`` from a root shell with umask 022: the restored
    copy of the whole mail database is owner-only (the wrapper sets its own umask)."""
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "s3.env").write_text(
        "LITESTREAM_ACCESS_KEY_ID=fake\nLITESTREAM_SECRET_ACCESS_KEY=fake\n", encoding="utf-8"
    )
    standin = tmp_path / "litestream"
    standin.write_text(
        "#!/bin/sh\n"
        "# like the real binary, create the -o file with the process umask\n"
        'while [ $# -gt 0 ]; do [ "$1" = "-o" ] && out="$2"; shift; done\n'
        ': > "$out" || exit 1\n',
        encoding="utf-8",
    )
    standin.chmod(0o755)
    restored = tmp_path / "restored.db"  # stands in for the documented restored.db
    env = {
        "PATH": os.environ["PATH"],
        "PYX_OPS_BACKUP_DIR": str(backup),
        "PYX_LITESTREAM_BIN": str(standin),
    }
    wrapper = OPS_DIR / "pyx-litestream"
    proc = subprocess.run(
        ["bash", "-c", f'umask {OPERATOR_UMASK:04o}; exec "{wrapper}" restore -o "{restored}" /db'],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    mode = stat.S_IMODE(restored.stat().st_mode)
    assert mode & 0o077 == 0, (
        f"pyx-litestream restore left the restored database {oct(mode)} under umask "
        f"{OPERATOR_UMASK:04o}: a full copy of every mailbox that any local process can read at "
        f"the documented path restored.db"
    )
