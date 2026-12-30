"""The live SQLite database (and its -wal / -shm) is readable by every local account.

Attacker: a local unprivileged process on the box (a compromised
``rsyslogd``/``dbus``/``polkitd``, another project's non-root service). ``/root`` is mode 0711
(anyone can traverse it) and the checkout is 0755, so a file in it that is group/other readable
can be opened by any account that knows the documented path
``/var/lib/pyexchange/pyexchange.db``: all mail, the argon2 hashes, and the two-step (TOTP)
secrets, which are stored in clear.

The server creates the file with the mode SQLite gives it, 0666 minus the process umask (0022
under the systemd unit, which sets none), and nothing tightens it afterwards: ``create_db_engine``
and ``main()`` never set a mode. SQLite gives the -wal and -shm files the mode of the main file.

Secure behaviour: the files the server creates, and the ones it finds on startup, are owner-only
(no group/other bits), whatever the umask of the service is. Both tests go through ``main()`` (with
``web.run_app`` captured, as ``tests/server/test_longpoll_shutdown.py`` does), so a fix anywhere on
the startup path (``os.umask`` in ``main()``, a chmod in ``create_db_engine``) is exercised.
"""

from __future__ import annotations

import errno
import logging
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

import pyexchangeserver.store.database as store_database
from pyexchangeserver import __main__ as server_main
from pyexchangeserver.store import create_db_engine, init_schema
from pyexchangeserver.store.database import BUSY_TIMEOUT_MS
from pyexchangeserver.store.schema import ensure_schema_for

#: ``systemctl show pyexchangeserver.service -p UMask`` on the box: the unit sets none, so 0022.
SERVICE_UMASK = 0o022
DB_NAME = "ops4.db"
#: The logger the tightening warning comes from.
DB_LOGGER = "pyexchangeserver.store.database"


def _modes(directory: Path) -> dict[str, int]:
    return {
        p.name: stat.S_IMODE(p.stat().st_mode)
        for p in sorted(directory.iterdir())
        if p.name.startswith(DB_NAME)
    }


def _leaked(modes: dict[str, int]) -> dict[str, str]:
    return {name: oct(mode) for name, mode in modes.items() if mode & 0o077}


def _start_server_like_systemd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``main()`` up to ``web.run_app`` (captured): it opens the database and creates the schema."""
    for name in [n for n in os.environ if n.startswith("PYEXCHANGE_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{tmp_path / DB_NAME}")
    monkeypatch.setenv("PYEXCHANGE_HELO_NAME", "mail.example.test")
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: None)
    assert server_main.main([]) == 0


def test_ops4_a_database_the_server_creates_is_owner_only_under_the_service_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server starts on a fresh database under umask 022: no group/other bit on any of the
    database, -wal and -shm files."""
    previous = os.umask(SERVICE_UMASK)
    try:
        _start_server_like_systemd(monkeypatch, tmp_path)
        modes = _modes(tmp_path)
    finally:
        os.umask(previous)
    assert DB_NAME in modes and f"{DB_NAME}-wal" in modes, f"no WAL-mode database made: {modes}"
    leaked = _leaked(modes)
    assert not leaked, (
        f"the database files the server created under umask {SERVICE_UMASK:04o} are readable by "
        f"group/other users: {leaked} (any local account can open them through /root's 0711)"
    )


def test_ops4_a_world_readable_database_found_at_startup_is_made_owner_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live box already has a 0644 database, -wal and -shm (made before any fix): starting the
    server on it must leave them owner-only, so the next deploy repairs the box by itself."""
    db = tmp_path / DB_NAME
    previous = os.umask(SERVICE_UMASK)
    engine = create_db_engine(f"sqlite+pysqlite:///{db}")
    try:
        init_schema(engine)
        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT count(*) FROM sqlite_master").fetchall()
            conn.commit()  # the pooled connection stays open, so the -wal / -shm files stay too
        for path in tmp_path.iterdir():
            if path.name.startswith(DB_NAME):
                path.chmod(0o644)  # what the box has today
        before = _modes(tmp_path)
        assert set(before) == {DB_NAME, f"{DB_NAME}-wal", f"{DB_NAME}-shm"}, before
        assert set(before.values()) == {0o644}, before
        _start_server_like_systemd(monkeypatch, tmp_path)
        modes = _modes(tmp_path)
    finally:
        engine.dispose()
        os.umask(previous)
    leaked = _leaked(modes)
    assert not leaked, (
        f"starting the server on an existing database left it group/other readable: {leaked}"
    )


# --- Controls: what must stay as it was, and the edges of the fix ------------------------------


@contextmanager
def _umask(value: int) -> Iterator[None]:
    previous = os.umask(value)
    try:
        yield
    finally:
        os.umask(previous)


def _current_umask() -> int:
    current = os.umask(0)
    os.umask(current)
    return current


def _database_log(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == DB_LOGGER]


def _legacy_database(directory: Path) -> sqlite3.Connection:
    """A WAL-mode database as a server before this fix left it: made at the process umask (call
    this under ``_umask``), with its -wal and -shm present while the connection stays open."""
    con = sqlite3.connect(directory / DB_NAME, isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE ops4_probe (v TEXT)")
    con.execute("INSERT INTO ops4_probe VALUES ('ops4-marker')")
    return con


def test_ops4_a_database_already_owner_only_is_left_alone_with_no_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The control for the repair: the server makes the database, then restarts on it (every
    deploy). The first start has nothing to tighten (it made the files owner-only itself) and the
    second finds them so: neither logs anything, and no mode changes."""
    caplog.set_level(logging.INFO)
    with _umask(SERVICE_UMASK):
        _start_server_like_systemd(monkeypatch, tmp_path)
        first = _modes(tmp_path)
        _start_server_like_systemd(monkeypatch, tmp_path)
        second = _modes(tmp_path)
    assert set(first) == {DB_NAME, f"{DB_NAME}-wal", f"{DB_NAME}-shm"}, first
    assert set(first.values()) == {0o600}, first
    assert second == first
    assert _database_log(caplog) == []


