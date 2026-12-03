"""Every committed change wakes the held long-polls.

Before, only an SMTP delivery woke a held EAS Ping; an edit made over EWS or another phone
waited for the 30 s safety poll. The wake now comes from the store: ``allocate_change_numbers``
notes the mailbox, the outermost commit publishes it (``store/changes.py``), the EAS application
turns that into a notification-bus key (``eas/notify.py``) and Ping / EWS streaming wake on it.

These tests cover the three layers: the store hook (commit fires, rollback and a rolled-back
SAVEPOINT do not, no leak), the bus (cross-thread publish, many waiters, no lost wake-up), and the
end-to-end Ping / GetStreamingEvents behaviour with NO explicit ``bus.notify`` call.
"""

from __future__ import annotations

import asyncio
import base64
import threading
import time
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from xml.etree.ElementTree import Element as XmlElement
from xml.etree.ElementTree import fromstring

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas import ping as ping_module
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations import notification as notif_ops
from pyexchangeserver.ews.soap import build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    add_commit_listener,
    create_db_engine,
    create_folder,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    mailbox_changed_key,
    session_scope,
    update_item,
)

Factory = sessionmaker[Session]


@pytest.fixture
def factory(tmp_path: Path) -> Factory:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'wake.db'}")
    init_schema(engine)
    made = create_session_factory(engine)
    with session_scope(made) as session:
        create_user(session, "alice@example.com", "pw")
        create_user(session, "bob@example.com", "pw")
    return made


def _mailbox_id(factory: Factory, address: str = "alice@example.com") -> int:
    with session_scope(factory) as session:
        mailboxes = session.scalars(select(Mailbox).order_by(Mailbox.id)).all()
        return mailboxes[0 if address.startswith("alice") else 1].id


