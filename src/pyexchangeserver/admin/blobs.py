"""The commands that move stored messages into the blob store and back.

The backfill and the deploy phases that follow it, and the way back:

* ``pyexchange-admin store-blobs`` -- **the backfill**. Every row still in the legacy form (the
  message whole in ``item.mime_blob`` / ``outbound_message.mime_blob``, the file whole in
  ``attachment.content``, the new columns NULL) is converted to the form of
  :mod:`pyexchangeserver.store.blobstore`: a message is its header block (``mime_head``), a
  reference to its body (NULL for an empty body) and its exact length, a file is a reference to
  its content (the one zero-length blob for an empty file), an outbound row that holds no message
  is the empty form (head ``b""``, no body, length 0). **The legacy bytes are kept**: the release
  after the backfill reads either form, and a week of both forms is what ``check-blobs
  --compare-legacy`` is run over. The relay's queue goes first (its legacy shim lives until those
  rows are converted), then the items, then the files.
* ``store-blobs --release-legacy --i-have-a-fresh-backup FILE`` -- **phase 5, and destructive**:
  the legacy column of a row whose new form joins to exactly the legacy bytes is emptied (NULL;
  ``b""`` for the queue's NOT NULL column), except in a send the relay owns (``queued``: it may be
  reading the old column, and its settle empties it; see :data:`RELAY_STATES`). It refuses to start
  unless FILE is a backup that holds every legacy byte it is about to destroy and is not older than
  the last conversion (:func:`check_backup`). It never VACUUMs: the freed pages are reused, and the
  file keeps its size (``docs/operations.md``, "The blob store in a backup").
* ``unshare-blobs`` -- **the inverse, for a code rollback**: the legacy form is written back from
  the store for every row in the new form, the new form is cleared (the triggers drop the counts),
  and the blobs left, which nothing refers to, are deleted. A backfill followed by it is the
  identity on every row.
* ``check-blobs --compare-legacy`` and ``store-blobs --verify`` -- I7: every row in both forms
  joins to exactly its legacy bytes. ``repair-blobs [--apply]`` recounts ``blob.refs`` from the
  references and says what it cannot repair; it never deletes and never writes message bytes.

**Slices.** All of it is online, in slices, and a slice is one write transaction of at most 8 MiB
of the rows' bytes or 200 rows, ending early when it has held the lock for ``slice_seconds``; a
message larger than 8 MiB is a slice of its own. A row of that size is hashed before the lock is
taken, its blob written in one transaction (``stage``) and its row switched in another (``link``),
so that neither holds the lock for as long as the whole conversion would (a 45 MiB message
converted in one transaction takes about twice what each of the two does). **A row that size is
never converted in one transaction**, not when the world moved under it either (the row was
written since it was read, or a reclaim deleted the staged blob in the gap between the two): it is
read again, staged and linked again, each its own short transaction, up to
:data:`LARGE_ATTEMPTS` times in a visit; then it is left for the next sweep, and a row still in the
legacy form after :data:`MAX_SWEEPS` sweeps is reported as such. The bytes are never
held: a message is read through blob handles
(:func:`~pyexchangeserver.store.blobstore.column_pieces`) in pieces of 256 KiB, hashed as it goes,
and written into the store between two handles on the one connection
(:func:`~pyexchangeserver.store.blobstore.put_stream`).

**Every conversion is checked inside its own slice**: the row is read back, joined from its head and
the stored body, and compared byte for byte with the legacy bytes it was made from. (For a large
row the stage compares the body it stored with the legacy bytes, under the lock it holds; the link
compares the joined row again unless no other connection has committed since the stage, which
SQLite's ``data_version`` on the one connection says: nothing can then have changed the row, and
the second pass over the whole message is a fifth of what the link costs.) A mismatch rolls
the slice back, is run again row by row so that one bad row does not hold up the rest, and is
reported with its table and id (never a byte, a subject or an address). A row that changed, was
deleted or was converted by someone else between the slice's read and its write is found again under
the lock and left alone (or, when only its bytes changed, converted from the new ones in a later
pass).

**Online manners.** Before each slice the command waits while the disk is at or above 85 % (the
monitor's threshold), and it sleeps ``--pause`` milliseconds between slices so that the server's
writers get the lock. A lock the server holds for longer than the 5 s of the busy timeout is waited
for, not an error.

``Limits`` and ``Hooks`` are the seams the tests use (the clock, the disk, the sleep, and the two
moments a test needs: after a slice's read and before its write, and after each row); the commands
pass the defaults.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from itertools import chain
from pathlib import Path
from typing import Any, Literal, NamedTuple

from sqlalchemy import ColumnElement, LargeBinary, Table, and_, func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from ..store import (
    blobio,
    blobstore,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
)
from ..store.blobio import StoredBlobError
from ..store.blobstore import BlobIdentityError, StreamedBlob
from ..store.models import Base
from ..store.models import Blob as BlobRow

MIB = 1024 * 1024

#: The monitor's threshold for the disk (``pyxops.checks.Thresholds.disk_percent``; a test in
#: ``tests/ops`` pins the two together): a slice is not started while the disk is at or above it.
DISK_WAIT_PERCENT = 85.0
#: How long the wait for the disk sleeps between two looks at it, and how often it says so.
DISK_POLL_SECONDS = 10.0
DISK_SAY_SECONDS = 60.0
#: How many times a lock held for longer than the busy timeout is waited for, a second at a time.
LOCK_RETRIES = 120
#: How many passes over the tables a run makes to convert rows that changed while it ran.
MAX_SWEEPS = 4
#: How many times a large row is tried in one visit. An attempt is a reading (before the lock), a
#: stage and a link, and it is spoiled when the world moved under it: the row was written since it
#: was read, or the blob it staged was reclaimed in the gap before the link. A reclaim pass meets
#: that gap (the run's pause of 0.05 s, against a pass every 15 s) one attempt in 300, each on its
#: own: it spoils two in a row once in 90,000 rows and three once in 27 million, so after the
#: second the cause is more likely a writer than the reclaim, and a third attempt makes the reclaim
#: out of the question. More than three adds nothing against the reclaim and, against a writer that
#: rewrites the row again and again, only costs: an attempt reads a 45 MiB message four times and
#: writes it once, about a second of CPU, and trying again at once does not outwait the writer. The
#: next sweep does: it comes after the rest of the work. So three, then the row is postponed to
#: the next sweep, and after :data:`MAX_SWEEPS` it is left in the legacy form for the operator to
#: run the command again: twelve attempts at the most for one row in one run, each stage and each
#: link as short as the first.
LARGE_ATTEMPTS = 3
#: Slices of the garbage collection that ends ``unshare-blobs``.
GARBAGE_SLICE_BYTES = 8 * MIB
GARBAGE_SLICE_BLOBS = 200
#: Blobs a ``repair-blobs`` slice recounts.
RECOUNT_SLICE = 200
#: What a SQLite database file starts with.
SQLITE_MAGIC = b"SQLite format 3\x00"


class BlobsError(Exception):
    """A command cannot go on, and says why in words for the operator."""


class MismatchError(Exception):
    """A row whose new form is not its legacy bytes (or cannot be made): the slice is rolled
    back."""

    def __init__(self, table: str, row_id: int, why: str) -> None:
        super().__init__(f"{table} {row_id}: {why}")
        self.table, self.row_id, self.why = table, row_id, why


class BackupRefusedError(BlobsError):
    """The backup named for ``--release-legacy`` will not do; ``reasons`` say why."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = reasons


# --------------------------------------------------------------------------- #
# Limits, hooks, engines
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Limits:
    """How a run is cut into slices."""

    #: The rows' bytes in one slice; a row larger than this is a slice of its own.
    slice_bytes: int = 8 * MIB
    slice_rows: int = 200
    #: A slice stops taking rows once it has held the lock this long (it always does one row).
    slice_seconds: float = 0.3
    #: Seconds between two slices.
    pause: float = 0.05


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _clock() -> float:
    return time.perf_counter()


def _cpu() -> float:
    return time.thread_time()


def _runq() -> float:
    """The seconds the running thread has spent ready to run and waiting for a processor, in all
    (Linux: the second field of ``/proc/thread-self/schedstat``; 0.0 where it is not there)."""
    try:
        with open("/proc/thread-self/schedstat", "rb") as handle:
            return int(handle.read().split()[1]) / 1e9
    except (OSError, ValueError, IndexError):
        return 0.0


def _disk_usage(path: Path) -> tuple[int, int, int]:
    return shutil.disk_usage(path)


@dataclass
class Hooks:
    """The clock, the sleep and the disk of a run, and two moments a test acts at."""

    sleep: Callable[[float], None] = _sleep
    clock: Callable[[], float] = _clock
    #: The CPU the running thread has used: what a slice costs whatever else the box is doing (the
    #: wall clock of a loaded box says how long it waited for a processor).
    cpu: Callable[[], float] = _cpu
    #: The seconds the running thread has waited for a processor, in all: what a slice held the
    #: lock through that was not its own work (see :attr:`SliceStat.runq`).
    runq: Callable[[], float] = _runq
    disk_usage: Callable[[Path], tuple[int, int, int]] = _disk_usage
    #: A line of progress, for the operator (``None``: silence).
    say: Callable[[str], None] | None = None
    #: ``(table, ids)``: after a slice's rows were read and before the lock is asked for (a large
    #: row: after each attempt's reading, before its stage).
    before_write: Callable[[str, Sequence[int]], None] | None = None
    #: ``(table, id)``: inside the transaction, after a row was dealt with.
    after_row: Callable[[str, int], None] | None = None


