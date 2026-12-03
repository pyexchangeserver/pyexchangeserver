"""Ping long-poll tests: heartbeat expiry and wake-on-new-mail via the bus."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas import ping as ping_module
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands.foldersync import HIERARCHY_KEY
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Device,
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    SyncState,
    create_db_engine,
    create_session_factory,
    create_user,
    delete_item,
    init_schema,
    session_scope,
    touch_item,
)

Fixture = tuple[sessionmaker[Session], TestClient, NotificationBus]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    bus = NotificationBus()
    client = TestClient(TestServer(build_eas_app(factory, bus=bus)))
    await client.start_server()
    try:
        yield factory, client, bus
    finally:
        await client.close()


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _text(element: Element, tag: str) -> str:
    node = element.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _inbox(factory: sessionmaker[Session]) -> tuple[int, str]:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert fid is not None
        return mailbox.id, str(fid)


async def _prime(eas_client: EasClient, fid: str) -> None:
    """Establish hierarchy + collection sync state so Ping can long-poll.

    Without the FolderSync the server answers Status 7 (hierarchy sync
    required) instead of monitoring.
    """
    await eas_client.folder_sync("0")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    # The inbox is empty, so this poll gets the empty no-changes response.
    await eas_client.sync_poll(fid, key, body_type=1)


def _deliver_aged(factory: sessionmaker[Session], subject: str, *, age_days: float) -> None:
    """Deliver a message and back-date its date_received by ``age_days``."""
    msg = EmailMessage()
    msg["From"] = "bob@example.net"
    msg["To"] = "alice@example.com"
    msg["Subject"] = subject
    msg.set_content("hi")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, msg.as_bytes())
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None
        item.date_received = datetime.now(UTC) - timedelta(days=age_days)


async def test_ping_times_out_with_status_1(eas: Fixture) -> None:
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)
    response = await eas_client.ping((fid, "Email"), heartbeat=1)
    assert _text(response, "Status") == "1"


async def test_ping_ignores_tombstones_for_never_synced_collection(eas: Fixture) -> None:
    """A folder holding only tombstones is quiet for a client at watermark 0:
    an initial sync would never send those Deletes, so Ping must not report
    Status 2 for them (MSASCMD_S11_TC08 loops sync+Ping expecting the changes
    to clear; tombstone-counting pinned it at 2 forever)."""
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)

    msg = EmailMessage()
    msg["From"] = "b@x.net"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "doomed"
    msg.set_content("x")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, msg.as_bytes())

    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    listed = await eas_client.sync(fid, key, body_type=1)
    commands = listed.find("Commands")
    assert commands is not None
    add = commands.find("Add")
    assert add is not None
    server_id = _text(add, "ServerId")
    key = _text(listed, "SyncKey")

    delete = Element("AirSync", "Commands")
    delete.add(Element("AirSync", "Delete")).add(Element("AirSync", "ServerId", text=server_id))
    await eas_client.sync(fid, key, commands=delete, deletes_as_moves=False)

    # Re-prime as TC08's retry loop does: the from-scratch poll masks the
    # tombstone and stays quiet, leaving this device at watermark 0.
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    assert await eas_client.sync_poll(fid, key, body_type=1) is None

    response = await eas_client.ping((fid, "Email"), heartbeat=1)
    assert _text(response, "Status") == "1"


# --------------------------------------------------------------------------- #
# Never-primed folders: Ping only reads sync state
# --------------------------------------------------------------------------- #


def _collection_keys(factory: sessionmaker[Session]) -> set[str]:
    """Every SyncState collection_key recorded for the (single) test device."""
    with session_scope(factory) as session:
        return set(session.scalars(select(SyncState.collection_key)))


async def test_ping_on_a_never_primed_folder_is_quiet_and_writes_no_sync_state(
    eas: Fixture,
) -> None:
    """The device FolderSynced but never Synced the inbox, which holds mail. There is
    no sync baseline to be out of date against, so Ping reports nothing for it -- and
    must not mint a watermark-0 SyncState row on the way (it used to, which then
    answered Status 2 on every heartbeat for a folder the device never downloads).
    [MS-ASCMD] 2.2.1.13 / 2.2.3.177.11 define no per-folder status for this, so the
    folder is simply not reported: Status 1 at heartbeat expiry."""
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await eas_client.folder_sync("0")
    _deliver_aged(factory, "waiting", age_days=0)

    response = await eas_client.ping((fid, "Email"), heartbeat=1)

    assert _text(response, "Status") == "1"
    assert _collection_keys(factory) == {HIERARCHY_KEY}  # still no row for the inbox


async def test_ping_treats_a_leftover_placeholder_row_as_never_primed(eas: Fixture) -> None:
    """Older builds let Ping mint a SyncKey-"0" row; such a row records no sync the
    device ever completed, so it is just as quiet -- and is left untouched."""
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await eas_client.folder_sync("0")
    _deliver_aged(factory, "waiting", age_days=0)
    with session_scope(factory) as session:
        device = session.scalar(select(Device))
        assert device is not None
        session.add(SyncState(device_id=device.id, collection_key=fid))  # key "0", watermark 0

    response = await eas_client.ping((fid, "Email"), heartbeat=1)

    assert _text(response, "Status") == "1"
    with session_scope(factory) as session:
        state = session.scalar(select(SyncState).where(SyncState.collection_key == fid))
        assert state is not None
        assert (state.sync_key, state.watermark) == ("0", 0)


async def test_ping_on_a_primed_folder_with_waiting_mail_still_reports_it(
    eas: Fixture,
) -> None:
    """Priming mints a real key at watermark 0 and the first non-priming Sync then
    downloads the mail: until it does, the folder genuinely has changes for the
    device, so Ping reports Status 2 (unchanged behaviour)."""
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await eas_client.folder_sync("0")
    _deliver_aged(factory, "waiting", age_days=0)
    await eas_client.sync(fid, "0")  # prime only

    response = await eas_client.ping((fid, "Email"), heartbeat=1)

    assert _text(response, "Status") == "2"
    folders = response.find("Folders")
    assert folders is not None and [f.text for f in folders.children] == [fid]


async def test_ping_started_before_the_prime_wakes_once_the_device_primes(
    eas: Fixture,
) -> None:
    """A long Ping that began on a never-primed folder is not stuck: each pass reads
    the state fresh, so it reports the folder as soon as the device primes it."""
    factory, client, bus = eas
    mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await eas_client.folder_sync("0")
    _deliver_aged(factory, "waiting", age_days=0)

    ping_task = asyncio.create_task(eas_client.ping((fid, "Email"), heartbeat=15))
    await asyncio.sleep(0.3)
    assert not ping_task.done()  # quiet while the folder is unprimed

    await eas_client.sync(fid, "0")  # the device now primes it ...
    bus.notify((mailbox_id, int(fid)))  # ... and the Ping's wait is woken to re-check

    response = await asyncio.wait_for(ping_task, timeout=5)
    assert _text(response, "Status") == "2"


async def test_ping_wakes_on_new_mail(eas: Fixture) -> None:
    factory, client, bus = eas
    mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)

    ping_task = asyncio.create_task(eas_client.ping((fid, "Email"), heartbeat=15))
    await asyncio.sleep(0.2)  # let the ping enter its wait loop

    msg = EmailMessage()
    msg["From"] = "bob@example.net"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "New!"
    msg.set_content("hi")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, msg.as_bytes())
    bus.notify((mailbox_id, int(fid)))

    response = await asyncio.wait_for(ping_task, timeout=5)
    assert _text(response, "Status") == "2"
    folders = response.find("Folders")
    assert folders is not None
    assert folders.children[0].text == fid


# --------------------------------------------------------------------------- #
# Request-validation edges (MS-ASCMD S11 TC01/TC02/TC03/TC07)
# --------------------------------------------------------------------------- #


async def test_empty_ping_element_returns_status_4(eas: Fixture) -> None:
    """S11_TC02: a body carrying a bare <Ping/> is poorly formed -> Status 4."""
    _factory, client, _bus = eas
    response = await _client(client).send("Ping", Element("Ping", "Ping"))
    assert response is not None
    assert _text(response, "Status") == "4"


async def test_empty_folders_element_returns_status_4(eas: Fixture) -> None:
    _factory, client, _bus = eas
    request = Element("Ping", "Ping")
    request.add(Element("Ping", "HeartbeatInterval", text="1"))
    request.add(Element("Ping", "Folders"))
    response = await _client(client).send("Ping", request)
    assert response is not None
    assert _text(response, "Status") == "4"


async def test_heartbeat_only_without_cached_state_returns_status_3(eas: Fixture) -> None:
    """S11_TC01: the folder list was never supplied on this device -> Status 3."""
    _factory, client, _bus = eas
    eas_client = _client(client)
    await eas_client.folder_sync("0")
    request = Element("Ping", "Ping")
    request.add(Element("Ping", "HeartbeatInterval", text="1"))
    response = await eas_client.send("Ping", request)
    assert response is not None
    assert _text(response, "Status") == "3"


async def test_heartbeat_too_low_returns_status_5_echoing_minimum(eas: Fixture) -> None:
    """S11_TC03: out of range is rejected (not clamped), echoing the min bound."""
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    response = await _client(client).ping((fid, "Email"), heartbeat=-100)
    assert _text(response, "Status") == "5"
    assert _text(response, "HeartbeatInterval") == "1"  # MIN_HEARTBEAT


async def test_heartbeat_too_high_returns_status_5_echoing_maximum(eas: Fixture) -> None:
    """S11_TC07: too-long heartbeat echoes the max bound alongside Status 5."""
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    response = await _client(client).ping((fid, "Email"), heartbeat=6000000)
    assert _text(response, "Status") == "5"
    assert _text(response, "HeartbeatInterval") == "3540"  # MAX_HEARTBEAT


# --------------------------------------------------------------------------- #
# Hierarchy staleness (S11 TC04/TC05) and cached-state re-issue (TC01/TC08)
# --------------------------------------------------------------------------- #


async def test_ping_before_any_folder_sync_returns_status_7(eas: Fixture) -> None:
    """S11_TC04: a device that never completed a FolderSync must sync first."""
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    response = await _client(client).ping((fid, "Email"), heartbeat=1)
    assert _text(response, "Status") == "7"


async def test_ping_after_hierarchy_changed_on_other_device_returns_status_7(
    eas: Fixture,
) -> None:
    """S11_TC05: another device grew the hierarchy past this device's FolderSync."""
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)

    other = EasClient(client, username="alice@example.com", password="pw", device_id="OtherDevice")
    key = _text(await other.folder_sync("0"), "SyncKey")
    created = await other.folder_create(key, "GrownElsewhere")
    assert _text(created, "Status") == "1"

    response = await eas_client.ping((fid, "Email"), heartbeat=1)
    assert _text(response, "Status") == "7"


