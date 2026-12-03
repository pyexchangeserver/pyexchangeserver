"""A large row is never converted in one transaction.

``store-blobs`` converts a message (or a file) over its slice size in two short transactions: a
``stage``, which stores the body's blob at no references, and a ``link``, which points the row at
it. That split is what bounds the write lock. When either found that the world had moved since the
row was read (the row was written, or a reclaim deleted the staged blob in the gap between the
two), the row used to be converted *whole, in one transaction*: at 45 MiB 0.77 to 0.79 s of CPU in
one hold against 0.26 s for a stage and 0.39 s for a link. Now the row is read again, staged and
linked again, each its own short transaction as before, up to ``LARGE_ATTEMPTS`` times in a visit;
then it is postponed to the next sweep, and after ``MAX_SWEEPS`` it is reported as left in the
legacy form. What is held here:

* **The real reclaim between a stage and its link** (``blobstore.reclaim`` and the
  ``Reclaimer.pass_now``): the row is staged again and linked. Its slices are stage, stage, link,
  none of them converts a row over the slice size whole, the joined view is the legacy bytes, the
  counts are right, ``audit(deep=True)`` is clean and no garbage is left after a reclaim. A blob
  staged by an attempt that is not linked stays at no references, for the reclaim; a stage that
  finds its blob already stored uses it.
* **A stale reading** (the bytes change, at the same length, between the plan and the stage) is
  read again, staged and linked, and the row holds the new bytes.
* **A row that is spoiled at every attempt** is postponed and then reported as left in the legacy
  form; no transaction wrote it whole, and the attempts are bounded.
* **A stage that stores a wrong body again from a reading that did not change** is not a stale
  reading: it is named (``MISMATCH``) after the second, not tried a dozen times.
* **A run killed** (SIGKILL) between a second stage and its link leaves garbage and nothing else,
  and the next run converts the row from the blob it finds.
* **Every other way a row over the slice size could be written in one transaction** in the
  backfill: a row that grows over the slice between the plan and its slice; one that shrinks; one
  that is gone, rewritten or converted between the list of candidates and its reading, or between
  two attempts.
* **One heavy test at 45 MiB**, under the shared lock: the longest hold with a reclaim in the gap
  is no longer than the longest hold of a stage or a link without one.

Which of them fail on 84c76ee (the code before this item) is in the report of the item.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from backfill_support import (
    assert_counts_right,
    blob_rows,
    checkpoint,
    columns_view,
    connect,
    form_view,
    joined_view,
    legacy_view,
)
from pyexchangeserver.admin import blobs
from pyexchangeserver.store import (
    blobstore,
    create_db_engine,
    create_session_factory,
    session_scope,
)
from pyexchangeserver.store.garbage import Reclaimer
from store.test_admin import Seeded, audit_ok, message_of, pattern, rewrite_legacy, seed

KIB = 1024
MIB = 1024 * KIB
_TESTS = Path(__file__).resolve().parents[1] / "support"

#: The slice of these tests: a row over it is a slice of its own, stored and linked in two
#: transactions.
SLICE = 100 * KIB
LIMITS = blobs.Limits(slice_bytes=SLICE, pause=0)

BIG = message_of(pattern(400 * KIB, 21))
#: Other bytes of the length of ``BIG``.
SECOND = message_of(pattern(400 * KIB, 22))
BIG_FILE = pattern(300 * KIB, 23)
BIG_SEND = message_of(pattern(350 * KIB, 24))
SMALL = message_of(b"a small message")
assert len(BIG) == len(SECOND) and len(BIG) > SLICE

#: What each table's large row holds.
BYTES = {"item": BIG, "attachment": BIG_FILE, "outbound_message": BIG_SEND}

#: A run that goes on past this many attempts is not bounded: the tests stop it themselves rather
#: than hang.
CEILING = 100


@pytest.fixture(autouse=True)
def _a_roomy_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """The commands wait while the disk is above 85 %: whatever the box this runs on holds, they
    see a disk that is 10 % full."""

    gib = 1 << 30

    def usage(path: Any) -> shutil._ntuple_diskusage:
        # (shutil's own shape and real sizes: the delivery's guard of the free space reads it too)
        return shutil._ntuple_diskusage(100 * gib, 10 * gib, 90 * gib)

    monkeypatch.setattr(shutil, "disk_usage", usage)


# --------------------------------------------------------------------------- #
# The world, and a backfill that notes what it did
# --------------------------------------------------------------------------- #


def a_world(tmp_path: Path) -> Seeded:
    """The legacy form with a message, a file and a queued send over the slice, and a small one of
    each beside them."""
    return seed(
        tmp_path,
        messages={"big": BIG, "after": SMALL},
        files={"big file": BIG_FILE, "small file": b"x"},
        queue={"big send": (BIG_SEND, "queued")},
    )


def a_world_of_one(tmp_path: Path) -> Seeded:
    """A message over the slice, and a small one after it."""
    return seed(tmp_path, messages={"big": BIG, "after": SMALL}, files={}, queue={})


Large = tuple[str, int, int]


def large_rows(made: Seeded) -> dict[str, Large]:
    """``label -> (table, row id, length)`` of the rows of ``a_world`` over the slice."""
    return {
        "a message": ("item", made.items["big"], len(BIG)),
        "a file": ("attachment", made.files["big file"], len(BIG_FILE)),
        "a queued send": ("outbound_message", made.outbound["big send"], len(BIG_SEND)),
    }


@dataclass
class Ran:
    """A backfill, and what it did to the large rows."""

    report: Any = None
    #: ``(what, table, row id, outcome)`` of every stage and every link, in the order they ran.
    calls: list[tuple[str, str, int, str]] = field(default_factory=list)
    #: ``(table, row id, length)`` of every row over the slice size that ``run_slice`` was given:
    #: ``run_slice`` is one write transaction over the rows it is given, so a row here was converted
    #: whole.
    whole: list[tuple[str, int, int]] = field(default_factory=list)

    def of(self, table: str, row_id: int) -> list[tuple[str, str]]:
        """``(stage | link, outcome)`` of one row, in order."""
        return [(w, o) for w, t, i, o in self.calls if (t, i) == (table, row_id)]

    def stages(self, table: str, row_id: int) -> int:
        return sum(1 for w, _o in self.of(table, row_id) if w == "stage")


def run_backfill(
    made: Seeded,
    monkeypatch: pytest.MonkeyPatch,
    *,
    between: Callable[[str, int], None] | None = None,
    spoil_link: Callable[[str, int], bool] | None = None,
    hooks: blobs.Hooks | None = None,
    limits: blobs.Limits = LIMITS,
) -> Ran:
    """The backfill with slices of ``SLICE``, noting every stage, every link and every row given to
    ``run_slice``. ``between(table, id)`` runs after the stage of a large row and before its link,
    as another writer would; ``spoil_link(table, id)`` true makes that link answer ``retry``
    without touching the row (as a compare that failed does)."""
    ran = Ran()
    real_stage, real_link, real_slice = blobs._stage, blobs._link_large, blobs.run_slice

    def stage(engines: Any, step: Any, row: Any, *rest: Any) -> Any:
        outcome, staged = real_stage(engines, step, row, *rest)
        ran.calls.append(("stage", step.kind.name, row.row_id, outcome))
        return outcome, staged

    def link(engines: Any, step: Any, row: Any, *rest: Any) -> Any:
        table = step.kind.name
        if between is not None:
            between(table, row.row_id)
        if spoil_link is not None and spoil_link(table, row.row_id):
            ran.calls.append(("link", table, row.row_id, "retry"))
            return "retry"
        outcome = real_link(engines, step, row, *rest)
        ran.calls.append(("link", table, row.row_id, outcome))
        return outcome

    def run_slice(
        engines: Any, step: Any, batch: Any, limits_: Any, hooks_: Any, tally: Any
    ) -> Any:
        ran.whole.extend(
            (step.kind.name, r.row_id, r.length) for r in batch if r.length > limits_.slice_bytes
        )
        return real_slice(engines, step, batch, limits_, hooks_, tally)

    monkeypatch.setattr(blobs, "_stage", stage)
    monkeypatch.setattr(blobs, "_link_large", link)
    monkeypatch.setattr(blobs, "run_slice", run_slice)
    with blobs.open_engines(made.url) as engines:
        ran.report = blobs.backfill(engines, limits=limits, hooks=hooks or blobs.Hooks())
    return ran


def kinds_of(report: Any, table: str, length: int) -> list[str]:
    """The kinds of the slices that wrote a row of this table of exactly this many bytes."""
    return [s.kind for s in report.slices if s.table == table and s.bytes == length]


def assert_never_whole(ran: Ran) -> None:
    """No transaction converted a row over the slice: ``run_slice`` was never given one, and no
    slice of the report is a batch of such a row."""
    assert ran.whole == [], f"rows over the slice converted in one transaction: {ran.whole}"
    whole = [s for s in ran.report.slices if s.kind == "batch" and s.bytes > SLICE]
    assert whole == [], f"slices that converted a row over the slice whole: {whole}"


def reclaim_by(how: str, url: str) -> Any:
    """The real reclaim, as the server runs it, on an engine of its own: ``blobstore.reclaim``, or
    the ``Reclaimer`` pass (``Reclaimer.pass_now``: a look, then the same loop)."""
    engine = create_db_engine(url)
    try:
        factory = create_session_factory(engine)
        if how == "Reclaimer.pass_now":
            return Reclaimer(factory).pass_now()
        return blobstore.reclaim(factory)
    finally:
        engine.dispose()


def garbage_blobs(made: Seeded) -> int:
    with connect(made.path) as con:
        return int(con.execute("SELECT count(*) FROM blob WHERE refs = 0").fetchone()[0])


def convert_by_the_server(made: Seeded, row_id: int, raw: bytes) -> None:
    """The row is written by the code that writes the new form (release N): its body is put in the
    store, the row refers to it, and the old column is emptied (the accessor does)."""
    head, body = blobstore.split_mime(raw)
    engine = create_db_engine(made.url)
    try:
        with session_scope(create_session_factory(engine)) as session:
            blob_id = blobstore.put(session, bytes(body))
            session.connection().exec_driver_sql(
                "UPDATE item SET mime_head = ?, mime_body_id = ?, mime_len = ?, mime_blob = NULL "
                "WHERE id = ?",
                (head, blob_id, len(raw), row_id),
            )
    finally:
        engine.dispose()


# --------------------------------------------------------------------------- #
# 1. The real reclaim between a stage and its link
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("how", ["blobstore.reclaim", "Reclaimer.pass_now"])
def test_a_reclaim_between_a_stage_and_its_link_is_met_by_staging_the_row_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The reclaim deletes the staged blob, as it deletes any blob nothing refers to. The link
    finds it gone and the row is staged again from a new reading and linked: stage, stage, link,
    for a message, a file and a queued send. No transaction converts the row whole."""
    made = a_world(tmp_path)
    rows = large_rows(made)
    reclaimed: dict[tuple[str, int], Any] = {}

    def between(table: str, row_id: int) -> None:
        if (table, row_id) not in reclaimed:  # (the first gap of each row: the window is 0.05 s)
            reclaimed[(table, row_id)] = reclaim_by(how, made.url)

    ran = run_backfill(made, monkeypatch, between=between)
    report = ran.report
    assert set(reclaimed) == {(t, i) for t, i, _n in rows.values()}
    for label, (table, row_id, length) in rows.items():
        taken = reclaimed[(table, row_id)]
        assert taken is not None and taken.blobs == 1 and taken.skipped == (), label
        assert kinds_of(report, table, length) == ["stage", "stage", "link"], (label, report.slices)
        assert ran.of(table, row_id) == [
            ("stage", "done"),
            ("link", "retry"),
            ("stage", "done"),
            ("link", "done"),
        ], label
    assert_never_whole(ran)
    assert report.ok, "\n".join(report.lines())

    forms, joined, old = form_view(made.path), joined_view(made.path), legacy_view(made.path)
    for label, (table, row_id, _length) in rows.items():
        key = (table, row_id)
        assert forms[key] == "both" and joined[key] == old[key] == BYTES[table], label
    assert_counts_right(made.path)
    assert audit_ok(made)
    assert garbage_blobs(made) == 0, "the blob of the first attempt was reclaimed, not left"
    reclaim_by(how, made.url)
    assert garbage_blobs(made) == 0
    assert report.retried == 3, "one spoiled attempt for each of the three rows"
    assert report.postponed == 0, "staged again in the same visit, not left for the next sweep"
    assert any("3 attempts were spoiled" in line for line in report.lines()), report.lines()