@dataclass(frozen=True)
class Engines:
    """The two ways into one database: the writing engine's sessions (``BEGIN IMMEDIATE``) and the
    read-only engine's (a deferred ``BEGIN``: it never asks for the write lock)."""

    write: sessionmaker[Session]
    read: sessionmaker[Session]
    #: The database file (the disk that is watched is its disk); ``None`` if it is not a file.
    database: Path | None
    #: The URL the two were made for.
    url: str


def database_file(url: str) -> Path | None:
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite" or parsed.database in (None, "", ":memory:"):
        return None
    return Path(str(parsed.database))


@contextmanager
def open_engines(url: str) -> Iterator[Engines]:
    write = create_db_engine(url)
    read = create_read_only_engine(url)
    try:
        yield Engines(
            create_session_factory(write),
            create_read_session_factory(read),
            database_file(url),
            url,
        )
    finally:
        read.dispose()
        write.dispose()


# --------------------------------------------------------------------------- #
# The three places a message or a file is kept
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Kind:
    """One table that holds messages or files, and its columns (``Table`` objects, so that a rename
    of an ORM attribute -- the accessor does one -- cannot reach it)."""

    name: str
    table: Table
    legacy: Any  # a Column
    head: Any | None
    ref: Any
    length: Any | None
    #: What the release leaves in the legacy column.
    released: bytes | None

    @property
    def message(self) -> bool:
        return self.head is not None

    @property
    def id(self) -> Any:
        return self.table.c.id

    @property
    def marker(self) -> Any:
        """The column whose being NULL says the row is not in the new form."""
        return self.head if self.head is not None else self.ref

    def legacy_form(self) -> ColumnElement[bool]:
        """Bytes in the old column and nothing in the new ones."""
        return and_(self.marker.is_(None), self.legacy.is_not(None))

    def new_form(self) -> ColumnElement[bool]:
        return self.marker.is_not(None)

    def releasable(self) -> ColumnElement[bool]:
        """Both forms, and legacy bytes to release (the queue's column is never NULL: ``b""`` is
        the nothing it holds)."""
        both = and_(self.new_form(), self.legacy.is_not(None))
        if self.released is not None:
            return and_(both, func.length(self.legacy) > 0)
        return both


def _kind(
    name: str, legacy: str, head: str | None, ref: str, length: str | None, released: bytes | None
) -> Kind:
    table = Base.metadata.tables[name]
    return Kind(
        name=name,
        table=table,
        legacy=table.c[legacy],
        head=None if head is None else table.c[head],
        ref=table.c[ref],
        length=None if length is None else table.c[length],
        released=released,
    )


#: In the order the backfill takes them: the relay's queue first (its legacy shim lives until those
#: rows are converted), then the items, then the files.
KINDS: tuple[Kind, ...] = (
    _kind("outbound_message", "mime_blob", "mime_head", "body_id", "mime_len", b""),
    _kind("item", "mime_blob", "mime_head", "mime_body_id", "mime_len", None),
    _kind("attachment", "content", None, "blob_id", None, None),
)


@dataclass(frozen=True, slots=True)
class Row:
    """A row a slice is to deal with, and the bytes it is about (as they were when it was read)."""

    row_id: int
    length: int


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Problem:
    """A row that could not be dealt with, by table and id: no byte of it is in the report."""

    table: str
    row_id: int
    why: str

    def line(self) -> str:
        return f"MISMATCH {self.table} {self.row_id}: {self.why}"


@dataclass(slots=True)
class SliceStat:
    """One write transaction (or, in a dry run, one read)."""

    table: str
    #: ``batch`` (rows of a slice converted in one transaction: never a row over the slice size),
    #: ``stage`` (a large row's blob written), ``link`` (the row switched to it), ``dry`` (a read),
    #: ``release``, ``unshare`` or ``garbage``. A stage or a link that was spoiled and rolled back
    #: is no slice: nothing was committed.
    kind: str
    rows: int
    converted: int
    bytes: int
    #: How long the write lock was held, up to the commit (a read: how long it took). The commit's
    #: own frames are a few pages (the cache is cut to 256 KiB while the bytes move); it is not
    #: counted, and nor is what follows it, see ``commit``.
    seconds: float
    #: The ``COMMIT`` call. A transaction that grew the log past 1000 pages ends with SQLite's
    #: automatic checkpoint, which runs after the lock is released (a second writer is let in
    #: within milliseconds of the call, whatever the checkpoint takes): it is time this process
    #: spends, not time anyone else waits.
    commit: float = 0.0
    #: The CPU the slice used until its commit (``seconds`` is the wall clock: on a busy box it
    #: also counts the time the process waited for a processor).
    cpu: float = 0.0
    #: How much of ``seconds`` the thread was ready to run and waiting for a processor (Linux; 0.0
    #: where the kernel does not say). A slice holds the lock through it, but it is the box's
    #: doing: ``seconds - runq`` is what the slice takes on a box that is not busy.
    runq: float = 0.0


@dataclass
class Scratch:
    """What a slice counts, kept apart until the slice has committed (a rollback counts nothing)."""

    created: int = 0
    shared: int = 0
    written: int = 0
    changed: int = 0
    postponed: int = 0
    kept: int = 0


@dataclass
class Tally:
    """What a run has done, kept as it goes."""

    slices: list[SliceStat] = field(default_factory=list)
    converted: dict[str, int] = field(default_factory=dict)
    bytes: dict[str, int] = field(default_factory=dict)
    problems: list[Problem] = field(default_factory=list)
    #: Rows that were gone or converted by someone else when the slice came to them.
    changed: int = 0
    #: Rows left for a later pass: their size or bytes changed, or (a large row) every attempt of
    #: a visit was spoiled.
    postponed: int = 0
    #: Attempts at a large row that were spoiled (the row was written, or its staged blob was
    #: reclaimed, between the reading and the stage or between the stage and the link) and rolled
    #: back: the row was read, staged and linked again, or postponed after the last.
    retried: int = 0
    blobs_created: int = 0
    blobs_shared: int = 0
    bytes_written: int = 0
    #: Rows whose legacy bytes already were what the new form joins to (``unshare-blobs``).
    kept: int = 0
    waited_seconds: float = 0.0
    elapsed: float = 0.0
    #: Slices begun so far (the first has no pause before it).
    begun: int = 0
    #: A dry run: its slices are reads, which hold no lock and have no CPU of their own measured.
    dry_run: bool = False

    @property
    def longest_slice(self) -> float:
        return max((s.seconds for s in self.slices), default=0.0)

    @property
    def longest_cpu(self) -> float:
        return max((s.cpu for s in self.slices), default=0.0)

    @property
    def ok(self) -> bool:
        return not self.problems

    def count(self, kind: Kind, rows: int, size: int) -> None:
        self.converted[kind.name] = self.converted.get(kind.name, 0) + rows
        self.bytes[kind.name] = self.bytes.get(kind.name, 0) + size

    def merge(self, scratch: Scratch) -> None:
        self.blobs_created += scratch.created
        self.blobs_shared += scratch.shared
        self.bytes_written += scratch.written
        self.changed += scratch.changed
        self.postponed += scratch.postponed
        self.kept += scratch.kept

    def timing(self) -> str:
        longest = (
            f"the longest slice {self.longest_slice:.3f} s (reads: no lock)"
            if self.dry_run
            else f"the longest lock hold {self.longest_slice:.3f} s "
            f"({self.longest_cpu:.3f} s of CPU)"
        )
        return f"time: {self.elapsed:.2f} s in {len(self.slices):,} slices, {longest}" + (
            f"; waited {self.waited_seconds:.0f} s for the disk" if self.waited_seconds else ""
        )


class BackfillReport(Tally):
    """What ``store-blobs`` did (or, with ``dry_run``, would do)."""

    def __init__(self, dry_run: bool = False) -> None:
        super().__init__()
        self.dry_run = dry_run
        #: Rows still in the legacy form when the last pass ended, that no problem accounts for.
        self.left = 0

    @property
    def ok(self) -> bool:
        return not self.problems and not self.left

    def lines(self) -> list[str]:
        verb = "would convert" if self.dry_run else "converted"
        lines = [
            "store-blobs --dry-run: nothing is written"
            if self.dry_run
            else "store-blobs: legacy form -> blob store (the legacy bytes are kept)"
        ]
        total = 0
        for kind in KINDS:
            rows = self.converted.get(kind.name, 0)
            total += rows
            slices = sum(1 for s in self.slices if s.table == kind.name and s.kind != "stage")
            lines.append(
                f"  {kind.name}: {rows:,} rows {verb}, {self.bytes.get(kind.name, 0):,} bytes in "
                f"{slices:,} slices"
            )
        if not total and self.ok:
            lines.append("nothing to convert: every row is in the new form already")
        lines.append(
            f"blobs: {self.blobs_created:,} {'new' if self.dry_run else 'created'} "
            f"({self.bytes_written:,} bytes {'to write' if self.dry_run else 'written'}), "
            f"{self.blobs_shared:,} found already stored"
        )
        lines.append(self.timing())
        if self.retried:
            lines.append(
                f"large rows: {self.retried:,} attempts were spoiled (the row was written, or its "
                "blob reclaimed, between its transactions)"
            )
        if self.changed or self.postponed:
            lines.append(
                f"changed while it ran: {self.changed:,} rows gone or converted elsewhere, "
                f"{self.postponed:,} rows left for a later pass"
            )
        lines.extend(problem.line() for problem in self.problems)
        if self.left:
            lines.append(f"FAILED: {self.left:,} rows are still in the legacy form: run it again")
        elif self.problems:
            lines.append(f"FAILED: {len(self.problems):,} rows could not be converted (see above)")
        elif self.dry_run:
            lines.append(
                "ok: every row was split, hashed, joined again and compared with its legacy "
                "bytes; nothing was written"
            )
        else:
            lines.append("ok: every converted row was joined again and is its legacy bytes")
        return lines