async def test_empty_body_reissues_cached_ping(eas: Fixture) -> None:
    """S11_TC08 (R335): a body-less Ping re-runs from the cached parameters."""
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)
    assert _text(await eas_client.ping((fid, "Email"), heartbeat=1), "Status") == "1"

    response = await eas_client.send("Ping", None)
    assert response is not None
    assert _text(response, "Status") == "1"


async def test_folders_only_request_reuses_cached_heartbeat(eas: Fixture) -> None:
    """S11_TC01/R5836: after one full request, the folder list alone suffices."""
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)
    assert _text(await eas_client.ping((fid, "Email"), heartbeat=1), "Status") == "1"

    request = Element("Ping", "Ping")
    folder = request.add(Element("Ping", "Folders")).add(Element("Ping", "Folder"))
    folder.add(Element("Ping", "Id", text=fid))
    folder.add(Element("Ping", "Class", text="Email"))
    # Completes within the test budget only if the cached heartbeat (1s) is used.
    response = await asyncio.wait_for(eas_client.send("Ping", request), timeout=10)
    assert response is not None
    assert _text(response, "Status") == "1"


async def test_ping_reports_change_when_item_moved_into_monitored_folder(
    eas: Fixture,
) -> None:
    """S11_TC06 mirror: a MoveItems into a pinged folder fires Status 2."""
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)

    msg = EmailMessage()
    msg["From"] = "bob@example.net"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "Movable"
    msg.set_content("hi")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, msg.as_bytes())
        deleted_fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.DELETED.value,
            )
        )
    assert deleted_fid is not None
    dfid = str(deleted_fid)

    # Pick up the delivery and prime the destination folder's sync state.
    inbox_sync = await eas_client.sync(fid, _text(await eas_client.sync(fid, "0"), "SyncKey"))
    add = inbox_sync.find("Commands")
    assert add is not None
    server_id = _text(add.children[0], "ServerId")
    await eas_client.sync_poll(dfid, _text(await eas_client.sync(dfid, "0"), "SyncKey"))

    move_request = Element("Move", "MoveItems")
    move = move_request.add(Element("Move", "Move"))
    move.add(Element("Move", "SrcMsgId", text=server_id))
    move.add(Element("Move", "SrcFldId", text=fid))
    move.add(Element("Move", "DstFldId", text=dfid))
    move_response = await eas_client.send("MoveItems", move_request)
    assert move_response is not None
    assert _text(move_response.children[0], "Status") == "3"

    response = await eas_client.ping((dfid, "Email"), heartbeat=1)
    assert _text(response, "Status") == "2"
    folders = response.find("Folders")
    assert folders is not None
    assert [f.text for f in folders.children] == [dfid]