@pytest.mark.parametrize("umask", [0o000, 0o022, 0o027, 0o077], ids=["000", "022", "027", "077"])
def test_ops4_the_files_are_owner_only_under_any_umask_and_the_umask_is_not_changed(
    umask: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mode is set on the files, not through the process umask: it holds under a umask that
    would leave them open (000), and the umask is what it was once the server has started (the
    tests call ``main()`` in the pytest process, so a changed umask would reach every later
    test and every file another thread makes)."""
    with _umask(umask):
        _start_server_like_systemd(monkeypatch, tmp_path)
        after = _current_umask()
        modes = _modes(tmp_path)
    assert after == umask
    assert set(modes) == {DB_NAME, f"{DB_NAME}-wal", f"{DB_NAME}-shm"}, modes
    assert set(modes.values()) == {0o600}, modes


def test_ops4_each_tightened_file_is_logged_once_with_its_name_and_old_mode_and_no_contents(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """One warning line per file changed, not per connection: it names the file and the mode it
    had, and carries nothing from inside the database."""
    with _umask(SERVICE_UMASK):
        legacy = _legacy_database(tmp_path)
    try:
        assert set(_modes(tmp_path).values()) == {0o644}, _modes(tmp_path)
        caplog.set_level(logging.INFO)
        engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / DB_NAME}")
        try:
            with engine.connect(), engine.connect():  # a second connection finds them tight
                pass
        finally:
            engine.dispose()
    finally:
        legacy.close()
    records = _database_log(caplog)
    messages = [r.getMessage() for r in records]
    assert [r.levelno for r in records] == [logging.WARNING] * 3, messages
    for suffix in ("", "-wal", "-shm"):
        named = os.path.realpath(tmp_path / f"{DB_NAME}{suffix}")
        assert sum(f"database file {named} was mode 0644" in m for m in messages) == 1, messages
    assert not any("ops4-marker" in m for m in messages), messages


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:", "sqlite+pysqlite:///:memory:"])
def test_ops4_a_memory_database_works_as_before_and_makes_no_file(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """No file name, so nothing to make or tighten: the engine works as it did."""
    monkeypatch.chdir(tmp_path)
    caplog.set_level(logging.INFO)
    engine = create_db_engine(url)
    try:
        init_schema(engine)
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT count(*) FROM sqlite_master").scalar() > 0
    finally:
        engine.dispose()
    assert list(tmp_path.iterdir()) == []
    assert _database_log(caplog) == []


def test_ops4_a_database_in_a_temp_directory_works_as_before(tmp_path: Path) -> None:
    """The settings of the connection are the ones the server relies on, and the files are the ones
    SQLite makes, where it makes them."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'plain.db'}")
    try:
        init_schema(engine)
        with engine.connect() as conn:
            conn.exec_driver_sql("CREATE TABLE ops4_t (v INTEGER)")
            conn.exec_driver_sql("INSERT INTO ops4_t VALUES (7)")
            conn.commit()
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT v FROM ops4_t").scalar() == 7
            pragmas = {
                name: conn.exec_driver_sql(f"PRAGMA {name}").scalar()
                for name in ("journal_mode", "foreign_keys", "busy_timeout", "synchronous")
            }
        assert pragmas == {
            "journal_mode": "wal",
            "foreign_keys": 1,
            "busy_timeout": BUSY_TIMEOUT_MS,
            "synchronous": 2,  # FULL: a commit is on the disk before anybody is told of it
        }
        assert {p.name for p in tmp_path.iterdir()} == {"plain.db", "plain.db-wal", "plain.db-shm"}
    finally:
        engine.dispose()
    assert {p.name for p in tmp_path.iterdir()} == {"plain.db"}


