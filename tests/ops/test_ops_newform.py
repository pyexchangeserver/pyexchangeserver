"""The blob store's contracts with the ops tooling.

* ``pyxops.newform``: the read-only count that ``pyx-rollback`` asks before it changes anything --
  how many rows are in the blob store's new form, the rows the release before the blob store reads
  as having no message;
* the disk threshold that ``store-blobs`` and ``unshare-blobs`` wait at is the monitor's.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig

from blob_schema_support import add_attachment, add_item, add_outbound, make_db, seed_world
from pyexchangeserver.store import blobstore, session_scope
from pyxops import newform

REPO = Path(__file__).resolve().parents[2]


def database_with_new_form_rows(tmp_path: Path) -> Path:
    """The application's own schema, and rows in both forms: two items and an attachment and a
    queued send in the new form, and others in the legacy form."""
    db = make_db(tmp_path, "live.db")
    with session_scope(db.factory) as session:
        world = seed_world(session)
        one = blobstore.put(session, b"x" * 100)
        item = add_item(session, world, mime_head=b"A: b\r\n\r\n", mime_body_id=one, mime_len=108)
        add_item(session, world, mime_head=b"", mime_len=0)  # (an empty message, new form)
        add_item(session, world, mime_blob_legacy=b"A: b\r\n\r\nlegacy")
        add_item(session, world, subject="a contact: no message at all")
        add_attachment(session, item, blob_id=one)
        add_attachment(session, item, content_legacy=b"legacy file")
        add_outbound(session, state="queued", mime_head=b"", body_id=one, mime_len=100)
        add_outbound(session, state="queued", mime_blob_legacy=b"legacy")
    db.engine.dispose()
    return db.path


def test_it_counts_the_rows_in_the_new_form_and_not_the_legacy_ones(tmp_path: Path) -> None:
    path = database_with_new_form_rows(tmp_path)
    assert newform.count_new_form(path) == {"items": 2, "attachments": 1, "outbound": 1}


def test_it_counts_nothing_in_a_database_without_the_blob_store(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    cfg = AlembicConfig(str(REPO / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO / "migrations"))
    mp = pytest.MonkeyPatch()
    mp.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite:///{path}")
    try:
        command.upgrade(cfg, "b68654b2bed6")  # (the revision before the blob store)
    finally:
        mp.undo()
    assert newform.count_new_form(path) == {"items": 0, "attachments": 0, "outbound": 0}


def test_it_reads_and_writes_nothing(tmp_path: Path) -> None:
    path = database_with_new_form_rows(tmp_path)
    con = sqlite3.connect(path)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    before = path.read_bytes()
    newform.count_new_form(path)
    assert path.read_bytes() == before


def test_the_command_prints_one_line_of_fields_that_the_script_reads(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = database_with_new_form_rows(tmp_path)
    env = tmp_path / "pyexchange.env"
    env.write_text(f"PYEXCHANGE_DATABASE_URL=sqlite:///{path}\n", encoding="utf-8")
    assert newform.main(["count", "--env-file", str(env)]) == 0
    assert capsys.readouterr().out.strip() == "items=2 attachments=1 outbound=1 total=4"
    assert newform.main(["count", "--db", str(path)]) == 0


def test_the_blob_commands_wait_at_the_disk_threshold_of_the_monitors_check() -> None:
    """The commands copy a copy of the mail's bytes (the legacy ones stay for a week), and the disk
    alert fires at 85 %: they stop a slice short of it, and the number is the monitor's."""
    from pyexchangeserver.admin import blobs
    from pyxops.checks import Thresholds

    assert blobs.DISK_WAIT_PERCENT == Thresholds().disk_percent == 85.0


def test_a_database_that_is_not_there_or_not_one_is_an_error_not_a_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert newform.main(["count", "--db", str(tmp_path / "missing.db")]) == 2
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"this is not a database" * 100)
    assert newform.main(["count", "--db", str(junk)]) == 3
    captured = capsys.readouterr()
    assert captured.out == "" and "cannot count" in captured.err