# --------------------------------------------------------------------------- #
# FilterType sync-window interaction — the busy-loop fix
# --------------------------------------------------------------------------- #


async def test_ping_stays_quiet_for_out_of_window_change(eas: Fixture) -> None:
    """An out-of-window item changed via another protocol must NOT wake a Ping
    on a filtered collection — the unfiltered-count wake loop this bundle fixes."""
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    _deliver_aged(factory, "ancient", age_days=40)
    await eas_client.folder_sync("0")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    # Cache FilterType 3 (7 days); the old item is out of window, poll is quiet.
    assert await eas_client.sync_poll(fid, key, filter_type=3, body_type=1) is None
    # A cross-protocol flag toggle bumps the old item's change_number.
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "ancient"))
        assert item is not None
        touch_item(session, item)
    # The filtered Ping stays quiet (Status 1); an unfiltered Ping woke forever.
    assert _text(await eas_client.ping((fid, "Email"), heartbeat=1), "Status") == "1"


async def test_ping_wakes_on_out_of_window_delete_then_quiets(eas: Fixture) -> None:
    """An out-of-window DELETE must still wake Ping (tombstones are unfiltered),
    the Sync acks it (sending no Delete for an item the device never held), and after the ack the
    Ping converges back to quiet."""
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    _deliver_aged(factory, "fresh", age_days=1)
    _deliver_aged(factory, "ancient", age_days=40)
    await eas_client.folder_sync("0")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    # From-scratch content sync at FilterType 3: only the in-window item, so the
    # watermark advances past it while the old item stays hidden.
    listed = await eas_client.sync(fid, key, filter_type=3, body_type=1)
    commands = listed.find("Commands")
    assert commands is not None and [c.tag for c in commands.children] == ["Add"]
    key = _text(listed, "SyncKey")
    # Delete the out-of-window item via another protocol: a tombstone past wm.
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "ancient"))
        assert item is not None
        delete_item(session, item)
    # The delete wakes Ping even though the item was never in the window.
    assert _text(await eas_client.ping((fid, "Email"), heartbeat=1), "Status") == "2"
    # The Sync moves the key past the delete without sending it: the device never held the item
    # (S1 held-item tracking), so a Delete would only name a ServerId it has not got. After the
    # ack the Ping is quiet again.
    synced = await eas_client.sync(fid, key, filter_type=3, body_type=1)
    assert synced.find("Commands") is None
    assert _text(synced, "SyncKey") != key
    key = _text(synced, "SyncKey")
    assert _text(await eas_client.ping((fid, "Email"), heartbeat=1), "Status") == "1"


