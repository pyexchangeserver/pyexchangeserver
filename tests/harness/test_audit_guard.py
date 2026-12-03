"""Every database a test made is audited when the test ends.

The blob store's counts are kept by SQLite triggers, so every path keeps them, the ones nobody
remembers included. This guard makes the suite prove it: ``tests/conftest.py`` has an
autouse fixture that, when a test has ended and its own fixtures are gone, runs a reclaim on every
database the test made and then ``blobstore.audit``: I1 (``refs`` is the number of rows that refer
to the blob), I2 (every reference exists; one ``blob_data`` row for each blob and the reverse; the
sizes), I4 (``mime_len`` is the length of the head and of the body) and I6 (no garbage is left
after the reclaim). A violation fails the test that ran the path, with the audit's report.

What is held here, each by running a project of its own under ``pytester`` (a subprocess, with this
suite's own ``conftest.py``, so that what fails fails for the reason given):

* a test that bumps ``refs`` by SQL, or deletes a ``blob_data`` row under a reference, or counts a
  referred-to blob at zero, or leaves a reference to a blob that is not there, fails at its end with
  the audit's report; one that leaves garbage a reclaim can take passes, and the reclaim has taken
  it (and with a reclaim that takes nothing, the garbage left is I6 and fails it);
* **every kind of database is found**: a file under the test's ``tmp_path`` (by the scan of it,
  whoever made it: a subprocess, a copy), a file elsewhere in pytest's temp tree (by the engine
  events: a module-scoped fixture's), a database an in-process server opens, and an in-memory one
  (copied when its last connection closes, or at the end of the test if it is still open);
* **nothing that is not the test's is opened**: a database outside pytest's temp tree, and
  ``tests/fixtures/legacy_world.sqlite`` read in place, are never audited, never touched, and no
  ``-wal`` or ``-shm`` appears beside them;
* a database without the blob store (an older schema made on purpose) is skipped, and the run says
  so; so are a file that was removed before the test ended and one that holds no database;
* the opt-out marker ``no_blob_audit`` carries a reason, or it is refused;
* a test that failed on its own is not audited again, and a database that several tests share is
  reported once, at the test that broke it.

Each of these runs a project under ``pytester``: about five seconds each on a loaded box.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import xml.etree.ElementTree as ET
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

TESTS = Path(__file__).resolve().parents[1]
CONFTEST = TESTS / "conftest.py"
FIXTURES = TESTS / "fixtures"

# --------------------------------------------------------------------------- #
# The projects the tests run
# --------------------------------------------------------------------------- #

#: What the inner tests share: a store with a message and a file in it, in the form the blob store
#: keeps them (the Core statements of 2b-02's helpers), and the ways to spoil a count.
HELPERS = r'''
"""What the inner tests share."""

import sqlite3
from contextlib import closing

from sqlalchemy import text

from pyexchangeserver.store import blobstore, session_scope
from blob_schema_support import add_attachment, add_item, make_db, seed_world

HEAD = b"Subject: a message\r\n\r\n"
BODY = b"the body of the message " * 40
FILE = b"the content of a file " * 30


def store_a_message(factory):
    """An item with a body and a file; the id of the item."""
    with session_scope(factory) as session:
        world = seed_world(session)
        body = blobstore.put(session, BODY)
        item = add_item(
            session, world, mime_head=HEAD, mime_body_id=body, mime_len=len(HEAD) + len(BODY)
        )
        add_attachment(session, item, blob_id=blobstore.put(session, FILE))
    return item


def sql(factory, statement):
    """One statement through the application's engine."""
    with session_scope(factory) as session:
        session.execute(text(statement))


def sqlite_sql(path, statement):
    """One statement through a plain connection (foreign keys off, as SQLite's default is)."""
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute(statement)