# --------------------------------------------------------------------------- #
# The skeleton of a pass: plan, pause, write, isolate
# --------------------------------------------------------------------------- #


def _say(hooks: Hooks, text: str) -> None:
    if hooks.say is not None:
        hooks.say(text)


def wait_for_disk(engines: Engines, hooks: Hooks, tally: Tally) -> None:
    """Sleep while the disk the database is on is at or above :data:`DISK_WAIT_PERCENT`, counted as
    the monitor counts it (used over used and available)."""
    if engines.database is None:
        return
    path = engines.database.resolve().parent
    last_said = -DISK_SAY_SECONDS
    while True:
        _total, used, free = hooks.disk_usage(path)
        percent = 100.0 * used / (used + free) if used + free else 0.0
        if percent < DISK_WAIT_PERCENT:
            return
        if tally.waited_seconds - last_said >= DISK_SAY_SECONDS:
            last_said = tally.waited_seconds
            _say(
                hooks,
                f"waiting: the disk is {percent:.0f}% full (the limit is {DISK_WAIT_PERCENT:.0f}%)",
            )
        hooks.sleep(DISK_POLL_SECONDS)
        tally.waited_seconds += DISK_POLL_SECONDS


def _driver(session: Session) -> sqlite3.Connection:
    driver = blobio.blob_connection(session)
    if driver is None:
        raise BlobsError("these commands need SQLite through pysqlite (blob handles)")
    return driver


def _candidates(
    session: Session, kind: Kind, where: ColumnElement[bool], size: Any, after: int, limit: int
) -> list[Row]:
    rows = session.execute(
        select(kind.id, size).where(where, kind.id > after).order_by(kind.id).limit(limit)
    ).all()
    return [Row(int(i), int(n or 0)) for i, n in rows]


def _take(plan: list[Row], limits: Limits) -> tuple[list[Row], bool]:
    """The first slice of ``plan``: rows up to the bytes and the rows a slice holds, or one row
    larger than the bytes, alone (``True``)."""
    batch: list[Row] = []
    total = 0
    for row in plan:
        if row.length > limits.slice_bytes:
            if batch:
                break
            return [row], True
        if len(batch) >= limits.slice_rows or total + row.length > limits.slice_bytes:
            break
        batch.append(row)
        total += row.length
    return batch, False


Work = Callable[[Session, sqlite3.Connection, "Kind", Row, Scratch], None]
LargeWork = Callable[["Engines", "Step", Row, "Limits", "Hooks", "Tally"], int]


@dataclass(frozen=True)
class Step:
    """What a pass does to the rows of a table: which rows (``where``, and the ``size`` it counts
    them by), what it does to each (``work``), and what the slice is called."""

    kind: Kind
    where: ColumnElement[bool]
    size: Any
    work: Work
    label: str
    #: A row larger than the slice, which the pass does in its own way (``None``: in a slice).
    large: LargeWork | None = None


class SliceFailedError(Exception):
    """A slice was rolled back because of one row; ``problem`` names it."""

    def __init__(self, problem: Problem) -> None:
        super().__init__(problem.line())
        self.problem = problem


def _begin(session: Session, hooks: Hooks) -> None:
    """Take the write lock (the session's first statement does), waiting for a holder that keeps it
    longer than the busy timeout."""
    for attempt in range(LOCK_RETRIES):
        try:
            session.connection()
            return
        except OperationalError as error:
            if "locked" not in str(error) and "busy" not in str(error):
                raise
            session.rollback()
            if attempt == LOCK_RETRIES - 1:
                raise BlobsError(
                    "the database stayed locked; is something else holding it?"
                ) from error
            hooks.sleep(1.0)


class Timing(NamedTuple):
    """How long a slice took: see :class:`SliceStat`."""

    held: float
    commit: float
    cpu: float
    runq: float


class Began(NamedTuple):
    """The readings of the clocks when a slice took the lock."""

    clock: float
    cpu: float
    runq: float


def _began(hooks: Hooks) -> Began:
    return Began(hooks.clock(), hooks.cpu(), hooks.runq())


def _commit(session: Session, hooks: Hooks, began: Began) -> Timing:
    """Commit the slice: the seconds the lock was held until the commit, the seconds of the commit
    call itself (the checkpoint after a big commit is in them, and nobody waits for it), the CPU
    used until the commit and the seconds of the hold that were spent waiting for a processor."""
    held = hooks.clock() - began.clock
    cpu = hooks.cpu() - began.cpu
    runq = hooks.runq() - began.runq
    session.commit()
    return Timing(held, hooks.clock() - began.clock - held, cpu, runq)


def _current(session: Session, step: Step, batch: Sequence[Row]) -> dict[int, int]:
    """``id -> size`` of the rows of the batch that are still in the form the pass is after."""
    ids = [row.row_id for row in batch]
    found = session.execute(
        select(step.kind.id, step.size).where(step.kind.id.in_(ids), step.where)
    ).all()
    return {int(i): int(n or 0) for i, n in found}


def run_slice(
    engines: Engines,
    step: Step,
    batch: Sequence[Row],
    limits: Limits,
    hooks: Hooks,
    tally: Tally,
) -> int:
    """One write transaction over ``batch``; the id of the last row it dealt with.

    Each row is read again under the lock first: one that is gone, or that is no longer in the form
    the pass is after, is left (``changed``); one whose size is not the size it was planned at is
    left for a later pass (``postponed``), because the slice was cut for the size it had. A row that
    cannot be made right raises :class:`SliceFailedError` with the transaction rolled back.
    """
    kind = step.kind
    session = engines.write()
    scratch = Scratch()
    try:
        _begin(session, hooks)
        began = _began(hooks)
        driver = _driver(session)
        current = _current(session, step, batch)
        done = size = looked = 0
        last = batch[-1].row_id
        with blobio.lean_page_cache(driver):
            for n, row in enumerate(batch):
                looked = n + 1
                now = current.get(row.row_id)
                if now is None:
                    scratch.changed += 1
                    continue
                if now != row.length:
                    scratch.postponed += 1
                    continue
                try:
                    step.work(session, driver, kind, row, scratch)
                except (BlobIdentityError, StoredBlobError) as error:
                    raise MismatchError(kind.name, row.row_id, str(error)[:200]) from error
                done += 1
                size += row.length
                if hooks.after_row is not None:
                    hooks.after_row(kind.name, row.row_id)
                if n + 1 < len(batch) and hooks.clock() - began.clock >= limits.slice_seconds:
                    last = row.row_id
                    break
        timing = _commit(session, hooks, began)
    except MismatchError as bad:
        session.rollback()
        raise SliceFailedError(Problem(bad.table, bad.row_id, bad.why)) from bad
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
    tally.slices.append(SliceStat(kind.name, step.label, looked, done, size, *timing))
    tally.count(kind, done, size)
    tally.merge(scratch)
    return last


def _dry_slice(
    engines: Engines,
    step: Step,
    batch: Sequence[Row],
    hooks: Hooks,
    tally: Tally,
    seen: set[bytes],
) -> int:
    """A read of ``batch`` that does what a slice does but the writing: in a deferred transaction
    that never asks for the lock."""
    kind = step.kind
    scratch = Scratch()
    began = hooks.clock()
    done = size = 0
    with engines.read() as session:
        driver = _driver(session)
        with blobio.lean_page_cache(driver):
            for row in batch:
                try:
                    _dry_row(session, driver, kind, row, scratch, seen)
                except (BlobIdentityError, StoredBlobError) as error:
                    raise SliceFailedError(
                        Problem(kind.name, row.row_id, str(error)[:200])
                    ) from error
                except MismatchError as bad:
                    raise SliceFailedError(Problem(bad.table, bad.row_id, bad.why)) from bad
                done += 1
                size += row.length
    tally.slices.append(SliceStat(kind.name, "dry", len(batch), done, size, hooks.clock() - began))
    tally.count(kind, done, size)
    tally.merge(scratch)
    return batch[-1].row_id


def run_step(
    engines: Engines,
    step: Step,
    limits: Limits,
    hooks: Hooks,
    tally: Tally,
    *,
    dry_run: bool = False,
    seen: set[bytes] | None = None,
) -> None:
    """Take the rows of ``step`` a slice at a time until none is left to take."""
    kind = step.kind
    after = 0
    seen = seen if seen is not None else set()
    while True:
        wait_for_disk(engines, hooks, tally)
        with engines.read() as session:
            plan = _candidates(session, kind, step.where, step.size, after, limits.slice_rows)
        if not plan:
            return
        batch, alone = _take(plan, limits)
        if tally.begun and limits.pause > 0:
            hooks.sleep(limits.pause)
        tally.begun += 1
        try:
            if dry_run:
                after = _dry_slice(engines, step, batch, hooks, tally, seen)
            elif alone and step.large is not None:
                after = step.large(engines, step, batch[0], limits, hooks, tally)
            else:
                if hooks.before_write is not None:
                    hooks.before_write(kind.name, [r.row_id for r in batch])
                after = run_slice(engines, step, batch, limits, hooks, tally)
        except SliceFailedError as failed:
            after = _isolate(
                engines, step, batch, failed, limits, hooks, tally, dry_run=dry_run, seen=seen
            )


