"""End-to-end EWS folder-mutation tests (CreateFolder/DeleteFolder/UpdateFolder/
MoveFolder/FindFolder) plus GetUserAvailability free/busy.

Driven by the Layer-2 synthetic EwsClient over an in-process aiohttp server:
real SOAP envelopes, Basic auth, body-name dispatch, and the folder handlers
over the store. The SyncFolderHierarchy round-trips prove the change-number
and tombstone wiring — a mutation invisible to the shared delta engine would
silently strand every synced client.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import TypedDict
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import DISTINGUISHED_ROLE_BY_NAME, decode_change_key
from pyexchangeserver.ews.operations.getuseravailability import _MAX_MERGED_SLOTS, _merged_bitmap
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    DEFAULT_FOLDERS,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _response_code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _folder_element(message: Element) -> Element:
    """The single ``t:*Folder`` child of a successful response message."""
    folders = message.find(_m("Folders"))
    assert folders is not None, "missing <m:Folders>"
    folder = next(iter(folders), None)
    assert folder is not None, "<m:Folders> is empty"
    return folder


def _folder_id(message: Element) -> tuple[str, str]:
    """The ``(Id, ChangeKey)`` of the folder carried by a response message."""
    folder_id = _folder_element(message).find(_t("FolderId"))
    assert folder_id is not None, "missing <t:FolderId>"
    opaque = folder_id.get("Id")
    change_key = folder_id.get("ChangeKey")
    assert opaque and change_key
    return opaque, change_key


def _text(parent: Element, tag: str) -> str:
    node = parent.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _sync_state(message: Element) -> str:
    state = message.find(_m("SyncState"))
    assert state is not None and state.text, "missing <m:SyncState>"
    return state.text


def _changes(message: Element) -> list[Element]:
    changes = message.find(_m("Changes"))
    assert changes is not None, "missing <m:Changes>"
    return list(changes)


async def _create(ews_client: EwsClient, display_name: str) -> tuple[str, str]:
    """Create ``display_name`` under msgfolderroot; return ``(Id, ChangeKey)``."""
    (message,) = await ews_client.create_folder("msgfolderroot", display_name)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    return _folder_id(message)


# --------------------------------------------------------------------------- #
# CreateFolder
# --------------------------------------------------------------------------- #


async def test_create_folder_round_trips_via_get_folder(ews: Fixture) -> None:
    """CreateFolder returns a FolderId that GetFolder resolves with the given name."""
    _factory, client = ews
    ews_client = _make_client(client)
    opaque, change_key = await _create(ews_client, "Projects")
    assert decode_change_key(change_key) is not None

    (message,) = await ews_client.get_folder(opaque)
    assert message.get("ResponseClass") == "Success"
    folder = _folder_element(message)
    assert folder.tag == _t("Folder")  # IPF.Note default -> generic t:Folder
    assert _text(folder, _t("DisplayName")) == "Projects"
    returned = folder.find(_t("FolderId"))
    assert returned is not None and returned.get("Id") == opaque


async def test_create_folder_preserves_custom_folder_class(ews: Fixture) -> None:
    """An explicit t:FolderClass round-trips through GetFolder (MS-OXWSFOLD S03_TC01
    asserts the custom class survives a move)."""
    _factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_folder(
        "msgfolderroot", "Custom", folder_class="IPF.MyCustomFolderClass"
    )
    assert created.get("ResponseClass") == "Success"
    opaque = _folder_id(created)[0]

    (message,) = await ews_client.get_folder(opaque)
    folder = _folder_element(message)
    assert folder.tag == _t("Folder")  # an unknown class serves as generic t:Folder
    assert _text(folder, _t("FolderClass")) == "IPF.MyCustomFolderClass"


async def test_created_folder_surfaces_as_hierarchy_create(ews: Fixture) -> None:
    """A created folder is a t:Create in the next SyncFolderHierarchy (CN wiring)."""
    _factory, client = ews
    ews_client = _make_client(client)
    (primed,) = await ews_client.sync_folder_hierarchy()
    state = _sync_state(primed)

    opaque, _change_key = await _create(ews_client, "Projects")

    (message,) = await ews_client.sync_folder_hierarchy(state)
    assert message.get("ResponseClass") == "Success"
    (change,) = _changes(message)
    assert change.tag == _t("Create")
    folder = next(iter(change))
    assert _text(folder, _t("DisplayName")) == "Projects"
    folder_id = folder.find(_t("FolderId"))
    assert folder_id is not None and folder_id.get("Id") == opaque


# --------------------------------------------------------------------------- #
# UpdateFolder
# --------------------------------------------------------------------------- #


async def test_update_folder_renames_display_name(ews: Fixture) -> None:
    """folder:DisplayName via t:SetFolderField renames and bumps the ChangeKey."""
    _factory, client = ews
    ews_client = _make_client(client)
    opaque, created_key = await _create(ews_client, "Projects")

    (message,) = await ews_client.update_folder(opaque, display_name="Projects (renamed)")
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    updated_id, updated_key = _folder_id(message)
    assert updated_id == opaque  # the fid is stable across renames
    created_cn = decode_change_key(created_key)
    updated_cn = decode_change_key(updated_key)
    assert created_cn is not None and updated_cn is not None and updated_cn > created_cn

    (fetched,) = await ews_client.get_folder(opaque)
    assert fetched.get("ResponseClass") == "Success"
    assert _text(_folder_element(fetched), _t("DisplayName")) == "Projects (renamed)"


# --------------------------------------------------------------------------- #
# DeleteFolder
# --------------------------------------------------------------------------- #


async def test_delete_folder_removes_and_tombstones(ews: Fixture) -> None:
    """DeleteFolder removes the folder and leaves a hierarchy tombstone."""
    _factory, client = ews
    ews_client = _make_client(client)
    opaque, _change_key = await _create(ews_client, "Doomed")
    (primed,) = await ews_client.sync_folder_hierarchy()
    state = _sync_state(primed)

    (message,) = await ews_client.delete_folder(opaque)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"

    # The folder is gone...
    (missing,) = await ews_client.get_folder(opaque)
    assert missing.get("ResponseClass") == "Error"
    assert _response_code(missing) == "ErrorItemNotFound"

    # ...and the tombstone surfaces as a t:Delete carrying the stable FolderId.
    (synced,) = await ews_client.sync_folder_hierarchy(state)
    assert synced.get("ResponseClass") == "Success"
    (change,) = _changes(synced)
    assert change.tag == _t("Delete")
    folder_id = change.find(_t("FolderId"))
    assert folder_id is not None and folder_id.get("Id") == opaque


async def test_delete_distinguished_folder_is_refused(ews: Fixture) -> None:
    """Deleting a special-role folder (inbox) fails, and the folder survives."""
    _factory, client = ews
    ews_client = _make_client(client)
    (message,) = await ews_client.delete_folder("inbox")
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorDeleteDistinguishedFolder"

    (inbox,) = await ews_client.get_folder("inbox")
    assert inbox.get("ResponseClass") == "Success"
    assert _text(_folder_element(inbox), _t("DisplayName")) == "Inbox"


# --------------------------------------------------------------------------- #
# MoveFolder
# --------------------------------------------------------------------------- #


async def test_move_folder_reparents(ews: Fixture) -> None:
    """MoveFolder keeps the FolderId but the folder gains the new parent."""
    _factory, client = ews
    ews_client = _make_client(client)
    parent_id, _key = await _create(ews_client, "Parent")
    child_id, _key = await _create(ews_client, "Child")

    (message,) = await ews_client.move_folder(child_id, to_folder=parent_id)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    moved_id, _moved_key = _folder_id(message)
    assert moved_id == child_id  # the fid is stable across moves

    (fetched,) = await ews_client.get_folder(child_id)
    assert fetched.get("ResponseClass") == "Success"
    parent_ref = _folder_element(fetched).find(_t("ParentFolderId"))
    assert parent_ref is not None and parent_ref.get("Id") == parent_id


# --------------------------------------------------------------------------- #
# CopyFolder
# --------------------------------------------------------------------------- #


def _seed_item(factory: sessionmaker[Session], folder_ews_id: str, subject: str) -> None:
    """Create one plain item directly in the folder named by its opaque FolderId."""
    from sqlalchemy import select

    from pyexchangeserver.ews.folders import decode_folder_id
    from pyexchangeserver.store import Folder, create_item

    decoded = decode_folder_id(folder_ews_id)
    assert decoded is not None
    mailbox_id, fid = decoded
    with session_scope(factory) as store:
        folder = store.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.fid == fid)
        )
        assert folder is not None
        create_item(store, folder=folder, subject=subject)


def _child_folders(message: Element) -> list[Element]:
    """The ``t:*Folder`` children of a FindFolder response's RootFolder."""
    root = message.find(_m("RootFolder"))
    assert root is not None, "missing <m:RootFolder>"
    folders = root.find(_t("Folders"))
    assert folders is not None, "missing <t:Folders>"
    return list(folders)


