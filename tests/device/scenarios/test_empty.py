"""Emptying a folder that holds subfolders, as the iPhone, the Mac and the web do it.

The pin tests say what EWS EmptyFolder (HardDelete, DeleteSubFolders) and EAS ItemOperations
EmptyFolderContents (DeleteSubFolders) store today: the items directly in the folder leave an item
tombstone, the subfolders go through ``delete_folder`` (a folder tombstone each, the items cascade
away with no item tombstone). The web's batched purge (F6) and the EAS built-in-folder skip (F7) are
tested below them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert, select, update

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.store import (
    Folder,
    FolderTombstone,
    Item,
    ItemTombstone,
    Mailbox,
    SpecialFolder,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import create_folder, folder_by_role
from scenarios.devices import Browser, World


def _mailbox_id(world: World) -> int:
    with session_scope(world.server.factory) as session:
        user = user_by_address(session, world.address)
        assert user is not None and user.mailbox is not None
        return user.mailbox.id


def _role_fid(world: World, role: SpecialFolder) -> int:
    with session_scope(world.server.factory) as session:
        folder = folder_by_role(session, _mailbox_id(world), role)
        assert folder is not None
        return folder.fid


def _make_folder(world: World, parent_fid: int, name: str) -> int:
    with session_scope(world.server.factory) as session:
        return create_folder(
            session,
            mailbox_id=_mailbox_id(world),
            parent_fid=parent_fid,
            display_name=name,
            folder_class="IPF.Note",
        ).fid


def _put(world: World, fid: int, count: int, tag: str) -> list[int]:
    """``count`` delivered messages in the folder; their mids."""
    mids = []
    with session_scope(world.server.factory) as session:
        mailbox = session.get(Mailbox, _mailbox_id(world))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.fid == fid)
        )
        assert folder is not None
        for number in range(count):
            raw = (
                f"From: carol@remote.example\r\nTo: {world.address}\r\n"
                f"Subject: {tag} {number}\r\nMessage-ID: <{tag}-{number}@remote.example>\r\n"
                "\r\nbody\r\n"
            ).encode()
            mids.append(deliver(session, mailbox, raw, folder=folder).mid)
    return mids


@dataclass
class Stored:
    item_tombstones: list[tuple[int, int, int]]  # (folder_fid, mid, change_number)
    folder_tombstones: list[tuple[int, int]]  # (fid, change_number)
    counter: int
    folders: set[int]
    mids: set[int]


def _stored(world: World) -> Stored:
    with session_scope(world.server.factory) as session:
        mailbox_id = _mailbox_id(world)
        mailbox = session.get(Mailbox, mailbox_id)
        assert mailbox is not None
        return Stored(
            item_tombstones=sorted(
                (t.folder_fid, t.mid, t.change_number)
                for t in session.scalars(
                    select(ItemTombstone).where(ItemTombstone.mailbox_id == mailbox_id)
                )
            ),
            folder_tombstones=sorted(
                (t.fid, t.change_number)
                for t in session.scalars(
                    select(FolderTombstone).where(FolderTombstone.mailbox_id == mailbox_id)
                )
            ),
            counter=mailbox.next_change_number,
            folders={
                f.fid
                for f in session.scalars(select(Folder).where(Folder.mailbox_id == mailbox_id))
            },
            mids={
                i.mid for i in session.scalars(select(Item).where(Item.mailbox_id == mailbox_id))
            },
        )


def _efc(collection_id: str, *, delete_subfolders: bool) -> Element:
    request = Element("ItemOperations", "ItemOperations")
    efc = request.add(Element("ItemOperations", "EmptyFolderContents"))
    efc.add(Element("AirSync", "CollectionId", text=collection_id))
    if delete_subfolders:
        options = efc.add(Element("ItemOperations", "Options"))
        options.add(Element("ItemOperations", "DeleteSubFolders"))
    return request


def _status(response: Element | None) -> str:
    assert response is not None
    efc = response.find("Response")
    assert efc is not None
    efc = efc.find("EmptyFolderContents")
    assert efc is not None
    status = efc.find("Status")
    assert status is not None and status.text
    return status.text


async def _sync_all(world: World, *names: str) -> None:
    await world.iphone.refresh_folders()
    for name in names:
        await world.iphone.sync(name)


# --------------------------------------------------------------------------------------------
# Pin: nothing here may change when the empty moves into itemactions
# --------------------------------------------------------------------------------------------


async def test_pin_eas_empty_folder_contents_leaves_no_item_tombstone_for_a_subfolder(
    web_world: World,
) -> None:
    world = web_world
    trash = _role_fid(world, SpecialFolder.DELETED)
    sub = _make_folder(world, trash, "Sub")
    deep = _make_folder(world, sub, "Deep")
    (direct,) = _put(world, trash, 1, "direct")
    in_sub = _put(world, sub, 2, "sub")
    (in_deep,) = _put(world, deep, 1, "deep")
    await _sync_all(world, "Deleted Items", "Sub", "Deep")
    assert len(world.iphone.view("Sub")) == 2
    before = _stored(world)

    response = await world.iphone.eas.send(
        "ItemOperations",
        _efc(world.iphone.folder_id("Deleted Items"), delete_subfolders=True),
    )
    assert _status(response) == "1"

    after = _stored(world)
    # the one message directly in Deleted Items: an item tombstone (the folder stays)
    ((folder_fid, mid, item_cn),) = after.item_tombstones
    assert (folder_fid, mid) == (trash, direct)
    # each subfolder: a folder tombstone, parent first; its messages cascade away with NO item
    # tombstone carrying the subfolder's id
    assert [fid for fid, _cn in after.folder_tombstones] == [sub, deep]
    assert [cn for _fid, cn in after.folder_tombstones] == [item_cn + 1, item_cn + 2]
    assert not [t for t in after.item_tombstones if t[0] in (sub, deep)]
    assert after.counter - before.counter == 3
    assert {sub, deep}.isdisjoint(after.folders) and trash in after.folders
    assert {direct, *in_sub, in_deep}.isdisjoint(after.mids)

    # what the phone is told: a Delete of the direct message, and the two folders gone
    assert (await world.iphone.sync("Deleted Items")).deleted == [str(direct)]
    await world.iphone.refresh_folders()
    assert "Sub" not in world.iphone.folders and "Deep" not in world.iphone.folders


async def test_pin_ews_empty_folder_leaves_no_item_tombstone_for_a_subfolder(
    web_world: World,
) -> None:
    world = web_world
    trash = _role_fid(world, SpecialFolder.DELETED)
    sub = _make_folder(world, trash, "Sub")
    deep = _make_folder(world, sub, "Deep")
    (direct,) = _put(world, trash, 1, "direct")
    in_sub = _put(world, sub, 2, "sub")
    (in_deep,) = _put(world, deep, 1, "deep")
    (primed,) = await world.mac.ews.sync_folder_items("deleteditems")
    state = primed.find(f"{{{NS_M}}}SyncState")
    assert state is not None and state.text
    before = _stored(world)

    (message,) = await world.mac.ews.empty_folder(
        "deleteditems", delete_type="HardDelete", delete_subfolders=True
    )
    assert message.get("ResponseClass") == "Success"

    after = _stored(world)
    ((folder_fid, mid, item_cn),) = after.item_tombstones
    assert (folder_fid, mid) == (trash, direct)
    assert [fid for fid, _cn in after.folder_tombstones] == [sub, deep]
    assert [cn for _fid, cn in after.folder_tombstones] == [item_cn + 1, item_cn + 2]
    assert after.counter - before.counter == 3
    assert {sub, deep}.isdisjoint(after.folders) and trash in after.folders
    assert {direct, *in_sub, in_deep}.isdisjoint(after.mids)

    # what the Mac is told by SyncFolderItems of the emptied folder: one Delete, the direct message
    (synced,) = await world.mac.ews.sync_folder_items("deleteditems", state.text)
    changes = synced.find(f"{{{NS_M}}}Changes")
    assert changes is not None
    assert [c.tag for c in changes] == [f"{{{NS_T}}}Delete"]


# --------------------------------------------------------------------------------------------
# The web's batched purge tells the devices about the messages of a subfolder, a batch at a time
# --------------------------------------------------------------------------------------------


def _web(world: World) -> Browser:
    assert world.browser is not None
    return world.browser


def _cut_after_one_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """One message per batch and no time for a second batch: the empty stops after the first."""
    from pyexchangeserver.web.apps.mail import actions, actions_routes

    monkeypatch.setattr(actions, "BATCH_SIZE", 1)
    monkeypatch.setattr(actions, "BATCH_PAUSE", 0)
    monkeypatch.setattr(actions_routes, "BULK_BUDGET", 0)


def _bulk_put(world: World, fid: int, count: int, *, first_mid: int = 500_000) -> list[int]:
    """``count`` bare messages written straight into a folder (like the web tests' fill_folder)."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    with session_scope(world.server.factory) as session:
        mailbox_id = _mailbox_id(world)
        folder = session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.fid == fid)
        )
        assert folder is not None
        session.execute(
            insert(Item),
            [
                {
                    "mailbox_id": mailbox_id,
                    "folder_id": folder.id,
                    "mid": first_mid + n,
                    "message_class": "IPM.Note",
                    "added_to_folder_cn": 1,
                    "change_number": 1,
                    "subject": f"bulk {first_mid + n}",
                    "is_read": False,
                    "size": 100,
                    "date_received": start + timedelta(seconds=n),
                }
                for n in range(count)
            ],
        )
        session.execute(
            update(Mailbox)
            .where(Mailbox.id == mailbox_id, Mailbox.next_object_id < first_mid + count + 1000)
            .values(next_object_id=first_mid + count + 1000)
        )
    return [first_mid + n for n in range(count)]