def _isolate(
    engines: Engines,
    step: Step,
    batch: Sequence[Row],
    failed: SliceFailedError,
    limits: Limits,
    hooks: Hooks,
    tally: Tally,
    *,
    dry_run: bool,
    seen: set[bytes],
) -> int:
    """A slice that failed was rolled back whole. Its rows are run again one at a time, so that the
    row that cannot be made right is named and the others are not held up by it."""
    if len(batch) == 1:
        tally.problems.append(failed.problem)
        return batch[0].row_id
    plain = replace(step, large=None)
    for row in batch:
        try:
            if dry_run:
                _dry_slice(engines, plain, [row], hooks, tally, seen)
            else:
                run_slice(engines, plain, [row], limits, hooks, tally)
        except SliceFailedError as again:
            tally.problems.append(again.problem)
    return batch[-1].row_id


# --------------------------------------------------------------------------- #
# Reading a row
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Plan:
    """What a row of the legacy form is to become: its header block, and its body as bytes known by
    their pieces (``None``: nothing to store -- a message with an empty body)."""

    length: int
    head: bytes
    body: StreamedBlob | None


def _legacy_pieces(
    driver: sqlite3.Connection, kind: Kind, row_id: int, start: int, end: int, length: int
) -> Iterator[bytes]:
    return blobstore.column_pieces(
        driver, kind.table.name, kind.legacy.name, row_id, start, end, expect=length
    )


def read_plan(driver: sqlite3.Connection, kind: Kind, row_id: int, length: int) -> Plan:
    """Split the legacy bytes of a row as :func:`~pyexchangeserver.store.blobstore.split_mime` does
    (it is given the first 256 KiB, which is all it looks at) and hash the body in one pass over
    the blob, a piece at a time."""
    head = b""
    if kind.message:
        prefix = b"".join(
            _legacy_pieces(driver, kind, row_id, 0, min(length, blobstore.HEAD_MAX_BYTES), length)
        )
        head = blobstore.split_mime(prefix)[0]
    cut = len(head)
    if kind.message and cut == length:
        return Plan(length, head, None)

    def pieces() -> Iterator[bytes]:
        return _legacy_pieces(driver, kind, row_id, cut, length, length)

    return Plan(length, head, StreamedBlob.measure(pieces))


def _rebound(plan: Plan, driver: sqlite3.Connection, kind: Kind, row_id: int) -> Plan:
    """The plan of a reading made on another connection, with its pieces read from this one."""
    body = plan.body
    if body is None:
        return plan
    cut = len(plan.head)

    def pieces() -> Iterator[bytes]:
        return _legacy_pieces(driver, kind, row_id, cut, plan.length, plan.length)

    return Plan(plan.length, plan.head, StreamedBlob(pieces, body.sha256, body.size))


def _store_body(session: Session, plan: Plan, scratch: Scratch) -> int | None:
    """The blob of the plan's body (found by its hash, or created); ``None`` for no body."""
    body = plan.body
    if body is None:
        return None
    existing = session.execute(select(BlobRow.id).where(BlobRow.sha256 == body.sha256)).first()
    if existing is None:
        scratch.created += 1
        scratch.written += body.size
    else:
        scratch.shared += 1
    if body.size == 0:
        return blobstore.put(session, b"")  # (a file with no bytes: the one empty blob)
    return blobstore.put_stream(session, body)


def _guard_updated_at(table: Table, values: dict[str, Any]) -> None:
    """A Core UPDATE moves a column that has an ``onupdate`` (``item.updated_at``) unless it is
    named: it is named as itself, so that a conversion changes nothing a client can see."""
    if "updated_at" in table.c:
        values["updated_at"] = table.c.updated_at


def _link(session: Session, kind: Kind, row_id: int, plan: Plan, blob_id: int | None) -> None:
    """Point the row at its blob, in the new columns only. The row's other columns and its legacy
    bytes stay as they are."""
    values: dict[str, Any] = {kind.ref.name: blob_id}
    guard = kind.ref.is_(None)
    if kind.message:
        assert kind.head is not None and kind.length is not None
        values[kind.head.name] = plan.head
        values[kind.length.name] = plan.length
        guard = kind.head.is_(None)
    _guard_updated_at(kind.table, values)
    result = session.execute(update(kind.table).where(kind.id == row_id, guard).values(**values))
    if getattr(result, "rowcount", 0) != 1:
        raise MismatchError(kind.name, row_id, "the row changed under the lock")


@dataclass(frozen=True, slots=True)
class NewForm:
    """A row in the new form: its header block, the blob of its body (``None``: no body) and the
    body's size."""

    head: bytes
    ref: int | None
    size: int

    @property
    def length(self) -> int:
        return len(self.head) + self.size

    def pieces(self, driver: sqlite3.Connection) -> Iterator[bytes]:
        """The bytes it joins to, in pieces: the head, then the stored body through one handle."""
        if self.head:
            yield self.head
        if self.ref is not None:
            yield from blobstore.blob_pieces(driver, self.ref, self.size)


def _new_form(session: Session, kind: Kind, row_id: int) -> NewForm:
    """Read the new form of a row. A length that is not the head's and the body's together is a
    :class:`MismatchError`."""
    connection = session.connection()
    length: int | None = None
    if kind.message:
        assert kind.head is not None and kind.length is not None
        head, ref, length = connection.execute(
            select(kind.head, kind.ref, kind.length).where(kind.id == row_id)
        ).one()
        head = bytes(head)
    else:
        (ref,) = connection.execute(select(kind.ref).where(kind.id == row_id)).one()
        head = b""
    size = 0
    if ref is not None:
        stored = connection.execute(select(BlobRow.size).where(BlobRow.id == ref)).scalar()
        if stored is None:
            raise MismatchError(kind.name, row_id, f"the blob {ref} it refers to is not there")
        size = int(stored)
    if length is not None and length != len(head) + size:
        raise MismatchError(
            kind.name, row_id, "the length of the row is not its head's and its body's"
        )
    return NewForm(head, ref, size)


def verify_row(
    session: Session, driver: sqlite3.Connection, kind: Kind, row_id: int, length: int
) -> None:
    """The new form of the row, read back from the row and the store, is the ``length`` bytes of the
    legacy column, byte for byte; else :class:`MismatchError`."""
    form = _new_form(session, kind, row_id)
    if form.length != length:
        raise MismatchError(
            kind.name, row_id, f"the new form is {form.length:,} bytes, the legacy {length:,}"
        )
    legacy = _legacy_pieces(driver, kind, row_id, 0, length, length)
    if not blobstore.streams_equal(legacy, form.pieces(driver)):
        raise MismatchError(kind.name, row_id, "the new form does not join to the legacy bytes")


# --------------------------------------------------------------------------- #
# The backfill
# --------------------------------------------------------------------------- #


def _convert(
    session: Session, driver: sqlite3.Connection, kind: Kind, row: Row, scratch: Scratch
) -> None:
    """Convert one row inside the slice: read it (hash and all), store its body, point the row at
    it, read the row back and compare it with the legacy bytes."""
    plan = read_plan(driver, kind, row.row_id, row.length)
    blob_id = _store_body(session, plan, scratch)
    _link(session, kind, row.row_id, plan, blob_id)
    verify_row(session, driver, kind, row.row_id, row.length)


def _dry_row(
    session: Session,
    driver: sqlite3.Connection,
    kind: Kind,
    row: Row,
    scratch: Scratch,
    seen: set[bytes],
) -> None:
    """Everything a conversion does but the writing: split, hash, join the head and the pieces of
    the body again and compare their hash with the hash of the legacy bytes whole."""
    plan = read_plan(driver, kind, row.row_id, row.length)
    joined = hashlib.sha256(plan.head)
    size = len(plan.head)
    if plan.body is not None:
        for piece in plan.body.pieces():
            joined.update(piece)
            size += len(piece)
    whole = hashlib.sha256()
    for piece in _legacy_pieces(driver, kind, row.row_id, 0, row.length, row.length):
        whole.update(piece)
    if size != row.length or joined.digest() != whole.digest():
        raise MismatchError(
            kind.name, row.row_id, "the head and the body, joined, are not the legacy bytes"
        )
    body = plan.body
    if body is None:
        return
    stored = session.execute(select(BlobRow.id).where(BlobRow.sha256 == body.sha256)).first()
    if stored is None and body.sha256 not in seen:
        scratch.created += 1
        scratch.written += body.size
    else:
        scratch.shared += 1
    seen.add(body.sha256)


Outcome = Literal["done", "gone", "retry"]


@dataclass(frozen=True, slots=True)
class Staged:
    """What a stage leaves for the link that follows it: the blob of the body (``None``: the message
    has no body), and the connection it wrote on, with that connection's ``PRAGMA data_version``."""

    blob_id: int | None
    driver: sqlite3.Connection
    version: int


def _data_version(driver: sqlite3.Connection) -> int:
    """SQLite's ``data_version`` of the connection: it differs between two reads on the one
    connection when another connection (of any process) has committed in between, and not
    otherwise (the connection's own commits do not move it). A checkpoint or a restart of the log by
    another process moves it too, which is only a false alarm."""
    return int(driver.execute("PRAGMA data_version").fetchone()[0])