def _child_folder_id(folder_element: Element) -> str:
    """The opaque ``Id`` of a ``t:*Folder`` element's ``t:FolderId``."""
    ref = folder_element.find(_t("FolderId"))
    assert ref is not None and ref.get("Id")
    return ref.get("Id", "")


def _item_rows(message: Element) -> list[tuple[str, str]]:
    """The ``(Subject, ItemId)`` pairs of a FindItem response's items, in order."""
    root = message.find(_m("RootFolder"))
    assert root is not None, "missing <m:RootFolder>"
    items = root.find(_t("Items"))
    assert items is not None, "missing <t:Items>"
    rows: list[tuple[str, str]] = []
    for item in items:
        subject = item.find(_t("Subject"))
        item_id = item.find(_t("ItemId"))
        assert item_id is not None and item_id.get("Id")
        rows.append(
            (subject.text if subject is not None and subject.text else "", item_id.get("Id", ""))
        )
    return rows


async def test_copy_folder_deep_subtree(ews: Fixture) -> None:
    """CopyFolder creates a fresh subtree under the destination: new FolderIds
    throughout, new ItemIds for every contained item, and the same parent/child
    topology and item content as the source."""
    factory, client = ews
    ews_client = _make_client(client)
    parent_id, _key = await _create(ews_client, "Parent")
    child_id, _key = await _create(ews_client, "Child")
    (reparent,) = await ews_client.move_folder(child_id, to_folder=parent_id)
    assert reparent.get("ResponseClass") == "Success"
    dest_id, _key = await _create(ews_client, "Dest")
    _seed_item(factory, parent_id, "In Parent")
    _seed_item(factory, child_id, "In Child")

    (message,) = await ews_client.copy_folder(parent_id, to_folder=dest_id)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    new_parent_id, _new_key = _folder_id(message)
    assert new_parent_id != parent_id  # a fresh FolderId, not the source's

    (fetched_new_parent,) = await ews_client.get_folder(new_parent_id)
    assert fetched_new_parent.get("ResponseClass") == "Success"
    new_parent_element = _folder_element(fetched_new_parent)
    assert _text(new_parent_element, _t("DisplayName")) == "Parent"
    parent_ref = new_parent_element.find(_t("ParentFolderId"))
    assert parent_ref is not None and parent_ref.get("Id") == dest_id

    (find_children,) = await ews_client.find_folder(new_parent_id)
    assert find_children.get("ResponseClass") == "Success"
    children = _child_folders(find_children)
    assert len(children) == 1
    new_child = children[0]
    assert _text(new_child, _t("DisplayName")) == "Child"
    new_child_id = _child_folder_id(new_child)
    assert new_child_id not in (parent_id, child_id, new_parent_id)

    (parent_items,) = await ews_client.find_item(new_parent_id)
    assert [subject for subject, _item_id in _item_rows(parent_items)] == ["In Parent"]
    (child_items,) = await ews_client.find_item(new_child_id)
    assert [subject for subject, _item_id in _item_rows(child_items)] == ["In Child"]

    # The copied item is a fresh row, not the source's.
    (source_parent_items,) = await ews_client.find_item(parent_id)
    source_item_id = _item_rows(source_parent_items)[0][1]
    copied_item_id = _item_rows(parent_items)[0][1]
    assert copied_item_id != source_item_id