def _message(subject: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "bob@example.net"
    msg["To"] = "alice@example.com"
    msg["Subject"] = subject
    msg.set_content("hi")
    return msg.as_bytes()


def _deliver(factory: Factory, subject: str) -> int:
    """File a message in alice's Inbox; return its mid."""
    with session_scope(factory) as session:
        mailbox = session.scalars(select(Mailbox).order_by(Mailbox.id)).first()
        assert mailbox is not None
        deliver(session, mailbox, _message(subject))
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None
        return item.mid


def _inbox(factory: Factory) -> tuple[int, str]:
    with session_scope(factory) as session:
        mailbox = session.scalars(select(Mailbox).order_by(Mailbox.id)).first()
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert fid is not None
        return mailbox.id, str(fid)


def _edit_as_another_client(factory: Factory, mid: int, *, commit: bool = True) -> None:
    """What an EWS/second-phone edit does to the store: change an item in its own txn."""
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        update_item(session, item, is_read=not item.is_read)
        if not commit:
            raise RuntimeError("the request failed after its write")


# --------------------------------------------------------------------------- #
# The store hook: fires after COMMIT, never on rollback
# --------------------------------------------------------------------------- #


def test_commit_publishes_the_changed_mailbox_after_the_commit(factory: Factory) -> None:
    mid = _deliver(factory, "seed")
    seen: list[tuple[frozenset[int], bool]] = []

    def listener(mailboxes: frozenset[int]) -> None:
        # A second connection sees the write only once it is committed.
        with session_scope(factory) as other:
            item = other.scalar(select(Item).where(Item.mid == mid))
            assert item is not None
            seen.append((mailboxes, item.is_read))

    add_commit_listener(factory, listener)
    _edit_as_another_client(factory, mid)

    assert seen == [(frozenset({_mailbox_id(factory)}), True)]


def test_a_failed_request_publishes_nothing(factory: Factory) -> None:
    mid = _deliver(factory, "seed")
    calls: list[frozenset[int]] = []
    add_commit_listener(factory, calls.append)

    with pytest.raises(RuntimeError):
        _edit_as_another_client(factory, mid, commit=False)  # raises before the scope commits

    assert calls == []
    with session_scope(factory) as session:  # ... and the write really was undone
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None and item.is_read is False


def test_a_handler_rollback_then_an_empty_commit_publishes_nothing(factory: Factory) -> None:
    """EAS folder handlers answer a failure with ``session.rollback()`` and still return; the
    scope then commits an EMPTY transaction. What was rolled back must not be announced."""
    mid = _deliver(factory, "seed")
    calls: list[frozenset[int]] = []
    add_commit_listener(factory, calls.append)

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        update_item(session, item, is_read=True)
        session.rollback()

    assert calls == []


def test_work_after_a_rollback_in_the_same_scope_is_published(factory: Factory) -> None:
    mid = _deliver(factory, "seed")
    calls: list[frozenset[int]] = []
    add_commit_listener(factory, calls.append)

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        update_item(session, item, is_read=True)
        session.rollback()
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        update_item(session, item, is_read=True)

    assert calls == [frozenset({_mailbox_id(factory)})]


def test_a_read_only_commit_publishes_nothing(factory: Factory) -> None:
    _deliver(factory, "seed")
    calls: list[frozenset[int]] = []
    add_commit_listener(factory, calls.append)

    with session_scope(factory) as session:
        session.scalars(select(Item)).all()

    assert calls == []


def test_one_commit_touching_two_mailboxes_publishes_once_with_both(factory: Factory) -> None:
    calls: list[frozenset[int]] = []
    add_commit_listener(factory, calls.append)
    alice, bob = _mailbox_id(factory, "alice@example.com"), _mailbox_id(factory, "bob@example.com")

    with session_scope(factory) as session:
        for mailbox_id in (alice, bob):
            inbox = session.scalar(
                select(Folder).where(
                    Folder.mailbox_id == mailbox_id,
                    Folder.special_role == SpecialFolder.INBOX.value,
                )
            )
            assert inbox is not None
            create_folder(
                session, mailbox_id=mailbox_id, parent_fid=inbox.parent_fid, display_name="Both"
            )

    assert calls == [frozenset({alice, bob})]


def test_a_released_savepoint_is_published_with_the_outer_commit(factory: Factory) -> None:
    mid = _deliver(factory, "seed")
    calls: list[frozenset[int]] = []
    add_commit_listener(factory, calls.append)

    with session_scope(factory) as session:
        with session.begin_nested():
            item = session.scalar(select(Item).where(Item.mid == mid))
            assert item is not None
            update_item(session, item, is_read=True)
        assert calls == []  # releasing a savepoint is not a commit

    assert calls == [frozenset({_mailbox_id(factory)})]


def test_a_rolled_back_savepoint_publishes_nothing_if_nothing_else_changed(
    factory: Factory,
) -> None:
    mid = _deliver(factory, "seed")
    calls: list[frozenset[int]] = []
    add_commit_listener(factory, calls.append)

    with session_scope(factory) as session:
        savepoint = session.begin_nested()
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        update_item(session, item, is_read=True)
        savepoint.rollback()  # the failed command of a Sync request

    assert calls == []


def test_nested_savepoints_are_forgotten_with_the_rolled_back_outer_one(factory: Factory) -> None:
    mid = _deliver(factory, "seed")
    calls: list[frozenset[int]] = []
    add_commit_listener(factory, calls.append)

    with session_scope(factory) as session:
        outer = session.begin_nested()
        inner = session.begin_nested()
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        update_item(session, item, is_read=True)
        inner.commit()  # released ...
        outer.rollback()  # ... but its parent is undone, and takes it along

    assert calls == []


def test_a_savepoint_rollback_does_not_hide_the_real_changes_of_the_same_commit(
    factory: Factory,
) -> None:
    mid = _deliver(factory, "seed")
    calls: list[frozenset[int]] = []
    add_commit_listener(factory, calls.append)

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        update_item(session, item, is_read=True)  # kept
        savepoint = session.begin_nested()
        update_item(session, item, is_read=False)
        savepoint.rollback()  # undone

    assert calls == [frozenset({_mailbox_id(factory)})]


def test_a_session_closed_with_work_pending_leaves_nothing_to_publish_later(
    factory: Factory,
) -> None:
    mid = _deliver(factory, "seed")
    calls: list[frozenset[int]] = []
    add_commit_listener(factory, calls.append)

    session = factory()
    item = session.scalar(select(Item).where(Item.mid == mid))
    assert item is not None
    update_item(session, item, is_read=True)
    session.close()  # discarded, never committed
    session.execute(select(Item.id)).all()
    session.commit()  # the same session object, reused

    assert calls == []


def test_a_failing_listener_neither_breaks_the_commit_nor_hides_the_others(
    factory: Factory, caplog: pytest.LogCaptureFixture
) -> None:
    mid = _deliver(factory, "seed")
    calls: list[frozenset[int]] = []

    def broken(_mailboxes: frozenset[int]) -> None:
        raise RuntimeError("listener bug")

    add_commit_listener(factory, broken)
    add_commit_listener(factory, calls.append)

    _edit_as_another_client(factory, mid)  # does not raise

    assert calls == [frozenset({_mailbox_id(factory)})]
    assert "commit listener" in caplog.text
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None and item.is_read is True  # the commit stood


def test_a_removed_listener_is_not_called_and_the_registry_does_not_grow(
    factory: Factory,
) -> None:
    mid = _deliver(factory, "seed")
    calls: list[frozenset[int]] = []
    remove = add_commit_listener(factory, calls.append)
    remove()
    remove()  # idempotent

    _edit_as_another_client(factory, mid)

    assert calls == []


def test_listeners_of_one_factory_do_not_hear_another_factorys_commits(
    factory: Factory, tmp_path: Path
) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'other.db'}")
    init_schema(engine)
    other = create_session_factory(engine)
    with session_scope(other) as session:
        create_user(session, "carol@example.com", "pw")
    calls: list[frozenset[int]] = []
    add_commit_listener(factory, calls.append)

    with session_scope(other) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _message("elsewhere"))

    assert calls == []


