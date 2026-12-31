"""Shared test fixtures."""

from __future__ import annotations

import gc
import os
import shutil
import sqlite3
import stat
import sys
import threading
import time
from collections import Counter
from collections.abc import Generator, Iterator
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import aiohttp.web_app
import pytest
from aiohttp import web
from sqlalchemy import event
from sqlalchemy import exc as sa_exc
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import Pool

import pyexchangeserver.eas.transport
import pyexchangeserver.ews.transport
import schema_validation
from pyexchangeserver.accesslog import install_access_log
from pyexchangeserver.adminops import notices, pushhook
from pyexchangeserver.adminops.helperclient import HelperClient
from pyexchangeserver.store import (
    blobstore,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    init_schema,
    session_scope,
)

#: The OPS tooling (deployment/ops: systemd units, fcntl locks, the box's paths) runs only on the
#: Linux server; the Windows smoke job collects the whole suite, so its tests are skipped there.
collect_ignore = ["ops"] if sys.platform == "win32" else []


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    """A session factory over a fresh file-backed SQLite database.

    File-backed (not ``:memory:``) so the real WAL/foreign-key pragmas apply.
    """
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'test.db'}")
    init_schema(engine)
    return create_session_factory(engine)


@pytest.fixture
def session(factory: sessionmaker[Session]) -> Iterator[Session]:
    with session_scope(factory) as sess:
        yield sess


# --------------------------------------------------------------------------- #
# Layer-1 schema validation of every EAS/EWS response
# --------------------------------------------------------------------------- #


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "no_schema_validation: the test deliberately provokes responses that are not "
        "schema-valid (error shapes, probes); skip the EAS/EWS XSD failure for it",
    )
    config.addinivalue_line(
        "markers",
        f"{NO_BLOB_AUDIT}(reason): the test breaks the blob store's counts, references or sizes "
        "on purpose, so the audit every test database gets when the test ends leaves "
        "its databases alone; the reason is required: say what the test does to the store",
    )


@pytest.fixture(scope="session", autouse=True)
def _schema_validation_hook() -> Iterator[None]:
    """Validate every response the EAS/EWS apps built in this session produce.

    Both app builders call ``install_access_log`` (see ``accesslog.py``), so wrapping that name
    in the two transport modules puts the validating middleware on every app any test builds,
    with no change to the tests. Streamed EWS responses are validated chunk by chunk via a
    ``StreamResponse.write`` shim.
    """

    def install(app: web.Application) -> None:
        install_access_log(app)
        if schema_validation.HOOK.middleware not in app.middlewares:
            app.middlewares.append(schema_validation.HOOK.middleware)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pyexchangeserver.eas.transport, "install_access_log", install)
        patch.setattr(pyexchangeserver.ews.transport, "install_access_log", install)
        patch.setattr(
            web.StreamResponse,
            "write",
            schema_validation.capture_stream_chunks(web.StreamResponse.write),
        )
        yield


