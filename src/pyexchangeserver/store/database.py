"""Engine and session construction with SQLite operational settings.

Long-poll workloads (EAS Ping held open up to ~59 min) mean many idle
connections plus serialized writes. On SQLite that calls for WAL mode (readers
don't block the writer), a ``busy_timeout`` so brief lock contention retries
instead of erroring, and enforced foreign keys.

It also requires taking transaction control away from pysqlite: by default
pysqlite starts a transaction lazily at the first DML, so SELECTs run in
autocommit and a multi-statement read (e.g. a sync delta reading items, then
tombstones, then the watermark) sees a torn view if a writer commits in between.
We disable pysqlite's implicit transactions and emit ``BEGIN IMMEDIATE`` at
transaction start, so every transaction takes a consistent snapshot up front and
writers serialize where ``busy_timeout`` applies (avoiding the WAL
snapshot-upgrade ``SQLITE_BUSY`` trap on read-then-write transactions).

The database holds every mailbox, the password hashes and the two-step secrets, so its files are
kept owner-only (mode 0600), whatever umask the process runs under: see
:func:`_keep_database_files_private`.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import URL, Connection, Engine, create_engine, event, make_url, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from .changes import install_commit_hooks
from .models import Base, ServerSetting

logger = logging.getLogger(__name__)

#: Unix permission bits exist here. On Windows a file's privacy comes from the ACL of its
#: directory, and ``chmod`` only flips the read-only flag.
_UNIX_MODES = os.name == "posix"

#: What SQLite keeps beside a database in WAL mode: the log and its shared-memory index.
_COMPANION_SUFFIXES = ("-wal", "-shm")

#: The permission bits of the file's group and of everyone else.
_GROUP_OTHER = 0o077
#: How long a connection waits for the write lock before "database is locked". Every transaction
#: takes the lock up front (BEGIN IMMEDIATE), so a burst of requests queues behind each other: a
#: Mac's first sync of a large folder sends several syncs and 400-item GetItems at once, each a
#: few seconds on a one-CPU host, and at 5 s the last in the queue failed with HTTP 500. Clients
#: wait a minute or more for an answer; a request that waits is better than one that fails.
BUSY_TIMEOUT_MS = 30_000
#: A commit is on the disk when it returns (``FULL``), not up to half a minute later (``NORMAL``, in
#: WAL mode). What the server says next is a promise: a mail server that is told 250 forgets the
#: message, and a device that is given a sync key never asks again for what lies before it. When the
#: machine lost its power or was reset, the commits of the last seconds were gone after they had
#: been answered: mail that nobody would send again, and the numbers of the lost messages went to
#: the next ones, which the devices passed over. It costs one sync of the log per commit, some
#: five milliseconds on a small virtual machine.
SYNCHRONOUS = "FULL"


def _database_file_name(url: URL) -> str | None:
    """The file a SQLite URL names, absolute; ``None`` for a memory database or a ``file:`` URI.

    Made absolute now, as the driver does when the engine is created, so a later ``chdir`` moves
    neither.
    """
    name = url.database
    if not name or name == ":memory:" or name.startswith("file:"):
        return None
    return os.path.abspath(name)


def _tighten_to_owner(file: Path) -> None:
    """Take the group and other permission bits off ``file``, if it is a file that has any.

    One warning line per file changed: its name and its old mode, never its contents. A file
    that cannot be changed (not ours, a read-only mount) is reported the same way and left as it
    is: a server that starts with a warning beats one that refuses over a hardening step.
    """
    try:
        info = file.lstat()
    except OSError:
        return  # not made yet: SQLite creates the -wal and -shm when a connection needs them
    mode = stat.S_IMODE(info.st_mode)
    if not stat.S_ISREG(info.st_mode) or not mode & _GROUP_OTHER:
        return
    owner_only = mode & ~_GROUP_OTHER
    try:
        file.chmod(owner_only)
    except FileNotFoundError:
        return  # removed since (another process closed its last connection)
    except OSError as exc:
        logger.warning(
            "database file %s is mode %04o, open to other accounts, and could not be tightened: %s",
            file,
            mode,
            exc,
        )
    else:
        logger.warning(
            "database file %s was mode %04o, open to other accounts: tightened to %04o",
            file,
            mode,
            owner_only,
        )


def _tighten_database_files(name: str) -> None:
    """Make the database called ``name``, and the files SQLite keeps beside it, owner-only.

    A database that does not exist yet is created empty with mode 0600; SQLite opens that as a
    new database. It gives the ``-wal`` and ``-shm`` files it makes later the mode of the main
    file (its unix VFS copies ``st_mode & 0777``), so they are born 0600 too. A database found
    with group or other access (made by a server before this check, restored from a backup,
    copied in by hand) is tightened, and so are the ``-wal`` / ``-shm`` an earlier process left
    behind: SQLite never changes the mode of a file it finds. Only paths are used, never a
    descriptor on an existing database file: closing one releases the POSIX locks SQLite holds
    on it in this process.
    """
    path = Path(os.path.realpath(name))  # as SQLite: a symlinked database keeps its -wal beside it
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    except OSError:
        return  # no such directory and the like: SQLite reports it when it opens the file
    else:
        os.close(fd)
    for file in (path, *(path.with_name(path.name + suffix) for suffix in _COMPANION_SUFFIXES)):
        _tighten_to_owner(file)


def _keep_database_files_private(engine: Engine) -> None:
    """Keep the database and its -wal / -shm files owner-only.

    SQLite makes them at the process umask, 0644 under the systemd unit, so any local account
    that can reach the directory could read every mailbox, the password hashes and the two-step
    secrets. Before each new connection, and so before SQLite touches the file, the files are
    created or tightened by :func:`_tighten_database_files`: a new database is private from its
    first byte, and an old one is repaired by the next start. The umask is left alone. It is
    process-wide, so changing it would catch the files other threads create meanwhile; the mode
    is set on the file instead. A memory database has no file, and Windows no permission bits.
    """
    name = _database_file_name(engine.url)
    if name is None or not _UNIX_MODES:
        return

    @event.listens_for(engine, "do_connect")
    def _tighten(_dialect, _connection_record, _cargs, _cparams):  # noqa: ANN001, ANN202
        _tighten_database_files(name)  # returns None: the connection is made as usual


def _apply_sqlite_pragmas(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection, _connection_record):  # noqa: ANN001, ANN202
        # Take transaction control away from pysqlite (no implicit BEGIN).
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        cursor.execute(f"PRAGMA synchronous={SYNCHRONOUS}")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _begin_immediate(connection):  # noqa: ANN001, ANN202
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def _stop_when_the_transaction_is_lost(engine: Engine) -> None:
    """Once SQLite has taken a transaction back, make every further statement and the commit fail.

    A statement that meets a full disk, an I/O error or no memory can cost the whole transaction and
    not only itself, one that reads too (it may be the one that has to write a changed page to the
    log to make room in the cache). Whoever takes its error as no reason to stop, as the look for
    garbage and the sync window do (one item whose end cannot be worked out is kept in it), would go
    on without a transaction: what came next was stored statement by statement, the driver's
    ``commit()`` had nothing to do and said nothing, and the client was told that all of it was
    stored. About two microseconds a statement.
    """

    def check(connection: Connection, statement: str) -> None:
        driver = connection.connection.dbapi_connection
        if connection.in_transaction() and not getattr(driver, "in_transaction", True):
            lost = sqlite3.OperationalError("an earlier error has ended this transaction")
            raise OperationalError(statement, None, lost)

    @event.listens_for(engine, "before_cursor_execute")
    def _before_a_statement(connection, _cursor, statement, _parameters, _context, _many):  # noqa: ANN001, ANN202
        check(connection, statement)

    @event.listens_for(engine, "commit")
    def _before_the_commit(connection):  # noqa: ANN001, ANN202
        check(connection, "COMMIT")


def _apply_sqlite_read_only_pragmas(engine: Engine) -> None:
    """The pragmas of a connection that must never write (see :func:`create_read_only_engine`).

    ``journal_mode`` is not set here: WAL is a property of the database file, which the writing
    engine has already put in WAL mode, and changing the mode is a write. The transaction starts
    with a plain deferred ``BEGIN`` -- not ``BEGIN IMMEDIATE`` -- so it never asks for the write
    lock, yet every statement of the transaction still reads the one snapshot taken at its first
    read (pysqlite's own implicit transactions are off, as for the writing engine).

    ``foreign_keys`` is on here too, though nothing on this engine writes: it is on for every
    connection the application opens (the blob store's references are foreign keys, and a
    connection that could delete a blob without the check would be the one that loses a message),
    so the rule has no exception to remember.
    """

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection, _connection_record):  # noqa: ANN001, ANN202
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA query_only=ON")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _begin_deferred(connection):  # noqa: ANN001, ANN202
        connection.exec_driver_sql("BEGIN")


def create_db_engine(url: str, *, echo: bool = False) -> Engine:
    """Create an :class:`Engine`, applying SQLite pragmas when applicable.

    ``check_same_thread=False`` lets pooled SQLite connections cross threads (the
    async transport runs store work in a thread executor); this is safe because
    the pool hands out one connection at a time and writes are serialized by
    BEGIN IMMEDIATE.

    A SQLite database file is created owner-only, and one found with group or other access is
    tightened (with a logged warning): see :func:`_keep_database_files_private`.
    """
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    engine = create_engine(url, echo=echo, connect_args=connect_args)
    if engine.dialect.name == "sqlite":
        _keep_database_files_private(engine)
        _apply_sqlite_pragmas(engine)
        _stop_when_the_transaction_is_lost(engine)
    return engine


def create_read_only_engine(url: str, *, echo: bool = False, uri: bool = False) -> Engine:
    """A second engine for pure reads (the web UI's; EAS's sign-in check and send preparation),
    beside :func:`create_db_engine`'s.

    Deferred ``BEGIN``, ``PRAGMA query_only=ON`` (any write fails), and no ``BEGIN IMMEDIATE``
    hook, so its transactions never take the write lock the EAS, EWS and SMTP writers need and a
    long read does not block them (WAL lets readers run beside the writer). Create the writing
    engine and its schema first: this one never creates or alters anything.
    """
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    if uri and url.startswith("sqlite"):
        # URI mode, asked for on the connection: a ``file:`` URI given to ATTACH is read as one only
        # then, and SQLite builds that leave URIs off by default (python-build-standalone's) do not.
        connect_args["uri"] = True
    engine = create_engine(url, echo=echo, connect_args=connect_args)
    if engine.dialect.name == "sqlite":
        _apply_sqlite_read_only_pragmas(engine)
    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    # After a commit that changed a mailbox, tell whoever registered with `add_commit_listener`
    # (the long-polls: EAS Ping, EWS streaming). See store/changes.py.
    install_commit_hooks(factory)
    return factory


def create_read_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Sessions over a ``read_only`` engine: no commit listener (a read-only session never
    changes a mailbox, so there is nothing to publish)."""
    return sessionmaker(bind=engine, expire_on_commit=False)


def init_schema(engine: Engine) -> None:
    """Create all tables. (A migration tool replaces this once schema stabilises.)"""
    Base.metadata.create_all(engine)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Transactional session scope: commit on success, roll back on error."""
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def read_setting_rows(database_url: str) -> list[tuple[str, str]]:
    """Every ``(key, value)`` of the ``server_setting`` table, read without writing anything.

    Used before the real configuration exists. A database file that is not there yet, or has no
    ``server_setting`` table yet (before the first start of this release), gives ``[]``. It reads
    through :func:`create_read_only_engine` (``query_only``, a deferred ``BEGIN``, no journal-mode
    change, no tightening of the file's mode), never the writing engine, whose pragmas would switch
    a database nobody has migrated to WAL: a database found as it is stays, byte for byte, as it is.
    """
    url = make_url(database_url)
    if url.get_backend_name() == "sqlite":
        name = url.database
        if not name or name == ":memory:" or not Path(name).exists():
            return []
    engine = create_read_only_engine(database_url)
    try:
        with Session(engine) as session:
            return [(r.key, r.value) for r in session.scalars(select(ServerSetting))]
    except OperationalError:
        return []
    finally:
        engine.dispose()