def test_a_commit_made_on_a_worker_thread_publishes_on_that_thread(factory: Factory) -> None:
    mid = _deliver(factory, "seed")
    threads: list[int] = []
    add_commit_listener(factory, lambda _m: threads.append(threading.get_ident()))

    worker = threading.Thread(target=_edit_as_another_client, args=(factory, mid))
    worker.start()
    worker.join()

    assert threads == [worker.ident]


# --------------------------------------------------------------------------- #
# The bus: cross-thread publish, many waiters, nothing leaks, no lost wake-up
# --------------------------------------------------------------------------- #

KEY = (1, -1)


async def test_publish_from_another_thread_wakes_a_waiting_subscription() -> None:
    bus = NotificationBus()
    with bus.subscribe([KEY]) as wake:
        waiter = asyncio.create_task(wake.wait(5))
        await asyncio.sleep(0.05)
        threading.Thread(target=bus.publish, args=([KEY],)).start()
        assert await asyncio.wait_for(waiter, 2) is True
    assert not bus._waiters  # noqa: SLF001


async def test_one_publish_wakes_every_waiter_and_all_of_them_unsubscribe() -> None:
    bus = NotificationBus()
    waiters = []
    for _ in range(200):
        waiters.append(asyncio.create_task(bus.wait([KEY, (1, 7)], timeout=10)))
    await asyncio.sleep(0.05)
    assert len(bus._waiters[KEY]) == 200  # noqa: SLF001

    bus.publish([KEY])

    assert all(await asyncio.wait_for(asyncio.gather(*waiters), 2))
    assert not bus._waiters  # noqa: SLF001


async def test_a_waiter_that_times_out_or_is_cancelled_leaves_nothing_behind() -> None:
    bus = NotificationBus()
    assert await bus.wait([KEY], timeout=0.01) is False
    cancelled = asyncio.create_task(bus.wait([KEY], timeout=60))
    await asyncio.sleep(0.02)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert not bus._waiters  # noqa: SLF001


async def test_a_wake_between_the_check_and_the_wait_is_not_lost() -> None:
    bus = NotificationBus()
    with bus.subscribe([KEY]) as wake:
        bus.publish([KEY])  # lands "between the check and the wait"
        await asyncio.sleep(0)
        assert await wake.wait(1) is True  # returns at once
        assert await wake.wait(0.05) is False  # and the wake-up was consumed