def _check_staged(
    driver: sqlite3.Connection, kind: Kind, row: Row, plan: Plan, blob_id: int | None
) -> None:
    """The body a stage has stored (written, or found already stored), read back, with the row's
    head is the legacy bytes of the row, byte for byte; else :class:`MismatchError`. The stage holds
    the lock, so the legacy bytes it compares with are the ones it copied."""
    stored = (
        blobstore.blob_pieces(driver, blob_id, plan.body.size)
        if blob_id is not None and plan.body is not None
        else iter(())
    )
    joined = chain([plan.head] if plan.head else [], stored)
    legacy = _legacy_pieces(driver, kind, row.row_id, 0, plan.length, plan.length)
    if not blobstore.streams_equal(legacy, joined):
        raise MismatchError(
            kind.name, row.row_id, "the stored body and the head do not join to the legacy bytes"
        )


def _read_large(engines: Engines, step: Step, row: Row, tally: Tally) -> Plan | None:
    """The reading of a large row, made before the lock: the row is looked at first (it was listed
    some time ago, and an attempt before this one may have passed since), then cut and hashed, in
    the one read transaction, so that both see the one snapshot. A row that is gone, converted by
    someone else or no longer the size it was listed at is counted as the stage counts it, and
    ``None`` is given back: the visit is over (a changed size is met again by the next sweep)."""
    kind = step.kind
    with engines.read() as reading:
        now = _current(reading, step, [row]).get(row.row_id)
        if now is None:
            tally.changed += 1
            return None
        if now != row.length:
            tally.postponed += 1
            return None
        driver = _driver(reading)
        with blobio.lean_page_cache(driver):
            return read_plan(driver, kind, row.row_id, row.length)


def _reading_of(plan: Plan) -> tuple[int, bytes, bytes | None]:
    """What a reading says of the row, as a value: two readings of the same bytes are equal."""
    return plan.length, plan.head, None if plan.body is None else plan.body.sha256


def _convert_large(
    engines: Engines, step: Step, row: Row, limits: Limits, hooks: Hooks, tally: Tally
) -> int:
    """A row larger than a slice: hashed before the lock (a read), its blob written in one
    transaction (``stage``) and the row switched to it in another (``link``). **It is never
    converted whole**, in one transaction: that holds the lock for as long as both together, and
    for more (0.77 s of CPU at 45 MiB against 0.26 s for a stage and 0.39 s for a link), and the
    hold grows with the message.

    Neither transaction holds the lock for as long as that. The reading was made before the lock,
    so what a stage writes is checked against it as it is written (``put_stream`` hashes the
    pieces) and against the row under the lock, and what a link finds is checked against the row
    as it is by then. When either finds the world moved -- the reading is stale (the row was
    written since), or the staged blob is gone (a reclaim ran in the gap, as it may: nothing refers
    to a staged blob) -- the attempt is rolled back and the row is read again, staged and linked
    again, each in its own short transaction as before, up to :data:`LARGE_ATTEMPTS` times. After
    the last the row is postponed to the next sweep (:func:`backfill`), where it is met again.

    **A blob staged by an attempt that is not linked stays at no references**, as garbage for the
    reclaim (``store/garbage.py``: the relay's loop, within seconds, and at start-up): this command
    deletes nothing of the store's (one deleter). The stage of the next attempt finds it by
    its hash when the bytes are the same, and it is referred to like any other blob: stored once,
    not twice."""
    kind = step.kind
    refused: tuple[int, bytes, bytes | None] | None = None
    for attempt in range(LARGE_ATTEMPTS):
        if attempt and limits.pause > 0:
            hooks.sleep(limits.pause)
        plan = _read_large(engines, step, row, tally)
        if plan is None:
            return row.row_id
        if hooks.before_write is not None:
            hooks.before_write(kind.name, [row.row_id])
        outcome, staged = _stage(engines, step, row, plan, hooks, tally)
        if outcome == "retry":  # (a stale reading, or a stage that stored a body that is not it)
            tally.retried += 1
            reading = _reading_of(plan)
            if reading == refused:
                # The same reading, stored again, is still not the row's bytes: not a reading that
                # went stale (those differ from one attempt to the next), so reading it a third
                # time cannot help. Named as a row that cannot be converted, as it was when it was
                # converted whole and failed there.
                raise SliceFailedError(
                    Problem(
                        kind.name,
                        row.row_id,
                        "a body stored twice from the same reading is not the bytes of the row",
                    )
                )
            refused = reading
            continue
        refused = None
        if outcome == "done":
            assert staged is not None
            if limits.pause > 0:
                hooks.sleep(limits.pause)
            outcome = _link_large(engines, step, row, plan, staged, hooks, tally)
            if outcome == "retry":
                # The row was written, or the blob reclaimed, in the gap. The blob this attempt
                # staged stays at no references: garbage, for the reclaim (it is deleted there and
                # nowhere else); the next stage finds it by its hash if the bytes are the same.
                tally.retried += 1
                continue
        return row.row_id
    # Every attempt of this visit was spoiled, and what they staged and did not link is garbage in
    # the same way: the row is postponed, and the next sweep reads it again.
    tally.postponed += 1
    return row.row_id


def _stage(
    engines: Engines, step: Step, row: Row, plan: Plan, hooks: Hooks, tally: Tally
) -> tuple[Outcome, Staged | None]:
    """The first transaction of a large row: store its body (hashed again as it is written, and read
    back against the legacy bytes it was copied from, both under the lock). The row is not touched:
    the blob stays at no references, and a run killed here leaves garbage and nothing else. A
    reading that went stale (the pieces are not the bytes that were hashed; or the blob that the
    hash finds is not the row's bytes) rolls the stage back, stores nothing and answers ``retry``:
    :func:`_convert_large` reads the row again."""
    kind = step.kind
    session = engines.write()
    scratch = Scratch()
    try:
        _begin(session, hooks)
        began = _began(hooks)
        driver = _driver(session)
        version = _data_version(driver)
        now = _current(session, step, [row]).get(row.row_id)
        if now is None:
            tally.changed += 1
            session.rollback()
            return "gone", None
        if now != row.length:
            tally.postponed += 1
            session.rollback()
            return "gone", None
        with blobio.lean_page_cache(driver):
            try:
                blob_id = _store_body(session, _rebound(plan, driver, kind, row.row_id), scratch)
                _check_staged(driver, kind, row, plan, blob_id)
            except (BlobIdentityError, StoredBlobError, MismatchError):
                session.rollback()
                return "retry", None
        timing = _commit(session, hooks, began)
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
    tally.slices.append(SliceStat(kind.name, "stage", 1, 0, row.length, *timing))
    tally.merge(scratch)
    return "done", Staged(blob_id, driver, version)


def _link_large(
    engines: Engines,
    step: Step,
    row: Row,
    plan: Plan,
    staged: Staged,
    hooks: Hooks,
    tally: Tally,
) -> Outcome:
    """The second transaction of a large row: switch the row to the blob the stage stored.

    The stage compared the stored body with the legacy bytes under the lock it held. If no other
    connection has committed since (SQLite's ``data_version``, asked on the connection the stage
    used), nothing can have changed the row in between: the link points the row at the blob (the
    guard of the statement says it was in the legacy form, and the blob is checked to be the one
    that was hashed) and does not read the message a second time, which is about a fifth of what the
    link would cost. If any other connection has committed, or the connection is not the stage's,
    the link joins the row again and compares the bytes, as a slice of whole rows does.

    A blob that is gone (a reclaim ran in the gap and took it, as it takes any blob nothing refers
    to) or changed, and a compare that fails (the row was written in the gap), answer ``retry``
    with nothing written: the row is staged again by :func:`_convert_large`, never converted here.
    The blob this stage left stays at no references, for the reclaim."""
    kind = step.kind
    blob_id = staged.blob_id
    session = engines.write()
    try:
        _begin(session, hooks)
        began = _began(hooks)
        driver = _driver(session)
        quiet = driver is staged.driver and _data_version(driver) == staged.version
        now = _current(session, step, [row]).get(row.row_id)
        if now is None:
            tally.changed += 1
            session.rollback()
            return "gone"
        if now != row.length:
            tally.postponed += 1
            session.rollback()
            return "gone"
        if blob_id is not None:
            have = session.execute(
                select(BlobRow.size, BlobRow.sha256).where(BlobRow.id == blob_id)
            ).first()
            body = plan.body
            if (
                body is None
                or have is None
                or have.size != body.size
                or bytes(have.sha256) != body.sha256
            ):
                session.rollback()  # (reclaimed between the two transactions)
                return "retry"
        with blobio.lean_page_cache(driver):
            _link(session, kind, row.row_id, plan, blob_id)
            if not quiet:
                verify_row(session, driver, kind, row.row_id, row.length)
        if hooks.after_row is not None:
            hooks.after_row(kind.name, row.row_id)
        timing = _commit(session, hooks, began)
    except (MismatchError, BlobIdentityError, StoredBlobError):
        session.rollback()
        return "retry"
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
    tally.slices.append(SliceStat(kind.name, "link", 1, 1, row.length, *timing))
    tally.count(kind, 1, row.length)
    return "done"


def backfill_step(kind: Kind) -> Step:
    return Step(
        kind=kind,
        where=kind.legacy_form(),
        size=func.length(kind.legacy),
        work=_convert,
        label="batch",
        large=_convert_large,
    )