@pytest.fixture(autouse=True)
def _schema_violations(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fail the test (at teardown) on any schema violation its responses carried.

    Violations listed in ``tests/schemas/known_violations.py`` never reach here. A test that
    deliberately provokes invalid shapes opts out with ``@pytest.mark.no_schema_validation``.
    """
    schema_validation.HOOK.begin_test()
    yield
    violations = schema_validation.HOOK.end_test()
    if violations and request.node.get_closest_marker("no_schema_validation") is None:
        shown = "\n".join(f"  {v}" for v in violations[:10])
        more = f"\n  ... and {len(violations) - 10} more" if len(violations) > 10 else ""
        pytest.fail(
            f"{len(violations)} EAS/EWS schema violation(s) in this test's responses "
            "(fix the server, or add a justified entry to tests/schemas/known_violations.py):\n"
            f"{shown}{more}",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _release_aiohttp_middleware_cache() -> Iterator[None]:
    """Drop aiohttp's per-handler middleware cache after every test.

    ``aiohttp.web_app._cached_build_middleware`` is an ``lru_cache(maxsize=1024)`` keyed by
    ``(handler, (app, ...))``, so every entry pins the whole application of the test that
    filled it: its engine (with the compiled-query cache), session factory, notification bus
    and everything they reach. A suite that builds thousands of apps therefore kept the last
    1024 of them alive -- the bulk of the one-process run's growth to 2.8 GB and of the
    0.5-1.2 million objects each full garbage collection walked. The server builds ONE app, so
    in production the cache holds a handful of entries and never grows; only the tests need
    this.
    """
    yield
    cache = getattr(aiohttp.web_app, "_cached_build_middleware", None)
    if cache is not None:
        cache.cache_clear()


@pytest.fixture(autouse=True)
def _no_alert_leaves_a_test() -> Iterator[None]:
    """The server and ``pyexchange-admin`` send alerts to a phone: through the root helper's socket,
    or to the address in the environment. A machine that runs the server has the one or the other,
    and somebody reads what arrives there, so no test may reach it: one that wants to see an alert
    puts a stand-in of its own in the way."""
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("PYX_NTFY_URL", raising=False)
        patch.setattr(notices, "NTFY_HOOK", None)
        patch.setattr(pushhook, "HelperClient", partial(HelperClient, "/nonexistent/helper.sock"))
        yield


@pytest.fixture
def gc_quiet() -> Iterator[None]:
    """No cyclic garbage collection while the test runs.

    For the tests that bound what a parse costs (``time.thread_time()`` around a call in the test's
    own thread). The cost they are about is the code's own: a full collection of the whole suite's
    heap -- hundreds of MB, ~1.4 s of CPU on this box, 4 s when it is busy -- lands in whichever
    test happens to allocate next, and a parse that costs 0.06 s alone read as 4.3 s (the canary of
    the b21-07 run caught one inside a 0.06 s parse). Reference counting still frees everything
    that is not in a cycle; the collector runs again when the test is over.
    """
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


# --------------------------------------------------------------------------- #
# The blob store's invariants, held at the end of every test
# --------------------------------------------------------------------------- #
#
# The counts of the blob store are kept by SQLite triggers (store/blobtriggers.py), so every path
# keeps them, the ones nobody remembers included. This is where the suite proves it. When a test has
# ended and its own fixtures are gone, every database the test made gets a reclaim and then the
# audit (store/blobstore.py), and a violation fails the test that ran the path, with the audit's
# report:
#
#   I1  ``refs`` is the number of rows that refer to the blob
#   I2  every reference exists; one ``blob_data`` row for each blob and the reverse; the sizes
#   I4  ``mime_len`` is the length of the head and of the body (and a row is in one form)
#   I6  no garbage is left after the reclaim (a blob a reclaim cannot take is a count that is wrong)
#
# (I3, the hashes, is ``check-blobs --deep``: it reads every byte. I5, the text of the triggers, is
# a fact of the schema that test_blob_schema.py and the state machine hold. What a path can get
# wrong is a count, a reference or a length.)
#
# **Which databases are "the test's".** Only a file under pytest's temp tree is ever opened, the
# tree of this run's tests and of nothing else: tests/fixtures/legacy_world.sqlite is copied by the
# tests (``legacy_world_support.copy_of``) and the copy is the test's; the file itself is never
# opened by this, so no ``-wal`` or ``-shm`` appears beside it. Inside the tree they are found by
#
#   * the scan of the test's own tmp_path for files that start with SQLite's magic: whoever made
#     them, a subprocess, a copy, a plain ``sqlite3`` connection;
#   * the pool events of every engine in the process (a server under test, a module-scoped
#     fixture's database), which name the file a connection is on: a file anywhere in the tree that
#     the test used, shared or not;
#   * for an in-memory database, the same events: its connection is held, and copied to a file when
#     the pool closes it or, if it is still open, when the test ends.
#
# Not found, and why: a database a subprocess puts outside the temp tree, or a plain ``sqlite3``
# connection to a file outside tmp_path (nothing says where they are, and a file that is not the
# test's is never opened); a file or directory the test deletes before it ends (gone); an in-memory
# database whose connection is closed behind the pool's back, or used from another thread when it
# is copied (SQLite refuses the copy). Each of the first kind that an engine of this process did use
# is counted in the run's summary as outside the tree.
#
# **When.** At the teardown of an autouse fixture that depends on ``tmp_path``, so it comes after
# every fixture the test asked for (the servers are closed, the sessions committed) and before
# pytest removes the test's directory. A test that did not pass is not audited: its own report is
# the one that matters. The failure is an error at teardown, like the schema validation's.

#: The marker of a test that breaks the store's counts on purpose, with the reason why.
NO_BLOB_AUDIT = "no_blob_audit"

#: The fewest characters of a reason: a sentence, not a word.
MIN_REASON = 12

#: What a SQLite database starts with, and the size of the smallest (one page).
SQLITE_MAGIC = b"SQLite format 3\x00"
SQLITE_MIN_BYTES = 512

#: What the audit says that this does not hold a test to: I5, the triggers' text.
NOT_HELD = frozenset({blobstore.TRIGGER_MISSING, blobstore.TRIGGER_CHANGED})

#: The key of ``ConnectionPoolEntry.info`` under which the file of a connection is kept (``""``
#: for a database in memory, ``None`` for a connection that is not SQLite's).
CONNECTION_FILE = "pyx_blob_audit_file"
_UNKNOWN = object()

#: Why a database is not audited; the run's summary says each, with how many.
WITHOUT_STORE = "without the blob store"
OUTSIDE_TREE = "outside pytest's temp tree"
GONE = "gone when the test ended"
NO_DATABASE = "empty, or not SQLite's"
UNREADABLE = "SQLite cannot read it"
LOCKED = "another connection holds it locked"

#: How long the reclaim waits for a write lock that a connection of the test is holding. The
#: application waits 5 s for a busy server; this runs when the test is over.
RECLAIM_WAIT_MS = 1000

#: The most files the scan of a test's directory looks at.
SCAN_LIMIT = 50_000

_OUTCOMES = pytest.StashKey[dict[str, str]]()


@dataclass
class _Used:
    """What one test used: the files its connections were on, its connections to databases in
    memory, and the databases in memory already copied to a file (their last connection closed)."""

    files: set[str] = field(default_factory=set)
    memory: dict[int, sqlite3.Connection] = field(default_factory=dict)
    copies: list[Path] = field(default_factory=list)


@dataclass(frozen=True)
class _Database:
    path: Path
    label: str
    #: How it was found: ``events``, ``scan``, ``events and scan``, or ``memory``.
    via: str


@dataclass
class _Checked:
    """What a database came to: why it was not audited, or its report; what the reclaim did."""

    skipped: str = ""
    detail: str = ""
    report: blobstore.AuditReport | None = None
    reclaimed: blobstore.Reclaimed | None = None
    held_back: str = ""


def _plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}{'' if count == 1 else 's'}"


def _file_of(connection: sqlite3.Connection) -> str | None:
    """The file a SQLite connection is on, absolute (``""``: a database in memory or a private
    temporary one); ``None`` if it cannot say."""
    try:
        row = connection.execute("PRAGMA database_list").fetchone()
    except sqlite3.Error:
        return None
    return str(row[2]) if row else None


def _is_a_database(path: str | Path) -> bool:
    """Whether ``path`` is a regular file of at least a page that starts with SQLite's magic (a
    link is not followed; an empty file, which is what an engine that never wrote makes, is not)."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size < SQLITE_MIN_BYTES:
            return False
        with open(path, "rb") as file:
            return file.read(len(SQLITE_MAGIC)) == SQLITE_MAGIC
    except OSError:
        return False