async def test_an_unrelated_key_does_not_wake_a_subscription() -> None:
    bus = NotificationBus()
    with bus.subscribe([KEY]) as wake:
        bus.publish([(2, -1), (1, 5)])
        await asyncio.sleep(0.02)
        assert await wake.wait(0.05) is False


async def test_publish_with_nobody_waiting_schedules_nothing_and_never_raises() -> None:
    bus = NotificationBus()
    bus.publish([KEY])  # never subscribed: no loop known
    with bus.subscribe([KEY]):
        pass
    loop = MagicMock()
    bus._loop = loop  # noqa: SLF001 - everyone left; the next publish must not touch the loop
    bus.publish([KEY])
    loop.call_soon_threadsafe.assert_not_called()


def test_publish_after_the_loop_is_closed_is_silent() -> None:
    bus = NotificationBus()

    async def subscribe_and_leave() -> None:
        with bus.subscribe([KEY]):
            bus._waiters.setdefault(KEY, set())  # noqa: SLF001 - keep "somebody waiting" true
            bus._loop = asyncio.get_running_loop()  # noqa: SLF001

    asyncio.run(subscribe_and_leave())  # the loop is closed now
    bus._waiters[KEY] = {asyncio.Event()}  # noqa: SLF001
    bus.publish([KEY])  # must not raise


# --------------------------------------------------------------------------- #
# Ping: woken by a change that did NOT come through SMTP (no bus.notify in these tests)
# --------------------------------------------------------------------------- #

PingFixture = tuple[Factory, TestClient, NotificationBus]


@pytest_asyncio.fixture
async def eas(factory: Factory) -> AsyncIterator[PingFixture]:
    bus = NotificationBus()
    client = TestClient(TestServer(build_eas_app(factory, bus=bus)))
    await client.start_server()
    try:
        yield factory, client, bus
    finally:
        await client.close()


def _text(element: Element, tag: str) -> str:
    node = element.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


async def _primed(client: TestClient, fid: str) -> EasClient:
    """A phone that has FolderSynced and fully synced the Inbox (so nothing is pending)."""
    phone = EasClient(client, username="alice@example.com", password="pw")
    await phone.folder_sync("0")
    key = _text(await phone.sync(fid, "0"), "SyncKey")
    await phone.sync_poll(fid, key, body_type=1)  # downloads whatever the Inbox holds
    return phone


async def test_a_change_from_another_client_wakes_a_held_ping_at_once(eas: PingFixture) -> None:
    factory, client, _bus = eas
    mid = await asyncio.to_thread(_deliver, factory, "already synced")
    _mailbox, fid = _inbox(factory)
    phone = await _primed(client, fid)  # the phone now holds that message

    ping = asyncio.create_task(phone.ping((fid, "Email"), heartbeat=30))
    await asyncio.sleep(0.3)
    assert not ping.done()

    started = time.monotonic()
    await asyncio.to_thread(_edit_as_another_client, factory, mid)  # e.g. the Mac marks it read
    response = await asyncio.wait_for(ping, timeout=5)

    assert _text(response, "Status") == "2"
    assert time.monotonic() - started < 3, "woken by the commit, not by the 30 s safety poll"


async def test_a_folder_created_elsewhere_wakes_a_held_ping_with_status_7(eas: PingFixture) -> None:
    factory, client, _bus = eas
    mailbox_id, fid = _inbox(factory)
    phone = await _primed(client, fid)
    ping = asyncio.create_task(phone.ping((fid, "Email"), heartbeat=30))
    await asyncio.sleep(0.3)

    def mac_creates_a_folder() -> None:
        with session_scope(factory) as session:
            inbox = session.scalar(
                select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.fid == int(fid))
            )
            assert inbox is not None
            create_folder(
                session, mailbox_id=mailbox_id, parent_fid=inbox.parent_fid, display_name="New"
            )

    await asyncio.to_thread(mac_creates_a_folder)
    response = await asyncio.wait_for(ping, timeout=5)

    assert _text(response, "Status") == "7"  # the phone must FolderSync