def backfill(
    engines: Engines,
    *,
    limits: Limits | None = None,
    hooks: Hooks | None = None,
    dry_run: bool = False,
) -> BackfillReport:
    """Convert every row in the legacy form (see the module); with ``dry_run`` do all of it but the
    writing, in reads that never ask for the lock.

    A pass over the three tables is repeated (at most :data:`MAX_SWEEPS` times) while it postponed
    a row: one whose bytes changed under it, or a large row all of whose attempts were spoiled
    (:data:`LARGE_ATTEMPTS`). A row still in the legacy form after the last pass, that no problem
    accounts for, is ``left``: the report fails and says to run it again."""
    limits = limits or Limits()
    hooks = hooks or Hooks()
    report = BackfillReport(dry_run)
    started = hooks.clock()
    seen: set[bytes] = set()
    for _ in range(1 if dry_run else MAX_SWEEPS):
        postponed_before = report.postponed
        for kind in KINDS:
            run_step(
                engines, backfill_step(kind), limits, hooks, report, dry_run=dry_run, seen=seen
            )
        if report.postponed == postponed_before:
            break
    if not dry_run:
        report.left = max(0, _legacy_rows(engines) - len(report.problems))
    report.elapsed = hooks.clock() - started
    return report


def _legacy_rows(engines: Engines) -> int:
    """How many rows are in the legacy form."""
    with engines.read() as session:
        return sum(
            int(
                session.scalar(
                    select(func.count()).select_from(kind.table).where(kind.legacy_form())
                )
                or 0
            )
            for kind in KINDS
        )


# --------------------------------------------------------------------------- #
# The comparison of the two forms (I7)
# --------------------------------------------------------------------------- #


def both_forms(kind: Kind) -> ColumnElement[bool]:
    """Rows in the new form that still hold legacy bytes to compare (the queue's column is never
    NULL: ``b""`` is no bytes)."""
    return kind.releasable()


class CompareReport:
    """What the comparison of the two forms found."""

    def __init__(self) -> None:
        self.compared: dict[str, int] = {}
        self.bytes: dict[str, int] = {}
        #: Rows in the new form that no longer hold legacy bytes (released).
        self.released: dict[str, int] = {}
        #: Rows in the legacy form only (not converted).
        self.unconverted: dict[str, int] = {}
        self.problems: list[Problem] = []
        self.elapsed = 0.0

    @property
    def ok(self) -> bool:
        return not self.problems

    def lines(self) -> list[str]:
        lines = []
        for kind in KINDS:
            lines.append(
                f"  {kind.name}: compared {self.compared.get(kind.name, 0):,} rows "
                f"({self.bytes.get(kind.name, 0):,} bytes), "
                f"{self.released.get(kind.name, 0):,} without legacy bytes (released), "
                f"{self.unconverted.get(kind.name, 0):,} not converted"
            )
        lines.extend(problem.line() for problem in self.problems)
        total = sum(self.compared.values())
        if self.problems:
            lines.append(f"FAILED: {len(self.problems):,} rows differ from their legacy bytes")
        else:
            lines.append(
                f"ok: {total:,} rows in both forms join to exactly their legacy bytes "
                f"({self.elapsed:.2f} s)"
            )
        return lines


def compare_legacy(
    read: sessionmaker[Session], *, limits: Limits | None = None, hooks: Hooks | None = None
) -> CompareReport:
    """I7: every row in both forms joins to exactly its legacy bytes. Reads only, a slice at a time,
    each slice in one read transaction (so a row is judged on one snapshot) that never asks for the
    lock; a row is held in memory a piece at a time."""
    limits = limits or Limits()
    hooks = hooks or Hooks()
    report = CompareReport()
    started = hooks.clock()
    for kind in KINDS:
        where = both_forms(kind)
        size = func.length(kind.legacy)
        after = 0
        while True:
            with read() as session:
                plan = _candidates(session, kind, where, size, after, limits.slice_rows)
                if not plan:
                    break
                batch, _alone = _take(plan, limits)
                driver = _driver(session)
                with blobio.lean_page_cache(driver):
                    for row in batch:
                        try:
                            verify_row(session, driver, kind, row.row_id, row.length)
                        except MismatchError as bad:
                            report.problems.append(Problem(bad.table, bad.row_id, bad.why))
                        except (StoredBlobError, BlobIdentityError) as error:
                            report.problems.append(Problem(kind.name, row.row_id, str(error)[:200]))
                        else:
                            report.compared[kind.name] = report.compared.get(kind.name, 0) + 1
                            report.bytes[kind.name] = report.bytes.get(kind.name, 0) + row.length
            after = batch[-1].row_id
        with read() as session:
            report.released[kind.name] = int(
                session.scalar(
                    select(func.count())
                    .select_from(kind.table)
                    .where(kind.new_form(), ~both_forms(kind))
                )
                or 0
            )
            report.unconverted[kind.name] = int(
                session.scalar(
                    select(func.count()).select_from(kind.table).where(kind.legacy_form())
                )
                or 0
            )
    report.elapsed = hooks.clock() - started
    return report


# --------------------------------------------------------------------------- #
# Phase 5: the release of the legacy bytes
# --------------------------------------------------------------------------- #


#: The states in which a queued send is the relay's, not the release's. The relay reads the message
#: of a row that is ``queued`` (the old column, for a row it found before the backfill converted it)
#: from the moment it takes the row from the queue to the settle that ends the attempt, and it marks
#: the row with nothing meanwhile: a send being relayed is ``queued`` like one that is waiting for
#: its time. (``sending`` is in the enumeration and is never set; if a relay ever sets it, it is
#: covered.) The settle that ends the send empties its message itself, in the one UPDATE that
#: settles it, so there is nothing for the release to do for these rows, and emptying the old column
#: under a relay that is reading it would fail its attempt (see ``release_step``).
RELAY_STATES = ("queued", "sending")


class ReleaseReport(Tally):
    """What ``store-blobs --release-legacy`` did."""

    def __init__(self, dry_run: bool = False) -> None:
        super().__init__()
        self.dry_run = dry_run
        #: Queued sends that still hold their old copy and are left to the relay (it empties the
        #: copy when it settles them).
        self.left_to_the_relay = 0

    def lines(self) -> list[str]:
        verb = "would release" if self.dry_run else "released"
        lines = [
            "store-blobs --release-legacy --dry-run: nothing is written"
            if self.dry_run
            else "store-blobs --release-legacy: the legacy bytes are emptied (a backup holds them)"
        ]
        total = 0
        for kind in KINDS:
            rows = self.converted.get(kind.name, 0)
            total += rows
            slices = sum(1 for s in self.slices if s.table == kind.name)
            lines.append(
                f"  {kind.name}: {rows:,} rows {verb}, {self.bytes.get(kind.name, 0):,} bytes in "
                f"{slices:,} slices"
            )
        if not total and self.ok:
            lines.append("nothing to release: no row holds legacy bytes beside its new form")
        if self.left_to_the_relay:
            lines.append(
                f"left for the relay: {self.left_to_the_relay:,} queued sends "
                "(it empties their old copy when it settles them)"
            )
        lines.append(self.timing())
        if self.changed or self.postponed:
            lines.append(f"changed while it ran: {self.changed + self.postponed:,} rows (left)")
        lines.extend(problem.line() for problem in self.problems)
        if self.problems:
            lines.append(
                f"FAILED: {len(self.problems):,} rows do not join to their legacy bytes and were "
                "not released"
            )
        else:
            lines.append(
                "ok: every released row joins to exactly the bytes that were in its legacy column"
            )
        return lines


def _release(
    session: Session, driver: sqlite3.Connection, kind: Kind, row: Row, scratch: Scratch
) -> None:
    """Empty the legacy column of one row, after reading its new form back and comparing it with
    the bytes about to go."""
    verify_row(session, driver, kind, row.row_id, row.length)
    values: dict[str, Any] = {kind.legacy.name: kind.released}
    _guard_updated_at(kind.table, values)
    result = session.execute(
        update(kind.table).where(kind.id == row.row_id, kind.releasable()).values(**values)
    )
    if getattr(result, "rowcount", 0) != 1:
        raise MismatchError(kind.name, row.row_id, "the row changed under the lock")


def _relays() -> ColumnElement[bool]:
    """A queued send the relay owns (see :data:`RELAY_STATES`)."""
    return Base.metadata.tables["outbound_message"].c.state.in_(RELAY_STATES)


def release_step(kind: Kind) -> Step:
    """The rows whose legacy bytes the release empties: those that join to them, and, in the
    queue, those the relay does not own. A relay attempt reads the old column of a row it found
    before the backfill converted it, piece by piece, for as long as the far end takes; a release
    that emptied the column between two pieces would fail the attempt, and the relay would send it
    again later. The relay marks nothing while it reads (every send in its hands is ``queued``), so
    the only rows that are certainly not being read are the ones it has settled, and those hold no
    bytes."""
    where = kind.releasable()
    if kind.name == "outbound_message":
        where = and_(where, ~_relays())
    return Step(
        kind=kind, where=where, size=func.length(kind.legacy), work=_release, label="release"
    )


def release_legacy(
    engines: Engines,
    *,
    backup: Path | None,
    limits: Limits | None = None,
    hooks: Hooks | None = None,
    dry_run: bool = False,
) -> ReleaseReport:
    """Empty the legacy columns of the rows whose new form joins to exactly them. Refuses
    (:class:`BackupRefusedError`) unless ``backup`` is a backup that is not older than the last
    conversion and holds the bytes (a dry run without one only reports)."""
    limits = limits or Limits()
    hooks = hooks or Hooks()
    if backup is not None or not dry_run:
        if backup is None or engines.database is None:
            raise BackupRefusedError(["a backup file is needed (--i-have-a-fresh-backup FILE)"])
        problems = check_backup(engines.url, backup)
        if problems:
            raise BackupRefusedError(problems)
    report = ReleaseReport(dry_run)
    started = hooks.clock()
    for kind in KINDS:
        step = release_step(kind)
        if dry_run:
            _dry_release(engines, step, limits, hooks, report)
        else:
            run_step(engines, step, limits, hooks, report)
    with engines.read() as session:
        outbound = KINDS[0]
        report.left_to_the_relay = int(
            session.scalar(
                select(func.count())
                .select_from(outbound.table)
                .where(outbound.releasable(), _relays())
            )
            or 0
        )
    report.elapsed = hooks.clock() - started
    return report


