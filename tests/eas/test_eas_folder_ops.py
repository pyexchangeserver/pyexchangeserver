"""FolderCreate/FolderDelete/FolderUpdate and FolderSync SyncKey-edge tests.

Linux-CI mirror of the MS-ASCMD Interop scenarios S02 (FolderCreate), S03
(FolderDelete), S05 (FolderUpdate) and the S04 TC05/TC06 SyncKey edge cases,
driven over the wire by the Layer-2 synthetic client.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    DEFAULT_FOLDERS,
    Folder,
    Item,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _child(element: Element, tag: str) -> Element:
    found = element.find(tag)
    assert found is not None, f"missing <{tag}>"
    return found


def _text(element: Element, tag: str) -> str:
    value = _child(element, tag).text
    assert value is not None
    return value


def _changes(response: Element, kind: str) -> list[Element]:
    return [c for c in _child(response, "Changes").children if c.tag == kind]


def _server_id_of(response: Element, display_name: str) -> str:
    """ServerId of the Add entry with the given DisplayName in a FolderSync."""
    for add in _changes(response, "Add"):
        if _text(add, "DisplayName") == display_name:
            return _text(add, "ServerId")
    raise AssertionError(f"no Add for folder {display_name!r}")


def _assert_error_shape(response: Element, status: str) -> None:
    """A failed folder operation returns Status only — no SyncKey/ServerId."""
    assert _text(response, "Status") == status
    assert response.find("SyncKey") is None
    assert response.find("ServerId") is None


async def _primed(client: TestClient) -> tuple[EasClient, str, Element]:
    """Prime the hierarchy; return (client, current SyncKey, priming response)."""
    eas_client = _make_client(client)
    response = await eas_client.folder_sync("0")
    assert _text(response, "Status") == "1"
    return eas_client, _text(response, "SyncKey"), response


# --------------------------------------------------------------------------- #
# The Search Folders root ("Finder") is invisible to EAS FolderSync
# --------------------------------------------------------------------------- #


async def test_folder_sync_omits_the_search_folders_root(eas: Fixture) -> None:
    """FolderSync must advertise exactly the EAS-visible set — never the Finder.

    The Search Folders root is a real store folder (EWS resolves and syncs it),
    but Exchange hides it from ActiveSync. Pin that here: a priming FolderSync
    surfaces every default folder that carries an EAS Type plus the virtual
    recipient-information cache, and NOT the searchfolders root. If it leaked in,
    the MS-ASCMD folder-count assertions (S02–S05) would regress.
    """
    _factory, client = eas
    _eas_client, _key, priming = await _primed(client)

    add_names = {_text(add, "DisplayName") for add in _changes(priming, "Add")}

    search_root = next(
        spec for spec in DEFAULT_FOLDERS if spec.role is SpecialFolder.SEARCH_FOLDERS_ROOT
    )
    assert search_root.eas_type is None  # guards the "no EAS Type" contract
    assert search_root.display_name not in add_names

    eas_visible = {spec.display_name for spec in DEFAULT_FOLDERS if spec.eas_type is not None}
    # Exactly the 10 EAS-visible defaults plus the virtual RI cache — no Finder.
    assert add_names == eas_visible | {"RecipientInfo"}


# --------------------------------------------------------------------------- #
# FolderSync SyncKey edges (S04 TC05/TC06)
# --------------------------------------------------------------------------- #


async def test_folder_sync_empty_sync_key_returns_status_9(eas: Fixture) -> None:
    _factory, client = eas
    response = await _make_client(client).folder_sync("")
    assert _text(response, "Status") == "9"
    assert response.find("SyncKey") is None
    assert response.find("Changes") is None


async def test_folder_sync_missing_sync_key_returns_status_10(eas: Fixture) -> None:
    _factory, client = eas
    request = Element("FolderHierarchy", "FolderSync")  # no SyncKey element at all
    response = await _make_client(client).send("FolderSync", request)
    assert response is not None
    assert _text(response, "Status") == "10"
    assert response.find("SyncKey") is None
    assert response.find("Changes") is None


async def test_second_device_priming_key_differs_from_first_device_mint(eas: Fixture) -> None:
    """S04 TC08 (R5020): the key FolderSync(0) mints on a second device differs
    from the one FolderCreate returned on the first at the same hierarchy state."""
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    created = await eas_client.folder_create(key, "Projects")
    first_device_key = _text(created, "SyncKey")

    second_device = EasClient(
        client, username="alice@example.com", password="pw", device_id="TestDevice2"
    )
    primed = await second_device.folder_sync("0")
    assert _text(primed, "Status") == "1"
    second_device_key = _text(primed, "SyncKey")
    assert second_device_key != first_device_key
    # Both keys stay live: each device's next FolderSync succeeds with its own.
    assert _text(await eas_client.folder_sync(first_device_key), "Status") == "1"
    assert _text(await second_device.folder_sync(second_device_key), "Status") == "1"


async def test_pre_nonce_sync_key_still_drives_a_delta(eas: Fixture) -> None:
    """A key issued before the uniqueness nonce existed (bare epoch.watermark)
    is accepted and resumes from the same watermark as its minted form."""
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    created = await eas_client.folder_create(key, "Projects")

    legacy = ".".join(key.split(".")[:2])  # the primed key without its nonce
    after = await eas_client.folder_sync(legacy)
    assert _text(after, "Status") == "1"
    assert _server_id_of(after, "Projects") == _text(created, "ServerId")


# --------------------------------------------------------------------------- #
# FolderCreate (S02)
# --------------------------------------------------------------------------- #


async def test_folder_create_success_returns_synckey_and_serverid(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    response = await eas_client.folder_create(key, "Projects")
    # Response element order per the FolderCreateResponse XSD.
    assert [c.tag for c in response.children] == ["Status", "SyncKey", "ServerId"]
    assert _text(response, "Status") == "1"
    assert _text(response, "SyncKey") not in ("", key)
    assert _text(response, "ServerId").isdigit()


async def test_folder_create_under_special_folder_is_allowed(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, primed = await _primed(client)
    inbox_id = _server_id_of(primed, "Inbox")
    response = await eas_client.folder_create(key, "Receipts", parent_id=inbox_id)
    assert _text(response, "Status") == "1"

    adds = _changes(await eas_client.folder_sync(key), "Add")
    entry = next(a for a in adds if _text(a, "DisplayName") == "Receipts")
    assert _text(entry, "ParentId") == inbox_id


async def test_folder_create_duplicate_name_returns_status_2(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    first = await eas_client.folder_create(key, "Projects")
    assert _text(first, "Status") == "1"
    second = await eas_client.folder_create(_text(first, "SyncKey"), "Projects")
    _assert_error_shape(second, "2")


async def test_folder_create_recipient_info_cache_type_returns_status_3(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    response = await eas_client.folder_create(key, "Cache", folder_type="19")
    _assert_error_shape(response, "3")


async def test_folder_create_under_recipient_info_cache_returns_status_3(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    # "RI" is Exchange's well-known ServerId for the recipient information
    # cache; creating a subfolder of it is refused with 3, not parent-not-found.
    response = await eas_client.folder_create(key, "Sub", parent_id="RI")
    _assert_error_shape(response, "3")


async def test_folder_create_unknown_parent_returns_status_5(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    for parent_id in ("99999", "InvalidParentId"):
        response = await eas_client.folder_create(key, "Orphan", parent_id=parent_id)
        _assert_error_shape(response, "5")


async def test_folder_create_invalid_sync_key_returns_status_9(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, _key, _ = await _primed(client)
    for bad_key in ("InvalidFolderSyncKey", "", "0"):
        response = await eas_client.folder_create(bad_key, "Projects")
        _assert_error_shape(response, "9")


async def test_folder_create_missing_sync_key_returns_status_10(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, _key, _ = await _primed(client)
    response = await eas_client.folder_create(None, "Projects")
    _assert_error_shape(response, "10")


async def test_folder_create_malformed_body_returns_status_10(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    # DisplayName absent, then empty (S02_TC02).
    _assert_error_shape(await eas_client.folder_create(key, None), "10")
    _assert_error_shape(await eas_client.folder_create(key, ""), "10")
    # ParentId absent, Type absent.
    _assert_error_shape(await eas_client.folder_create(key, "Projects", parent_id=None), "10")
    _assert_error_shape(await eas_client.folder_create(key, "Projects", folder_type=None), "10")
    # Type of a default folder (Inbox), then a non-numeric Type.
    _assert_error_shape(await eas_client.folder_create(key, "Projects", folder_type="2"), "10")
    _assert_error_shape(await eas_client.folder_create(key, "Projects", folder_type="abc"), "10")


async def test_folder_create_type_maps_to_folder_class(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    response = await eas_client.folder_create(key, "Family", folder_type="14")
    assert _text(response, "Status") == "1"
    adds = _changes(await eas_client.folder_sync(key), "Add")
    entry = next(a for a in adds if _text(a, "DisplayName") == "Family")
    assert _text(entry, "Type") == "14"  # user-created contacts folder


async def test_folder_sync_reports_add_after_create(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    created = await eas_client.folder_create(key, "Projects")
    server_id = _text(created, "ServerId")

    # The pre-operation key replays the create as an Add with the same ServerId.
    delta = await eas_client.folder_sync(key)
    adds = _changes(delta, "Add")
    assert [_text(a, "ServerId") for a in adds] == [server_id]
    assert _text(adds[0], "DisplayName") == "Projects"
    assert _text(adds[0], "ParentId") == "0"
    assert _text(adds[0], "Type") == "12"

    # The key minted by FolderCreate already covers the change.
    after = await eas_client.folder_sync(_text(created, "SyncKey"))
    assert _text(_child(after, "Changes"), "Count") == "0"


# --------------------------------------------------------------------------- #
# FolderDelete (S03)
# --------------------------------------------------------------------------- #


async def test_folder_delete_success_returns_synckey(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    created = await eas_client.folder_create(key, "Doomed")
    response = await eas_client.folder_delete(_text(created, "SyncKey"), _text(created, "ServerId"))
    assert [c.tag for c in response.children] == ["Status", "SyncKey"]
    assert _text(response, "Status") == "1"
    assert _text(response, "SyncKey") != _text(created, "SyncKey")


async def test_folder_delete_special_folder_returns_status_3(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, primed = await _primed(client)
    calendar_id = _server_id_of(primed, "Calendar")
    for server_id in (calendar_id, "0"):  # a default folder and the root itself
        response = await eas_client.folder_delete(key, server_id)
        _assert_error_shape(response, "3")


def _fid_nested_calendar(factory: sessionmaker[Session], holder_fid: int) -> None:
    """The state an earlier build could leave: Calendar moved under a user folder, with an event."""
    with session_scope(factory) as session:
        calendar = session.scalar(
            select(Folder).where(Folder.special_role == SpecialFolder.CALENDAR)
        )
        assert calendar is not None
        calendar.parent_fid = holder_fid
        create_item(session, folder=calendar, subject="an event")


async def test_folder_delete_refuses_a_folder_holding_a_built_in_folder(eas: Fixture) -> None:
    """Deleting a user folder with Calendar below it must not destroy Calendar."""
    factory, client = eas
    eas_client, key, _ = await _primed(client)
    created = await eas_client.folder_create(key, "Holder")
    holder_fid = int(_text(created, "ServerId"))
    _fid_nested_calendar(factory, holder_fid)
    response = await eas_client.folder_delete(_text(created, "SyncKey"), str(holder_fid))
    _assert_error_shape(response, "3")
    with session_scope(factory) as session:
        assert session.scalar(
            select(func.count()).select_from(Folder).where(Folder.fid == holder_fid)
        )
        calendar = session.scalar(
            select(Folder).where(Folder.special_role == SpecialFolder.CALENDAR)
        )
        assert calendar is not None and calendar.parent_fid == holder_fid
        assert (
            session.scalar(select(Item.subject).where(Item.folder_id == calendar.id)) == "an event"
        )


async def test_folder_delete_recipient_info_cache_returns_status_3(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    # The well-known "RI" ServerId gets the dedicated Status 3 (S03_TC02), not 4.
    response = await eas_client.folder_delete(key, "RI")
    _assert_error_shape(response, "3")


async def test_folder_delete_unknown_folder_returns_status_4(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    for server_id in ("InvalidServerId", "99999"):
        response = await eas_client.folder_delete(key, server_id)
        _assert_error_shape(response, "4")


async def test_folder_delete_empty_sync_key_returns_status_9(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    created = await eas_client.folder_create(key, "Doomed")
    response = await eas_client.folder_delete("", _text(created, "ServerId"))
    _assert_error_shape(response, "9")
    # The previously minted key remains valid after the failed attempt (S03_TC04).
    retry = await eas_client.folder_delete(_text(created, "SyncKey"), _text(created, "ServerId"))
    assert _text(retry, "Status") == "1"


async def test_folder_delete_malformed_returns_status_10(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    no_key = await eas_client.folder_delete(None, "1234")
    _assert_error_shape(no_key, "10")
    no_server_id = await eas_client.folder_delete(key, None)
    _assert_error_shape(no_server_id, "10")


async def test_folder_sync_reports_delete_after_delete(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    created = await eas_client.folder_create(key, "Doomed")
    server_id = _text(created, "ServerId")
    pre_delete_key = _text(created, "SyncKey")
    deleted = await eas_client.folder_delete(pre_delete_key, server_id)
    assert _text(deleted, "Status") == "1"

    # The pre-operation key replays the delete as a Delete with the same ServerId.
    delta = await eas_client.folder_sync(pre_delete_key)
    deletes = _changes(delta, "Delete")
    assert [_text(d, "ServerId") for d in deletes] == [server_id]

    after = await eas_client.folder_sync(_text(deleted, "SyncKey"))
    assert _text(_child(after, "Changes"), "Count") == "0"


async def test_folder_delete_removes_subtree(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    parent = await eas_client.folder_create(key, "Parent")
    child = await eas_client.folder_create(
        _text(parent, "SyncKey"), "Child", parent_id=_text(parent, "ServerId")
    )
    pre_delete_key = _text(child, "SyncKey")
    deleted = await eas_client.folder_delete(pre_delete_key, _text(parent, "ServerId"))
    assert _text(deleted, "Status") == "1"

    deletes = _changes(await eas_client.folder_sync(pre_delete_key), "Delete")
    assert {_text(d, "ServerId") for d in deletes} == {
        _text(parent, "ServerId"),
        _text(child, "ServerId"),
    }


# --------------------------------------------------------------------------- #
# FolderUpdate (S05)
# --------------------------------------------------------------------------- #


async def test_folder_update_rename_success(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    created = await eas_client.folder_create(key, "Projects")
    response = await eas_client.folder_update(
        _text(created, "SyncKey"), _text(created, "ServerId"), "Archive"
    )
    assert [c.tag for c in response.children] == ["Status", "SyncKey"]
    assert _text(response, "Status") == "1"
    assert _text(response, "SyncKey") != _text(created, "SyncKey")


async def test_folder_update_move_success(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    box = await eas_client.folder_create(key, "Box")
    item = await eas_client.folder_create(_text(box, "SyncKey"), "Item")
    pre_move_key = _text(item, "SyncKey")
    moved = await eas_client.folder_update(
        pre_move_key, _text(item, "ServerId"), "Item", parent_id=_text(box, "ServerId")
    )
    assert _text(moved, "Status") == "1"

    updates = _changes(await eas_client.folder_sync(pre_move_key), "Update")
    assert [_text(u, "ServerId") for u in updates] == [_text(item, "ServerId")]
    assert _text(updates[0], "ParentId") == _text(box, "ServerId")


async def test_folder_update_rename_to_own_name_is_success(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    created = await eas_client.folder_create(key, "Projects")
    response = await eas_client.folder_update(
        _text(created, "SyncKey"), _text(created, "ServerId"), "Projects"
    )
    assert _text(response, "Status") == "1"
    assert response.find("SyncKey") is not None


async def test_folder_update_duplicate_name_returns_status_2(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    first = await eas_client.folder_create(key, "Alpha")
    second = await eas_client.folder_create(_text(first, "SyncKey"), "Beta")
    # Rename collision with a sibling.
    renamed = await eas_client.folder_update(
        _text(second, "SyncKey"), _text(second, "ServerId"), "Alpha"
    )
    _assert_error_shape(renamed, "2")


async def test_folder_update_move_collision_returns_status_2(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, primed = await _primed(client)
    inbox_id = _server_id_of(primed, "Inbox")
    at_root = await eas_client.folder_create(key, "Same")
    in_inbox = await eas_client.folder_create(_text(at_root, "SyncKey"), "Same", parent_id=inbox_id)
    # Moving Inbox/Same to the root collides with the existing root/Same (S05_TC07).
    moved = await eas_client.folder_update(
        _text(in_inbox, "SyncKey"), _text(in_inbox, "ServerId"), "Same", parent_id="0"
    )
    _assert_error_shape(moved, "2")


async def test_folder_update_special_folder_returns_status_2(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, primed = await _primed(client)
    calendar_id = _server_id_of(primed, "Calendar")
    response = await eas_client.folder_update(key, calendar_id, "Notes")
    _assert_error_shape(response, "2")


async def test_folder_update_recipient_info_cache_returns_status_3(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    # S05_TC08 addresses the well-known "RI" ServerId and omits ParentId
    # entirely; the RI refusal (3) must win over the malformed-request 10.
    response = await eas_client.folder_update(key, "RI", "Renamed", parent_id=None)
    _assert_error_shape(response, "3")


async def test_folder_update_unknown_folder_returns_status_4(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    for server_id in ("InvalidServerId", "99999"):
        response = await eas_client.folder_update(key, server_id, "Renamed")
        _assert_error_shape(response, "4")


async def test_folder_update_unknown_parent_returns_status_5(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    created = await eas_client.folder_create(key, "Projects")
    response = await eas_client.folder_update(
        _text(created, "SyncKey"),
        _text(created, "ServerId"),
        "Projects",
        parent_id="InvalidParentId",
    )
    _assert_error_shape(response, "5")


async def test_folder_update_invalid_sync_key_returns_status_9(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    created = await eas_client.folder_create(key, "Projects")
    for bad_key in ("InvalidSyncKey", "", "0"):
        response = await eas_client.folder_update(bad_key, _text(created, "ServerId"), "Renamed")
        _assert_error_shape(response, "9")


async def test_folder_update_malformed_returns_status_10(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    created = await eas_client.folder_create(key, "Projects")
    new_key, server_id = _text(created, "SyncKey"), _text(created, "ServerId")
    # SyncKey, ServerId, DisplayName, and ParentId each absent in turn.
    _assert_error_shape(await eas_client.folder_update(None, server_id, "Renamed"), "10")
    _assert_error_shape(await eas_client.folder_update(new_key, None, "Renamed"), "10")
    _assert_error_shape(await eas_client.folder_update(new_key, server_id, None), "10")
    _assert_error_shape(
        await eas_client.folder_update(new_key, server_id, "Renamed", parent_id=None), "10"
    )
    # A Status element in the request is a semantic error (MS-ASCMD R3102).
    _assert_error_shape(
        await eas_client.folder_update(new_key, server_id, "Renamed", request_status="1"), "10"
    )


async def test_folder_update_move_under_own_subtree_returns_status_10(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    outer = await eas_client.folder_create(key, "Outer")
    inner = await eas_client.folder_create(
        _text(outer, "SyncKey"), "Inner", parent_id=_text(outer, "ServerId")
    )
    response = await eas_client.folder_update(
        _text(inner, "SyncKey"),
        _text(outer, "ServerId"),
        "Outer",
        parent_id=_text(inner, "ServerId"),
    )
    _assert_error_shape(response, "10")


async def test_folder_sync_reports_update_after_rename(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, key, _ = await _primed(client)
    created = await eas_client.folder_create(key, "Projects")
    pre_rename_key = _text(created, "SyncKey")
    renamed = await eas_client.folder_update(pre_rename_key, _text(created, "ServerId"), "Archive")
    assert _text(renamed, "Status") == "1"

    # The pre-operation key replays the rename as an Update, not an Add.
    delta = await eas_client.folder_sync(pre_rename_key)
    updates = _changes(delta, "Update")
    assert [_text(u, "ServerId") for u in updates] == [_text(created, "ServerId")]
    assert _text(updates[0], "DisplayName") == "Archive"
    assert _changes(delta, "Add") == []

    after = await eas_client.folder_sync(_text(renamed, "SyncKey"))
    assert _text(_child(after, "Changes"), "Count") == "0"