def _scan(directory: Path) -> Iterator[str]:
    """The files under ``directory`` that can be databases (not a ``-wal``, ``-shm`` or
    ``-journal``); no more than :data:`SCAN_LIMIT` of them are looked at."""
    seen = 0
    for folder, _dirs, names in os.walk(directory):
        for name in names:
            seen += 1
            if seen > SCAN_LIMIT:
                return
            if not name.endswith(("-wal", "-shm", "-journal")):
                yield os.path.join(folder, name)


def _reason_of(marker: pytest.Mark) -> str | None:
    """The reason a ``no_blob_audit`` marker carries (``reason=`` or the one positional argument),
    or ``None`` if it carries none worth the name."""
    reason = marker.kwargs.get("reason", marker.args[0] if marker.args else None)
    if isinstance(reason, str) and len(reason.strip()) >= MIN_REASON:
        return reason.strip()
    return None


def _wait_a_little(connection: Any, _record: Any) -> None:
    connection.execute(f"PRAGMA busy_timeout={RECLAIM_WAIT_MS}")


def _reclaim(url: str) -> blobstore.Reclaimed:
    """The reclaim of the server's own (``blobstore.reclaim``: exact, whole), through the writing
    engine the application makes."""
    engine = create_db_engine(url)
    event.listen(engine, "connect", _wait_a_little)  # (after the application's own: it overrides)
    try:
        return blobstore.reclaim(create_session_factory(engine))
    finally:
        engine.dispose()