async def test_a_new_message_over_a_non_smtp_path_wakes_the_ping(eas: PingFixture) -> None:
    """The delivery commit itself is enough -- the explicit notify the SMTP path adds is not."""
    factory, client, _bus = eas
    _mailbox, fid = _inbox(factory)
    phone = await _primed(client, fid)
    ping = asyncio.create_task(phone.ping((fid, "Email"), heartbeat=30))
    await asyncio.sleep(0.3)

    await asyncio.to_thread(_deliver, factory, "arrives")
    response = await asyncio.wait_for(ping, timeout=5)

    assert _text(response, "Status") == "2"
    folders = response.find("Folders")
    assert folders is not None and [f.text for f in folders.children] == [fid]


async def test_a_change_in_an_unwatched_folder_wakes_the_ping_but_it_stays_quiet(
    eas: PingFixture,
) -> None:
    factory, client, _bus = eas
    mailbox_id, fid = _inbox(factory)
    phone = await _primed(client, fid)
    ping = asyncio.create_task(phone.ping((fid, "Email"), heartbeat=2))
    await asyncio.sleep(0.3)

    def write_in_another_folder() -> None:
        with session_scope(factory) as session:
            drafts = session.scalar(
                select(Folder).where(
                    Folder.mailbox_id == mailbox_id,
                    Folder.special_role == SpecialFolder.DRAFTS.value,
                )
            )
            assert drafts is not None
            create_item(session, folder=drafts, subject="a draft")

    await asyncio.to_thread(write_in_another_folder)
    response = await asyncio.wait_for(ping, timeout=6)

    assert _text(response, "Status") == "1"  # nothing the phone watches changed