async def test_copy_folder_source_intact(ews: Fixture) -> None:
    """The source subtree — folders and items alike — is unchanged after a copy."""
    factory, client = ews
    ews_client = _make_client(client)
    parent_id, _key = await _create(ews_client, "Parent")
    child_id, _key = await _create(ews_client, "Child")
    (reparent,) = await ews_client.move_folder(child_id, to_folder=parent_id)
    assert reparent.get("ResponseClass") == "Success"
    dest_id, _key = await _create(ews_client, "Dest")
    _seed_item(factory, parent_id, "In Parent")
    _seed_item(factory, child_id, "In Child")

    (before_parent_items,) = await ews_client.find_item(parent_id)
    (before_child_items,) = await ews_client.find_item(child_id)
    before_parent_rows = _item_rows(before_parent_items)
    before_child_rows = _item_rows(before_child_items)

    (message,) = await ews_client.copy_folder(parent_id, to_folder=dest_id)
    assert message.get("ResponseClass") == "Success"

    (after_parent,) = await ews_client.get_folder(parent_id)
    assert after_parent.get("ResponseClass") == "Success"

    (after_children,) = await ews_client.find_folder(parent_id)
    children = _child_folders(after_children)
    assert len(children) == 1
    assert _child_folder_id(children[0]) == child_id

    (after_parent_items,) = await ews_client.find_item(parent_id)
    (after_child_items,) = await ews_client.find_item(child_id)
    assert _item_rows(after_parent_items) == before_parent_rows
    assert _item_rows(after_child_items) == before_child_rows


async def test_copy_folder_into_own_descendant_errors(ews: Fixture) -> None:
    """Copying a folder into one of its own descendants is refused."""
    _factory, client = ews
    ews_client = _make_client(client)
    parent_id, _key = await _create(ews_client, "Parent")
    child_id, _key = await _create(ews_client, "Child")
    (reparent,) = await ews_client.move_folder(child_id, to_folder=parent_id)
    assert reparent.get("ResponseClass") == "Success"

    (message,) = await ews_client.copy_folder(parent_id, to_folder=child_id)
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorMoveCopyFailed"


async def test_copy_folder_bad_destination_errors(ews: Fixture) -> None:
    """An unresolvable ToFolderId fails the batch with ErrorMoveCopyFailed."""
    _factory, client = ews
    ews_client = _make_client(client)
    source_id, _key = await _create(ews_client, "Source")

    (message,) = await ews_client.copy_folder(source_id, to_folder="not-a-real-folder-id")
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorMoveCopyFailed"


async def test_copy_folder_missing_source_errors(ews: Fixture) -> None:
    """A source FolderId that does not resolve fails with ErrorFolderNotFound -- or, when the id is
    not an id at all ("not-a-real-folder-id"), with ErrorInvalidIdMalformed (this asserted
    ErrorFolderNotFound for the garbage id)."""
    _factory, client = ews
    ews_client = _make_client(client)
    dest_id, _key = await _create(ews_client, "Dest")

    (message,) = await ews_client.copy_folder("not-a-real-folder-id", to_folder=dest_id)
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorInvalidIdMalformed"


# --------------------------------------------------------------------------- #
# FindFolder
# --------------------------------------------------------------------------- #


async def test_find_folder_shallow_lists_msgfolderroot_children(ews: Fixture) -> None:
    """Shallow FindFolder returns the root's direct children, defaults and user's."""
    _factory, client = ews
    ews_client = _make_client(client)
    await _create(ews_client, "Projects")

    (message,) = await ews_client.find_folder("msgfolderroot")
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    root = message.find(_m("RootFolder"))
    assert root is not None, "missing <m:RootFolder>"
    assert root.get("IncludesLastItemInRange") == "true"
    folders = root.find(_t("Folders"))
    assert folders is not None, "missing <t:Folders>"
    names = {_text(folder, _t("DisplayName")) for folder in folders}
    # The Finder is a non-IPM folder, a child of `root` rather than of msgfolderroot (m3b). The
    # Journal and Sync Issues are provisioned children of it (m3c-01); Sync Issues' own three
    # children are one level down.
    expected = {spec.display_name for spec in DEFAULT_FOLDERS if not spec.non_ipm} | {
        "Journal",
        "Sync Issues",
        "Projects",
    }
    assert names == expected
    assert root.get("TotalItemsInView") == str(len(expected))


