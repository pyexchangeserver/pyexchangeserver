"""The monitor's check of the blob store's garbage.

A blob whose last reference goes is deleted by the server's reclaim within a pass of its relay loop;
the monitor (``pyxops.checks.check_blob_garbage``, read only, from the database and not from the
server's word) alerts on two things:

* garbage that has waited longer than an hour: the reclaimer has stopped, or fails. How long is
  known because the database stamps a blob when its count reaches zero (``blob.garbage_since``),
  whether or not a reclaimer runs;
* a blob counted at zero that a row refers to (a wrong count): the reclaim skips it and never
  deletes it, the monitor alerts at once, and ``repair-blobs`` is what to do.

The monitor is installed apart from the application and imports none of it, so what it calls
garbage is pinned here to what the application calls garbage.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig

from blob_schema_support import add_attachment, add_item, add_outbound, seed_world
from pyexchangeserver.store import (
    blobstore,
    create_db_engine,
    create_session_factory,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.blobtriggers import REFERENCES
from pyxops import alerts, checks
from pyxops.checks import Deps, Thresholds
from pyxops.common import Settings, app_db_path

NOW = datetime(2026, 10, 16, 12, 0, tzinfo=UTC).timestamp()
MINUTE = 60.0
KEY = "blobs.garbage"
REPO = Path(__file__).resolve().parents[2]


def deps_for(box: Settings, **kw: object) -> Deps:
    deps = Deps(settings=box, now=lambda: NOW)
    for name, value in kw.items():
        setattr(deps, name, value)
    return deps


def live_db(box: Settings) -> Path:
    """The box's database file, made with the application's own schema (as the server makes it)."""
    path = app_db_path(box)
    assert path is not None
    engine = create_db_engine(f"sqlite:///{path}")
    init_schema(engine)
    engine.dispose()
    return path


def garbage_aged(path: Path, minutes: float, size: int = 1000, *, number: int = 1) -> list[int]:
    """``number`` blobs of ``size`` bytes that nothing refers to and that have been so for
    ``minutes`` (the stamp the database made when they reached zero is moved back)."""
    engine = create_db_engine(f"sqlite:///{path}")
    factory = create_session_factory(engine)
    ids: list[int] = []
    with session_scope(factory) as session:
        for n in range(number):
            ids.append(blobstore.put(session, (b"g%d-" % n) * (size // 3)))
    with sqlite3.connect(path, isolation_level=None) as connection:
        for blob_id in ids:
            connection.execute(
                "UPDATE blob SET garbage_since = ? WHERE id = ?", (int(NOW - minutes * 60), blob_id)
            )
    engine.dispose()
    return ids


def referred_blob_counted_zero(path: Path, *, table: str = "item") -> int:
    """A blob a row of ``table`` refers to and whose count says nothing does: its id."""
    engine = create_db_engine(f"sqlite:///{path}")
    factory = create_session_factory(engine)
    body = b"referred to by " + table.encode() * 10
    with session_scope(factory) as session:
        world = seed_world(session, f"{table}@example.com")
        blob_id = blobstore.put(session, body)
        # (the rows are in the form the application writes: a message that is the blob has an empty
        # head, the blob as its body and the blob's length; the count is what is made wrong, below)
        if table == "item":
            add_item(session, world, mime_head=b"", mime_body_id=blob_id, mime_len=len(body))
        elif table == "attachment":
            item = add_item(session, world, mime_head=b"", mime_len=0)
            add_attachment(session, item, blob_id=blob_id)
        else:
            add_outbound(
                session, state="queued", mime_head=b"", body_id=blob_id, mime_len=len(body)
            )
    with sqlite3.connect(path, isolation_level=None) as connection:
        connection.execute("UPDATE blob SET refs = 0 WHERE id = ?", (blob_id,))
    engine.dispose()
    return blob_id


# --------------------------------------------------------------------------- #
# Garbage that waits
# --------------------------------------------------------------------------- #


def test_no_garbage_is_no_alert(box: Settings) -> None:
    live_db(box)
    result = checks.check_blob_garbage(deps_for(box))
    assert result.ok and result.detail == "no garbage" and result.key == KEY


def test_garbage_younger_than_an_hour_is_no_alert(box: Settings) -> None:
    garbage_aged(live_db(box), 59, number=3)
    result = checks.check_blob_garbage(deps_for(box))
    assert result.ok, result
    assert "3 blobs" in result.detail


def test_garbage_older_than_an_hour_is_an_alert_at_the_first_run(box: Settings) -> None:
    path = live_db(box)
    garbage_aged(path, 61, 3 * 2**20)
    garbage_aged(path, 5, 1000)  # (a young one beside the old one: the oldest is judged)
    result = checks.check_blob_garbage(deps_for(box))
    assert not result.ok and result.confirm == 1 and result.key == KEY
    assert "2 blobs" in result.detail and "3.0 MiB" in result.detail
    assert "waited 61 min" in result.detail
    assert "reclaim" in result.detail


def test_an_hour_is_the_threshold_and_it_is_the_threshold_of_the_oldest_blob(box: Settings) -> None:
    path = live_db(box)
    garbage_aged(path, 60)
    assert checks.check_blob_garbage(deps_for(box)).ok, "waiting exactly an hour is not longer"
    garbage_aged(path, 60.5, number=1)
    assert not checks.check_blob_garbage(deps_for(box)).ok
    long_wait = Thresholds(garbage_wait_min=240.0)
    assert checks.check_blob_garbage(deps_for(box, thresholds=long_wait)).ok


def test_the_threshold_is_an_hour() -> None:
    assert Thresholds().garbage_wait_min == 60.0


def test_the_alert_goes_out_at_the_first_run_and_recovers_when_the_garbage_goes(
    box: Settings,
) -> None:
    path = live_db(box)
    garbage_aged(path, 90)
    states: dict[str, alerts.CheckState] = {}
    result = checks.check_blob_garbage(deps_for(box))
    events = alerts.step(states, [result], NOW)
    assert [(e.kind, e.key) for e in events] == [("alert", KEY)], "no second run is waited for"
    with sqlite3.connect(path, isolation_level=None) as connection:
        connection.execute("DELETE FROM blob_data")
        connection.execute("DELETE FROM blob")
    events = alerts.step(states, [checks.check_blob_garbage(deps_for(box))], NOW + 300)
    assert [(e.kind, e.key) for e in events] == [("recovered", KEY)]


# --------------------------------------------------------------------------- #
# A blob that is counted wrong
# --------------------------------------------------------------------------- #


@pytest.mark.no_blob_audit(
    reason="counts a blob that a row refers to at zero, to see the monitor alert on it"
)
@pytest.mark.parametrize("table", ["item", "attachment", "outbound_message"])
def test_a_blob_counted_at_zero_that_a_row_refers_to_is_an_alert_at_once(
    box: Settings, table: str
) -> None:
    path = live_db(box)
    referred_blob_counted_zero(path, table=table)
    result = checks.check_blob_garbage(deps_for(box))
    assert not result.ok and result.confirm == 1
    assert "1 blob count no reference" in result.detail and "repair-blobs" in result.detail


@pytest.mark.no_blob_audit(
    reason="counts a blob that a row refers to at zero, to see the monitor alert on it once"
)
def test_a_skipped_blob_is_not_also_garbage_that_waited(box: Settings) -> None:
    """It is a different thing, with a different remedy: one alert, for the count."""
    path = live_db(box)
    blob_id = referred_blob_counted_zero(path)
    with sqlite3.connect(path, isolation_level=None) as connection:
        connection.execute(
            "UPDATE blob SET garbage_since = ? WHERE id = ?", (int(NOW - 600 * 60), blob_id)
        )
    result = checks.check_blob_garbage(deps_for(box))
    assert not result.ok and "waited" not in result.detail
    assert result.detail.count("repair-blobs") == 1


@pytest.mark.no_blob_audit(
    reason="counts a blob that a row refers to at zero, to see the monitor tell it with the garbage"
)
def test_both_problems_are_told_in_one_alert(box: Settings) -> None:
    path = live_db(box)
    referred_blob_counted_zero(path)
    garbage_aged(path, 120)
    result = checks.check_blob_garbage(deps_for(box))
    assert not result.ok
    assert "repair-blobs" in result.detail and "waited 120 min" in result.detail


@pytest.mark.no_blob_audit(
    reason="counts a blob that a row refers to at zero, to read what the monitor's alert names"
)
def test_the_alert_names_counts_and_sizes_and_nothing_of_a_message(box: Settings) -> None:
    path = live_db(box)
    garbage_aged(path, 120, 5000, number=2)
    referred_blob_counted_zero(path)
    detail = checks.check_blob_garbage(deps_for(box)).detail
    assert "g0-" not in detail and "referred to" not in detail
    assert all(ch.isdigit() or ch.isalpha() or ch in " .,;()/-|:_'" for ch in detail), detail


# --------------------------------------------------------------------------- #
# What the monitor can meet
# --------------------------------------------------------------------------- #


def test_a_database_without_the_blob_store_has_no_garbage(
    box: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = app_db_path(box)
    assert path is not None
    cfg = AlembicConfig(str(REPO / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO / "migrations"))
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite:///{path}")
    command.upgrade(cfg, "b68654b2bed6")  # (the revision before the blob store)
    result = checks.check_blob_garbage(deps_for(box))
    assert result.ok and "no blob store yet" in result.detail


def test_a_blob_table_without_garbage_since_is_unreadable_not_judged_by_halves(
    box: Settings,
) -> None:
    """Migration M1 makes the column with the table, and M1 had not run on a live database when
    the column was added to it: no database that exists has a ``blob`` table without it (the
    recorded legacy world was the one file that had, and was refreshed). If one turns up the check
    does not judge the half it can: it says that it cannot read the blob store, as an alert."""
    path = live_db(box)
    with sqlite3.connect(path, isolation_level=None) as connection:
        connection.execute("DROP TRIGGER blob_garbage_since")
        connection.execute("ALTER TABLE blob DROP COLUMN garbage_since")
    result = checks.check_blob_garbage(deps_for(box))
    assert not result.ok and result.confirm == 2, result
    assert "cannot read the blob store" in result.detail


def test_the_check_reads_and_writes_nothing_and_survives_a_missing_database(box: Settings) -> None:
    path = live_db(box)
    garbage_aged(path, 120)
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = path.stat().st_mtime_ns, path.read_bytes()
    checks.check_blob_garbage(deps_for(box))
    assert (path.stat().st_mtime_ns, path.read_bytes()) == before
    path.unlink()
    for sidecar in (Path(f"{path}-wal"), Path(f"{path}-shm")):
        sidecar.unlink(missing_ok=True)
    result = checks.check_blob_garbage(deps_for(box))
    assert not result.ok and "cannot find the database" in result.detail


def test_the_check_is_in_the_registry_and_runs_with_the_others(box: Settings) -> None:
    keys = [key for key, _ in checks.all_checks(deps_for(box))]
    assert KEY in keys and keys.index(KEY) == keys.index("queue.outbound") + 1


# --------------------------------------------------------------------------- #
# The monitor and the application mean the same by garbage
# --------------------------------------------------------------------------- #


def test_the_references_are_the_applications(box: Settings) -> None:
    assert tuple((table, column) for table, column, _ in REFERENCES) == checks.BLOB_REFERENCES


@pytest.mark.no_blob_audit(
    reason="counts three blobs that rows refer to at zero, to compare the monitor's look with the "
    "server's"
)
def test_the_monitors_garbage_is_what_the_server_would_delete_and_what_it_would_skip(
    box: Settings,
) -> None:
    """The monitor's SQL against ``blobstore.garbage_state``, over a database with garbage that is
    free, garbage each table refers to, and blobs that are referred to and counted right."""
    path = live_db(box)
    garbage_aged(path, 10, 4000, number=3)
    for table in ("item", "attachment", "outbound_message"):
        referred_blob_counted_zero(path, table=table)
    engine = create_db_engine(f"sqlite:///{path}")
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        world = seed_world(session, "second@example.com")
        kept = blobstore.put(session, b"kept" * 100)
        add_item(session, world, mime_head=b"", mime_body_id=kept, mime_len=400)
        state = blobstore.garbage_state(session)
    engine.dispose()
    with sqlite3.connect(path) as connection:
        waiting, size, oldest = connection.execute(checks._GARBAGE_WAITING).fetchone()
        skipped = connection.execute(checks._GARBAGE_SKIPPED).fetchone()[0]
    assert (waiting, size, skipped) == (state.blobs, state.bytes, state.skipped)
    assert (state.blobs, state.skipped) == (3, 3)
    assert oldest == int(NOW - 10 * 60)
