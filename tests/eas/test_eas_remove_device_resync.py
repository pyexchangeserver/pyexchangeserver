"""A re-provisioned device must not resurrect its CLIENT-cached SyncKeys.

Repro: an iPhone re-provisions after ``pyexchange-admin remove-device`` (Status
144 -> new policy key), but — like real iOS — re-presents its stale,
pre-removal, non-zero item-collection SyncKey rather than re-priming from "0"
(only the hierarchy visibly re-primes). Re-provisioning gets the device a NEW
``device.id`` (the old row and its cascaded SyncState rows are gone), so the
question is whether the server can tell "a key this device never had" apart
from "a key from before its state was wiped" — nothing about the key ITSELF
says which.

An earlier fix rolled ``mailbox.sync_epoch`` in ``remove_devices`` to force an
epoch mismatch on the stale key. That worked but was collateral: ``sync_epoch``
is mailbox-wide, so invalidating one stale key this way forced every OTHER EAS
device on the mailbox to
re-prime too, whether or not they were ever touched by the removal.

The current fix moves the check to where the ambiguity actually lives: a
non-priming SyncKey is now rejected outright when no :class:`SyncState` row
exists for the (device, collection) making the claim
(``eas/commands/base.py::find_sync_state``, consulted from Sync/FolderSync/
FolderCreate/FolderDelete/FolderUpdate) — the same invalid-key status an
unparseable key already draws. ``remove_devices`` no longer touches
``sync_epoch`` at all: see its docstring in ``store/devices.py`` for the full
incident history and ``test_store_devices.py`` for the epoch-untouched proof.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    SpecialFolder,
    SyncState,
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    remove_devices,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]


def _message(subject: str, body: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject}@example.net>"
    msg.set_content(body)
    return msg.as_bytes()


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _child(element: Element, *tags: str) -> Element:
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    return node


def _text(element: Element, tag: str) -> str:
    value = _child(element, tag).text
    assert value is not None, f"<{tag}> has no text"
    return value


def _inbox_fid(factory: sessionmaker[Session]) -> str:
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
        return str(fid)


def _sync_epoch(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        return mailbox.sync_epoch


async def test_remove_device_forces_reprime_and_redelivers_mail(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _message("Hello iOS", "This is the body text."))
    fid = _inbox_fid(factory)
    eas_client = _client(client)

    # 1) Prime, then follow up: the message arrives as an Add and the device's
    #    sync_state row advances off watermark 0 (a real, non-priming key).
    primed = await eas_client.sync(fid, "0")
    assert _text(primed, "Status") == "1"
    prime_key = _text(primed, "SyncKey")
    assert prime_key != "0"

    followed_up = await eas_client.sync(fid, prime_key)
    assert _text(followed_up, "Status") == "1"
    adds = [c for c in _child(followed_up, "Commands").children if c.tag == "Add"]
    assert len(adds) == 1
    assert _text(_child(adds[0], "ApplicationData"), "Subject") == "Hello iOS"
    cached_key = _text(followed_up, "SyncKey")
    assert cached_key != "0"

    epoch_before = _sync_epoch(factory)

    # 2) The admin (or the user, self-service) removes the device partnership —
    #    exactly `pyexchange-admin remove-device`'s code path.
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == "alice@example.com"))
        assert user is not None
        removed = remove_devices(session, user)
        assert removed == 1

    epoch_after = _sync_epoch(factory)
    assert epoch_after == epoch_before, (
        "remove_devices must NOT roll mailbox.sync_epoch — the stale-key "
        "defect it used to work around this way is now fixed upstream"
    )

    # 3) The iPhone re-provisions (new Device row, new policy key) but — like
    #    real iOS — re-presents its OLD, client-cached, non-zero item SyncKey
    #    instead of re-priming. The new Device row has no SyncState of its own
    #    (the old row's rows cascade-deleted with it), so the server must
    #    reject the claim outright (Status 3, SyncKey "0") and force a
    #    re-prime, NOT go quiet with an empty response and strand the
    #    recreated sync_state row at watermark 0 forever.
    stale_result = await eas_client.sync_poll(fid, cached_key)
    assert stale_result is not None, (
        "server went quiet on a stale post-removal key instead of forcing a "
        "re-prime (Status 3) — this is the empty-response / stuck-Ping bug"
    )
    assert _text(stale_result, "Status") == "3"
    assert _text(stale_result, "SyncKey") == "0"

    # 4) Re-priming from "0" and following up must re-deliver the mail — proof
    #    the mailbox itself is fine and the device is no longer stranded.
    reprimed = await eas_client.sync(fid, "0")
    assert _text(reprimed, "Status") == "1"
    reprime_key = _text(reprimed, "SyncKey")

    redelivered = await eas_client.sync(fid, reprime_key)
    assert _text(redelivered, "Status") == "1"
    redelivered_adds = [c for c in _child(redelivered, "Commands").children if c.tag == "Add"]
    assert len(redelivered_adds) == 1
    assert _text(_child(redelivered_adds[0], "ApplicationData"), "Subject") == "Hello iOS"


async def test_synckey_replay_without_syncstate_forces_reprime_and_redelivers_mail(
    eas: Fixture,
) -> None:
    """The core fix in isolation, independent of ``remove_devices`` entirely:
    wiping a device's SyncState rows directly (what a cascade-delete off a
    brand-new ``device.id`` leaves behind for a genuinely re-provisioned
    device) and then replaying its old, well-formed, current-epoch item
    SyncKey must draw the invalid-key status (Status 3) and re-prime cleanly
    — not silently mint a fresh watermark-0 row and honor the stale claim.
    """
    factory, client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _message("Hello again", "This is the body text."))
    fid = _inbox_fid(factory)
    eas_client = _client(client)

    primed = await eas_client.sync(fid, "0")
    prime_key = _text(primed, "SyncKey")
    followed_up = await eas_client.sync(fid, prime_key)
    adds = [c for c in _child(followed_up, "Commands").children if c.tag == "Add"]
    assert len(adds) == 1
    cached_key = _text(followed_up, "SyncKey")

    epoch_before = _sync_epoch(factory)

    # Simulate re-provisioning WITHOUT touching the Device row or going
    # through remove_devices at all — just the SyncState wipe a cascade
    # delete off a new device.id would leave.
    with session_scope(factory) as session:
        session.execute(delete(SyncState))

    assert _sync_epoch(factory) == epoch_before  # untouched by the simulated wipe

    stale_result = await eas_client.sync_poll(fid, cached_key)
    assert stale_result is not None, "server must not go quiet on an orphaned key"
    assert _text(stale_result, "Status") == "3"
    assert _text(stale_result, "SyncKey") == "0"

    reprimed = await eas_client.sync(fid, "0")
    reprime_key = _text(reprimed, "SyncKey")
    redelivered = await eas_client.sync(fid, reprime_key)
    redelivered_adds = [c for c in _child(redelivered, "Commands").children if c.tag == "Add"]
    assert len(redelivered_adds) == 1
    assert _text(_child(redelivered_adds[0], "ApplicationData"), "Subject") == "Hello again"


async def test_foldersync_key_replay_without_syncstate_forces_reprime(eas: Fixture) -> None:
    """Same guard, FolderSync's collection: a well-formed, current-epoch
    hierarchy SyncKey with no recorded SyncState draws Status 9 (FolderSync's
    invalid-key status) and a subsequent SyncKey-0 FolderSync re-primes
    cleanly."""
    factory, client = eas
    eas_client = _client(client)

    primed = await eas_client.folder_sync("0")
    assert _text(primed, "Status") == "1"
    cached_key = _text(primed, "SyncKey")
    assert cached_key != "0"

    with session_scope(factory) as session:
        session.execute(delete(SyncState))

    stale = await eas_client.folder_sync(cached_key)
    assert _text(stale, "Status") == "9"

    reprimed = await eas_client.folder_sync("0")
    assert _text(reprimed, "Status") == "1"
    assert _text(reprimed, "SyncKey") != "0"


async def test_prev_sync_key_replay_still_succeeds_with_state_present(eas: Fixture) -> None:
    """The tolerance fence must not regress: the new check only fires when NO
    SyncState row exists at all, so a device that HAS one can still replay a
    key other than its current ``sync_key`` (here, what has since become
    ``prev_sync_key``) and get a normal ack rather than the new rejection."""
    factory, client = eas
    fid = _inbox_fid(factory)
    eas_client = _client(client)

    primed = await eas_client.sync(fid, "0")
    key1 = _text(primed, "SyncKey")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _message("One", "body text"))

    followed_up = await eas_client.sync(fid, key1)  # key1 demotes to prev_sync_key
    key2 = _text(followed_up, "SyncKey")
    assert key2 != key1

    replay = await eas_client.sync(fid, key1)
    assert _text(replay, "Status") == "1"


async def test_remove_device_does_not_disturb_other_device_still_syncing(eas: Fixture) -> None:
    """The whole point of removing the epoch-roll workaround: removing one
    device's partnership must not force a SECOND device sharing the mailbox
    to re-prime, and must not touch ``mailbox.sync_epoch`` (which is what the
    old fix used to disturb the survivor through)."""
    factory, client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _message("Before removal", "first body"))
    fid = _inbox_fid(factory)

    device_a = EasClient(client, username="alice@example.com", password="pw", device_id="PHONE-A")
    device_b = EasClient(client, username="alice@example.com", password="pw", device_id="PHONE-B")

    a_key1 = _text(await device_a.sync(fid, "0"), "SyncKey")
    a_synced = await device_a.sync(fid, a_key1)
    assert len([c for c in _child(a_synced, "Commands").children if c.tag == "Add"]) == 1
    a_key = _text(a_synced, "SyncKey")

    b_key1 = _text(await device_b.sync(fid, "0"), "SyncKey")
    b_synced = await device_b.sync(fid, b_key1)
    assert len([c for c in _child(b_synced, "Commands").children if c.tag == "Add"]) == 1
    b_key = _text(b_synced, "SyncKey")

    epoch_before = _sync_epoch(factory)

    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == "alice@example.com"))
        assert user is not None
        removed = remove_devices(session, user, device_id="PHONE-A")
        assert removed == 1

    assert _sync_epoch(factory) == epoch_before, (
        "removing PHONE-A must not roll the shared mailbox.sync_epoch — that "
        "would needlessly force PHONE-B to re-prime"
    )

    # PHONE-B's already-cached key keeps working uninterrupted: new mail rides
    # a normal delta ack (Status 1), never an epoch-mismatch re-prime (Status 3).
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _message("After removal", "second body"))
    b_poll = await device_b.sync_poll(fid, b_key)
    assert b_poll is not None
    assert _text(b_poll, "Status") == "1"
    b_adds = [c for c in _child(b_poll, "Commands").children if c.tag == "Add"]
    assert len(b_adds) == 1
    assert _text(_child(b_adds[0], "ApplicationData"), "Subject") == "After removal"

    # PHONE-A, meanwhile, is the one that gets the invalid-key re-prime — its
    # own SyncState is gone (new device.id on the next request), not the
    # mailbox's epoch.
    a_stale = await device_a.sync_poll(fid, a_key)
    assert a_stale is not None
    assert _text(a_stale, "Status") == "3"