async def test_find_folder_searchfolders_returns_empty_success(ews: Fixture) -> None:
    """FindFolder/FindItem under searchfolders resolve to an empty view.

    This is the exact call MS-OXWSSYNC's CleanupMailBox makes after every case:
    a Deep FindFolder(searchfolders) then FindItem(searchfolders). Before the
    Search Folders root existed both returned ErrorFolderNotFound, and the C#
    adapter threw dereferencing the null folder array. They must now return
    Success with an empty <t:Folders>/<t:Items> so cleanup (hence the whole
    suite) can run.
    """
    _factory, client = ews
    ews_client = _make_client(client)

    (folders_msg,) = await ews_client.find_folder("searchfolders", "Deep")
    assert folders_msg.get("ResponseClass") == "Success"
    assert _response_code(folders_msg) == "NoError"
    root = folders_msg.find(_m("RootFolder"))
    assert root is not None and root.get("TotalItemsInView") == "0"
    folders = root.find(_t("Folders"))
    assert folders is not None and len(folders) == 0

    (items_msg,) = await ews_client.find_item("searchfolders")
    assert items_msg.get("ResponseClass") == "Success"
    items_root = items_msg.find(_m("RootFolder"))
    assert items_root is not None and items_root.get("TotalItemsInView") == "0"
    items = items_root.find(_t("Items"))
    assert items is not None and len(items) == 0


# --------------------------------------------------------------------------- #
# GetUserAvailability (stub)
# --------------------------------------------------------------------------- #


class _Window(TypedDict):
    start: str
    end: str


_WINDOW: _Window = {"start": "2026-08-01T00:00:00Z", "end": "2026-08-02T00:00:00Z"}


def _seed_appointment(
    factory: sessionmaker[Session], subject: str, start: str, end: str, busy: str = "2"
) -> None:
    from datetime import UTC, datetime

    from sqlalchemy import select

    from pyexchangeserver.store import ItemProperty, Mailbox, SpecialFolder, create_item
    from pyexchangeserver.store.service import folder_by_role

    with session_scope(factory) as store:
        mailbox = store.scalar(select(Mailbox))
        assert mailbox is not None
        calendar = folder_by_role(store, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        create_item(
            store,
            folder=calendar,
            message_class="IPM.Appointment",
            subject=subject,
            date_received=datetime.now(UTC),
            properties=[
                ItemProperty(prop_key="eas:Calendar:StartTime", prop_type=0x1F, value_text=start),
                ItemProperty(prop_key="eas:Calendar:EndTime", prop_type=0x1F, value_text=end),
                ItemProperty(prop_key="eas:Calendar:BusyStatus", prop_type=0x1F, value_text=busy),
            ],
        )


async def test_get_user_availability_empty_calendar_is_freebusy_view(ews: Fixture) -> None:
    """A reachable calendar with no appointments returns a FreeBusy view (empty array),
    not the old 'no information' stub."""
    _factory, client = ews
    (response,) = await _make_client(client).get_user_availability("alice@example.com", **_WINDOW)
    inner = response.find(_m("ResponseMessage"))
    assert inner is not None and inner.get("ResponseClass") == "Success"
    view = response.find(_m("FreeBusyView"))
    assert view is not None
    assert _text(view, _t("FreeBusyViewType")) == "FreeBusy"
    array = view.find(_t("CalendarEventArray"))
    assert array is not None and len(array) == 0


async def test_get_user_availability_reports_busy_appointment(ews: Fixture) -> None:
    """An appointment overlapping the window surfaces as a CalendarEvent with its
    Start/End/BusyType computed from the stored calendar item."""
    factory, client = ews
    _seed_appointment(factory, "Standup", "20260801T100000Z", "20260801T110000Z", busy="2")
    (response,) = await _make_client(client).get_user_availability("alice@example.com", **_WINDOW)
    view = response.find(_m("FreeBusyView"))
    assert view is not None
    events = view.findall(f"{_t('CalendarEventArray')}/{_t('CalendarEvent')}")
    assert len(events) == 1
    assert _text(events[0], _t("StartTime")) == "2026-08-01T10:00:00Z"
    assert _text(events[0], _t("EndTime")) == "2026-08-01T11:00:00Z"
    assert _text(events[0], _t("BusyType")) == "Busy"


async def test_get_user_availability_unknown_mailbox_is_none_view(ews: Fixture) -> None:
    """An unknown mailbox withholds availability with a 'None' view (no leak)."""
    _factory, client = ews
    (response,) = await _make_client(client).get_user_availability("ghost@example.com", **_WINDOW)
    view = response.find(_m("FreeBusyView"))
    assert view is not None and _text(view, _t("FreeBusyViewType")) == "None"


async def test_get_user_availability_merged_emits_bitmap(ews: Fixture) -> None:
    """A FreeBusyMerged request with a known interval carries a per-slot busy digit
    bitmap: slots overlapping the appointment are '2' (Busy), the rest '0' — and the
    bitmap element precedes the CalendarEventArray inside FreeBusyView (schema order)."""
    factory, client = ews
    _seed_appointment(factory, "Standup", "20260801T100000Z", "20260801T110000Z", busy="2")
    (response,) = await _make_client(client).get_user_availability(
        "alice@example.com", **_WINDOW, view="FreeBusyMerged", interval=60
    )
    view = response.find(_m("FreeBusyView"))
    assert view is not None
    merged = view.find(_t("MergedFreeBusy"))
    assert merged is not None and merged.text is not None
    # _WINDOW spans 24h in 60-minute slots; 10:00-11:00Z is slot index 10.
    expected = "".join("2" if i == 10 else "0" for i in range(24))
    assert merged.text == expected
    array = view.find(_t("CalendarEventArray"))
    assert array is not None
    children = list(view)
    assert children.index(merged) < children.index(array)


async def test_get_user_availability_merged_precedence(ews: Fixture) -> None:
    """When Tentative and OOF appointments overlap the same slot, OOF (higher
    precedence) wins that slot's digit."""
    factory, client = ews
    _seed_appointment(factory, "Hold", "20260801T100000Z", "20260801T103000Z", busy="1")
    _seed_appointment(factory, "OutOfOffice", "20260801T101000Z", "20260801T102000Z", busy="3")
    (response,) = await _make_client(client).get_user_availability(
        "alice@example.com", **_WINDOW, view="FreeBusyMerged", interval=60
    )
    view = response.find(_m("FreeBusyView"))
    assert view is not None
    merged = view.find(_t("MergedFreeBusy"))
    assert merged is not None and merged.text is not None
    assert merged.text[10] == "3"


async def test_get_user_availability_merged_absent_interval_defaults_to_thirty(
    ews: Fixture,
) -> None:
    """[MS-OXWAVLS] MergedFreeBusyIntervalInMinutes: "Default is 30", and MergedFreeBusy MUST be
    present for a Merged view. (This test used to pin the opposite: an absent interval omitted
    the bitmap.)"""
    factory, client = ews
    _seed_appointment(factory, "Standup", "20260801T100000Z", "20260801T110000Z", busy="2")
    (response,) = await _make_client(client).get_user_availability(
        "alice@example.com", **_WINDOW, view="FreeBusyMerged"
    )
    view = response.find(_m("FreeBusyView"))
    assert view is not None
    merged = view.find(_t("MergedFreeBusy"))
    assert merged is not None
    # 24h in 30-minute slots; 10:00-11:00Z is slots 20 and 21.
    assert merged.text == "".join("2" if i in (20, 21) else "0" for i in range(48))
    array = view.find(_t("CalendarEventArray"))
    assert array is not None and len(array) == 1


def test_merged_bitmap_over_cap_returns_no_bitmap_not_a_truncated_one() -> None:
    """Unit-level counterpart to the end-to-end huge-window test below, and the
    surviving half of a genuine disagreement between the two audit passes.

    One pass CLAMPED slot_count to its cap and still returned a bitmap; this one
    returns no bitmap at all. Clamping was rejected deliberately: it caps the
    slot COUNT, not the window, so a client asking about a multi-year range gets
    a bitmap covering only its first slice with nothing in the response marking
    it as truncated — every uncomputed slot reads as '0' (Free), which is a
    WRONG availability answer rather than a missing one. Degrading also matches
    this module's pre-existing posture for a missing/zero interval ("yields no
    bitmap ... rather than a divide-by-zero or 500").

    Retained from the clamping pass's test suite, re-asserted against the agreed
    semantics, so its unit-level coverage of `_merged_bitmap` (distinct from the
    end-to-end request path) is not lost in the reconciliation.
    """
    from datetime import UTC, datetime

    start = datetime(1, 1, 1, tzinfo=UTC)
    end = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)

    assert _merged_bitmap([], start, end, 1) == ""


