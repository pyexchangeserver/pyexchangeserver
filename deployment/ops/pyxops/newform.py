"""Does the database hold rows in the blob store's new form?

    python -m pyxops.newform count --env-file /etc/pyexchangeserver/pyexchange.env
    #   items=3 attachments=2 outbound=0 total=5

A message is stored in the new form when its body (and an attachment's content) is a row of the
blob store and the old column is empty or no longer read: the release after the blob store's
migration writes only that form. The release before it reads such a row as having no message, and
its CopyItem would copy none, so a rollback of the code across such rows needs
``pyexchange-admin unshare-blobs`` first (``docs/operations.md``, "Rolling back across the blob
store"). ``pyx-rollback`` asks
this tool how many there are, before it changes anything, and says so when there are.

Read only: the file is opened ``mode=ro``, nothing is written, nothing of a message is read -- only
a count of rows whose header-block / reference column is not NULL. A table or a column that the
database does not have yet (a database that has not been migrated) holds none, and counts 0. A
database that cannot be opened is an error the caller turns into "unknown": a rollback is the
emergency exit, and a helper that cannot count must not stand in its way.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from .common import Settings, db_path_from_url, read_env_file

#: ``(label, table, the column that is not NULL in the new form)``.
NEW_FORM = (
    ("items", "item", "mime_head"),
    ("attachments", "attachment", "blob_id"),
    ("outbound", "outbound_message", "mime_head"),
)


def count_new_form(db: Path) -> dict[str, int]:
    """How many rows of each table are in the new form (0 for a table or column not there yet)."""
    counts: dict[str, int] = {}
    with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)) as con:
        for label, table, column in NEW_FORM:
            columns = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
            counts[label] = (
                int(
                    con.execute(
                        f"SELECT count(*) FROM {table} WHERE {column} IS NOT NULL"
                    ).fetchone()[0]
                )
                if column in columns
                else 0
            )
    return counts


def main(argv: list[str] | None = None) -> int:
    settings = Settings.from_env()
    parser = argparse.ArgumentParser(prog="pyxops.newform")
    parser.add_argument("command", choices=["count"])
    parser.add_argument("--db", type=Path, help="database file (default: from --env-file)")
    parser.add_argument("--env-file", type=Path, default=settings.app_env_file)
    args = parser.parse_args(argv)
    db = args.db
    if db is None:
        url = read_env_file(args.env_file).get("PYEXCHANGE_DATABASE_URL", "")
        db = db_path_from_url(url, settings.app_dir) if url else settings.database
    if db is None or not db.is_file():
        print("no database file to count in", file=sys.stderr)
        return 2
    try:
        counts = count_new_form(db)
    except sqlite3.Error as exc:
        print(f"cannot count ({type(exc).__name__})", file=sys.stderr)
        return 3
    print(" ".join(f"{label}={n}" for label, n in counts.items()), f"total={sum(counts.values())}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
