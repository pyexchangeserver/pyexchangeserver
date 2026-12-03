"""The read-only engine and ``dbwork``."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.store import (
    Mailbox,
    User,
    add_commit_listener,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    init_schema,
    mailbox_changed_key,
    session_scope,
)
from pyexchangeserver.web.core.dbwork import DbWork

Engines = tuple[Engine, Engine, sessionmaker[Session], sessionmaker[Session]]


@pytest.fixture
def engines(tmp_path: Path) -> Iterator[Engines]:
    url = f"sqlite+pysqlite:///{tmp_path / 'db.db'}"
    writer = create_db_engine(url)
    init_schema(writer)
    reader = create_read_only_engine(url)
    yield writer, reader, create_session_factory(writer), create_read_session_factory(reader)
    reader.dispose()
    writer.dispose()


def add_user(session: Session, address: str = "a@example.invalid") -> int:
    return create_user(session, address, "pw").id


def count_users(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(User)) or 0


# --------------------------------------------------------------------------------------------
# The read-only engine
# --------------------------------------------------------------------------------------------


def test_the_read_only_engine_reads_what_the_writer_committed(engines: Engines) -> None:
    _writer, _reader, factory, read_factory = engines
    with session_scope(factory) as session:
        add_user(session)
    with read_factory() as session:
        assert count_users(session) == 1
        assert session.scalar(select(func.count()).select_from(Mailbox)) == 1


def test_the_read_only_engine_cannot_write(engines: Engines) -> None:
    _writer, _reader, factory, read_factory = engines
    with session_scope(factory) as session:
        add_user(session)
    for statement in (
        "UPDATE user SET display_name = 'x'",
        "DELETE FROM user",
        "CREATE TABLE scratch (a integer)",
    ):
        with read_factory() as session, pytest.raises(OperationalError, match="readonly"):
            session.execute(text(statement))
    with read_factory() as session, pytest.raises(OperationalError, match="readonly"):
        session.add(User(primary_address="b@example.invalid", password_hash="x"))
        session.commit()
    with session_scope(factory) as session:
        assert count_users(session) == 1


def test_the_read_only_engine_is_query_only_and_never_asks_for_the_write_lock(
    engines: Engines,
) -> None:
    writer, reader, _factory, _read_factory = engines
    with reader.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA query_only").scalar() == 1
    with writer.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA query_only").scalar() == 0
    # Its transactions begin deferred: a write transaction on the other engine commits while a
    # read transaction of this one stays open (a BEGIN IMMEDIATE reader would block it).
    statements: list[str] = []
    from sqlalchemy import event

    @event.listens_for(reader, "before_cursor_execute")
    def record(_conn, _cursor, statement, *_rest):  # noqa: ANN001, ANN202
        statements.append(statement)

    with reader.connect() as connection:
        connection.exec_driver_sql("SELECT 1")
    assert "BEGIN" in statements and "BEGIN IMMEDIATE" not in statements


def test_the_writing_engine_is_unchanged(engines: Engines) -> None:
    writer, _reader, _factory, _read_factory = engines
    statements: list[str] = []
    from sqlalchemy import event

    @event.listens_for(writer, "before_cursor_execute")
    def record(_conn, _cursor, statement, *_rest):  # noqa: ANN001, ANN202
        statements.append(statement)

    with writer.connect() as connection:
        connection.exec_driver_sql("SELECT 1")
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    assert "BEGIN IMMEDIATE" in statements


def test_a_long_read_does_not_block_a_concurrent_writer(engines: Engines) -> None:
    _writer, _reader, factory, read_factory = engines
    with session_scope(factory) as session:
        add_user(session, "first@example.invalid")
    reading = threading.Event()
    release = threading.Event()
    seen: list[int] = []

    def long_read() -> None:
        with read_factory() as session:
            seen.append(count_users(session))  # the transaction (and its snapshot) is open
            reading.set()
            release.wait(30)
            seen.append(count_users(session))  # same snapshot: the writer's row is not visible

    reader = threading.Thread(target=long_read)
    reader.start()
    assert reading.wait(10)
    started = time.monotonic()
    with session_scope(factory) as session:  # BEGIN IMMEDIATE + commit, beside the open read
        add_user(session, "second@example.invalid")
    assert time.monotonic() - started < 2, "the writer waited for the reader"
    release.set()
    reader.join(10)
    assert seen == [1, 1]
    with read_factory() as session:
        assert count_users(session) == 2  # a new read sees the commit


# --------------------------------------------------------------------------------------------
# dbwork
# --------------------------------------------------------------------------------------------


async def test_read_and_write_run_on_their_own_threads(engines: Engines) -> None:
    _writer, _reader, factory, read_factory = engines
    dbwork = DbWork(factory, read_factory)
    names: list[str] = []

    def note_thread(_session: Session) -> int:
        names.append(threading.current_thread().name)
        return 1

    await dbwork.read(note_thread)
    await dbwork.write(note_thread)
    await dbwork.close()
    assert names and all(name.startswith("web-db") for name in names)
    assert asyncio.get_running_loop()  # the event loop thread did none of it
    assert threading.current_thread().name not in names


async def test_write_commits_and_publishes_the_post_commit_wakeup(engines: Engines) -> None:
    _writer, _reader, factory, read_factory = engines
    woken: list[frozenset[int]] = []
    remove = add_commit_listener(factory, woken.append)
    dbwork = DbWork(factory, read_factory)
    mailbox_id = await dbwork.write(
        lambda session: create_user(session, "w@example.invalid", "p").id
    )
    assert mailbox_id
    assert await dbwork.read(count_users) == 1
    assert woken and mailbox_changed_key(1)[0] in set().union(*woken)
    remove()
    await dbwork.close()


async def test_a_failing_write_rolls_back(engines: Engines) -> None:
    _writer, _reader, factory, read_factory = engines
    dbwork = DbWork(factory, read_factory)

    def fail(session: Session) -> None:
        add_user(session)
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        await dbwork.write(fail)
    assert await dbwork.read(count_users) == 0
    await dbwork.close()


async def test_a_read_cannot_write_through_dbwork(engines: Engines) -> None:
    _writer, _reader, factory, read_factory = engines
    dbwork = DbWork(factory, read_factory)
    with pytest.raises(OperationalError):
        await dbwork.read(add_user)
    await dbwork.close()


async def test_a_function_that_returns_an_orm_object_is_refused(engines: Engines) -> None:
    _writer, _reader, factory, read_factory = engines
    dbwork = DbWork(factory, read_factory)
    await dbwork.write(add_user)
    with pytest.raises(TypeError, match="ORM object"):
        await dbwork.read(lambda session: session.scalar(select(User)))
    with pytest.raises(TypeError, match="ORM object"):
        await dbwork.read(lambda session: list(session.scalars(select(User))))
    with pytest.raises(TypeError, match="ORM object"):
        await dbwork.read(lambda session: {"u": session.scalar(select(User))})
    assert await dbwork.read(lambda session: session.scalar(select(User.primary_address))) == (
        "a@example.invalid"
    )
    await dbwork.close()


async def _peak_concurrency(dbwork: DbWork, keys: list[object]) -> int:
    lock = threading.Lock()
    running = 0
    peak = 0

    def slow(_session: Session) -> None:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with lock:
            running -= 1

    await asyncio.gather(*(dbwork.read(slow, key=key) for key in keys))
    return peak


async def test_the_executor_has_four_threads(engines: Engines) -> None:
    _writer, _reader, factory, read_factory = engines
    dbwork = DbWork(factory, read_factory)
    assert await _peak_concurrency(dbwork, list(range(16))) == 4
    await dbwork.close()


async def test_one_key_never_has_more_than_its_limit_in_flight(engines: Engines) -> None:
    _writer, _reader, factory, read_factory = engines
    dbwork = DbWork(factory, read_factory, per_key_limit=2)
    assert await _peak_concurrency(dbwork, ["session-1"] * 12) == 2
    # other keys are not held back by it: two keys at two each fill the four threads
    assert await _peak_concurrency(dbwork, ["a"] * 8 + ["b"] * 8) == 4
    await dbwork.close()


async def test_the_default_per_key_limit_is_two_and_leaves_threads_for_everybody_else(
    engines: Engines,
) -> None:
    """Audit A6: with a limit equal to the pool (4), one session -- or all the anonymous sign-in
    work, which shares one key -- could hold every thread. Below it, another key always runs."""
    from pyexchangeserver.web.core.dbwork import MAX_WORKERS, PER_KEY_LIMIT

    assert PER_KEY_LIMIT == 2 < MAX_WORKERS
    _writer, _reader, factory, read_factory = engines
    dbwork = DbWork(factory, read_factory)
    assert await _peak_concurrency(dbwork, ["one-browser"] * 12) == 2
    release = threading.Event()
    hogs = [
        asyncio.create_task(dbwork.read(lambda _s: release.wait(10), key="hog")) for _ in range(12)
    ]
    await asyncio.sleep(0.1)
    # the hog holds its two threads; another session's call is answered at once
    answered = await asyncio.wait_for(dbwork.read(count_users, key="someone else"), 2)
    assert answered == 0
    release.set()
    await asyncio.gather(*hogs)
    await dbwork.close()


async def test_semaphores_are_released_with_their_key(engines: Engines) -> None:
    _writer, _reader, factory, read_factory = engines
    dbwork = DbWork(factory, read_factory)
    await _peak_concurrency(dbwork, [f"key-{i}" for i in range(50)])
    assert len(dbwork._semaphores) == 0  # noqa: SLF001 - the leak this guards against
    await dbwork.close()


async def test_the_web_pool_is_not_the_default_executor(engines: Engines) -> None:
    _writer, _reader, factory, read_factory = engines
    dbwork = DbWork(factory, read_factory)
    # Saturate the web pool: the default executor (EAS/EWS's) must still answer at once.
    release = threading.Event()
    blockers = [
        asyncio.create_task(dbwork.read(lambda _s: release.wait(10), key=i)) for i in range(4)
    ]
    await asyncio.sleep(0.1)
    answered = await asyncio.wait_for(asyncio.to_thread(lambda: "default pool free"), 2)
    assert answered == "default pool free"
    release.set()
    await asyncio.gather(*blockers)
    await dbwork.close()