BUMP = "UPDATE blob SET refs = refs + 3 WHERE id = (SELECT min(id) FROM blob)"
LOSE_THE_BYTES = "DELETE FROM blob_data WHERE blob_id = (SELECT min(blob_id) FROM blob_data)"
COUNT_ZERO = "UPDATE blob SET refs = 0"
DANGLE = "UPDATE item SET mime_body_id = 999999"
'''

#: One spoiled count on a database in the test's own ``tmp_path``, for each way the audit can say
#: no (I1 high, I2 bytes, I1 low, I2 reference), and the clean ones.
BREAKS = r"""
from guarded import (
    BUMP,
    COUNT_ZERO,
    DANGLE,
    LOSE_THE_BYTES,
    make_db,
    sql,
    sqlite_sql,
    store_a_message,
)


def test_bumps_refs(tmp_path):
    db = make_db(tmp_path)
    store_a_message(db.factory)
    sql(db.factory, BUMP)
    db.engine.dispose()


def test_loses_the_bytes_under_a_reference(tmp_path):
    db = make_db(tmp_path)
    store_a_message(db.factory)
    sql(db.factory, LOSE_THE_BYTES)
    db.engine.dispose()


def test_counts_a_referred_to_blob_at_zero(tmp_path):
    db = make_db(tmp_path)
    store_a_message(db.factory)
    sql(db.factory, COUNT_ZERO)
    db.engine.dispose()


def test_leaves_a_reference_to_nothing(tmp_path):
    db = make_db(tmp_path)
    store_a_message(db.factory)
    db.engine.dispose()
    sqlite_sql(db.path, DANGLE)


def test_keeps_the_store_in_order(tmp_path):
    db = make_db(tmp_path)
    store_a_message(db.factory)
    db.engine.dispose()
"""

#: Garbage a reclaim can take: a message deleted (its body and its file at no reference), and a blob
#: stored that nothing ever referred to.
GARBAGE = r"""
from sqlalchemy import text

from guarded import make_db, sql, store_a_message
from pyexchangeserver.store import blobstore, session_scope


def test_leaves_garbage_a_reclaim_can_take(tmp_path):
    db = make_db(tmp_path)
    store_a_message(db.factory)
    sql(db.factory, "DELETE FROM attachment")
    sql(db.factory, "DELETE FROM item")
    with session_scope(db.factory) as session:
        blobstore.put(session, b"stored and never referred to")
        garbage = session.execute(text("SELECT count(*) FROM blob WHERE refs = 0")).scalar_one()
    assert garbage == 3, "the test itself leaves three blobs at no reference"
    db.engine.dispose()
"""

#: A reclaim that takes nothing (a plugin of the inner project, put on with ``-p``): garbage is
#: then left after it, which is the audit's I6 -- what a reclaim that stopped working would do.
BROKEN_RECLAIM = r"""
from pyexchangeserver.store import blobstore


def broken(factory, **options):
    return blobstore.Reclaimed(0, 0, 0, ())


blobstore.reclaim = broken
"""

#: Marked tests: both spellings of the reason.
MARKED = r"""
import pytest

from guarded import BUMP, make_db, sql, store_a_message


def spoil(tmp_path):
    db = make_db(tmp_path)
    store_a_message(db.factory)
    sql(db.factory, BUMP)
    db.engine.dispose()


@pytest.mark.no_blob_audit(reason="bumps a count on purpose, to see what the audit says of it")
def test_marked_with_a_keyword(tmp_path):
    spoil(tmp_path)


@pytest.mark.no_blob_audit("spoils a count on purpose, to see what the audit says of it")
def test_marked_with_a_positional_reason(tmp_path):
    spoil(tmp_path)


def test_not_marked(tmp_path):
    spoil(tmp_path)
"""

#: A marker without a reason, in every way of writing one.
NO_REASON = {
    "bare": "@pytest.mark.no_blob_audit",
    "called with nothing": "@pytest.mark.no_blob_audit()",
    "an empty reason": '@pytest.mark.no_blob_audit(reason="")',
    "a blank reason": '@pytest.mark.no_blob_audit(reason="   ")',
    "a positional blank": '@pytest.mark.no_blob_audit("  ")',
    "not a string": "@pytest.mark.no_blob_audit(reason=3)",
}

UNREASONED = r"""
import pytest


{marker}
def test_that_opts_out_without_saying_why():
    pass


def test_next_to_it():
    pass
"""

#: Two in-memory databases: one whose engine the test leaves open, one it disposes before it ends.
IN_MEMORY = r"""
from guarded import BUMP, sql, store_a_message
from pyexchangeserver.store import create_db_engine, create_session_factory, init_schema


def memory():
    engine = create_db_engine("sqlite+pysqlite://")
    init_schema(engine)
    return engine, create_session_factory(engine)


def test_memory_left_open():
    engine, factory = memory()
    store_a_message(factory)
    sql(factory, BUMP)


def test_memory_disposed_before_the_end():
    engine, factory = memory()
    store_a_message(factory)
    sql(factory, BUMP)
    engine.dispose()


def test_memory_in_good_order():
    engine, factory = memory()
    store_a_message(factory)
    engine.dispose()
"""

#: A database a subprocess made and the test never opened; one the test made beside its tmp_path,
#: in pytest's temp tree; and one outside the tree altogether.
PLACES = r'''
import hashlib
import subprocess
import sys
from pathlib import Path