def _dry_release(
    engines: Engines, step: Step, limits: Limits, hooks: Hooks, report: ReleaseReport
) -> None:
    """What a release would do to the rows of one table: read each one back and compare it."""
    kind = step.kind
    after = 0
    while True:
        with engines.read() as session:
            plan = _candidates(session, kind, step.where, step.size, after, limits.slice_rows)
            if not plan:
                return
            batch, _alone = _take(plan, limits)
            began = hooks.clock()
            driver = _driver(session)
            done = size = 0
            with blobio.lean_page_cache(driver):
                for row in batch:
                    try:
                        verify_row(session, driver, kind, row.row_id, row.length)
                    except MismatchError as bad:
                        report.problems.append(Problem(bad.table, bad.row_id, bad.why))
                    except (StoredBlobError, BlobIdentityError) as error:
                        report.problems.append(Problem(kind.name, row.row_id, str(error)[:200]))
                    else:
                        done += 1
                        size += row.length
        report.slices.append(
            SliceStat(kind.name, "dry", len(batch), done, size, hooks.clock() - began)
        )
        report.count(kind, done, size)
        after = batch[-1].row_id


def check_backup(url: str, backup: Path) -> list[str]:
    """Why ``backup`` will not do as the backup for the release of the legacy bytes of the database
    at ``url`` (empty: it will).

    It must be a SQLite database that holds, row for row, every legacy byte the release is about to
    destroy, and it must not be older than the last conversion: no row that is in the new form now
    may be in the legacy form only in it. (A backup is the file that ``pyx-deploy`` takes, or a
    restore of the replica; "older than the last conversion" is judged on the data, which is not
    fooled by a copied file's date.) It must also be a copy: not the database itself, which holds
    every byte and is not older than itself, and not a database in use, whose write-ahead log
    holds changes that the file does not.

    The two are compared through a read-only connection of the application's own engine, with the
    backup attached to it as :func:`_read_only_uri` says: nothing is written to either, and
    nothing is made beside the backup. (A backup in WAL mode, as SQLite's backup API and a restore
    of the replica make one, attached plainly gets a ``-wal`` and a ``-shm`` file for as long as it
    is attached; ``mode=ro`` alone gets them too, and leaves them behind, for a connection that
    cannot write cannot clean them up.)
    """
    if not backup.exists():
        return [f"the backup {backup} is not there"]
    if not backup.is_file():
        return [f"the backup {backup} is not a file"]
    try:
        with open(backup, "rb") as handle:
            magic = handle.read(len(SQLITE_MAGIC))
    except OSError as error:
        return [f"the backup cannot be read: {error.strerror or type(error).__name__}"]
    if not magic:
        return [f"the backup {backup} is empty"]
    if magic != SQLITE_MAGIC:
        return [f"the backup {backup} is not a SQLite database"]
    live_file = database_file(url)
    if live_file is not None and live_file.exists() and os.path.samefile(live_file, backup):
        return [f"the backup {backup} is the database itself: name a copy of it"]
    log = Path(f"{backup}-wal")
    if log.exists() and log.stat().st_size > 0:
        return [
            f"the backup has a write-ahead log with changes in it beside it ({log.name}): it is a "
            "database in use and not a finished copy; name a copy made with SQLite's backup "
            "(python -m pyxops.dbbackup)"
        ]
    reasons: list[str] = []
    engine = create_read_only_engine(url, uri=True)  # ATTACH reads a file: URI only in URI mode
    raw = engine.raw_connection()
    try:
        live = raw.driver_connection
        assert isinstance(live, sqlite3.Connection), "comparing two files needs pysqlite"
        live.execute("ATTACH DATABASE ? AS bk", (_read_only_uri(backup),))
        for kind in KINDS:
            reasons.extend(_backup_reasons(live, kind))
    except sqlite3.Error as error:
        reasons.append(f"the backup cannot be compared with the database ({error})")
    finally:
        raw.close()
        engine.dispose()
    return reasons


def _read_only_uri(backup: Path) -> str:
    """The URI that attaches ``backup`` as a file that SQLite only reads: ``mode=ro`` (it opens the
    file read-only) and ``immutable=1`` (it is told the file does not change, so that it takes no
    lock, looks for no write-ahead log and makes no ``-wal`` or ``-shm`` file for one). The path is
    percent-encoded (a space, ``?``, ``#`` or ``%`` in it is the file's, not the URI's own)."""
    return backup.resolve().as_uri() + "?mode=ro&immutable=1"


def _backup_reasons(live: sqlite3.Connection, kind: Kind) -> list[str]:
    table, marker, legacy = kind.name, kind.marker.name, kind.legacy.name
    columns = {row[1] for row in live.execute(f"PRAGMA bk.table_info({table})")}
    if not columns:
        return [f"the backup has no {table} table"]
    if marker not in columns:
        return [
            f"the backup is older than the last conversion: it was taken before the blob store "
            f"({table} has no {marker} in it)"
        ]
    reasons: list[str] = []
    stale = live.execute(
        f"SELECT count(*) FROM main.{table} m JOIN bk.{table} b ON b.id = m.id "
        f"WHERE m.{marker} IS NOT NULL AND b.{marker} IS NULL"
    ).fetchone()[0]
    if stale:
        reasons.append(
            f"the backup is older than the last conversion: {stale:,} {table} rows were converted "
            "after it was taken"
        )
    releasable = f"m.{marker} IS NOT NULL AND m.{legacy} IS NOT NULL"
    if kind.released is not None:
        releasable += f" AND length(m.{legacy}) > 0"
    missing = live.execute(
        f"SELECT count(*) FROM main.{table} m WHERE {releasable} AND NOT EXISTS "
        f"(SELECT 1 FROM bk.{table} b WHERE b.id = m.id AND b.{legacy} IS NOT NULL "
        f"AND length(b.{legacy}) = length(m.{legacy}))"
    ).fetchone()[0]
    if missing:
        reasons.append(
            f"the backup does not hold the legacy bytes of {missing:,} {table} rows that the "
            "release would destroy"
        )
    return reasons


# --------------------------------------------------------------------------- #
# The way back: unshare-blobs
# --------------------------------------------------------------------------- #


class UnshareReport(Tally):
    """What ``unshare-blobs`` did (or, with ``dry_run``, would do)."""

    def __init__(self, dry_run: bool = False) -> None:
        super().__init__()
        self.dry_run = dry_run
        self.garbage_deleted = 0
        self.garbage_bytes = 0
        self.garbage_kept = 0
        self.reclaimed = True
        self.skipped_blobs: list[int] = []

    def lines(self) -> list[str]:
        verb = "would give back" if self.dry_run else "gave back"
        lines = [
            "unshare-blobs --dry-run: nothing is written"
            if self.dry_run
            else "unshare-blobs: the legacy form is written back from the store"
        ]
        total = 0
        for kind in KINDS:
            rows = self.converted.get(kind.name, 0)
            total += rows
            lines.append(
                f"  {kind.name}: {rows:,} rows {verb}, {self.bytes.get(kind.name, 0):,} bytes"
            )
        if total:
            writing = "to write" if self.dry_run else "written"
            lines.append(
                f"legacy bytes: {total - self.kept:,} rows {writing}, "
                f"{self.kept:,} rows already held them"
            )
        if not total and self.ok:
            lines.append("nothing to give back: no row is in the new form")
        if not self.dry_run:
            if self.reclaimed:
                lines.append(
                    f"blobs: {self.garbage_deleted:,} deleted ({self.garbage_bytes:,} bytes); "
                    f"{self.garbage_kept:,} left (a row still refers to them)"
                )
                if self.garbage_kept:
                    lines.append(
                        f"skipped: {self.garbage_kept:,} blobs are counted at no reference and a "
                        "row refers to them (a wrong count, left alone): run repair-blobs"
                    )
            else:
                lines.append("blobs: left as garbage for a reclaim (--keep-blobs)")
        lines.append(self.timing())
        lines.extend(problem.line() for problem in self.problems)
        if self.problems:
            lines.append(f"FAILED: {len(self.problems):,} rows could not be given back (see above)")
        else:
            lines.append(
                "ok: every row in the new form was written back and is its legacy bytes"
                if not self.dry_run
                else "ok: every row in the new form joins; nothing was written"
            )
        return lines


def _joined_size(kind: Kind) -> Any:
    """How many bytes the new form of a row joins to, as SQL: the row's own length for a message,
    its blob's size for a file."""
    if kind.length is not None:
        return kind.length
    return (
        select(BlobRow.size).where(BlobRow.id == kind.ref).correlate(kind.table).scalar_subquery()
    )