def _check(path: Path) -> _Checked:
    """A reclaim on the database at ``path``, if there is garbage, and then the audit.

    The first look is the read-only engine's, which writes nothing and cannot (a database without
    the blob store is left as it is). Only a database with garbage is written to, by the reclaim.
    """
    url = f"sqlite+pysqlite:///{path}"
    engine = create_read_only_engine(url)
    try:
        read = create_read_session_factory(engine)
        try:
            with read() as session:
                missing = blobstore.missing_schema(session)
                garbage = None if missing else blobstore.garbage_state(session)
            if missing:
                return _Checked(skipped=WITHOUT_STORE, detail=", ".join(missing[:4]))
            reclaimed = None
            held_back = ""
            if garbage is not None and garbage.blobs:
                try:
                    reclaimed = _reclaim(url)
                except sa_exc.OperationalError as error:
                    why = str(error.orig or error).splitlines()[0]
                    held_back = f"the reclaim could not run ({why})"
            with read() as session:
                report = blobstore.audit(session)
        except sa_exc.DatabaseError as error:
            # (an IntegrityError is the reclaim refused by the store's own rules: not the file's)
            if isinstance(error, sa_exc.IntegrityError):
                raise
            message = str(error.orig or error).splitlines()[0]
            if "locked" in message or "busy" in message:
                return _Checked(skipped=LOCKED, detail=message)
            return _Checked(skipped=UNREADABLE, detail=message)
        return _Checked(report=report, reclaimed=reclaimed, held_back=held_back)
    finally:
        engine.dispose()


def _violations(report: blobstore.AuditReport, *, reclaimed: bool) -> list[str]:
    """The lines of what the audit found that a test is held to: its findings (but the triggers'
    text), and, after a reclaim, garbage that no count explains."""
    findings = [f for f in report.findings if f.code not in NOT_HELD]
    lines = [finding.line() for finding in findings]
    counted_low = sum(f.count for f in findings if f.code == blobstore.REFS_TOO_LOW)
    unexplained = report.garbage_blobs - counted_low
    if reclaimed and unexplained > 0:
        lines.append(
            f"VIOLATION garbage_after_reclaim (blob): {unexplained} -- {report.garbage_bytes:,} "
            "bytes of blobs that no row refers to are left after a reclaim."
        )
    return lines