from guarded import BUMP, make_db, sql, store_a_message

SCRIPT = """
import sys
sys.path.insert(0, sys.argv[2])
from pathlib import Path
from guarded import BUMP, make_db, sql, store_a_message
db = make_db(Path(sys.argv[1]), "child.db")
store_a_message(db.factory)
sql(db.factory, BUMP)
db.engine.dispose()
"""


def test_made_by_a_subprocess(tmp_path):
    here = str(Path(__file__).parent)
    subprocess.run([sys.executable, "-c", SCRIPT, str(tmp_path), here], check=True)
    assert (tmp_path / "child.db").exists()


def test_made_in_the_temp_tree_beyond_the_tests_tmp_path(tmp_path_factory):
    db = make_db(tmp_path_factory.mktemp("elsewhere"))
    store_a_message(db.factory)
    sql(db.factory, BUMP)
    db.engine.dispose()


def test_made_outside_the_temp_tree(request):
    db = make_db(request.config.rootpath, "outside.db")
    store_a_message(db.factory)
    sql(db.factory, BUMP)
    db.engine.dispose()
    # what the file is when the test is done with it; the project's owner compares
    digest = hashlib.sha256(db.path.read_bytes()).hexdigest()
    (request.config.rootpath / "outside.sha256").write_text(digest)
