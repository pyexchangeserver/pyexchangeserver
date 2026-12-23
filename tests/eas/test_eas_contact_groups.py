"""Contact groups and oversized photos stay off the EAS Contacts collection.

A macOS Contacts group is an ``IPM.DistList`` item in the Contacts folder. [MS-ASCNTC] has no
element for one, so serving it as a contact gives iOS a blank card; Exchange keeps contact groups
out of EAS. Sync, GetItemEstimate (and Ping, which counts the same way) leave them out, and a
device that may already hold one from before gets a Delete. A photo the Mac set over EWS can be
far over [MS-ASCNTC]'s 48 KB: the contact is served without its ``Picture``.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.contacts import PICTURE_MAX_BASE64
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    SyncHeld,
    SyncState,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    delete_item,
    init_schema,
    session_scope,
    touch_item,
)

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'groups.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _child(element: Element, *tags: str) -> Element:
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    return node


def _text(element: Element, tag: str) -> str:
    value = _child(element, tag).text
    assert value is not None
    return value


def _contacts_folder(session: Session) -> Folder:
    mailbox = session.scalar(select(Mailbox))
    assert mailbox is not None
    folder = session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.CONTACTS.value
        )
    )
    assert folder is not None
    return folder


def _add(factory: sessionmaker[Session], message_class: str, subject: str, **props: str) -> int:
    """File an item in the Contacts folder (as the Mac's EWS CreateItem would); return its mid."""
    with session_scope(factory) as session:
        item = create_item(
            session,
            folder=_contacts_folder(session),
            message_class=message_class,
            subject=subject,
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in props.items()
            ],
        )
        return item.mid


def _touch(factory: sessionmaker[Session], mid: int) -> None:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        touch_item(session, item)


def _predate_held_tracking(factory: sessionmaker[Session]) -> None:
    """Make the device one that synced before ``sync_held`` existed: the server then seeds what it
    holds from the watermark on its next Sync, as it does for every device after the deploy."""
    with session_scope(factory) as session:
        session.execute(delete(SyncHeld))
        session.execute(update(SyncState).values(held_tracked=False))


def _fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        return str(_contacts_folder(session).fid)


def _commands(collection: Element) -> list[tuple[str, str]]:
    """``(Add|Change|Delete, ServerId)`` of a Sync Collection's Commands."""
    commands = collection.find("Commands")
    return [
        (command.tag, _text(command, "ServerId"))
        for command in (commands.children if commands is not None else [])
    ]


async def _device(fixture: Fixture) -> tuple[EasClient, str, str]:
    """A device that has primed the Contacts collection: ``(client, fid, sync_key)``."""
    factory, http = fixture
    eas_client = EasClient(http, username="alice@example.com", password="pw")
    fid = _fid(factory)
    return eas_client, fid, _text(await eas_client.sync(fid, "0"), "SyncKey")


async def test_a_fresh_device_is_sent_the_contacts_but_not_the_group(eas: Fixture) -> None:
    factory, _ = eas
    contact = _add(factory, "IPM.Contact", "", **{"eas:Contacts:FileAs": "Ann"})
    _add(factory, "IPM.DistList", "Family")

    eas_client, fid, key = await _device(eas)
    collection = await eas_client.sync(fid, key, body_type=1)

    assert _commands(collection) == [("Add", str(contact))]


async def test_a_group_added_later_is_never_sent(eas: Fixture) -> None:
    factory, _ = eas
    eas_client, fid, key = await _device(eas)

    _add(factory, "IPM.DistList", "Family")
    # Nothing to report: the device stays quiet, with no Commands (not an empty Add).
    assert await eas_client.sync_poll(fid, key, body_type=1) is None


async def test_get_item_estimate_does_not_count_the_group(eas: Fixture) -> None:
    factory, _ = eas
    eas_client, fid, key = await _device(eas)
    _add(factory, "IPM.DistList", "Family")
    _add(factory, "IPM.Contact", "", **{"eas:Contacts:FileAs": "Ann"})

    estimate = await eas_client.get_item_estimate(fid, key)
    assert _text(_child(estimate, "Collection"), "Estimate") == "1"


async def test_a_group_the_device_may_hold_is_deleted_not_sent_when_it_changes(
    eas: Fixture,
) -> None:
    """Before groups were kept off the collection the group went out as a blank contact. A device
    that synced then holds it; the first change to the group on the Mac tells that device to drop
    it."""
    factory, _ = eas
    group = _add(factory, "IPM.DistList", "Family")
    _add(factory, "IPM.Contact", "", **{"eas:Contacts:FileAs": "Ann"})  # moves the watermark on
    eas_client, fid, key = await _device(eas)
    collection = await eas_client.sync(fid, key, body_type=1)
    assert [tag for tag, _ in _commands(collection)] == ["Add"]  # Ann only, never the group
    key = _text(collection, "SyncKey")
    _predate_held_tracking(factory)

    _touch(factory, group)

    estimate = await eas_client.get_item_estimate(fid, key)
    assert _text(_child(estimate, "Collection"), "Estimate") == "1"
    collection = await eas_client.sync(fid, key, body_type=1)
    assert _commands(collection) == [("Delete", str(group))]


async def test_deleting_a_group_still_reaches_the_device_as_a_delete(eas: Fixture) -> None:
    factory, _ = eas
    group = _add(factory, "IPM.DistList", "Family")
    _add(factory, "IPM.Contact", "", **{"eas:Contacts:FileAs": "Ann"})
    eas_client, fid, key = await _device(eas)
    key = _text(await eas_client.sync(fid, key, body_type=1), "SyncKey")
    _predate_held_tracking(factory)

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == group))
        assert item is not None
        delete_item(session, item)

    collection = await eas_client.sync(fid, key, body_type=1)
    assert _commands(collection) == [("Delete", str(group))]


async def test_a_photo_over_48kb_is_not_given_to_the_phone(eas: Fixture) -> None:
    factory, _ = eas
    big = base64.b64encode(b"\xff\xd8" + b"\x00" * (100 * 1024)).decode("ascii")
    assert len(big) > PICTURE_MAX_BASE64
    _add(
        factory,
        "IPM.Contact",
        "",
        **{"eas:Contacts:FileAs": "Big Photo", "eas:Contacts:Picture": big},
    )

    eas_client, fid, key = await _device(eas)
    collection = await eas_client.sync(fid, key, body_type=1)
    data = _child(collection, "Commands", "Add", "ApplicationData")
    assert _text(data, "FileAs") == "Big Photo"  # the contact is served
    # Without the photo it may not hold, and told so: a Picture that is left out means "unchanged"
    # ([MS-ASCMD] 2.2.3.24) to a phone that has an older one.
    picture = data.find("Picture")
    assert picture is not None and not picture.text


async def test_a_photo_within_48kb_is_still_served(eas: Fixture) -> None:
    factory, _ = eas
    small = base64.b64encode(b"\xff\xd8" + b"\x00" * 1024).decode("ascii")
    _add(
        factory,
        "IPM.Contact",
        "",
        **{"eas:Contacts:FileAs": "Small Photo", "eas:Contacts:Picture": small},
    )

    eas_client, fid, key = await _device(eas)
    data = _child(
        await eas_client.sync(fid, key, body_type=1), "Commands", "Add", "ApplicationData"
    )
    assert _text(data, "Picture") == small