# --------------------------------------------------------------------------- #
# b19: a Ping whose client has gone (the 2026-10-15 iPhone sitting held 20 of them at once)
# --------------------------------------------------------------------------- #


async def _until(condition: Callable[[], bool], *, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "condition not met in time"
        await asyncio.sleep(0.02)


def _serve_like_run_app(client: TestClient) -> None:
    """``web.run_app`` does not cancel a handler whose client has gone (``handler_cancellation``
    is off); aiohttp's TestServer turns it on, which would hide exactly what these tests are
    about. Put the test server back to the production setting."""
    runner = client.server.runner  # TestServer.runner, set once the server has started
    assert runner is not None and runner.server is not None
    runner.server.handler_cancellation = False


async def test_ping_ends_when_its_client_goes_away(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """iOS abandons its outstanding Ping when it has something else to send and opens a new one;
    aiohttp does not cancel the handler of a client that went. The abandoned Ping used to stay
    subscribed and re-read the store at every change until its heartbeat ran out -- 20 for one
    phone after half an hour -- and answer, to nobody, at the next folder change."""
    factory, client, bus = eas
    _serve_like_run_app(client)
    monkeypatch.setattr(ping_module, "CONNECTION_CHECK_INTERVAL", 0.05)
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)

    held = asyncio.create_task(eas_client.ping((fid, "Email"), heartbeat=60))
    await _until(lambda: bool(bus._waiters))  # noqa: SLF001 - the Ping is held, subscribed
    held.cancel()  # the phone drops the request (aiohttp closes the connection)
    with contextlib.suppress(asyncio.CancelledError):
        await held

    await _until(lambda: not bus._waiters)  # noqa: SLF001 - gone in a moment, not at 60 s


async def test_ping_of_a_client_that_stays_is_held_through_the_connection_checks(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The look at the connection must not cut a live Ping short: it is still held after many
    checks, and a change still wakes it."""
    factory, client, bus = eas
    monkeypatch.setattr(ping_module, "CONNECTION_CHECK_INTERVAL", 0.05)
    mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)

    held = asyncio.create_task(eas_client.ping((fid, "Email"), heartbeat=30))
    await asyncio.sleep(0.5)  # ten checks
    assert not held.done()

    _deliver_aged(factory, "arrived", age_days=0)
    bus.notify((mailbox_id, int(fid)))
    assert _text(await asyncio.wait_for(held, timeout=5), "Status") == "2"


# --------------------------------------------------------------------------- #
# b20: one held Ping per device. The phone keeps several Pings open on its one HTTP/2
# connection and ignores the older ones -- the proxy never closes anything, so the server must
# end a device's older Pings itself when a newer one arrives.
# --------------------------------------------------------------------------- #


def _held_pings(bus: NotificationBus) -> int:
    """How many Pings are held on the bus (each subscribes one event to each of its keys)."""
    return len({event for events in bus._waiters.values() for event in events})  # noqa: SLF001


def _pings(client: TestClient) -> ping_module.PingRegistry:
    return client.app[ping_module.PINGS_KEY]


async def _wait_held(bus: NotificationBus, count: int) -> None:
    await _until(lambda: _held_pings(bus) == count)


async def test_a_newer_ping_ends_the_devices_older_held_ping_with_status_1(eas: Fixture) -> None:
    """The older Ping answers Status 1 at once (not at its 60 s heartbeat) and leaves nothing
    subscribed; the newer one is the one held, and it still wakes on a change."""
    factory, client, bus = eas
    mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)

    older = asyncio.create_task(eas_client.ping((fid, "Email"), heartbeat=60))
    await _wait_held(bus, 1)
    started = asyncio.get_running_loop().time()
    newer = asyncio.create_task(eas_client.ping((fid, "Email"), heartbeat=60))

    response = await asyncio.wait_for(older, timeout=5)
    assert _text(response, "Status") == "1"
    assert asyncio.get_running_loop().time() - started < 3
    assert not newer.done()
    await _wait_held(bus, 1)  # the older one's subscription is gone; the newer one's is not
    assert len(_pings(client)) == 1

    _deliver_aged(factory, "after supersession", age_days=0)
    bus.notify((mailbox_id, int(fid)))
    response = await asyncio.wait_for(newer, timeout=5)
    assert _text(response, "Status") == "2"
    assert len(_pings(client)) == 0


async def test_only_the_newest_of_three_concurrent_pings_stays_held(eas: Fixture) -> None:
    """Three Pings of one device at once -- whichever order they reach the server in, two end
    with Status 1 and exactly one is held, and that one wakes on a change."""
    factory, client, bus = eas
    mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)

    tasks = [asyncio.create_task(eas_client.ping((fid, "Email"), heartbeat=60)) for _ in range(3)]
    await _until(lambda: sum(task.done() for task in tasks) == 2)
    await _wait_held(bus, 1)
    finished = [task for task in tasks if task.done()]
    assert [_text(task.result(), "Status") for task in finished] == ["1", "1"]
    (survivor,) = [task for task in tasks if not task.done()]

    _deliver_aged(factory, "for the survivor", age_days=0)
    bus.notify((mailbox_id, int(fid)))
    assert _text(await asyncio.wait_for(survivor, timeout=5), "Status") == "2"


async def test_a_body_less_ping_reissue_also_supersedes(eas: Fixture) -> None:
    """The re-issue from the cached parameters (an empty body, S11_TC08) is a Ping like the rest."""
    factory, client, bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)

    older = asyncio.create_task(eas_client.ping((fid, "Email"), heartbeat=60))
    await _wait_held(bus, 1)
    newer = asyncio.create_task(eas_client.send("Ping", None))

    assert _text(await asyncio.wait_for(older, timeout=5), "Status") == "1"
    await _wait_held(bus, 1)
    assert not newer.done()
    newer.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await newer


async def test_pings_of_two_devices_of_one_user_stay_independent(eas: Fixture) -> None:
    """Another phone (another DeviceId) of the same mailbox is another Ping: neither ends the
    other, and one change wakes both."""
    factory, client, bus = eas
    mailbox_id, fid = _inbox(factory)
    phone = _client(client)
    tablet = EasClient(client, username="alice@example.com", password="pw", device_id="OtherDevice")
    await _prime(phone, fid)
    await _prime(tablet, fid)

    on_phone = asyncio.create_task(phone.ping((fid, "Email"), heartbeat=60))
    on_tablet = asyncio.create_task(tablet.ping((fid, "Email"), heartbeat=60))
    await _wait_held(bus, 2)
    await asyncio.sleep(0.3)  # time enough for a wrongly superseded one to answer
    assert not on_phone.done() and not on_tablet.done()
    assert len(_pings(client)) == 2

    _deliver_aged(factory, "for both", age_days=0)
    bus.notify((mailbox_id, int(fid)))
    assert _text(await asyncio.wait_for(on_phone, timeout=5), "Status") == "2"
    assert _text(await asyncio.wait_for(on_tablet, timeout=5), "Status") == "2"
    assert len(_pings(client)) == 0


async def test_a_ping_that_fails_validation_does_not_end_the_held_one(eas: Fixture) -> None:
    """Only a Ping that is a real poll supersedes: a heartbeat out of range (Status 5) is
    answered at once and the device's held Ping stays held."""
    factory, client, bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)

    held = asyncio.create_task(eas_client.ping((fid, "Email"), heartbeat=60))
    await _wait_held(bus, 1)
    rejected = await eas_client.ping((fid, "Email"), heartbeat=ping_module.MAX_HEARTBEAT + 1)
    assert _text(rejected, "Status") == "5"
    await asyncio.sleep(0.3)
    assert not held.done()
    assert _held_pings(bus) == 1
    held.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await held


async def test_a_sync_from_the_same_device_does_not_end_a_held_ping(eas: Fixture) -> None:
    """The phone's Sync / FolderSync bursts arrive while its Ping is held: they are not a Ping.
    (This server holds no Sync, so a Sync's Wait has nothing to supersede or be superseded by.)"""
    factory, client, bus = eas
    mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await eas_client.folder_sync("0")
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    await eas_client.sync_poll(fid, key, body_type=1)

    held = asyncio.create_task(eas_client.ping((fid, "Email"), heartbeat=60))
    await _wait_held(bus, 1)
    await eas_client.folder_sync("0")
    await eas_client.sync(fid, "0")
    await asyncio.sleep(0.3)
    assert not held.done()

    held.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await held


async def test_a_ping_that_times_out_leaves_the_registry_empty(eas: Fixture) -> None:
    factory, client, _bus = eas
    _mailbox_id, fid = _inbox(factory)
    eas_client = _client(client)
    await _prime(eas_client, fid)
    assert _text(await eas_client.ping((fid, "Email"), heartbeat=1), "Status") == "1"
    assert len(_pings(client)) == 0


def test_the_later_arrival_wins_whichever_order_the_pings_are_claimed_in() -> None:
    """Each Ping validates in a worker thread before it claims, so the claims can be in the
    opposite order of the arrivals: the older arrival is then superseded at birth, and it must not
    displace (or, on release, remove) the newer one."""
    registry = ping_module.PingRegistry()
    older, newer = registry.arrive(), registry.arrive()
    live = registry.claim(7, newer)
    late = registry.claim(7, older)
    assert late.superseded and not live.superseded
    late.release()
    assert len(registry) == 1  # the late one never held the slot
    live.release()
    live.release()  # idempotent
    assert len(registry) == 0


def test_a_claim_supersedes_only_its_own_devices_ping() -> None:
    registry = ping_module.PingRegistry()
    first = registry.claim(1, registry.arrive())
    other_device = registry.claim(2, registry.arrive())
    second = registry.claim(1, registry.arrive())
    assert first.superseded
    assert not other_device.superseded and not second.superseded
    assert len(registry) == 2
