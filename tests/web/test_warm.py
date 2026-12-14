"""The keep-warm task: it reads what ``GET /mail`` reads, changes nothing, and is bounded.

``core/warm.py`` is the loop and the choice of whom to warm for; ``apps/mail/warm.py`` is what it
reads for the mail app. The measured reason for it is in ``docs/decisions.md`` (PD-11).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select, update

from pyexchangeserver.store import SpecialFolder, User, WebSession, session_scope
from pyexchangeserver.web.core import warm as warm_module
from pyexchangeserver.web.core.dbwork import DbWork
from pyexchangeserver.web.core.sessions import SessionInfo, load_session
from pyexchangeserver.web.core.warm import KeepWarm, live_targets

from .harness import WebFactory, WebHarness, add_session, add_user, dev_config
from .mail.helpers import Mail, fill_folder

WARM_LOGGER = "pyexchangeserver.web.core.warm"


def _tasks() -> list[asyncio.Task[None]]:
    return [t for t in asyncio.all_tasks() if t.get_name() == "web-keep-warm"]


def _statements(engine) -> list[str]:  # noqa: ANN001
    seen: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:  # noqa: ANN001
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    return seen


def _info(harness: WebHarness, user_id: int) -> SessionInfo:
    with harness.read_factory() as session:
        row = session.scalar(
            select(WebSession.id_hash).where(WebSession.user_id == user_id).limit(1)
        )
        assert row is not None
        info = load_session(session, row)
    assert info is not None
    return info


# --------------------------------------------------------------------------------------------
# What it reads, and that it changes nothing
# --------------------------------------------------------------------------------------------


async def test_a_round_reads_the_statements_the_inbox_page_reads(make_web: WebFactory) -> None:
    harness = await make_web(config=dev_config(web_warm_interval=0))
    mail = Mail(harness)
    fill_folder(mail, mail.fid(SpecialFolder.INBOX), 30)
    mail.deliver(subject="Hello")
    keep = KeepWarm(
        DbWork(harness.factory, harness.read_factory),
        _mail_warmers(harness),
        interval=60,
    )
    read = _statements(harness.read_engine)
    assert await keep.tick() == 1
    from_tick = list(read)
    read.clear()
    page = await harness.client.get("/mail")
    assert page.status == 200
    from_page = list(read)
    # the round also looks up whom to warm for; everything else is the page's own reads
    scan = [s for s in from_tick if "FROM web_session" in s and "ORDER BY" in s]
    assert len(scan) == 1
    rest = [s for s in from_tick if s is not scan[0]]
    assert sorted(set(rest)) == sorted(set(from_page))
    assert any("FROM item" in s for s in rest)  # the list's rows


def _mail_warmers(harness: WebHarness):  # noqa: ANN202
    from pyexchangeserver.web.apps import app_warmers
    from pyexchangeserver.web.apps.context import AppContext
    from pyexchangeserver.web.core.app import BUS_KEY, DBWORK_KEY

    context = AppContext(harness.app[DBWORK_KEY], harness.app[BUS_KEY], harness.config, None)
    return app_warmers(context)


async def test_the_markup_it_renders_is_the_markup_of_the_page(make_web: WebFactory) -> None:
    from pyexchangeserver.web.apps.mail.warm import read_inbox_page, render_inbox_page

    harness = await make_web(config=dev_config(web_warm_interval=0))
    mail = Mail(harness)
    mail.deliver(subject="First")
    mail.deliver(subject="Second", read=True)
    assert harness.user is not None
    info = _info(harness, harness.user.user_id)
    with harness.read_factory() as session:
        data = read_inbox_page(session, info.mailbox_id or 0, info.user_id, None)
    assert data is not None
    rendered = render_inbox_page(info, data)
    page = await harness.client.get("/mail")
    assert rendered == await page.text()
    assert "Second" in rendered


async def test_a_round_writes_nothing_and_wakes_nothing(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await make_web(config=dev_config(web_warm_interval=0))
    mail = Mail(harness)
    mail.deliver(subject="Hello")
    assert harness.user is not None
    # a session the gate itself would touch (not seen for longer than its interval)
    stale = datetime.now(UTC) - timedelta(hours=3)
    with session_scope(harness.factory) as session:
        session.execute(update(WebSession).values(last_seen_at=stale))
    before = _info(harness, harness.user.user_id)
    writes = _statements(harness.write_engine)
    reads = _statements(harness.read_engine)
    woken: list[object] = []
    monkeypatch.setattr(harness.bus, "publish", lambda keys: woken.extend(keys))
    keep = KeepWarm(
        DbWork(harness.factory, harness.read_factory), _mail_warmers(harness), interval=60
    )
    assert await keep.tick() == 1
    assert writes == []  # the writing engine was not used at all
    assert reads
    assert not any(s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for s in reads)
    assert woken == []
    assert _info(harness, harness.user.user_id).last_seen_at == before.last_seen_at


# --------------------------------------------------------------------------------------------
# Whom it warms for
# --------------------------------------------------------------------------------------------


def _targets(harness: WebHarness, **kw) -> tuple[SessionInfo, ...]:  # noqa: ANN003
    with harness.read_factory() as session:
        return live_targets(session, datetime.now(UTC), **kw)


async def test_live_targets_are_one_per_user_most_recently_seen_first_and_bounded(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False, config=dev_config(web_warm_interval=0))
    users = [add_user(harness.factory, f"user{n}@example.com") for n in range(5)]
    now = datetime.now(UTC)
    for n, user in enumerate(users):
        add_session(harness.factory, user)
        add_session(harness.factory, user)  # a second browser of the same user
        with session_scope(harness.factory) as session:
            session.execute(
                update(WebSession)
                .where(WebSession.user_id == user.user_id)
                .values(last_seen_at=now - timedelta(minutes=n))
            )
    found = _targets(harness, limit=3)
    assert [t.address for t in found] == [u.address for u in users[:3]]
    assert len(_targets(harness, limit=50)) == 5


async def test_a_session_that_is_not_live_is_not_warmed_for(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False, config=dev_config(web_warm_interval=0))
    now = datetime.now(UTC)
    quiet = add_user(harness.factory, "quiet@example.com")
    expired = add_user(harness.factory, "expired@example.com")
    inactive = add_user(harness.factory, "inactive@example.com")
    idle = add_user(harness.factory, "idle@example.com")
    live = add_user(harness.factory, "live@example.com")
    for user in (quiet, expired, inactive, idle, live):
        add_session(harness.factory, user)
    with session_scope(harness.factory) as session:
        values = {
            quiet: {"last_seen_at": now - timedelta(days=8)},
            expired: {"expires_at": now - timedelta(minutes=1)},
            idle: {"last_seen_at": now - timedelta(hours=13)},  # past the idle limit, not "keep"
        }
        for user, change in values.items():
            session.execute(
                update(WebSession).where(WebSession.user_id == user.user_id).values(**change)
            )
        row = session.get(User, inactive.user_id)
        assert row is not None
        row.is_active = False
    assert [t.address for t in _targets(harness)] == [live.address]


# --------------------------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------------------------


async def _wait_for(predicate, seconds: float = 5.0) -> None:  # noqa: ANN001
    deadline = asyncio.get_running_loop().time() + seconds
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.01)


async def test_a_round_warms_at_most_per_tick_users(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False, config=dev_config(web_warm_interval=0))
    for n in range(6):
        add_session(harness.factory, add_user(harness.factory, f"user{n}@example.com"))
    warmed: list[str] = []

    async def warmer(info: SessionInfo) -> None:
        warmed.append(info.address)

    keep = KeepWarm(
        DbWork(harness.factory, harness.read_factory), [warmer], interval=60, per_tick=2
    )
    assert await keep.tick() == 2
    assert len(warmed) == 2


async def test_the_loop_runs_once_soon_and_then_every_interval(make_web: WebFactory) -> None:
    harness = await make_web(config=dev_config(web_warm_interval=0))
    ticks: list[float] = []

    async def warmer(_info: SessionInfo) -> None:
        ticks.append(asyncio.get_running_loop().time())

    keep = KeepWarm(
        DbWork(harness.factory, harness.read_factory), [warmer], interval=0.1, first_delay=0.05
    )
    task = asyncio.get_running_loop().create_task(keep.run())
    try:
        await _wait_for(lambda: len(ticks) >= 4)
    finally:
        task.cancel()
    gaps = [b - a for a, b in zip(ticks, ticks[1:], strict=False)]
    assert all(gap >= 0.09 for gap in gaps)  # never faster than the interval
    assert all(gap < 1.0 for gap in gaps)


async def test_a_round_is_skipped_while_the_database_threads_are_busy(
    make_web: WebFactory,
) -> None:
    harness = await make_web(config=dev_config(web_warm_interval=0))
    dbwork = DbWork(harness.factory, harness.read_factory)
    called: list[str] = []

    async def warmer(info: SessionInfo) -> None:
        called.append(info.address)

    release = threading.Event()
    started = threading.Event()

    def slow(_session) -> None:  # noqa: ANN001
        started.set()
        release.wait(5)

    busy = asyncio.get_running_loop().create_task(dbwork.read(slow, key="someone"))
    await asyncio.get_running_loop().run_in_executor(None, started.wait, 5)
    keep = KeepWarm(dbwork, [warmer], interval=60)
    assert await keep.tick() == 0
    assert called == []
    release.set()
    await busy
    assert dbwork.in_flight == 0
    assert await keep.tick() == 1
    await dbwork.close()


async def test_a_failing_warmer_neither_raises_nor_logs_above_debug(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await make_web(config=dev_config(web_warm_interval=0))
    caplog.set_level(logging.DEBUG, logger=WARM_LOGGER)
    later: list[str] = []

    async def broken(_info: SessionInfo) -> None:
        raise RuntimeError("boom")

    async def fine(info: SessionInfo) -> None:
        later.append(info.address)

    dbwork = DbWork(harness.factory, harness.read_factory)
    keep = KeepWarm(dbwork, [broken, fine], interval=60)
    assert await keep.tick() == 1
    assert later  # the next warmer still ran

    def unreadable(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        raise OSError("disk I/O error")

    # a round that cannot even look up whom to warm ends quietly, too
    monkeypatch.setattr(warm_module, "live_targets", unreadable)
    assert await keep.tick() == 0
    records = [r for r in caplog.records if r.name == WARM_LOGGER]
    assert records
    assert {r.levelno for r in records} == {logging.DEBUG}
    await dbwork.close()


async def test_a_quiet_round_logs_nothing_above_debug(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture
) -> None:
    harness = await make_web(config=dev_config(web_warm_interval=0))
    Mail(harness).deliver(subject="Hello")
    caplog.set_level(logging.INFO)
    keep = KeepWarm(
        DbWork(harness.factory, harness.read_factory), _mail_warmers(harness), interval=60
    )
    assert await keep.tick() == 1
    assert [r for r in caplog.records if r.levelno > logging.DEBUG] == []


# --------------------------------------------------------------------------------------------
# With the application
# --------------------------------------------------------------------------------------------


async def test_the_task_starts_with_the_app_and_stops_with_it(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(warm_module, "FIRST_DELAY", 0.01)
    assert _tasks() == []
    harness = await make_web(config=dev_config(web_warm_interval=3600))
    [task] = _tasks()
    assert not task.done()
    await harness.client.close()
    assert task.done()
    assert _tasks() == []


async def test_zero_turns_it_off(make_web: WebFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(warm_module, "FIRST_DELAY", 0.01)
    await make_web(config=dev_config(web_warm_interval=0))
    assert _tasks() == []


async def test_the_first_round_comes_soon_after_the_app_starts(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(warm_module, "FIRST_DELAY", 0.01)
    rounds: list[int] = []
    original = KeepWarm.tick

    async def counted(self: KeepWarm) -> int:
        warmed = await original(self)
        rounds.append(warmed)
        return warmed

    monkeypatch.setattr(KeepWarm, "tick", counted)
    harness = await make_web(config=dev_config(web_warm_interval=3600))
    Mail(harness)  # the signed-in user has a session from the start
    await _wait_for(lambda: bool(rounds))
    assert rounds == [1]
