"""A consistent, verified copy of the live SQLite database (the pre-deploy backup).

    python -m pyxops.dbbackup --env-file /etc/pyexchangeserver/pyexchange.env \\
        --dest-dir /var/backups/pyexchangeserver --label pre-abc1234  # prints the new file's path

Uses SQLite's online backup API on a READ-ONLY connection to the live file, so a running server
(and Litestream) are undisturbed and the copy is a transactionally consistent snapshot. The copy is
created mode 0600 *before* any data is written, converted to a single self-contained file
(journal mode DELETE: no -wal/-shm siblings to forget), and checked with ``PRAGMA integrity_check``;
a copy that fails is deleted and the command fails.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from .common import Settings, db_path_from_url, read_env_file


class BackupError(RuntimeError):
    pass


def backup_database(src: Path, dest_dir: Path, label: str, now: datetime | None = None) -> Path:
    if not src.is_file():
        raise BackupError(f"database not found: {src}")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-") or "backup"
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%d")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"pyexchange-{stamp}-{safe}.db"
    n = 1
    while dest.exists():
        n += 1
        dest = dest_dir / f"pyexchange-{stamp}-{safe}-{n}.db"
    old_umask = os.umask(0o177)
    try:
        fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    finally:
        os.umask(old_umask)
    try:
        source = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
        target = sqlite3.connect(dest)
        try:
            source.backup(target)
            target.execute("PRAGMA journal_mode=DELETE")
            verdict = target.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            target.close()
            source.close()
        if verdict != "ok":
            raise BackupError(f"integrity_check of the copy says {verdict!r}")
    except BaseException:
        for leftover in (dest, Path(f"{dest}-wal"), Path(f"{dest}-shm"), Path(f"{dest}-journal")):
            leftover.unlink(missing_ok=True)
        raise
    dest.chmod(0o600)
    return dest


def main(argv: list[str] | None = None) -> int:
    settings = Settings.from_env()
    parser = argparse.ArgumentParser(prog="pyxops.dbbackup")
    parser.add_argument("--db", type=Path, help="database file (default: from --env-file)")
    parser.add_argument("--env-file", type=Path, default=settings.app_env_file)
    parser.add_argument("--dest-dir", type=Path, required=True)
    parser.add_argument("--label", default="backup")
    parser.add_argument("--print-db-path", action="store_true", help="only print the resolved path")
    args = parser.parse_args(argv)
    db = args.db
    if db is None:
        url = read_env_file(args.env_file).get("PYEXCHANGE_DATABASE_URL", "")
        db = db_path_from_url(url, settings.app_dir) if url else settings.database
    if db is None:
        print("cannot determine the database file", file=sys.stderr)
        return 1
    if args.print_db_path:
        print(db)
        return 0
    try:
        print(backup_database(db, args.dest_dir, args.label))
    except (BackupError, sqlite3.Error, OSError) as exc:
        print(f"database backup failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