async def test_a_rolled_back_write_does_not_wake_the_ping(
    eas: PingFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory, client, _bus = eas
    mid = await asyncio.to_thread(_deliver, factory, "already synced")
    _mailbox, fid = _inbox(factory)
    phone = await _primed(client, fid)
    rechecks = 0
    real_recheck = ping_module._recheck  # noqa: SLF001

    def counting_recheck(*args: Any) -> tuple[list[int], bool]:
        nonlocal rechecks
        rechecks += 1
        return real_recheck(*args)

    monkeypatch.setattr(ping_module, "_recheck", counting_recheck)
    ping = asyncio.create_task(phone.ping((fid, "Email"), heartbeat=2))
    await asyncio.sleep(0.4)
    before = rechecks
    with pytest.raises(RuntimeError):
        await asyncio.to_thread(_edit_as_another_client, factory, mid, commit=False)
    await asyncio.sleep(0.4)
    assert rechecks == before, "a rolled-back write must not even wake the poll"
    response = await asyncio.wait_for(ping, timeout=6)

    assert _text(response, "Status") == "1"


async def test_a_change_that_lands_between_the_prelude_and_the_wait_is_not_missed(
    eas: PingFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prelude looks, then the Ping subscribes; a commit in that gap used to be seen by
    neither, and waited for the 30 s poll."""
    factory, client, _bus = eas
    mid = await asyncio.to_thread(_deliver, factory, "already synced")
    _mailbox, fid = _inbox(factory)
    phone = await _primed(client, fid)

    real_prelude = ping_module._prelude  # noqa: SLF001

    def prelude_then_a_commit(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        result = real_prelude(*args, **kwargs)
        _edit_as_another_client(factory, mid)  # after the look, before the subscription
        return result

    monkeypatch.setattr(ping_module, "_prelude", prelude_then_a_commit)
    started = time.monotonic()
    response = await asyncio.wait_for(phone.ping((fid, "Email"), heartbeat=30), timeout=10)

    assert _text(response, "Status") == "2"
    assert time.monotonic() - started < 5


async def test_the_listener_is_released_when_the_application_is_cleaned_up(
    factory: Factory,
) -> None:
    calls: list[frozenset[int]] = []
    add_commit_listener(factory, calls.append)  # a bystander, to count registrations around ours
    from pyexchangeserver.store.changes import _HOOKS

    hooks = _HOOKS[factory]
    before = len(hooks.listeners)
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    assert len(hooks.listeners) == before + 1
    await client.close()
    assert len(hooks.listeners) == before


# --------------------------------------------------------------------------- #
# EWS GetStreamingEvents on the combined application
# --------------------------------------------------------------------------- #


async def test_a_streaming_connection_drains_at_once_when_another_client_commits(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a 5 s poll interval, an event reaches the stream within about a second of the commit
    (the bus ended the sleep) -- not at the end of the interval."""
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 5.0)
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 8.0)
    app = build_eas_app(factory)
    add_ews_routes(app, factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        ews = EwsClient(client, username="alice@example.com", password="pw")
        subscribed = await ews.call(
            "<m:Subscribe>"
            '<m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
            "<t:EventTypes><t:EventType>CreatedEvent</t:EventType></t:EventTypes>"
            "</m:StreamingSubscriptionRequest>"
            "</m:Subscribe>"
        )
        subscription_id = next(
            e.text for e in subscribed.iter() if e.tag.endswith("SubscriptionId") and e.text
        )
        token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
        body = (
            "<m:GetStreamingEvents>"
            f"<m:SubscriptionIds><t:SubscriptionId>{subscription_id}</t:SubscriptionId>"
            "</m:SubscriptionIds><m:ConnectionTimeout>1</m:ConnectionTimeout>"
            "</m:GetStreamingEvents>"
        )
        response = await client.post(
            EWS_PATH,
            data=build_request_envelope(body).encode("utf-8"),
            headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
        )
        assert response.status == 200

        received = bytearray()
        committed_at = 0.0
        seen_at: float | None = None

        async def read() -> None:
            nonlocal seen_at
            async for chunk in response.content.iter_any():
                received.extend(chunk)
                if seen_at is None and b"CreatedEvent" in received:
                    seen_at = time.monotonic()

        reader = asyncio.create_task(read())
        await asyncio.sleep(0.6)  # the stream is now asleep in its 5 s interval
        committed_at = time.monotonic()
        await asyncio.to_thread(_deliver, factory, "pushed")
        await asyncio.wait_for(reader, timeout=15)

        assert seen_at is not None, "the CreatedEvent chunk never arrived"
        assert seen_at - committed_at < 2.5, "the stream waited out its poll interval"
    finally:
        await client.close()


def _xml_first(root: XmlElement, name: str) -> XmlElement | None:
    return next((e for e in root.iter() if e.tag.endswith(name)), None)


async def test_a_standalone_ews_application_keeps_the_plain_timed_poll(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No EAS bus mounted -> no subscription is opened and the stream still works."""
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.05)
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.3)
    app = web.Application()
    add_ews_routes(app, factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        ews = EwsClient(client, username="alice@example.com", password="pw")
        subscribed = await ews.call(
            "<m:Subscribe>"
            '<m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
            "<t:EventTypes><t:EventType>CreatedEvent</t:EventType></t:EventTypes>"
            "</m:StreamingSubscriptionRequest>"
            "</m:Subscribe>"
        )
        node = _xml_first(subscribed, "SubscriptionId")
        assert node is not None and node.text
        token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
        body = (
            "<m:GetStreamingEvents>"
            f"<m:SubscriptionIds><t:SubscriptionId>{node.text}</t:SubscriptionId>"
            "</m:SubscriptionIds><m:ConnectionTimeout>1</m:ConnectionTimeout>"
            "</m:GetStreamingEvents>"
        )
        response = await client.post(
            EWS_PATH,
            data=build_request_envelope(body).encode("utf-8"),
            headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
        )
        payload = await asyncio.wait_for(response.read(), timeout=10)
        docs = [
            fromstring(part)
            for part in payload.decode().split('<?xml version="1.0" encoding="utf-8"?>')
            if part.strip()
        ]
        closing = _xml_first(docs[-1], "ConnectionStatus")
        assert closing is not None and closing.text == "Closed"
    finally:
        await client.close()


def test_the_key_a_commit_publishes_is_the_one_waiters_subscribe_to() -> None:
    assert mailbox_changed_key(7) == (7, -1)