def test_merged_bitmap_small_window_unaffected_by_clamp() -> None:
    """A normal small window (well under _MAX_MERGED_SLOTS) produces the exact same
    bitmap as before the DoS/validation hardening was added -- the fix must not
    change legitimate output."""
    from datetime import UTC, datetime

    start = datetime(2026, 8, 1, tzinfo=UTC)
    end = datetime(2026, 8, 2, tzinfo=UTC)  # 24h @ 60-minute slots = 24 slots
    events = [("2026-08-01T10:00:00Z", "2026-08-01T11:00:00Z", "Busy")]
    digits = _merged_bitmap(events, start, end, 60)
    expected = "".join("2" if i == 10 else "0" for i in range(24))
    assert digits == expected
    assert len(digits) < _MAX_MERGED_SLOTS


async def test_get_user_availability_merged_ordinary_request_bitmap_unchanged(
    ews: Fixture,
) -> None:
    """Regression fence: an ordinary in-range request (1-day window, 30-minute
    interval -- distinct from the 60-minute interval already covered by
    test_get_user_availability_merged_emits_bitmap) must still produce exactly
    the bitmap it did before the DoS/validation hardening -- 48 slots, '2' for
    every slot the 10:00-11:00Z appointment overlaps, '0' elsewhere."""
    factory, client = ews
    _seed_appointment(factory, "Standup", "20260801T100000Z", "20260801T110000Z", busy="2")
    (response,) = await _make_client(client).get_user_availability(
        "alice@example.com", **_WINDOW, view="FreeBusyMerged", interval=30
    )
    view = response.find(_m("FreeBusyView"))
    assert view is not None
    merged = view.find(_t("MergedFreeBusy"))
    assert merged is not None and merged.text is not None
    # _WINDOW spans 24h in 30-minute slots (48 total); 10:00-11:00Z is slots 20-21.
    expected = "".join("2" if i in (20, 21) else "0" for i in range(48))
    assert merged.text == expected


async def test_get_user_availability_merged_huge_window_is_bounded_not_oom(
    ews: Fixture,
) -> None:
    """The audit repro: StartTime=0001-01-01, EndTime=9999-12-31, interval=5
    (the smallest *in-range* interval; interval=1 from the original report is
    additionally rejected by the range check below) would demand slot_count =
    span_seconds / 300 ~= 1.05 billion slots -- tens of GB as a Python int
    list -- if unbounded. The handler must still answer with a small,
    well-formed response instead of raising MemoryError or hanging."""
    _factory, client = ews
    (response,) = await _make_client(client).get_user_availability(
        "alice@example.com",
        start="0001-01-01T00:00:00Z",
        end="9999-12-31T23:59:59Z",
        view="FreeBusyMerged",
        interval=5,
    )
    view = response.find(_m("FreeBusyView"))
    assert view is not None
    assert _text(view, _t("FreeBusyViewType")) == "FreeBusyMerged"
    # The window vastly exceeds the 42-day cap -> degrades to no bitmap (same
    # posture as a missing interval/window) rather than a truncated one.
    assert view.find(_t("MergedFreeBusy")) is None
    array = view.find(_t("CalendarEventArray"))
    assert array is not None and len(array) == 0