def _unshare_row(
    session: Session, driver: sqlite3.Connection, kind: Kind, row: Row, scratch: Scratch
) -> None:
    """Give one row its legacy form back: write the legacy column from the new form (unless it holds
    those bytes already) and clear the new form, in the one UPDATE (a row that holds megabytes is
    rewritten by any UPDATE, and by two twice). The blob stays, counted down by the trigger and
    still readable, until the garbage is deleted: the legacy bytes just written are compared with
    it before the slice commits."""
    connection = session.connection()
    form = _new_form(session, kind, row.row_id)
    length = form.length
    held = connection.execute(
        select(func.length(kind.legacy), func.typeof(kind.legacy)).where(kind.id == row.row_id)
    ).one()
    same = (
        held[1] == "blob"
        and held[0] == length
        and blobstore.streams_equal(
            _legacy_pieces(driver, kind, row.row_id, 0, length, length), form.pieces(driver)
        )
    )
    large = length >= blobio.LARGE_BLOB_BYTES
    values: dict[str, Any] = {kind.ref.name: None}
    if kind.message:
        assert kind.head is not None and kind.length is not None
        values[kind.head.name] = None
        values[kind.length.name] = None
    if same:
        scratch.kept += 1
    elif large:
        values[kind.legacy.name] = func.zeroblob(length, type_=LargeBinary)
    else:
        values[kind.legacy.name] = b"".join(form.pieces(driver))
    _guard_updated_at(kind.table, values)
    result = connection.execute(
        update(kind.table).where(kind.id == row.row_id, kind.new_form()).values(**values)
    )
    if getattr(result, "rowcount", 0) != 1:
        raise MismatchError(kind.name, row.row_id, "the row changed under the lock")
    if same:
        return
    if large:
        blobstore.write_stream(
            driver, kind.table.name, kind.legacy.name, row.row_id, length, form.pieces(driver)
        )
    written = _legacy_pieces(driver, kind, row.row_id, 0, length, length)
    if not blobstore.streams_equal(written, form.pieces(driver)):
        raise MismatchError(kind.name, row.row_id, "the legacy bytes written are not the new form")


def unshare_step(kind: Kind) -> Step:
    return Step(
        kind=kind,
        where=kind.new_form(),
        size=_joined_size(kind),
        work=_unshare_row,
        label="unshare",
    )


def unshare(
    engines: Engines,
    *,
    limits: Limits | None = None,
    hooks: Hooks | None = None,
    dry_run: bool = False,
    reclaim: bool = True,
) -> UnshareReport:
    """Give every row in the new form its legacy form back, then clear the new form; then (unless
    ``reclaim`` is off) delete the blobs nothing refers to any more. A dry run reads each row's new
    form and says how many would be written."""
    limits = limits or Limits()
    hooks = hooks or Hooks()
    report = UnshareReport(dry_run)
    report.reclaimed = reclaim
    started = hooks.clock()
    for kind in KINDS:
        step = unshare_step(kind)
        if dry_run:
            _dry_unshare(engines, step, limits, hooks, report)
        else:
            run_step(engines, step, limits, hooks, report)
    if reclaim and not dry_run and report.ok:
        _reclaim(engines, limits, hooks, report)
    report.elapsed = hooks.clock() - started
    return report


def _dry_unshare(
    engines: Engines, step: Step, limits: Limits, hooks: Hooks, report: UnshareReport
) -> None:
    kind = step.kind
    after = 0
    while True:
        with engines.read() as session:
            plan = _candidates(session, kind, step.where, step.size, after, limits.slice_rows)
            if not plan:
                return
            batch, _alone = _take(plan, limits)
            began = hooks.clock()
            driver = _driver(session)
            done = size = 0
            with blobio.lean_page_cache(driver):
                for row in batch:
                    try:
                        form = _new_form(session, kind, row.row_id)
                        held = session.execute(
                            select(func.length(kind.legacy), func.typeof(kind.legacy)).where(
                                kind.id == row.row_id
                            )
                        ).one()
                        same = (
                            held[1] == "blob"
                            and held[0] == form.length
                            and blobstore.streams_equal(
                                _legacy_pieces(
                                    driver, kind, row.row_id, 0, form.length, form.length
                                ),
                                form.pieces(driver),
                            )
                        )
                        if same:
                            report.kept += 1
                        else:
                            for _piece in form.pieces(driver):  # (that it can be read is the point)
                                pass
                    except MismatchError as bad:
                        report.problems.append(Problem(bad.table, bad.row_id, bad.why))
                    except (StoredBlobError, BlobIdentityError) as error:
                        report.problems.append(Problem(kind.name, row.row_id, str(error)[:200]))
                    else:
                        done += 1
                        size += row.length
        report.slices.append(
            SliceStat(kind.name, "dry", len(batch), done, size, hooks.clock() - began)
        )
        report.count(kind, done, size)
        after = batch[-1].row_id


def _reclaim(engines: Engines, limits: Limits, hooks: Hooks, report: UnshareReport) -> None:
    """Delete the garbage in slices of at most 8 MiB or 200 blobs: the loop the server's own pass
    runs (:func:`~pyexchangeserver.store.blobstore.run_reclaim`), with these
    bounds, the command's pause between slices, and its manners for one slice: wait while the disk
    is full, take the lock as a command does (:func:`_begin`), record the slice
    (:class:`SliceStat`). The rules of what is deleted, what is skipped and counted are
    ``delete_garbage``'s, the same for both. It stops after the slice that says nothing is left
    (``confirm_empty`` is off): the service is stopped, so nothing becomes garbage while it runs."""

    def transact(
        work: Callable[[Session], blobstore.Garbage],
    ) -> tuple[blobstore.Garbage, float]:
        wait_for_disk(engines, hooks, report)
        report.begun += 1
        session = engines.write()
        try:
            _begin(session, hooks)
            began = _began(hooks)
            garbage = work(session)
            timing = _commit(session, hooks, began)
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()
        report.slices.append(
            SliceStat("blob", "garbage", garbage.deleted, garbage.deleted, garbage.bytes, *timing)
        )
        return garbage, timing.held

    if report.begun and limits.pause > 0:  # (the pause before the first slice, as before any)
        hooks.sleep(limits.pause)
    done = blobstore.run_reclaim(
        transact,
        max_bytes=GARBAGE_SLICE_BYTES,
        max_blobs=GARBAGE_SLICE_BLOBS,
        pause=limits.pause,
        sleep=hooks.sleep,
        confirm_empty=False,
    )
    report.garbage_deleted += done.blobs
    report.garbage_bytes += done.bytes
    report.garbage_kept += len(done.skipped)
    report.skipped_blobs.extend(done.skipped)


# --------------------------------------------------------------------------- #
# repair-blobs
# --------------------------------------------------------------------------- #


class RepairReport:
    """What ``repair-blobs`` found, and (with ``apply``) did."""

    def __init__(self, apply: bool) -> None:
        self.apply = apply
        self.mismatches: list[blobstore.CountMismatch] = []
        self.recounted = 0
        #: Findings of the audit that a recount does not mend (named, never touched).
        self.unrepaired: list[blobstore.Finding] = []
        self.elapsed = 0.0

    @property
    def needs_repair(self) -> bool:
        return bool(self.mismatches) and not self.apply

    @property
    def ok(self) -> bool:
        return not self.needs_repair and not self.unrepaired

    def lines(self) -> list[str]:
        lines = ["repair-blobs --apply: recounting" if self.apply else "repair-blobs (a dry run)"]
        high = [m for m in self.mismatches if m.stored > m.counted]
        low = [m for m in self.mismatches if m.stored < m.counted]
        verb = "recounted" if self.apply else "would recount"
        for label, found in (("too high (a leak)", high), ("too low (the dangerous way)", low)):
            if found:
                shown = ", ".join(str(m.blob_id) for m in found[: blobstore.MAX_IDS])
                more = (
                    f" and {len(found) - blobstore.MAX_IDS} more"
                    if len(found) > blobstore.MAX_IDS
                    else ""
                )
                lines.append(f"refs {label}: {len(found):,} blobs -- ids {shown}{more}: {verb}")
        if not self.mismatches:
            lines.append(
                "nothing to repair: every count is the number of rows that refer to the blob"
            )
        elif self.apply:
            lines.append(f"recounted {self.recounted:,} blobs")
        lines.extend(finding.line() for finding in self.unrepaired)
        if self.unrepaired:
            lines.append(
                "FAILED: the findings above are not counts, and are not repaired here (nothing was "
                "deleted, no byte was written)"
            )
        elif self.needs_repair:
            lines.append("nothing was written; add --apply to recount")
        else:
            lines.append("ok")
        return lines


def repair(
    engines: Engines,
    *,
    apply: bool = False,
    hooks: Hooks | None = None,
    limits: Limits | None = None,
) -> RepairReport:
    """Recount ``refs`` from the references (with ``apply``; a dry run says what it would change),
    and name the rest of what the audit finds. It never deletes a blob, a row or a byte of data."""
    hooks = hooks or Hooks()
    limits = limits or Limits()
    report = RepairReport(apply)
    started = hooks.clock()
    with engines.read() as session:
        report.mismatches = blobstore.count_mismatches(session)
    if apply and report.mismatches:
        ids = [m.blob_id for m in report.mismatches]
        for start in range(0, len(ids), RECOUNT_SLICE):
            if start and limits.pause > 0:
                hooks.sleep(limits.pause)
            session = engines.write()
            try:
                _begin(session, hooks)
                report.recounted += blobstore.recount(session, ids[start : start + RECOUNT_SLICE])
                session.commit()
            except BaseException:
                session.rollback()
                raise
            finally:
                session.close()
    with engines.read() as session:
        audited = blobstore.audit(session)
    counts = {blobstore.REFS_TOO_HIGH, blobstore.REFS_TOO_LOW}
    report.unrepaired = [f for f in audited.findings if f.code not in counts]
    report.elapsed = hooks.clock() - started
    return report