def test_the_blob_of_an_attempt_that_is_not_linked_stays_at_no_references_for_the_reclaim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first link is spoiled without a reclaim (as a compare that failed would): the blob its
    stage wrote stays, counted at no references -- garbage, for the reclaim, which is the one
    deleter. The same bytes put again by the next attempt's stage find it: nothing is written
    twice, and the link refers to the very blob."""
    made = a_world_of_one(tmp_path)
    big = made.items["big"]
    seen: list[list[int]] = []

    def spoil(table: str, row_id: int) -> bool:
        if seen:
            return False
        with connect(made.path) as con:
            seen.append([r[0] for r in con.execute("SELECT id FROM blob WHERE refs = 0")])
        return True

    ran = run_backfill(made, monkeypatch, spoil_link=spoil)
    assert ran.of("item", big) == [
        ("stage", "done"),
        ("link", "retry"),
        ("stage", "done"),
        ("link", "done"),
    ]
    (garbage,) = seen
    assert len(garbage) == 1, "the staged blob was left at no references"
    with connect(made.path) as con:
        (ref,) = con.execute("SELECT mime_body_id FROM item WHERE id = ?", (big,)).fetchone()
    assert ref == garbage[0], "found again by its hash and referred to, not written a second time"
    assert_never_whole(ran)
    assert ran.report.ok, "\n".join(ran.report.lines())
    assert ran.report.blobs_shared >= 1
    assert garbage_blobs(made) == 0
    assert_counts_right(made.path)
    assert audit_ok(made)


# --------------------------------------------------------------------------- #
# 2. A stale reading
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("old_bytes", ["not stored", "stored by another row"])
def test_a_stale_reading_is_read_again_staged_and_linked_and_holds_the_new_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_bytes: str
) -> None:
    """The row's bytes change, at the same length, between the plan and the stage. The stage finds
    out (the pieces are not the bytes that were hashed; or the blob of the old hash, which another
    row already has, is not the bytes of the row), nothing is kept of it, and the row is read
    again, staged and linked. Its slices are stage, link, and it holds the new bytes."""
    twin = old_bytes == "stored by another row"
    messages = {"twin": BIG, "big": BIG, "after": SMALL} if twin else {"big": BIG, "after": SMALL}
    made = seed(tmp_path, messages=messages, files={}, queue={})
    big = made.items["big"]
    swaps: list[int] = []

    def before_write(table: str, ids: Any) -> None:
        if table == "item" and list(ids) == [big]:
            swaps.append(1)
            assert len(swaps) <= CEILING
            if len(swaps) == 1:
                rewrite_legacy(made.path, "item", big, SECOND)

    ran = run_backfill(made, monkeypatch, hooks=blobs.Hooks(before_write=before_write))
    assert ran.of("item", big) == [("stage", "retry"), ("stage", "done"), ("link", "done")]
    assert_never_whole(ran)
    assert ran.report.ok, "\n".join(ran.report.lines())
    assert swaps == [1, 1], "the second attempt read the row again, before its stage"
    joined, old = joined_view(made.path), legacy_view(made.path)
    assert joined[("item", big)] == old[("item", big)] == SECOND
    if twin:
        assert joined[("item", made.items["twin"])] == BIG
    assert ran.report.retried == 1
    assert ran.report.postponed == 0, "read again in the same visit, not left for the next sweep"
    assert_counts_right(made.path)
    assert audit_ok(made)
    assert garbage_blobs(made) == 0


# --------------------------------------------------------------------------- #
# 3. A row that is spoiled at every attempt
# --------------------------------------------------------------------------- #

SPOILS = [
    "the bytes change before every stage",
    "the bytes change in every gap",
    "a reclaim runs in every gap",
]


@pytest.mark.parametrize("spoil", SPOILS)
def test_a_row_spoiled_at_every_attempt_is_postponed_and_then_left_in_the_legacy_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spoil: str
) -> None:
    """Attempts are bounded: ``LARGE_ATTEMPTS`` in a visit, then the row is postponed to the next
    sweep, and after ``MAX_SWEEPS`` it is reported as left in the legacy form (the operator's
    "run it again"). The others go on, no transaction wrote the row whole, and what the attempts
    staged is garbage for the reclaim."""
    made = a_world(tmp_path)
    rows = large_rows(made)
    table, big, _length = rows["a message"]
    moved: list[int] = []

    def fresh() -> None:
        moved.append(1)
        assert len(moved) <= CEILING, "more attempts than any bound"
        rewrite_legacy(made.path, "item", big, message_of(pattern(400 * KIB, 1000 + len(moved))))

    def before_write(name: str, ids: Any) -> None:
        if spoil == SPOILS[0] and name == "item" and list(ids) == [big]:
            fresh()

    def between(name: str, row_id: int) -> None:
        if (name, row_id) != ("item", big):
            return
        if spoil == SPOILS[1]:
            fresh()
        elif spoil == SPOILS[2]:
            moved.append(1)
            assert len(moved) <= CEILING, "more attempts than any bound"
            reclaim_by("blobstore.reclaim", made.url)

    ran = run_backfill(
        made, monkeypatch, between=between, hooks=blobs.Hooks(before_write=before_write)
    )
    report = ran.report
    # no transaction converted it whole
    assert_never_whole(ran)
    assert form_view(made.path)[(table, big)] == "legacy"
    # postponed at the end of each visit, left at the end of the sweeps
    assert report.left == 1 and not report.ok and report.problems == []
    assert any("still in the legacy form: run it again" in line for line in report.lines())
    assert report.postponed == blobs.MAX_SWEEPS
    assert ran.stages(table, big) == blobs.LARGE_ATTEMPTS * blobs.MAX_SWEEPS == len(moved)
    assert report.retried == len(moved)
    # the others were converted
    forms = form_view(made.path)
    for label in ("a file", "a queued send"):
        assert forms[rows[label][:2]] == "both", label
    assert forms[("item", made.items["after"])] == "both"
    # what the attempts staged was never linked: at no references, for the reclaim to take
    staged = garbage_blobs(made)
    assert staged == (len(moved) if spoil == SPOILS[1] else 0), spoil
    assert_counts_right(made.path)
    assert audit_ok(made)
    reclaim_by("blobstore.reclaim", made.url)
    assert garbage_blobs(made) == 0
    assert audit_ok(made)


def test_the_attempts_are_three_in_a_visit_and_the_sweeps_four() -> None:
    """The numbers, and why: see the comment on ``LARGE_ATTEMPTS``."""
    assert blobs.LARGE_ATTEMPTS == 3 and blobs.MAX_SWEEPS == 4


# --------------------------------------------------------------------------- #
# 4. A stage that stores the wrong bytes from a reading that did not change
# --------------------------------------------------------------------------- #


def test_a_stage_that_stores_a_wrong_body_again_is_named_after_the_second_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale reading changes between one attempt and the next; a stage that fails on the same
    reading twice is not stale. The row is named (``MISMATCH``, as when it was converted whole and
    failed there) and not tried again, in this visit or the next sweeps; it is not left to "run it
    again", which would not help."""
    made = a_world_of_one(tmp_path)
    big = made.items["big"]
    real = blobstore.write_stream

    def writing_a_byte_wrong(
        driver: Any, table: str, column: str, row_id: int, size: int, pieces: Any
    ) -> None:
        def wrong() -> Any:
            for n, piece in enumerate(pieces):
                yield bytes([piece[0] ^ 0x01]) + piece[1:] if n == 1 and piece else piece

        real(driver, table, column, row_id, size, wrong())

    monkeypatch.setattr(blobstore, "write_stream", writing_a_byte_wrong)
    ran = run_backfill(made, monkeypatch)
    report = ran.report
    assert_never_whole(ran)
    assert ran.of("item", big) == [("stage", "retry"), ("stage", "retry")]
    assert [p.row_id for p in report.problems] == [big]
    assert report.problems[0].table == "item" and report.left == 0 and not report.ok
    lines = report.lines()
    assert any(line.startswith(f"MISMATCH item {big}:") for line in lines), lines
    assert any("could not be converted" in line for line in lines), lines
    assert form_view(made.path)[("item", big)] == "legacy"
    assert form_view(made.path)[("item", made.items["after"])] == "both"
    assert_counts_right(made.path)
    assert audit_ok(made)
    assert garbage_blobs(made) == 0