@pytest.mark.parametrize("interval", [0, 4, 1441])
async def test_get_user_availability_merged_interval_out_of_range_is_an_error(
    ews: Fixture, interval: int
) -> None:
    """MergedFreeBusyIntervalInMinutes outside the documented 5..1440 minute range
    ([MS-OXWAVLS] FreeBusyViewOptionsType) is ErrorInvalidMergedFreeBusyInterval for the mailbox
    -- a ``None`` view, no bitmap, no events -- not a silent bitmap-less Success (this
    test used to pin the silent degrade)."""
    factory, client = ews
    _seed_appointment(factory, "Standup", "20260801T100000Z", "20260801T110000Z", busy="2")
    (response,) = await _make_client(client).get_user_availability(
        "alice@example.com", **_WINDOW, view="FreeBusyMerged", interval=interval
    )
    message = response.find(_m("ResponseMessage"))
    assert message is not None and message.get("ResponseClass") == "Error"
    assert _text(message, _m("ResponseCode")) == "ErrorInvalidMergedFreeBusyInterval"
    view = response.find(_m("FreeBusyView"))
    assert view is not None
    assert _text(view, _t("FreeBusyViewType")) == "None"
    assert view.find(_t("MergedFreeBusy")) is None
    assert view.find(_t("CalendarEventArray")) is None


async def _availability_with_raw_interval(
    client: EwsClient, email: str, interval_xml: str
) -> Element:
    """Issue a FreeBusyMerged GetUserAvailabilityRequest with a raw
    MergedFreeBusyIntervalInMinutes element, bypassing EwsClient.get_user_availability's
    typed ``interval: int`` parameter -- needed to put wire text on the request that
    ``int()`` could never have produced (a superscript digit, Arabic-Indic digits).
    Returns the m:FreeBusyResponse element; a pre-fix server would 500 out of ``client.call``
    (EwsClientError) instead of returning one."""
    transition = (
        "<t:Bias>0</t:Bias><t:Time>00:00:00</t:Time>"
        "<t:DayOrder>1</t:DayOrder><t:Month>1</t:Month>"
        "<t:DayOfWeek>Sunday</t:DayOfWeek>"
    )
    body_xml = (
        "<m:GetUserAvailabilityRequest>"
        "<t:TimeZone><t:Bias>0</t:Bias>"
        f"<t:StandardTime>{transition}</t:StandardTime>"
        f"<t:DaylightTime>{transition}</t:DaylightTime>"
        "</t:TimeZone>"
        "<m:MailboxDataArray><t:MailboxData>"
        f"<t:Email><t:Address>{email}</t:Address></t:Email>"
        "<t:AttendeeType>Required</t:AttendeeType>"
        "</t:MailboxData></m:MailboxDataArray>"
        "<t:FreeBusyViewOptions>"
        "<t:TimeWindow>"
        f"<t:StartTime>{_WINDOW['start']}</t:StartTime>"
        f"<t:EndTime>{_WINDOW['end']}</t:EndTime>"
        "</t:TimeWindow>"
        f"<t:MergedFreeBusyIntervalInMinutes>{interval_xml}</t:MergedFreeBusyIntervalInMinutes>"
        "<t:RequestedView>FreeBusyMerged</t:RequestedView>"
        "</t:FreeBusyViewOptions>"
        "</m:GetUserAvailabilityRequest>"
    )
    response = await client.call(body_xml)
    (freebusy,) = response.findall(f"{{{NS_M}}}FreeBusyResponseArray/{{{NS_M}}}FreeBusyResponse")
    return freebusy


@pytest.mark.parametrize(
    "interval_xml",
    [
        pytest.param("²", id="superscript-two"),  # isdigit() True, int() raises
        pytest.param("١٢", id="arabic-indic-12"),  # isdigit() True, int() -> 12
    ],
)
async def test_get_user_availability_merged_non_ascii_digit_interval_is_an_invalid_interval(
    ews: Fixture, interval_xml: str
) -> None:
    """str.isdigit() accepts Unicode decimal digits int() can't parse (superscript
    '²' raises ValueError) and Unicode decimal digits int() parses to a number a
    client never sent (Arabic-Indic '١٢' -> 12). Both must be answered as an invalid
    interval (ErrorInvalidMergedFreeBusyInterval, no bitmap) rather than a 500 (the pre-fix
    behavior for the superscript case) or a silently-accepted value from a different digit
    system."""
    _factory, client = ews
    response = await _availability_with_raw_interval(
        _make_client(client), "alice@example.com", interval_xml
    )
    message = response.find(_m("ResponseMessage"))
    assert message is not None and message.get("ResponseClass") == "Error"
    assert _text(message, _m("ResponseCode")) == "ErrorInvalidMergedFreeBusyInterval"
    view = response.find(_m("FreeBusyView"))
    assert view is not None
    assert view.find(_t("MergedFreeBusy")) is None
    assert _text(view, _t("FreeBusyViewType")) == "None"


# --------------------------------------------------------------------------- #
# Basic auth (shared with EAS)
# --------------------------------------------------------------------------- #


async def test_domain_qualified_basic_username(ews: Fixture) -> None:
    """EWS shares the EAS Basic-auth path: the down-level "domain\\user" logon
    form (what .NET sends when a domain is set on the credential) must resolve
    to user@domain, case-insensitively."""
    _factory, client = ews
    qualified = EwsClient(client, username="EXAMPLE.com\\Alice", password="pw")
    (message,) = await qualified.get_folder("inbox")
    assert _response_code(message) == "NoError"