def test_ops4_a_database_in_a_missing_directory_fails_as_it_did(tmp_path: Path) -> None:
    """The hardening makes nothing in a directory that is not there: SQLite reports the problem
    when the first connection is made, as before."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'absent' / DB_NAME}")
    with pytest.raises(OperationalError, match="unable to open database file"):
        engine.connect()
    assert list(tmp_path.iterdir()) == []


def test_ops4_a_file_that_cannot_be_tightened_is_logged_and_start_up_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A hardening step must not stop the server: a database file owned by another account (the
    chmod refused) is reported with its mode and used as it is."""
    with _umask(SERVICE_UMASK):
        legacy = _legacy_database(tmp_path)
    real_chmod = os.chmod

    def refuse(path: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path).name == DB_NAME:
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM), str(path))
        real_chmod(path, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", refuse)
    caplog.set_level(logging.INFO)
    try:
        engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / DB_NAME}")
        try:
            init_schema(engine)
            with engine.connect() as conn:
                assert conn.exec_driver_sql("SELECT v FROM ops4_probe").scalar() == "ops4-marker"
        finally:
            engine.dispose()
    finally:
        legacy.close()
    messages = [r.getMessage() for r in _database_log(caplog)]
    named = os.path.realpath(tmp_path / DB_NAME)
    failures = [m for m in messages if "and could not be tightened" in m]
    assert len(failures) == 1, messages
    assert f"database file {named} is mode 0644," in failures[0], failures
    assert stat.S_IMODE((tmp_path / DB_NAME).stat().st_mode) == 0o644
    assert sum("tightened to 0600" in m for m in messages) == 2, messages  # the -wal and -shm


def test_ops4_where_there_are_no_permission_bits_nothing_is_touched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Windows: no file is made or changed (the stand-in switches the platform check off)."""
    monkeypatch.setattr(store_database, "_UNIX_MODES", False)
    caplog.set_level(logging.INFO)
    with _umask(SERVICE_UMASK):
        engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / DB_NAME}")
        try:
            init_schema(engine)
            made = _modes(tmp_path)
        finally:
            engine.dispose()
    assert set(made.values()) == {0o644}, made  # as SQLite makes them under umask 022
    assert _database_log(caplog) == []


def test_ops4_a_relative_database_name_means_the_file_sqlite_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The driver makes ``relative.db`` absolute when the engine is made; so does the fix, or a
    later ``chdir`` would leave a stray file where the fix looked."""
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.chdir(first)
    engine = create_db_engine("sqlite+pysqlite:///relative.db")
    monkeypatch.chdir(second)
    try:
        init_schema(engine)
        made = {p.name: stat.S_IMODE(p.stat().st_mode) for p in first.iterdir()}
    finally:
        engine.dispose()
    assert made == {"relative.db": 0o600, "relative.db-wal": 0o600, "relative.db-shm": 0o600}
    assert list(second.iterdir()) == []


def test_ops4_a_symlinked_database_is_tightened_beside_its_real_file(tmp_path: Path) -> None:
    """SQLite puts the -wal and -shm of a symlinked database beside the file it points to."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link.db"
    link.symlink_to(real / "real.db")
    with _umask(SERVICE_UMASK):
        engine = create_db_engine(f"sqlite+pysqlite:///{link}")
        try:
            init_schema(engine)
            made = {p.name: stat.S_IMODE(p.stat().st_mode) for p in real.iterdir()}
        finally:
            engine.dispose()
    assert made == {"real.db": 0o600, "real.db-wal": 0o600, "real.db-shm": 0o600}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["link.db", "real"]


def test_ops4_a_database_restored_from_a_backup_is_tightened_at_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A restore (``litestream restore``, the backup API, a ``cp``) writes the file at the
    process umask, 0644 under the unit: the next start makes it owner-only and loses nothing."""
    # A real, stamped database (what a backup of a running server is) with one probe table added.
    backup_engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'backup.db'}")
    ensure_schema_for(backup_engine, None)
    backup_engine.dispose()
    source = sqlite3.connect(tmp_path / "backup.db", isolation_level=None)
    source.execute("CREATE TABLE ops4_probe (v TEXT)")
    source.execute("INSERT INTO ops4_probe VALUES ('ops4-marker')")
    live = tmp_path / DB_NAME
    with _umask(SERVICE_UMASK):
        restored = sqlite3.connect(live, isolation_level=None)
        source.backup(restored)
        restored.close()
        source.close()
        assert stat.S_IMODE(live.stat().st_mode) == 0o644
        caplog.set_level(logging.INFO)
        _start_server_like_systemd(monkeypatch, tmp_path)
        modes = _modes(tmp_path)
    assert set(modes.values()) == {0o600}, modes
    assert [r.getMessage().split(" was mode ")[0] for r in _database_log(caplog)] == [
        f"database file {os.path.realpath(live)}"
    ]
    check = sqlite3.connect(f"file:{live}?mode=ro", uri=True)
    try:
        assert check.execute("SELECT v FROM ops4_probe").fetchall() == [("ops4-marker",)]
    finally:
        check.close()