# --------------------------------------------------------------------------- #
# 5. A run killed between a second stage and its link
# --------------------------------------------------------------------------- #

KILLED = """
import os, signal, sys
from pyexchangeserver.admin import blobs
from pyexchangeserver.store import blobstore, create_db_engine, create_session_factory

url = sys.argv[1]
links = []
real = blobs._link_large


def link(engines, step, row, *rest):
    links.append(row.row_id)
    if len(links) == 1:  # the gap of the first attempt: the real reclaim takes the staged blob
        engine = create_db_engine(url)
        try:
            taken = blobstore.reclaim(create_session_factory(engine))
        finally:
            engine.dispose()
        print("RECLAIMED %d" % taken.blobs, flush=True)
    elif len(links) == 2:  # between the second stage and its link
        print("KILLING", flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
    return real(engines, step, row, *rest)


blobs._link_large = link
with blobs.open_engines(url) as engines:
    blobs.backfill(
        engines,
        limits=blobs.Limits(slice_bytes=100 * 1024, pause=0),
        hooks=blobs.Hooks(disk_usage=lambda path: (1000, 100, 900)),  # (whatever the box holds)
    )
print("finished", flush=True)
"""


def test_a_run_killed_between_a_second_stage_and_its_link_leaves_garbage_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = a_world_of_one(tmp_path)
    big = made.items["big"]
    checkpoint(made.path)
    before = {"columns": columns_view(made.path), "legacy": legacy_view(made.path)}

    done = subprocess.run(
        [sys.executable, "-c", KILLED, made.url],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == -signal.SIGKILL, (done.returncode, done.stdout, done.stderr[-600:])
    assert done.stdout.split() == ["RECLAIMED", "1", "KILLING"], done.stdout
    with connect(made.path) as con:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    # garbage -- the second stage's blob, at no references -- and nothing else
    blobs_now = blob_rows(made.path)
    assert len(blobs_now) == 1, blobs_now
    ((garbage_id, (_sha, size, refs)),) = blobs_now.items()
    assert refs == 0 and size == len(BIG) - len(blobstore.split_mime(BIG)[0])
    assert {"columns": columns_view(made.path), "legacy": legacy_view(made.path)} == before
    assert set(form_view(made.path).values()) == {"legacy"}
    assert audit_ok(made), "garbage is no violation"

    # the next run converts the row: its stage finds the blob by its hash and the link refers to it
    ran = run_backfill(made, monkeypatch)
    assert ran.report.ok, "\n".join(ran.report.lines())
    assert ran.of("item", big) == [("stage", "done"), ("link", "done")]
    assert_never_whole(ran)
    with connect(made.path) as con:
        (ref,) = con.execute("SELECT mime_body_id FROM item WHERE id = ?", (big,)).fetchone()
    assert ref == garbage_id, "the garbage of the killed run was found again, not written again"
    assert joined_view(made.path)[("item", big)] == BIG
    assert garbage_blobs(made) == 0
    assert_counts_right(made.path)
    assert audit_ok(made)


# --------------------------------------------------------------------------- #
# 6. Every other way a row over the slice could be written in one transaction
# --------------------------------------------------------------------------- #


def test_a_row_that_grows_over_the_slice_between_the_plan_and_its_slice_is_not_written_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two small messages are planned as one slice. Between the plan and the slice one of them grows
    over the slice size: the slice was cut for the size it had, so the row is left (postponed), and
    the next sweep finds it as what it is now, a row of its own, staged and linked."""
    first, second = message_of(pattern(30 * KIB, 31)), message_of(pattern(30 * KIB, 32))
    grown = message_of(pattern(300 * KIB, 33))
    made = seed(tmp_path, messages={"a": first, "b": second}, files={}, queue={})
    b = made.items["b"]
    acted: list[int] = []

    def before_write(table: str, ids: Any) -> None:
        if table == "item" and b in ids and not acted:
            acted.append(1)
            rewrite_legacy(made.path, "item", b, grown)

    ran = run_backfill(made, monkeypatch, hooks=blobs.Hooks(before_write=before_write))
    assert acted
    assert_never_whole(ran)
    assert ran.report.ok, "\n".join(ran.report.lines())
    assert ran.report.postponed == 1
    assert kinds_of(ran.report, "item", len(grown)) == ["stage", "link"]
    assert joined_view(made.path)[("item", b)] == grown
    assert joined_view(made.path)[("item", made.items["a"])] == first
    assert_counts_right(made.path)
    assert audit_ok(made)


def test_a_large_row_that_shrinks_below_the_slice_before_its_stage_is_converted_in_a_slice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = a_world_of_one(tmp_path)
    big = made.items["big"]
    shrunk = message_of(b"it shrank")
    acted: list[int] = []

    def before_write(table: str, ids: Any) -> None:
        if list(ids) == [big] and not acted:
            acted.append(1)
            rewrite_legacy(made.path, "item", big, shrunk)

    ran = run_backfill(made, monkeypatch, hooks=blobs.Hooks(before_write=before_write))
    assert acted and ran.report.ok and ran.report.postponed == 1
    assert_never_whole(ran)
    # (the stage looked at the row under the lock, found another size and left it for the sweep)
    assert ran.of("item", big) == [("stage", "gone")]
    assert kinds_of(ran.report, "item", len(shrunk)) == ["batch"]
    assert joined_view(made.path)[("item", big)] == shrunk
    assert_counts_right(made.path)
    assert audit_ok(made)


CHANGES = ["is deleted", "is rewritten at another length", "is converted by the server"]


@pytest.mark.parametrize("change", CHANGES)
def test_a_large_row_that_changes_between_the_list_of_candidates_and_its_reading_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The reading of a large row is made before the lock, some time after the rows were listed:
    the row may be gone, another size, or in the new form by then. It is counted as the stage
    counts them, and the run goes on; it does not fail for a row that is no longer there."""
    made = seed(
        tmp_path,
        messages={"first": SMALL, "big": BIG, "after": message_of(b"after")},
        files={},
        queue={},
    )
    big = made.items["big"]
    rewritten = message_of(pattern(200 * KIB, 41))
    acted: list[int] = []

    def sleep(seconds: float) -> None:
        """The pause before the second slice: the large row is listed and not yet read."""
        if acted:
            return
        acted.append(1)
        if change == CHANGES[0]:
            with connect(made.path) as con:
                con.execute("DELETE FROM item WHERE id = ?", (big,))
        elif change == CHANGES[1]:
            rewrite_legacy(made.path, "item", big, rewritten)
        else:
            convert_by_the_server(made, big, BIG)

    limits = blobs.Limits(slice_bytes=SLICE, pause=0.001)
    ran = run_backfill(made, monkeypatch, hooks=blobs.Hooks(sleep=sleep), limits=limits)
    assert acted, "the large row was never reached"
    assert_never_whole(ran)
    report = ran.report
    assert report.ok, "\n".join(report.lines())
    forms = form_view(made.path)
    if change == CHANGES[0]:
        assert report.changed == 1 and ("item", big) not in forms
    elif change == CHANGES[1]:
        assert report.postponed == 1
        assert joined_view(made.path)[("item", big)] == rewritten
        assert kinds_of(report, "item", len(rewritten)) == ["stage", "link"]
    else:
        assert report.changed == 1 and forms[("item", big)] == "new"
        assert joined_view(made.path)[("item", big)] == BIG
    assert forms[("item", made.items["first"])] == "both"
    assert forms[("item", made.items["after"])] == "both"
    assert_counts_right(made.path)
    assert audit_ok(made)


def test_a_large_row_deleted_between_two_attempts_is_counted_and_the_run_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first attempt is spoiled (the bytes changed before the stage). In the pause before the
    next, the message is deleted: the reading of the next attempt finds it gone."""
    made = a_world_of_one(tmp_path)
    big = made.items["big"]
    swaps: list[int] = []
    deleted: list[int] = []

    def before_write(table: str, ids: Any) -> None:
        if list(ids) == [big] and not swaps:
            swaps.append(1)
            rewrite_legacy(made.path, "item", big, SECOND)

    def sleep(seconds: float) -> None:
        if swaps and not deleted:
            deleted.append(1)
            with connect(made.path) as con:
                con.execute("DELETE FROM item WHERE id = ?", (big,))

    limits = blobs.Limits(slice_bytes=SLICE, pause=0.001)
    hooks = blobs.Hooks(before_write=before_write, sleep=sleep)
    ran = run_backfill(made, monkeypatch, hooks=hooks, limits=limits)
    assert deleted, "the pause between two attempts never came"
    assert_never_whole(ran)
    assert ran.of("item", big) == [("stage", "retry")]
    assert ran.report.ok and ran.report.changed == 1, "\n".join(ran.report.lines())
    assert ("item", big) not in form_view(made.path)
    assert form_view(made.path)[("item", made.items["after"])] == "both"
    assert_counts_right(made.path)
    assert audit_ok(made)


# --------------------------------------------------------------------------- #
# 7. Heavy: 45 MiB, under the shared lock
# --------------------------------------------------------------------------- #


def note_figures(name: str, figures: dict[str, Any]) -> None:
    """``PYX_S2B07C_TABLE=<file>`` appends the figures of the heavy test as a JSON line."""
    target = os.environ.get("PYX_S2B07C_TABLE")
    if target:
        with open(target, "a", encoding="utf-8") as out:
            out.write(json.dumps({"test": name, **figures}) + "\n")


def box_is_quiet() -> bool:
    """The one-minute load average is under the number of processors, so the wall clock of what
    runs now is the work's own and not its wait for a processor."""
    return os.getloadavg()[0] < (os.cpu_count() or 1)


HEAVY = """
import json, sys
sys.path.insert(0, sys.argv[3])
from write_lock_probe import lock_probe
from pyexchangeserver.admin import blobs
from pyexchangeserver.store import blobstore, create_db_engine, create_session_factory
from pyexchangeserver.store.garbage import Reclaimer

url, scenario = sys.argv[1], sys.argv[2]
met = []
real = blobs._link_large


def link(engines, step, row, *rest):
    if scenario != "clean" and not met:  # a reclaim in the gap of the 45 MiB row
        engine = create_db_engine(url)
        try:
            factory = create_session_factory(engine)
            if scenario == "pass":
                took = Reclaimer(factory).pass_now()
            else:
                took = blobstore.reclaim(factory)
        finally:
            engine.dispose()
        met.append(0 if took is None else took.blobs)
    return real(engines, step, row, *rest)


blobs._link_large = link
hooks = blobs.Hooks(disk_usage=lambda path: (1000, 100, 900))
with blobs.open_engines(url) as engines:
    with lock_probe() as probe:
        report = blobs.backfill(engines, limits=blobs.Limits(pause=0), hooks=hooks)
out = {
    "ok": report.ok,
    "met": met,
    "retried": getattr(report, "retried", None),
    "slices": [
        [s.table, s.kind, s.rows, s.bytes, s.seconds, s.commit, s.cpu, s.runq]
        for s in report.slices
    ],
    "transactions": [
        [t.site, t.end, t.held] for t in probe.transactions if t.site.startswith("admin/blobs.py")
    ],
}
print("RESULT " + json.dumps(out))
"""


def heavy_run(url: str, scenario: str) -> dict[str, Any]:
    done = subprocess.run(
        [sys.executable, "-c", HEAVY, url, scenario, str(_TESTS)],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    line = next(ln for ln in done.stdout.splitlines() if ln.startswith("RESULT "))
    return json.loads(line[len("RESULT ") :])


def test_heavy_a_reclaim_in_the_gap_of_45_mib_holds_the_lock_no_longer_than_a_stage_or_a_link(
    tmp_path: Path,
) -> None:
    """The same 45 MiB message is converted twice, from a copy of one file: once as it is, once with
    the ``Reclaimer`` pass in the gap between the stage and the link. With the pass the row is
    staged again and linked (stage, stage, link) and the longest hold of any transaction is a
    stage's, as it is without: no transaction holds the lock for a whole conversion (0.77 to 0.79 s
    of CPU, against 0.26 for a stage and 0.39 for a link, when it was done in one). Said three ways,
    as the other heavy tests say the half second: the CPU of a slice; its hold less the time its
    thread waited for a processor; and on a box that is not busy the wall clock itself. The
    figures go to ``PYX_S2B07C_TABLE``."""
    size = 45 * MIB
    made = seed(
        tmp_path,
        messages={"big": message_of(pattern(size, 41)), "after": SMALL},
        files={},
        queue={},
    )
    checkpoint(made.path)
    os.sync()
    copies = {}
    for scenario in ("clean", "pass"):
        target = tmp_path / f"{scenario}.db"
        shutil.copy(made.path, target)
        copies[scenario] = f"sqlite+pysqlite:///{target}"
    quiet = box_is_quiet()
    results = {scenario: heavy_run(url, scenario) for scenario, url in copies.items()}
    quiet = quiet and box_is_quiet()
    clean, passed = results["clean"], results["pass"]

    def holds(result: dict[str, Any]) -> dict[str, float]:
        slices = result["slices"]
        return {
            "cpu": max(s[6] for s in slices),
            "less_runq": max(s[4] - s[7] for s in slices),
            "wall": max(s[4] for s in slices),
        }

    figures = {
        "quiet": quiet,
        "clean": {"slices": clean["slices"], "holds": holds(clean)},
        "pass": {"slices": passed["slices"], "holds": holds(passed), "met": passed["met"]},
        "transactions": {k: v["transactions"] for k, v in results.items()},
    }
    note_figures("45mib", figures)
    assert clean["ok"] and passed["ok"]
    assert passed["met"] == [1], "the pass met the staged blob of the 45 MiB message"

    big = [s for s in passed["slices"] if s[3] > 8 * MIB]
    assert [s[1] for s in big] == ["stage", "stage", "link"], big
    assert [s[1] for s in clean["slices"] if s[3] > 8 * MIB] == ["stage", "link"]

    a, b = holds(clean), holds(passed)
    # no hold is a whole conversion: the half second the other heavy tests hold every slice to ...
    assert b["cpu"] <= 0.5, figures
    if Path("/proc/thread-self/schedstat").exists():
        assert b["less_runq"] <= 0.5, figures
    if quiet:
        assert b["wall"] <= 0.5, figures
    # ... and the longest hold with the reclaim in the gap is the longest of a stage or a link
    # without one (a tolerance of half again for the noise between two runs on a shared box: a
    # conversion in one transaction is three times a stage)
    assert b["cpu"] <= 1.5 * a["cpu"] + 0.05, figures
    if Path("/proc/thread-self/schedstat").exists():
        assert b["less_runq"] <= 1.5 * a["less_runq"] + 0.05, figures