# --------------------------------------------------------------------------- #
# FolderPermission + cross-mailbox delegate access (MS-OXWSFOLD S07)
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def ews_two(tmp_path: Path) -> AsyncIterator[Fixture]:
    """Two provisioned users: alice (folder owner) and bob (delegate grantee)."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice A")
        create_user(session, "bob@example.com", "pw", display_name="Bob B")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _client(client: TestClient, address: str) -> EwsClient:
    return EwsClient(client, username=address, password="pw")


def _folder_ref_xml(value: str) -> str:
    """A t:DistinguishedFolderId/t:FolderId element (as the EwsClient tells apart)."""
    if value.lower() in DISTINGUISHED_ROLE_BY_NAME:
        return f'<t:DistinguishedFolderId Id="{value}"/>'
    return f'<t:FolderId Id="{value}"/>'


def _item_id(message: Element) -> str:
    """The ItemId ``Id`` of the item carried by a successful response message."""
    items = message.find(_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    item_id = item.find(_t("ItemId"))
    opaque = item_id.get("Id") if item_id is not None else None
    assert opaque, "missing <t:ItemId>"
    return opaque


#: An Owner-level grant (the S07_TC03 shape).
_OWNER_PERMISSION = "<t:PermissionLevel>Owner</t:PermissionLevel>"
#: A Custom level with every base right enabled (the S07_TC01 bundle).
_CUSTOM_ALL_ENABLED = (
    "<t:CanCreateItems>true</t:CanCreateItems>"
    "<t:CanCreateSubFolders>true</t:CanCreateSubFolders>"
    "<t:IsFolderOwner>true</t:IsFolderOwner>"
    "<t:IsFolderVisible>true</t:IsFolderVisible>"
    "<t:IsFolderContact>true</t:IsFolderContact>"
    "<t:EditItems>All</t:EditItems>"
    "<t:DeleteItems>All</t:DeleteItems>"
    "<t:ReadItems>FullDetails</t:ReadItems>"
    "<t:PermissionLevel>Custom</t:PermissionLevel>"
)
#: A Custom level with every base right disabled (the S07_TC02 bundle).
_CUSTOM_ALL_DISABLED = (
    "<t:CanCreateItems>false</t:CanCreateItems>"
    "<t:CanCreateSubFolders>false</t:CanCreateSubFolders>"
    "<t:IsFolderOwner>false</t:IsFolderOwner>"
    "<t:IsFolderVisible>false</t:IsFolderVisible>"
    "<t:IsFolderContact>false</t:IsFolderContact>"
    "<t:EditItems>None</t:EditItems>"
    "<t:DeleteItems>None</t:DeleteItems>"
    "<t:PermissionLevel>Custom</t:PermissionLevel>"
)


async def _create_folder_granting(
    owner: EwsClient, parent: str, display_name: str, grantee: str, rights_xml: str
) -> str:
    """CreateFolder under ``parent`` with a t:PermissionSet granting ``grantee``
    the rights in ``rights_xml``; return the new folder's opaque FolderId."""
    permission_set = (
        "<t:PermissionSet><t:Permissions><t:Permission>"
        f"<t:UserId><t:PrimarySmtpAddress>{grantee}</t:PrimarySmtpAddress></t:UserId>"
        f"{rights_xml}"
        "</t:Permission></t:Permissions></t:PermissionSet>"
    )
    body = (
        "<m:CreateFolder>"
        f"<m:ParentFolderId>{_folder_ref_xml(parent)}</m:ParentFolderId>"
        "<m:Folders><t:Folder>"
        f"<t:DisplayName>{display_name}</t:DisplayName>{permission_set}"
        "</t:Folder></m:Folders>"
        "</m:CreateFolder>"
    )
    response = await owner.call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateFolderResponseMessage')}")
    assert message.get("ResponseClass") == "Success"
    return _folder_id(message)[0]


async def _get_folder_permission_set(reader: EwsClient, folder_id: str) -> Element:
    """GetFolder AllProperties + folder:PermissionSet; return the folder element."""
    body = (
        "<m:GetFolder><m:FolderShape><t:BaseShape>AllProperties</t:BaseShape>"
        '<t:AdditionalProperties><t:FieldURI FieldURI="folder:PermissionSet"/>'
        "</t:AdditionalProperties></m:FolderShape>"
        f'<m:FolderIds><t:FolderId Id="{folder_id}"/></m:FolderIds></m:GetFolder>'
    )
    response = await reader.call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetFolderResponseMessage')}")
    assert message.get("ResponseClass") == "Success"
    return _folder_element(message)