class _BlobAudit:
    """What the autouse fixtures and the pool events share: the test being run, the places that may
    be opened, and the figures of the run."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.current: _Used | None = None
        #: Where a database may be opened (pytest's temp tree), and where a database in memory is
        #: copied to.
        self.root: Path | None = None
        self.scratch: Path | None = None
        self.copied = 0
        #: What was said of a database already, so a database that tests share is reported once.
        self.reported: dict[str, str] = {}
        # --- the figures of the run
        self.tests = 0
        self.audited_tests = 0
        self.audits = 0
        self.found_by: Counter[str] = Counter()
        self.reclaimed_blobs = 0
        self.reclaimed_bytes = 0
        self.reclaim_runs = 0
        self.not_audited: dict[str, dict[str, str]] = {}
        self.held_back: dict[str, str] = {}
        self.opted_out: dict[str, str] = {}
        #: Seconds the guard took (wall clock and the calling thread's processor time): what it
        #: does when a test ends, and in the pool events.
        self.seconds = 0.0
        self.cpu_seconds = 0.0
        self.hook_seconds = 0.0

    # ------------------------------------------------------------------ the session
    def start(self, tmp_path_factory: pytest.TempPathFactory) -> None:
        self.root = Path(os.path.realpath(tmp_path_factory.getbasetemp()))
        self.scratch = tmp_path_factory.mktemp("blob-audit")
        for name, listener in (
            ("connect", _on_connect),
            ("checkout", _on_checkout),
            ("close", _on_close),
        ):
            if not event.contains(Pool, name, listener):
                event.listen(Pool, name, listener)

    def stop(self) -> None:
        for name, listener in (
            ("connect", _on_connect),
            ("checkout", _on_checkout),
            ("close", _on_close),
        ):
            if event.contains(Pool, name, listener):
                event.remove(Pool, name, listener)
        self.current = None
        if self.scratch is not None:
            shutil.rmtree(self.scratch, ignore_errors=True)

    # ------------------------------------------------------------------ the pool events
    def used(self, connection: Any, record: Any) -> None:
        """A connection was made or checked out: the test is using what it is on."""
        run = self.current
        if run is None:
            return
        begun = time.perf_counter()
        file = record.info.get(CONNECTION_FILE, _UNKNOWN)
        if file is _UNKNOWN:  # (made before the events were put on)
            file = _file_of(connection) if isinstance(connection, sqlite3.Connection) else None
            record.info[CONNECTION_FILE] = file
        if file:
            run.files.add(file)
        elif file == "":
            with self.lock:
                run.memory[id(connection)] = connection
        self.hook_seconds += time.perf_counter() - begun

    def connected(self, connection: Any, record: Any) -> None:
        record.info[CONNECTION_FILE] = (
            _file_of(connection) if isinstance(connection, sqlite3.Connection) else None
        )
        self.used(connection, record)

    def closing(self, connection: Any, record: Any) -> None:
        """The pool is about to close a connection: a database in memory goes with it, so it is
        copied to a file now."""
        run = self.current
        if run is None or record.info.get(CONNECTION_FILE) != "":
            return
        with self.lock:
            held = run.memory.pop(id(connection), None)
        if held is not None:
            copy = self.copy_of(connection)
            if copy is not None:
                run.copies.append(copy)

    def copy_of(self, connection: sqlite3.Connection) -> Path | None:
        """A database in memory as a file of the scratch directory (SQLite's backup), or ``None``
        if SQLite will not (the connection is closed, or belongs to another thread)."""
        if self.scratch is None:
            return None
        with self.lock:
            self.copied += 1
            path = self.scratch / f"memory-{self.copied}.sqlite"
        try:
            target = sqlite3.connect(path)
            try:
                connection.backup(target)
            finally:
                target.close()
        except sqlite3.Error:
            path.unlink(missing_ok=True)
            return None
        return path

    # ------------------------------------------------------------------ a test
    def begin(self) -> _Used:
        run = _Used()
        self.tests += 1
        self.current = run
        return run

    def finish(self, item: pytest.Item, tmp_path: Path, run: _Used) -> str:
        """The end of the test: the text of its failure, or ``""``."""
        self.current = None
        started, cpu_started = time.perf_counter(), time.thread_time()
        try:
            marker = item.get_closest_marker(NO_BLOB_AUDIT)
            if marker is not None:
                self.opted_out[item.nodeid] = _reason_of(marker) or ""
                return ""
            if item.stash.get(_OUTCOMES, {}).get("call") != "passed":
                return ""
            return self.audit(run, tmp_path)
        finally:
            for copy in run.copies:
                copy.unlink(missing_ok=True)
            run.copies.clear()
            run.memory.clear()
            self.seconds += time.perf_counter() - started
            self.cpu_seconds += time.thread_time() - cpu_started

    def inside(self, real: str) -> bool:
        return self.root is not None and Path(real).is_relative_to(self.root)

    def name_of(self, path: str | Path, tmp_path: Path) -> str:
        real = Path(os.path.realpath(path))
        for base in (Path(os.path.realpath(tmp_path)), self.root):
            if base is not None and real.is_relative_to(base):
                return str(real.relative_to(base))
        return str(real)

    def databases_of(self, run: _Used, tmp_path: Path) -> list[_Database]:
        """The databases the test made, as files in pytest's temp tree, by label."""
        for connection in list(run.memory.values()):  # (still open: copied before the test's goes)
            copy = self.copy_of(connection)
            if copy is not None:
                run.copies.append(copy)
        vias: dict[str, set[str]] = {}
        labels: dict[str, str] = {}

        def consider(path: str | Path, via: str, label: str | None = None) -> None:
            if not _is_a_database(path):
                if via == "events":  # (a file a connection was on: where is it now?)
                    why = NO_DATABASE if os.path.lexists(path) else GONE
                    self.not_audited.setdefault(why, {})[str(path)] = ""
                return
            real = os.path.realpath(path)
            if not self.inside(real):
                self.not_audited.setdefault(OUTSIDE_TREE, {})[real] = ""
                return
            vias.setdefault(real, set()).add(via)
            labels.setdefault(real, label or self.name_of(real, tmp_path))

        for file in sorted(run.files):
            consider(file, "events")
        for number, copy in enumerate(run.copies, 1):
            consider(copy, "memory", f"in-memory database {number}")
        for path in _scan(tmp_path):
            consider(path, "scan")
        return sorted(
            (
                _Database(Path(real), labels[real], " and ".join(sorted(via)))
                for real, via in vias.items()
            ),
            key=lambda database: database.label,
        )

    def audit(self, run: _Used, tmp_path: Path) -> str:
        failures: list[str] = []
        audited = False
        for database in self.databases_of(run, tmp_path):
            checked = _check(database.path)
            if checked.skipped:
                self.not_audited.setdefault(checked.skipped, {})[str(database.path)] = (
                    checked.detail
                )
                continue
            report = checked.report
            assert report is not None
            audited = True
            self.audits += 1
            self.found_by[database.via] += 1
            if checked.reclaimed is not None:
                self.reclaim_runs += 1
                self.reclaimed_blobs += checked.reclaimed.blobs
                self.reclaimed_bytes += checked.reclaimed.bytes
            if checked.held_back:
                self.held_back[str(database.path)] = checked.held_back
            lines = _violations(report, reclaimed=not checked.held_back)
            key = str(database.path)
            if not lines:
                self.reported.pop(key, None)
                continue
            said = "\n".join(lines)
            if self.reported.get(key) == said:
                continue  # (a database that tests share: said once, at the test that did it)
            self.reported[key] = said
            stats = report.lines()[:2]
            failures.append(
                "\n".join([f"{database.label}:", *("  " + t for t in (*stats, *lines))])
            )
        self.audited_tests += audited
        if not failures:
            return ""
        return (
            "blob store audit: a database this test made is not in order after "
            "a reclaim\n\n"
            + "\n\n".join(failures)
            + "\n\nA test that breaks the store's counts on purpose says so and why: "
            f'@pytest.mark.{NO_BLOB_AUDIT}(reason="...").'
        )

    # ------------------------------------------------------------------ the summary
    def summary(self) -> list[str]:
        lines: list[str] = []
        if self.audits:
            databases = _plural(self.audits, "database")
            tests = _plural(self.audited_tests, "test")
            if self.reclaim_runs:
                blobs = _plural(self.reclaimed_blobs, "blob")
                reclaim = f"reclaimed {blobs} ({self.reclaimed_bytes:,} bytes)"
            else:
                reclaim = "nothing to reclaim"
            took = self.seconds + self.hook_seconds
            cpu = self.cpu_seconds + self.hook_seconds
            each = 1000 * took / max(self.tests, 1)
            found = ", ".join(f"{via} {n:,}" for via, n in self.found_by.most_common())
            lines.append(f"audited {databases} in {tests} (found by {found}); {reclaim}")
            lines.append(
                f"took {took:.2f} s ({cpu:.2f} s of processor, {self.hook_seconds:.2f} s of it in "
                f"the pool events) in all, {each:.2f} ms a test of {self.tests:,}"
            )
        for why, databases in sorted(self.not_audited.items()):
            example = next((d for d in databases.values() if d), "")
            lines.append(
                f"not audited ({why}): {_plural(len(databases), 'database')}"
                + (f", e.g. {example}" if example else "")
            )
        for path, why in sorted(self.held_back.items()):
            lines.append(f"not reclaimed: {path}: {why}")
        if self.opted_out:
            lines.append(f"opted out: {_plural(len(self.opted_out), 'test')}, for these reasons:")
            for reason, count in sorted(Counter(self.opted_out.values()).items()):
                lines.append(f"  {count} x {reason}")
        return lines


_AUDIT = _BlobAudit()


def _on_connect(dbapi_connection: Any, record: Any) -> None:
    _AUDIT.connected(dbapi_connection, record)


def _on_checkout(dbapi_connection: Any, record: Any, _proxy: Any) -> None:
    _AUDIT.used(dbapi_connection, record)


def _on_close(dbapi_connection: Any, record: Any) -> None:
    _AUDIT.closing(dbapi_connection, record)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Refuse a ``no_blob_audit`` marker that carries no reason: a test that opts out of the audit
    says why, and the run does not start without it."""
    refused = [
        item.nodeid
        for item in items
        if any(_reason_of(marker) is None for marker in item.iter_markers(NO_BLOB_AUDIT))
    ]
    if refused:
        listed = "\n  ".join(refused[:20])
        more = f"\n  ... and {len(refused) - 20} more" if len(refused) > 20 else ""
        raise pytest.UsageError(
            f"the marker {NO_BLOB_AUDIT} must carry a reason of at least {MIN_REASON} characters "
            f'(@pytest.mark.{NO_BLOB_AUDIT}(reason="what the test does to the store")); '
            f"without one:\n  {listed}{more}"
        )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Keep how each phase of the test went: a test that did not pass is not audited."""
    report = yield
    item.stash.setdefault(_OUTCOMES, {})[report.when or ""] = report.outcome
    return report


@pytest.fixture(scope="session", autouse=True)
def _blob_audit_events(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """The pool events that say which databases a test used, for the length of the session."""
    _AUDIT.start(tmp_path_factory)
    try:
        yield
    finally:
        _AUDIT.stop()


@pytest.fixture(autouse=True)
def _blob_store_audit(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[None]:
    """When the test has ended and its own fixtures are gone, every database it made gets a reclaim
    and then the blob store's audit (I1, I2, I4, I6); a violation fails the test, with the report.

    It depends on ``tmp_path`` so that it ends before pytest removes the test's directory, and after
    every fixture the test asked for. A test that breaks the counts on purpose opts out with
    ``@pytest.mark.no_blob_audit(reason=...)``; one that failed on its own is not audited.
    """
    run = _AUDIT.begin()
    yield
    item = request.node
    assert isinstance(item, pytest.Item)
    failure = _AUDIT.finish(item, tmp_path, run)
    if failure:
        pytest.fail(failure, pytrace=False)


def pytest_terminal_summary(terminalreporter: Any) -> None:
    lines = _AUDIT.summary()
    if lines:
        terminalreporter.section("blob store audit")
        for line in lines:
            terminalreporter.write_line(line)
    hook = schema_validation.HOOK
    if not (hook.validated or hook.empty or hook.skipped):
        return
    terminalreporter.section("EAS/EWS schema validation")
    terminalreporter.write_line(
        f"validated: {hook.validated['EAS']} EAS + {hook.validated['EWS']} EWS responses; "
        f"empty EAS bodies: {hook.empty['EAS']}; "
        f"not checked (non-200/stream): {hook.skipped['EAS']} EAS + {hook.skipped['EWS']} EWS"
    )
    if hook.unschematized:
        listing = ", ".join(f"{name} x{n}" for name, n in sorted(hook.unschematized.items()))
        terminalreporter.write_line(f"EWS bodies without an XSD (header checked only): {listing}")
    known = schema_validation.KNOWN_VIOLATIONS
    if hook.suppressed:
        for index, count in sorted(hook.suppressed.items()):
            entry = known[index]
            terminalreporter.write_line(
                f"known violation x{count}: {entry.proto} {entry.context} {entry.path} "
                f"[fix: {entry.fix}]"
            )
    unused = [e for i, e in enumerate(known) if i not in hook.suppressed]
    if unused and hook.validated:
        terminalreporter.write_line(
            f"{len(unused)} known_violations entries did not match in this run "
            "(expected on a partial run; on a full run, delete them)"
        )
