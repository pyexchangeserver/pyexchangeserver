"""End-to-end EWS SyncFolderHierarchy / SyncFolderItems tests.

Driven by the Layer-2 synthetic EwsClient over an in-process aiohttp server:
real SOAP envelopes, Basic auth, body-name dispatch, and the sync handlers over
the shared store delta engine. Items are seeded through the real delivery path.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import decode_folder_id
from pyexchangeserver.ews.items import decode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.state import encode_sync_state
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    DEFAULT_FOLDERS,
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_folder,
    create_session_factory,
    create_user,
    delete_item,
    init_schema,
    session_scope,
    update_folder,
)

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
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


def _sync_state(message: Element) -> str:
    state = message.find(_m("SyncState"))
    assert state is not None and state.text, "missing <m:SyncState>"
    return state.text


def _changes(message: Element) -> list[Element]:
    changes = message.find(_m("Changes"))
    assert changes is not None, "missing <m:Changes>"
    return list(changes)


def _flag_text(message: Element, local: str) -> str:
    node = message.find(_m(local))
    assert node is not None and node.text is not None, f"missing <m:{local}>"
    return node.text


def _text(parent: Element, tag: str) -> str:
    node = parent.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _single_child(element: Element) -> Element:
    child = next(iter(element), None)
    assert child is not None, f"<{element.tag}> is empty"
    return child


def _message(subject: str, body: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject}@example.net>"
    msg.set_content(body)
    return msg.as_bytes()


def _deliver(factory: sessionmaker[Session], *messages: bytes) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        for raw in messages:
            deliver(session, mailbox, raw)


def _mailbox_epoch(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        return mailbox.sync_epoch


def _delete_by_subject(factory: sessionmaker[Session], subject: str) -> int:
    """Delete the (single) item with ``subject``; return its mid."""
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None
        mid = item.mid
        delete_item(session, item)
        return mid


# --------------------------------------------------------------------------- #
# SyncFolderHierarchy
# --------------------------------------------------------------------------- #


async def test_hierarchy_priming_creates_default_folders(ews: Fixture) -> None:
    _factory, client = ews
    (message,) = await _make_client(client).sync_folder_hierarchy()
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    assert _flag_text(message, "IncludesLastFolderInRange") == "true"
    assert _sync_state(message)

    changes = _changes(message)
    assert all(change.tag == _t("Create") for change in changes), "priming emits only Creates"
    names = {_text(_single_child(change), _t("DisplayName")) for change in changes}
    # No SyncFolderId syncs the IPM subtree: every default folder except the non-IPM Finder, plus
    # the provisioned IPM folders (m3c-01: the Journal and the Sync Issues family; the hidden
    # non-IPM Recoverable Items tree is outside it).
    assert names == {spec.display_name for spec in DEFAULT_FOLDERS if not spec.non_ipm} | {
        "Journal",
        "Sync Issues",
        "Conflicts",
        "Local Failures",
        "Server Failures",
    }


async def test_hierarchy_priming_includes_search_folders_root(ews: Fixture) -> None:
    """EWS SyncFolderHierarchy surfaces the Finder root (unlike EAS FolderSync) -- when the sync
    is rooted at the mailbox root, where it lives (m3b: it is a non-IPM folder, so the unscoped
    IPM-subtree sync no longer carries it).

    The MS-OXWSSYNC suite reaches the Search Folders root through EWS, so it must
    appear as a Create on the mailbox root's hierarchy — a generic t:Folder.
    """
    _factory, client = ews
    (message,) = await _make_client(client).sync_folder_hierarchy(sync_folder_id="root")
    creates = _changes(message)
    finder = [
        change for change in creates if _text(_single_child(change), _t("DisplayName")) == "Finder"
    ]
    assert len(finder) == 1, "the Search Folders root must be synced to EWS clients"
    assert _single_child(finder[0]).tag == _t("Folder")
    (unscoped,) = await _make_client(client).sync_folder_hierarchy()
    assert "Finder" not in {
        _text(_single_child(change), _t("DisplayName")) for change in _changes(unscoped)
    }


async def test_hierarchy_priming_orders_parent_before_child(ews: Fixture) -> None:
    """A child folder never precedes its parent, even when change-number order inverts."""
    factory, client = ews
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        root = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.ROOT.value,
            )
        )
        assert root is not None
        parent = create_folder(
            session, mailbox_id=mailbox.id, parent_fid=root.fid, display_name="Projects"
        )
        create_folder(session, mailbox_id=mailbox.id, parent_fid=parent.fid, display_name="Alpha")
        # Renaming the parent bumps its change_number past the child's, so raw
        # change-number order would emit the child first.
        update_folder(session, parent, display_name="Projects (renamed)")

    (message,) = await _make_client(client).sync_folder_hierarchy()
    assert message.get("ResponseClass") == "Success"
    changes = _changes(message)
    assert all(change.tag == _t("Create") for change in changes)

    ordered: list[tuple[int, int | None, str]] = []
    for change in changes:
        folder = _single_child(change)
        folder_id = folder.find(_t("FolderId"))
        assert folder_id is not None
        decoded = decode_folder_id(folder_id.get("Id", ""))
        assert decoded is not None
        parent_fid: int | None = None
        parent_id = folder.find(_t("ParentFolderId"))
        if parent_id is not None:
            parent_decoded = decode_folder_id(parent_id.get("Id", ""))
            assert parent_decoded is not None
            parent_fid = parent_decoded[1]
        ordered.append((decoded[1], parent_fid, _text(folder, _t("DisplayName"))))

    batch_fids = {fid for fid, _parent, _name in ordered}
    seen: set[int] = set()
    for fid, parent_fid, name in ordered:
        if parent_fid is not None and parent_fid in batch_fids:
            assert parent_fid in seen, f"child {name!r} preceded its parent"
        seen.add(fid)
    names = [name for _fid, _parent, name in ordered]
    assert names.index("Projects (renamed)") < names.index("Alpha")


async def test_hierarchy_incremental_returns_no_changes(ews: Fixture) -> None:
    _factory, client = ews
    ews_client = _make_client(client)
    (primed,) = await ews_client.sync_folder_hierarchy()
    state = _sync_state(primed)

    (message,) = await ews_client.sync_folder_hierarchy(state)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    assert _flag_text(message, "IncludesLastFolderInRange") == "true"
    assert _changes(message) == []
    assert _sync_state(message)  # a fresh state is still returned


async def test_hierarchy_id_only_calendar_subfolder_emits_only_folder_id(ews: Fixture) -> None:
    """IdOnly emits only the FolderId per folder — even for a typed CalendarFolder
    that has a parent (MS-OXWSSYNC R2573: BaseShape IdOnly is "only the ... ID").
    """
    factory, client = ews
    ews_client = _make_client(client)
    (primed,) = await ews_client.sync_folder_hierarchy(shape="IdOnly")
    state = _sync_state(primed)

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        calendar = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.CALENDAR.value,
            )
        )
        assert calendar is not None
        create_folder(
            session,
            mailbox_id=mailbox.id,
            parent_fid=calendar.fid,
            display_name="Team Calendar",
            folder_class="IPF.Appointment",
        )

    (message,) = await ews_client.sync_folder_hierarchy(state, shape="IdOnly")
    assert message.get("ResponseClass") == "Success"
    (change,) = _changes(message)
    assert change.tag == _t("Create")
    folder = _single_child(change)
    assert folder.tag == _t("CalendarFolder")  # IPF.Appointment -> t:CalendarFolder
    children = list(folder)
    assert len(children) == 1 and children[0].tag == _t("FolderId")
    assert children[0].get("Id")
    # ParentFolderId (and every non-id child) is withheld so IsIdOnly holds.
    assert folder.find(_t("ParentFolderId")) is None
    assert folder.find(_t("DisplayName")) is None


async def test_hierarchy_malformed_sync_state_is_error(ews: Fixture) -> None:
    """A present-but-unissued SyncState faults; absent/valid states still work."""
    _factory, client = ews
    ews_client = _make_client(client)

    # "H4sIAAA==" is the MS-OXWSSYNC suite's InvalidSyncState (gzip-ish bytes).
    (bad,) = await ews_client.sync_folder_hierarchy("H4sIAAA==")
    assert bad.get("ResponseClass") == "Error"
    assert _response_code(bad) == "ErrorInvalidSyncStateData"

    # An absent SyncState still primes, and the returned state round-trips.
    (primed,) = await ews_client.sync_folder_hierarchy()
    assert primed.get("ResponseClass") == "Success"
    (after,) = await ews_client.sync_folder_hierarchy(_sync_state(primed))
    assert after.get("ResponseClass") == "Success"
    assert _changes(after) == []


# --------------------------------------------------------------------------- #
# SyncFolderItems
# --------------------------------------------------------------------------- #


async def test_items_priming_default_shape(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, _message("First", "one"), _message("Second", "two"))

    (message,) = await _make_client(client).sync_folder_items("inbox")
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    assert _flag_text(message, "IncludesLastItemInRange") == "true"
    assert _sync_state(message)

    changes = _changes(message)
    assert [change.tag for change in changes] == [_t("Create"), _t("Create")]
    subjects: set[str] = set()
    for change in changes:
        item = _single_child(change)
        assert item.tag == _t("Message")  # IPM.Note -> t:Message
        item_id = item.find(_t("ItemId"))
        assert item_id is not None and item_id.get("Id")
        assert _text(item, _t("ItemClass")) == "IPM.Note"
        assert _text(item, _t("IsRead")) == "false"
        subjects.add(_text(item, _t("Subject")))
    assert subjects == {"First", "Second"}


async def test_items_priming_id_only_shape(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, _message("First", "one"))

    (message,) = await _make_client(client).sync_folder_items("inbox", shape="IdOnly")
    assert message.get("ResponseClass") == "Success"
    (change,) = _changes(message)
    item = _single_child(change)
    children = list(item)
    assert len(children) == 1 and children[0].tag == _t("ItemId")
    assert children[0].get("Id")


async def test_items_paging_with_max_changes(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, _message("First", "one"), _message("Second", "two"))
    ews_client = _make_client(client)

    (first,) = await ews_client.sync_folder_items("inbox", max_changes=1)
    assert first.get("ResponseClass") == "Success"
    assert _flag_text(first, "IncludesLastItemInRange") == "false"
    (change,) = _changes(first)
    assert change.tag == _t("Create")
    first_subject = _text(_single_child(change), _t("Subject"))

    (second,) = await ews_client.sync_folder_items("inbox", _sync_state(first), max_changes=1)
    assert second.get("ResponseClass") == "Success"
    assert _flag_text(second, "IncludesLastItemInRange") == "true"
    (change,) = _changes(second)
    assert change.tag == _t("Create")
    second_subject = _text(_single_child(change), _t("Subject"))
    assert {first_subject, second_subject} == {"First", "Second"}


async def test_delete_surfaces_incrementally_but_not_on_priming(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, _message("Keep", "stays"), _message("Doomed", "goes"))
    ews_client = _make_client(client)

    (primed,) = await ews_client.sync_folder_items("inbox")
    state = _sync_state(primed)
    deleted_mid = _delete_by_subject(factory, "Doomed")

    # The incremental sync reports exactly the delete, with the item's stable Id.
    (message,) = await ews_client.sync_folder_items("inbox", state)
    assert message.get("ResponseClass") == "Success"
    (change,) = _changes(message)
    assert change.tag == _t("Delete")
    item_id = _single_child(change)
    assert item_id.tag == _t("ItemId")
    decoded = decode_item_id(item_id.get("Id", ""))
    assert decoded is not None and decoded[1] == deleted_mid

    # A fresh priming sync after the delete never emits a Delete.
    (fresh,) = await ews_client.sync_folder_items("inbox")
    tags = [change.tag for change in _changes(fresh)]
    assert _t("Delete") not in tags
    assert tags == [_t("Create")]  # only the surviving item


@pytest.mark.parametrize("max_changes", [0, 999])
async def test_max_changes_out_of_range_is_error(ews: Fixture, max_changes: int) -> None:
    """MaxChangesReturned outside 1..512 is a protocol error, never clamped."""
    _factory, client = ews
    (message,) = await _make_client(client).sync_folder_items("inbox", max_changes=max_changes)
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorInvalidSyncStateData"


async def test_epoch_mismatch_state_is_a_fresh_full_sync(ews: Fixture) -> None:
    """A SyncState from another epoch (e.g. a restored backup) primes from zero."""
    factory, client = ews
    _deliver(factory, _message("Keep", "stays"), _message("Doomed", "goes"))
    ews_client = _make_client(client)
    (primed,) = await ews_client.sync_folder_items("inbox")
    _delete_by_subject(factory, "Doomed")
    assert _sync_state(primed)  # the good state exists; we present a stale one instead

    stale = encode_sync_state(f"{_mailbox_epoch(factory)}-restored", 5)
    (message,) = await ews_client.sync_folder_items("inbox", stale)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    # Priming semantics: Creates for the live items, the tombstone is dropped.
    (change,) = _changes(message)
    assert change.tag == _t("Create")
    assert _text(_single_child(change), _t("Subject")) == "Keep"

    # The returned state is usable: the follow-up incremental sync is quiet.
    (after,) = await ews_client.sync_folder_items("inbox", _sync_state(message))
    assert _changes(after) == []


async def test_items_malformed_sync_state_is_error(ews: Fixture) -> None:
    """A present-but-unissued SyncState faults with ErrorInvalidSyncStateData
    (MS-OXWSSYNC R518) instead of being silently re-primed as a full sync.
    """
    factory, client = ews
    _deliver(factory, _message("First", "one"))
    ews_client = _make_client(client)

    # "H4sIAAA==" is the MS-OXWSSYNC suite's InvalidSyncState (gzip-ish bytes).
    (bad,) = await ews_client.sync_folder_items("inbox", "H4sIAAA==")
    assert bad.get("ResponseClass") == "Error"
    assert _response_code(bad) == "ErrorInvalidSyncStateData"

    # An absent SyncState still primes cleanly (only present-but-bad errors) and
    # the state it returns round-trips on the next incremental sync.
    (primed,) = await ews_client.sync_folder_items("inbox")
    assert primed.get("ResponseClass") == "Success"
    assert _response_code(primed) == "NoError"
    (after,) = await ews_client.sync_folder_items("inbox", _sync_state(primed))
    assert after.get("ResponseClass") == "Success"
    assert _changes(after) == []


async def test_item_id_round_trips_and_get_folder_is_unaffected(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, _message("Hello", "body"))
    ews_client = _make_client(client)

    (message,) = await ews_client.sync_folder_items("inbox", shape="IdOnly")
    (change,) = _changes(message)
    item_id = _single_child(_single_child(change))
    decoded = decode_item_id(item_id.get("Id", ""))
    assert decoded is not None
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = session.scalar(select(Item).where(Item.mid == decoded[1]))
        assert item is not None
        assert decoded == (mailbox.id, item.mid)
        assert item.subject == "Hello"

    # GetFolder-by-id round-trips are unaffected by the serializer refactor.
    (inbox,) = await ews_client.get_folder("inbox")
    assert inbox.get("ResponseClass") == "Success"
    folders = inbox.find(_m("Folders"))
    assert folders is not None
    folder_id = _single_child(folders).find(_t("FolderId"))
    assert folder_id is not None
    opaque = folder_id.get("Id")
    assert opaque is not None
    (by_id,) = await ews_client.get_folder(opaque)
    assert by_id.get("ResponseClass") == "Success"
    folders = by_id.find(_m("Folders"))
    assert folders is not None
    returned = _single_child(folders).find(_t("FolderId"))
    assert returned is not None and returned.get("Id") == opaque