'''

#: A server's database: ``InProcessServer`` over a new file, a message stored through the server's
#: own session factory, and a count spoiled through it. The server is closed by the end of the
#: test; its engine, and the test's tmp_path, are what is left.
SERVER = r"""
from sqlalchemy import select, text

from guarded import BUMP, sql
from inprocess_server import Account, InProcessServer
from pyexchangeserver.store import Attachment, Folder, Mailbox, create_item, session_scope


async def test_server_database(tmp_path):
    async with InProcessServer(tmp_path, [Account("alice@example.com")]) as server:
        with session_scope(server.factory) as session:
            mailbox = session.scalars(select(Mailbox)).first()
            folder = session.scalars(select(Folder).where(Folder.mailbox_id == mailbox.id)).first()
            create_item(
                session,
                folder=folder,
                subject="s",
                mime_blob=b"Subject: s\r\n\r\n" + b"a body " * 100,
                attachments=[Attachment(name="f", content=b"file " * 100, size=500)],
            )
        sql(server.factory, BUMP)
"""

#: The legacy world: a copy is the test's own and is audited; the file itself is read in place the
#: way the other tests read it (read only and immutable, so that no log is made beside it), through
#: a connection of the application's own pool, which the engine events see.
FIXTURE_IN_PLACE = r"""
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy import text

from pyexchangeserver.store import create_db_engine, create_session_factory, session_scope

FIXTURE = Path(os.environ["PYX_TESTS_DIR"]) / "fixtures" / "legacy_world.sqlite"


def test_the_copy_and_the_original(tmp_path):
    copy = tmp_path / "world.db"
    shutil.copyfile(FIXTURE, copy)
    engine = create_db_engine(f"sqlite+pysqlite:///{copy}")
    with session_scope(create_session_factory(engine)) as session:
        copied = session.execute(text("SELECT count(*) FROM item")).scalar_one()
    engine.dispose()

    in_place = sa.create_engine(f"sqlite+pysqlite:///file:{FIXTURE}?mode=ro&immutable=1&uri=true")
    with in_place.connect() as connection:
        original = connection.execute(text("SELECT count(*) FROM item")).scalar_one()
    in_place.dispose()
    with closing(sqlite3.connect(f"file:{FIXTURE}?mode=ro&immutable=1", uri=True)) as connection:
        assert connection.execute("SELECT count(*) FROM item").fetchone()[0] == original
    assert copied == original > 0
"""

#: A database made on purpose with an older schema: it has no blob store at all.
OLDER_SCHEMA = r"""
import sqlite3
from contextlib import closing


def test_a_database_of_an_older_schema(tmp_path):
    with closing(sqlite3.connect(tmp_path / "older.db")) as connection:
        connection.execute("CREATE TABLE item (id INTEGER PRIMARY KEY, mime_blob BLOB)")
        connection.execute("INSERT INTO item (mime_blob) VALUES (x'00')")
        connection.commit()
"""

#: Files a connection was on that are not databases when the test ends: one the test removed, and
#: one an engine made empty (it never wrote). Neither can be audited; the run counts both.
GONE_OR_EMPTY = r"""
import sqlalchemy as sa

from guarded import BUMP, make_db, sql, store_a_message


def test_removes_its_database(tmp_path):
    db = make_db(tmp_path)
    store_a_message(db.factory)
    sql(db.factory, BUMP)
    db.engine.dispose()
    db.path.unlink()


def test_opens_an_engine_that_never_writes(tmp_path):
    # (a plain engine: the application's makes a database of the file at once, by setting WAL)
    engine = sa.create_engine(f"sqlite+pysqlite:///{tmp_path / 'empty.db'}")
    with engine.connect() as connection:
        connection.exec_driver_sql("SELECT 1")
    engine.dispose()
    assert (tmp_path / "empty.db").stat().st_size == 0
"""

#: A test that fails on its own and has spoiled a count: its own failure is its report.
FAILS_ON_ITS_OWN = r"""
from guarded import BUMP, make_db, sql, store_a_message


def test_fails_after_spoiling_a_count(tmp_path):
    db = make_db(tmp_path)
    store_a_message(db.factory)
    sql(db.factory, BUMP)
    db.engine.dispose()
    assert False, "the test's own failure"
"""

#: A database several tests share, made by a fixture of the module: the second test breaks it.
SHARED = r"""
import pytest

from guarded import BUMP, make_db, sql, store_a_message


@pytest.fixture(scope="module")
def shared(tmp_path_factory):
    db = make_db(tmp_path_factory.mktemp("shared"))
    store_a_message(db.factory)
    yield db
    db.engine.dispose()


def test_one_reads(shared):
    sql(shared.factory, "SELECT 1")


def test_two_breaks_it(shared):
    sql(shared.factory, BUMP)


def test_three_only_reads(shared):
    sql(shared.factory, "SELECT 1")
"""


# --------------------------------------------------------------------------- #
# Running a project, and what came of each of its tests
# --------------------------------------------------------------------------- #

#: The settings of the suite that matter to the guard: unknown markers are errors, a test's
#: directory is kept only when it failed, and async tests run without a mark.
INI = """\
[pytest]
addopts = --strict-markers
asyncio_mode = auto
tmp_path_retention_policy = failed
"""


@dataclass(frozen=True)
class Case:
    """What one test of a project came to. ``failure`` is the test body's; ``error`` is a fixture's,
    at set-up or tear-down: the guard's failure is an error at tear-down, like the schema
    validation's."""

    failure: str
    error: str

    @property
    def clean(self) -> bool:
        return not self.failure and not self.error


@dataclass(frozen=True)
class Project:
    """A project that was run: its exit code, its output and the outcome of each test."""

    code: int
    out: str
    cases: dict[str, Case]
    path: Path

    def case(self, name: str) -> Case:
        assert name in self.cases, f"{name} did not run: {sorted(self.cases)}\n{self.out}"
        return self.cases[name]


def outcomes(report: Path) -> dict[str, Case]:
    if not report.exists():
        return {}
    cases: dict[str, Case] = {}
    for element in ET.parse(report).getroot().iter("testcase"):
        failure = error = ""
        for child in element:
            if child.tag == "failure":
                failure += (child.get("message") or "") + (child.text or "")
            elif child.tag == "error":
                error += (child.get("message") or "") + (child.text or "")
        name = element.get("name") or ""
        old = cases.get(name)
        cases[name] = Case(
            (old.failure if old else "") + failure, (old.error if old else "") + error
        )
    return cases


#: The projects already run in this session, by their arguments and modules: the tests that read
#: different cases of one project share its run (a run is a subprocess that imports the suite's
#: whole conftest). The directory of a run stays until the session ends.
RUNS: dict[tuple[tuple[str, ...], tuple[tuple[str, str], ...]], Project] = {}


@pytest.fixture
def project(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Project]:
    """``project(*args, **modules)``: a project with this suite's own ``conftest.py`` and settings,
    ``guarded.py`` (what the inner tests share) and the modules given, run in a subprocess of its
    own with ``args`` after pytest's."""
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join(str(TESTS / d) for d in ("", "support", "device"))
    )
    monkeypatch.setenv("PYX_TESTS_DIR", str(TESTS))

    def run(*args: str, **modules: str) -> Project:
        key = (args, tuple(sorted(modules.items())))
        if key in RUNS:
            return RUNS[key]
        pytester.makeconftest(CONFTEST.read_text(encoding="utf-8"))
        pytester.makeini(INI)
        pytester.makepyfile(guarded=HELPERS, **modules)
        report = pytester.path / "report.xml"
        result = pytester.runpytest_subprocess(
            "-p",
            "no:cacheprovider",
            f"--junitxml={report}",
            f"--basetemp={pytester.path / 'bt'}",
            *args,
            timeout=300,
        )
        made = Project(
            result.ret, result.stdout.str() + result.stderr.str(), outcomes(report), pytester.path
        )
        RUNS[key] = made
        return made

    return run


# --------------------------------------------------------------------------- #
# A violation fails the test that left it
# --------------------------------------------------------------------------- #


def test_a_test_that_bumps_refs_by_sql_fails_at_its_end_with_the_audits_report(
    project: Callable[..., Project],
) -> None:
    run = project(test_inner=BREAKS)
    case = run.case("test_bumps_refs")
    assert not case.failure, "the test itself did its work: it is the end of it that fails"
    assert "blob store audit" in case.error, run.out
    assert "VIOLATION refs_too_high (blob)" in case.error, case.error
    assert "store.db" in case.error, "the report says which database"
    assert "rows that refer to a blob" in case.error, "the audit's own summary is in the report"


def test_a_test_that_deletes_a_blob_data_row_under_a_reference_fails(
    project: Callable[..., Project],
) -> None:
    case = project(test_inner=BREAKS).case("test_loses_the_bytes_under_a_reference")
    assert not case.failure
    assert "VIOLATION blob_without_data (blob)" in case.error, case.error


def test_a_referred_to_blob_counted_at_zero_is_garbage_no_reclaim_can_take_and_fails(
    project: Callable[..., Project],
) -> None:
    case = project(test_inner=BREAKS).case("test_counts_a_referred_to_blob_at_zero")
    assert not case.failure
    assert "VIOLATION refs_too_low (blob)" in case.error, case.error


def test_a_reference_to_a_blob_that_is_not_there_fails(project: Callable[..., Project]) -> None:
    case = project(test_inner=BREAKS).case("test_leaves_a_reference_to_nothing")
    assert not case.failure
    assert "VIOLATION dangling_reference (item)" in case.error, case.error


def test_a_store_in_good_order_passes(project: Callable[..., Project]) -> None:
    assert project(test_inner=BREAKS).case("test_keeps_the_store_in_order").clean


def test_a_test_that_leaves_garbage_a_reclaim_can_take_passes_and_the_reclaim_takes_it(
    project: Callable[..., Project],
) -> None:
    run = project("-o", "tmp_path_retention_policy=all", test_inner=GARBAGE)
    assert run.case("test_leaves_garbage_a_reclaim_can_take").clean, run.out
    assert "reclaimed 3 blobs" in run.out, "the run says what its reclaims did"
    # (pytest keeps a link to the latest directory of each name beside it: not a second database)
    (kept,) = (p for p in (run.path / "bt").glob("*/store.db") if not p.parent.is_symlink())
    with closing(sqlite3.connect(f"file:{kept}?mode=ro", uri=True)) as connection:
        assert connection.execute("SELECT count(*) FROM blob").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM blob_data").fetchone() == (0,)


def test_garbage_that_a_reclaim_leaves_behind_fails_the_test_as_a_wrong_count_does(
    project: Callable[..., Project],
) -> None:
    """I6: the same test that passes above, run with a reclaim that takes nothing."""
    run = project("-p", "broken_reclaim", test_inner=GARBAGE, broken_reclaim=BROKEN_RECLAIM)
    case = run.case("test_leaves_garbage_a_reclaim_can_take")
    assert not case.failure
    assert "VIOLATION garbage_after_reclaim (blob): 3" in case.error, f"{case.error!r}\n{run.out}"


# --------------------------------------------------------------------------- #
# The opt-out marker carries a reason
# --------------------------------------------------------------------------- #


def test_a_marked_test_passes_and_the_run_lists_its_reason(project: Callable[..., Project]) -> None:
    run = project(test_inner=MARKED)
    assert run.case("test_marked_with_a_keyword").clean, run.out
    assert run.case("test_marked_with_a_positional_reason").clean, run.out
    unmarked = run.case("test_not_marked")
    assert "VIOLATION refs_too_high" in unmarked.error, "the marker is the test's, not the file's"
    assert "opted out: 2 tests" in run.out, run.out
    assert "bumps a count on purpose" in run.out, "the reasons are in the summary"


@pytest.mark.parametrize("marker", NO_REASON.values(), ids=list(NO_REASON))
def test_the_marker_without_a_reason_is_refused(
    project: Callable[..., Project], marker: str
) -> None:
    run = project(test_inner=UNREASONED.replace("{marker}", marker))
    assert run.code == pytest.ExitCode.USAGE_ERROR, run.out
    assert "no_blob_audit must carry a reason" in run.out, run.out
    assert "test_inner.py::test_that_opts_out_without_saying_why" in run.out, run.out
    assert not run.cases, "nothing ran: a marker that does not say why is not a place to start"


# --------------------------------------------------------------------------- #
# Every kind of database is found
# --------------------------------------------------------------------------- #


def test_an_in_memory_database_is_audited_whether_its_engine_is_left_open_or_disposed(
    project: Callable[..., Project],
) -> None:
    run = project(test_inner=IN_MEMORY)
    for name in ("test_memory_left_open", "test_memory_disposed_before_the_end"):
        case = run.case(name)
        assert not case.failure
        assert "VIOLATION refs_too_high (blob)" in case.error, f"{name}: {case.error!r}\n{run.out}"
        assert "in-memory" in case.error, "the report says it was not a file"
    assert run.case("test_memory_in_good_order").clean, run.out


def test_a_database_made_by_a_subprocess_is_audited(project: Callable[..., Project]) -> None:
    case = project(test_inner=PLACES).case("test_made_by_a_subprocess")
    assert not case.failure
    assert "VIOLATION refs_too_high (blob)" in case.error, case.error
    assert "child.db" in case.error


def test_a_database_in_pytests_temp_tree_beyond_the_tests_tmp_path_is_audited(
    project: Callable[..., Project],
) -> None:
    case = project(test_inner=PLACES).case("test_made_in_the_temp_tree_beyond_the_tests_tmp_path")
    assert not case.failure
    assert "VIOLATION refs_too_high (blob)" in case.error, case.error
    assert "store.db" in case.error


def test_a_database_outside_pytests_temp_tree_is_never_opened(
    project: Callable[..., Project],
) -> None:
    run = project(test_inner=PLACES)
    assert run.case("test_made_outside_the_temp_tree").clean, "a file that is not the test's"
    assert "not audited (outside pytest's temp tree): 1 database" in run.out, run.out
    outside = run.path / "outside.db"
    assert hashlib.sha256(outside.read_bytes()).hexdigest() == (
        run.path / "outside.sha256"
    ).read_text(encoding="utf-8"), "the file is as the test left it"
    assert sorted(path.name for path in run.path.glob("outside.db*")) == ["outside.db"]


def test_a_servers_database_is_audited(project: Callable[..., Project]) -> None:
    run = project(test_inner=SERVER)
    case = run.case("test_server_database")
    assert not case.failure, run.out
    assert "VIOLATION refs_too_high (blob)" in case.error, f"{case.error!r}\n{run.out}"
    assert "server.db" in case.error


# --------------------------------------------------------------------------- #
# What the guard does not touch, and what it says it did not audit
# --------------------------------------------------------------------------- #


def fixtures_state() -> dict[str, tuple[int, int, str]]:
    """Every file of ``tests/fixtures``: size, modification time and digest."""
    state: dict[str, tuple[int, int, str]] = {}
    for path in sorted(FIXTURES.rglob("*")):
        if path.is_file():
            info = path.stat()
            state[path.name] = (
                info.st_size,
                info.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    return state


def test_the_fixture_leaves_tests_fixtures_unchanged(project: Callable[..., Project]) -> None:
    before = fixtures_state()
    assert "legacy_world.sqlite" in before
    run = project(test_inner=FIXTURE_IN_PLACE)
    assert run.case("test_the_copy_and_the_original").clean, run.out
    assert "audited 1 database" in run.out, "the copy is a database the test made: it is audited"
    assert fixtures_state() == before, "no file of tests/fixtures was written, and none was made"
    assert sorted(path.name for path in FIXTURES.iterdir()) == sorted(before), "no -wal, no -shm"


def test_a_database_without_the_blob_store_is_skipped_and_the_run_says_so(
    project: Callable[..., Project],
) -> None:
    run = project(test_inner=OLDER_SCHEMA)
    assert run.case("test_a_database_of_an_older_schema").clean, run.out
    assert "not audited (without the blob store): 1 database" in run.out, run.out


def test_a_file_that_is_gone_or_holds_no_database_when_the_test_ends_is_counted_not_audited(
    project: Callable[..., Project],
) -> None:
    run = project(test_inner=GONE_OR_EMPTY)
    assert run.case("test_removes_its_database").clean, run.out
    assert run.case("test_opens_an_engine_that_never_writes").clean, run.out
    assert "not audited (gone when the test ended): 1 database" in run.out, run.out
    assert "not audited (empty, or not SQLite's): 1 database" in run.out, run.out


def test_a_test_that_failed_on_its_own_is_not_audited_again(
    project: Callable[..., Project],
) -> None:
    case = project(test_inner=FAILS_ON_ITS_OWN).case("test_fails_after_spoiling_a_count")
    assert "the test's own failure" in case.failure
    assert not case.error, "its own failure is its report"


def test_a_database_several_tests_share_is_reported_once_at_the_test_that_broke_it(
    project: Callable[..., Project],
) -> None:
    run = project(test_inner=SHARED)
    assert run.case("test_one_reads").clean, run.out
    assert "VIOLATION refs_too_high (blob)" in run.case("test_two_breaks_it").error, run.out
    assert run.case("test_three_only_reads").clean, "already said, at the test that did it"