async def test_f6_empty_trash_cut_after_a_batch_tells_the_phone_about_the_subfolder_message(
    web_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = web_world
    trash = _role_fid(world, SpecialFolder.DELETED)
    sub = _make_folder(world, trash, "Sub")
    mids = _put(world, sub, 2, "sub")
    await _sync_all(world, "Sub")
    assert {e.server_id for e in world.iphone.view("Sub")} == {str(m) for m in mids}
    _cut_after_one_batch(monkeypatch)

    done = await _web(world).post(
        "/mail/actions/empty", {"folder": str(trash), "confirm": "1"}, htmx=True
    )
    assert done.status == 204, await done.text()

    left = _stored(world).mids & set(mids)
    assert len(left) == 1, "one batch of one message ran"
    (gone,) = set(mids) - left
    stored = _stored(world)
    assert [(fid, mid) for fid, mid, _cn in stored.item_tombstones] == [(sub, gone)]
    assert sub in stored.folders
    assert (await world.iphone.sync("Sub")).deleted == [str(gone)]
    assert [e.server_id for e in world.iphone.view("Sub")] == [str(m) for m in left]


async def test_f6_empty_trash_cut_after_a_batch_tells_the_mac_about_the_subfolder_message(
    web_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = web_world
    trash = _role_fid(world, SpecialFolder.DELETED)
    sub = _make_folder(world, trash, "Sub")
    mids = _put(world, sub, 2, "sub")
    sub_ref = await world.mac.folder("Sub")
    (primed,) = await world.mac.ews.sync_folder_items(sub_ref)
    state = primed.find(f"{{{NS_M}}}SyncState")
    assert state is not None and state.text
    assert len(primed.findall(f".//{{{NS_T}}}Create")) == 2
    _cut_after_one_batch(monkeypatch)

    done = await _web(world).post(
        "/mail/actions/empty", {"folder": str(trash), "confirm": "1"}, htmx=True
    )
    assert done.status == 204, await done.text()

    assert len(_stored(world).mids & set(mids)) == 1
    (synced,) = await world.mac.ews.sync_folder_items(sub_ref, state.text)
    changes = synced.find(f"{{{NS_M}}}Changes")
    assert changes is not None
    assert [c.tag for c in changes] == [f"{{{NS_T}}}Delete"]


async def test_f6_deleting_a_folder_cut_after_a_batch_tells_the_phone_about_the_subfolder_message(
    web_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = web_world
    root = _role_fid(world, SpecialFolder.ROOT)
    work = _make_folder(world, root, "Work")
    inner = _make_folder(world, work, "Inner")
    mids = _put(world, inner, 2, "inner")
    await _sync_all(world, "Inner")
    assert len(world.iphone.view("Inner")) == 2
    _cut_after_one_batch(monkeypatch)

    done = await _web(world).post(f"/mail/folders/{work}/delete", {})
    assert done.status == 422, "cut after one batch: 'delete it again'"

    stored = _stored(world)
    left = stored.mids & set(mids)
    assert len(left) == 1 and {work, inner} <= stored.folders
    (gone,) = set(mids) - left
    assert [(fid, mid) for fid, mid, _cn in stored.item_tombstones] == [(inner, gone)]
    assert (await world.iphone.sync("Inner")).deleted == [str(gone)]


async def test_f6_a_large_subfolder_still_empties_within_the_batching_loop(
    web_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cost check: several hundred subfolder messages, each now recorded as deleted, still go in
    the loop's batches (the default batch size and budget; only the pause is shortened)."""
    from pyexchangeserver.web.apps.mail import actions

    world = web_world
    monkeypatch.setattr(actions, "BATCH_PAUSE", 0)
    trash = _role_fid(world, SpecialFolder.DELETED)
    sub = _make_folder(world, trash, "Sub")
    mids = _bulk_put(world, sub, 450)

    done = await _web(world).post(
        "/mail/actions/empty", {"folder": str(trash), "confirm": "1"}, htmx=True
    )
    assert done.status == 204, await done.text()

    stored = _stored(world)
    assert not stored.mids & set(mids) and sub not in stored.folders
    assert sorted(mid for fid, mid, _cn in stored.item_tombstones if fid == sub) == mids
    assert [fid for fid, _cn in stored.folder_tombstones] == [sub]


# --------------------------------------------------------------------------------------------
# EAS EmptyFolderContents skips a subfolder that holds a built-in folder anywhere below it
# --------------------------------------------------------------------------------------------


async def test_f7_eas_empty_skips_a_subfolder_that_holds_a_built_in_folder_below_it(
    web_world: World,
) -> None:
    world = web_world
    trash = _role_fid(world, SpecialFolder.DELETED)
    user = _make_folder(world, trash, "User")
    plain = _make_folder(world, trash, "Plain")
    drafts = _role_fid(world, SpecialFolder.DRAFTS)
    with session_scope(world.server.factory) as session:  # the fixture: a role folder under User
        moved = session.scalar(
            select(Folder).where(Folder.mailbox_id == _mailbox_id(world), Folder.fid == drafts)
        )
        assert moved is not None and moved.special_role is not None
        moved.parent_fid = user
    (direct,) = _put(world, trash, 1, "direct")
    (in_user,) = _put(world, user, 1, "user")
    (in_drafts,) = _put(world, drafts, 1, "drafts")
    (in_plain,) = _put(world, plain, 1, "plain")
    await world.iphone.refresh_folders()

    response = await world.iphone.eas.send(
        "ItemOperations",
        _efc(world.iphone.folder_id("Deleted Items"), delete_subfolders=True),
    )
    assert _status(response) == "1"

    stored = _stored(world)
    assert {trash, user, drafts} <= stored.folders, "the role folder and the folder holding it stay"
    assert plain not in stored.folders, "a sibling with no built-in folder below it still goes"
    assert {in_user, in_drafts} <= stored.mids, "their messages survive"
    assert not {direct, in_plain} & stored.mids