async def test_permission_set_round_trips_via_get_folder(ews_two: Fixture) -> None:
    """CreateFolder persists a PermissionSet and GetFolder serializes it back with
    the implicit Default/Anonymous principals first, then the named grantee
    carrying SID/PrimarySmtpAddress/DisplayName (S07_TC03), plus EffectiveRights
    under AllProperties without a FieldURI."""
    _factory, client = ews_two
    alice = _client(client, "alice@example.com")
    bob = _client(client, "bob@example.com")
    folder_id = await _create_folder_granting(
        alice, "inbox", "Shared", "bob@example.com", _OWNER_PERMISSION
    )

    # bob (the grantee) reads back the folder he was granted access to, exactly as
    # S07_TC03's User2 does — the cross-mailbox folder resolution and PermissionSet
    # serialization in one call.
    folder = await _get_folder_permission_set(bob, folder_id)
    assert folder.find(_t("EffectiveRights")) is not None
    permissions = folder.findall(f"{_t('PermissionSet')}/{_t('Permissions')}/{_t('Permission')}")
    assert len(permissions) == 3
    default_user = permissions[0].find(f"{_t('UserId')}/{_t('DistinguishedUser')}")
    anon_user = permissions[1].find(f"{_t('UserId')}/{_t('DistinguishedUser')}")
    assert default_user is not None and default_user.text == "Default"
    assert anon_user is not None and anon_user.text == "Anonymous"
    granted = permissions[2].find(_t("UserId"))
    assert granted is not None
    assert _text(granted, _t("SID"))  # present (R1298); a synthetic well-formed SID
    assert _text(granted, _t("PrimarySmtpAddress")) == "bob@example.com"
    assert _text(granted, _t("DisplayName")) == "Bob B"
    assert _text(permissions[2], _t("PermissionLevel")) == "Owner"
    # Children in [MS-OXWSFOLD] PermissionType schema order (UserId leads) — the
    # order the suite's XmlSerializer requires to deserialize the response.
    assert [child.tag.split("}")[-1] for child in permissions[2]] == [
        "UserId",
        "CanCreateItems",
        "CanCreateSubFolders",
        "IsFolderOwner",
        "IsFolderVisible",
        "IsFolderContact",
        "EditItems",
        "DeleteItems",
        "ReadItems",
        "PermissionLevel",
    ]
    # UserIdType children also in schema order (SID, PrimarySmtpAddress, DisplayName).
    assert [child.tag.split("}")[-1] for child in granted] == [
        "SID",
        "PrimarySmtpAddress",
        "DisplayName",
    ]


@pytest.mark.parametrize("rights_xml", [_OWNER_PERMISSION, _CUSTOM_ALL_ENABLED])
async def test_delegate_write_grant_authorizes_shared_folder(
    ews_two: Fixture, rights_xml: str
) -> None:
    """An Owner / Custom-all grant lets the delegate create a subfolder and
    create/read/edit/delete items in the sharer's folder — addressed only by the
    FolderId/ItemId the owner's responses handed back (S07_TC01/TC03)."""
    _factory, client = ews_two
    alice = _client(client, "alice@example.com")
    bob = _client(client, "bob@example.com")
    folder_id = await _create_folder_granting(
        alice, "inbox", "Shared", "bob@example.com", rights_xml
    )
    # An item alice files that bob does not own.
    (seeded,) = await alice.create_item(
        "SaveOnly", subject="from alice", body="x", saved_folder=folder_id
    )
    assert seeded.get("ResponseClass") == "Success"
    not_owned = _item_id(seeded)

    # bob creates a subfolder under alice's folder.
    (sub,) = await bob.create_folder(folder_id, "Bob subfolder")
    assert sub.get("ResponseClass") == "Success"

    # bob files his own item there, then reads/edits/deletes both his and alice's.
    (owned_msg,) = await bob.create_item(
        "SaveOnly", subject="from bob", body="y", saved_folder=folder_id
    )
    assert owned_msg.get("ResponseClass") == "Success"
    owned = _item_id(owned_msg)
    for item_id in (not_owned, owned):
        (got,) = await bob.get_item(item_id)
        assert got.get("ResponseClass") == "Success"
        (edited,) = await bob.update_item(item_id, {"item:Subject": "edited by bob"})
        assert edited.get("ResponseClass") == "Success"
        (removed,) = await bob.delete_item(item_id, delete_type="HardDelete")
        assert removed.get("ResponseClass") == "Success"


async def test_delegate_none_grant_denies_shared_folder(ews_two: Fixture) -> None:
    """A Custom-all-disabled grant (level None) blocks every write and read on the
    sharer's folder, and leaks no existence — the delegate sees Error*NotFound
    (S07_TC02)."""
    _factory, client = ews_two
    alice = _client(client, "alice@example.com")
    bob = _client(client, "bob@example.com")
    folder_id = await _create_folder_granting(
        alice, "inbox", "Locked", "bob@example.com", _CUSTOM_ALL_DISABLED
    )
    (seeded,) = await alice.create_item(
        "SaveOnly", subject="secret", body="x", saved_folder=folder_id
    )
    not_owned = _item_id(seeded)

    (sub,) = await bob.create_folder(folder_id, "nope")
    assert sub.get("ResponseClass") == "Error"
    assert _response_code(sub) == "ErrorFolderNotFound"

    (blocked,) = await bob.create_item("SaveOnly", subject="nope", body="x", saved_folder=folder_id)
    assert blocked.get("ResponseClass") == "Error"
    assert _response_code(blocked) == "ErrorFolderNotFound"

    (got,) = await bob.get_item(not_owned)
    assert got.get("ResponseClass") == "Error"
    assert _response_code(got) == "ErrorItemNotFound"


async def test_delegate_owner_inherits_into_subfolder(ews_two: Fixture) -> None:
    """A subfolder created under an Owner-shared folder inherits the grant (Exchange
    copies parent permissions to a new child), so the delegate can read, rename and
    delete it though it carries no PermissionSet of its own (S07_TC03)."""
    _factory, client = ews_two
    alice = _client(client, "alice@example.com")
    bob = _client(client, "bob@example.com")
    folder_id = await _create_folder_granting(
        alice, "inbox", "Shared", "bob@example.com", _OWNER_PERMISSION
    )
    # alice creates a subfolder with no permission of its own.
    (sub,) = await alice.create_folder(folder_id, "Alice subfolder")
    assert sub.get("ResponseClass") == "Success"
    sub_id = _folder_id(sub)[0]

    (got,) = await bob.get_folder(sub_id)
    assert got.get("ResponseClass") == "Success"
    (renamed,) = await bob.update_folder(sub_id, display_name="Bob renamed")
    assert renamed.get("ResponseClass") == "Success"
    (deleted,) = await bob.delete_folder(sub_id, delete_type="HardDelete")
    assert deleted.get("ResponseClass") == "Success"
