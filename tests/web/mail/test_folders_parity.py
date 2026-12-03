"""Mail parity for the writes the other mail parity files do not call by name:
``archive_folder`` (the Archive folder made on first use), ``move_mail_folder`` and
``discard_draft`` (Don't Save).

Reference client: the Mac over EWS (CreateFolder, MoveFolder, DeleteItem ``HardDelete`` of a
draft). Compared: the folder rows (class, role, parent), and for a discarded draft that it is gone
with the same tombstone in Drafts. Read back over EAS: the phone's FolderSync and Drafts Sync.
Ignored: ids, change numbers (server-made).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from sqlalchemy import select

from pyexchangeserver.store import Folder, Item, ItemTombstone, SpecialFolder
from pyexchangeserver.web.apps.mail import actions, drafts
from scenarios.devices import World, start_world

from .test_actions_parity import Probe, role_fid
from .test_drafts_parity import Store, ews_draft, web_data


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    async with start_world(tmp_path / "server") as ready:
        yield ready


def _folder(session, mailbox_id: int, name: str) -> Folder:  # noqa: ANN001
    found = session.scalar(
        select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.display_name == name)
    )
    assert found is not None, f"no folder {name!r}"
    return found


async def test_the_archive_folder_is_the_folder_a_create_folder_makes(world: World) -> None:
    probe = Probe(world)
    made = probe.run(actions.archive_folder)
    again = probe.run(actions.archive_folder)
    assert made.fid == again.fid, "the second call finds the first's folder"
    await world.mac.create_folder("Archive Twin")

    def rows(session, mailbox_id):  # noqa: ANN001, ANN202
        root_fid = role_fid(session, mailbox_id, SpecialFolder.ROOT)
        return {
            name: (f.folder_class, f.special_role, f.parent_fid == root_fid)
            for name in ("Archive", "Archive Twin")
            for f in [_folder(session, mailbox_id, name)]
        }

    stored = probe.run(rows)
    assert stored["Archive"] == stored["Archive Twin"] == ("IPF.Note", None, True)
    await world.iphone.refresh_folders()
    assert world.iphone.folder_id("Archive") and world.iphone.folder_id("Archive Twin")


async def test_a_moved_folder_is_the_folder_ews_move_folder_moves(world: World) -> None:
    probe = Probe(world)
    web_child = probe.run(actions.create_mail_folder, "Web child").fid
    web_parent = probe.run(actions.create_mail_folder, "Web parent").fid
    assert web_child is not None and web_parent is not None
    await world.mac.create_folder("Mac child")
    await world.mac.create_folder("Mac parent")
    assert not probe.run(actions.move_mail_folder, web_child, web_parent).error
    moved = await world.mac.ews.move_folder(
        await world.mac.folder("Mac child"), to_folder=await world.mac.folder("Mac parent")
    )
    assert moved[0].get("ResponseClass") == "Success"

    def parent_of(session, mailbox_id, child: str, parent: str):  # noqa: ANN001, ANN202
        a, b = _folder(session, mailbox_id, child), _folder(session, mailbox_id, parent)
        return (a.parent_fid == b.fid, a.folder_class, a.special_role)

    assert probe.run(parent_of, "Web child", "Web parent") == (True, "IPF.Note", None)
    assert probe.run(parent_of, "Mac child", "Mac parent") == (True, "IPF.Note", None)
    # a name clash at the new parent, and a folder into itself, are refused as EWS refuses them
    twin = probe.run(actions.create_mail_folder, "Web child")  # same name, now at the top
    assert twin.fid is not None
    assert probe.run(actions.move_mail_folder, twin.fid, web_parent).error
    assert probe.run(actions.move_mail_folder, web_parent, web_child).error
    inside_itself = await world.mac.ews.move_folder(
        await world.mac.folder("Mac parent"), to_folder=await world.mac.folder("Mac child")
    )
    assert inside_itself[0].get("ResponseClass") == "Error"
    # moving to the top: the new parent is the mailbox root (None)
    assert not probe.run(actions.move_mail_folder, web_child, web_parent).error  # no change
    solo = probe.run(actions.create_mail_folder, "Solo", web_parent)
    assert solo.fid is not None and not probe.run(actions.move_mail_folder, solo.fid, None).error
    root_fid = probe.run(role_fid, SpecialFolder.ROOT)
    assert probe.run(lambda s, m: _folder(s, m, "Solo").parent_fid) == root_fid
    await world.iphone.refresh_folders()
    assert {"Web child", "Web parent", "Mac child", "Mac parent"} <= set(world.iphone.folders)


async def test_a_discarded_draft_goes_as_an_ews_hard_delete_takes_one(world: World) -> None:
    store = Store(world)
    saved = store.web(drafts.save_draft, web_data("Discard A"), mid=None, change_number=None)
    assert saved.status == "ok"
    await ews_draft(world, "Discard B")
    phone = {i.subject for i in await world.iphone.sync("Drafts")}
    assert {"Discard A", "Discard B"} <= phone

    assert store.run(drafts.discard_draft, store.item("Discard A", SpecialFolder.DRAFTS)["mid"])
    on_mac = await world.mac.item("drafts", "Discard B")
    await world.mac.delete(on_mac, permanently=True)

    def left(session, mailbox_id):  # noqa: ANN001, ANN202
        subjects = session.scalars(
            select(Item.subject).where(
                Item.mailbox_id == mailbox_id, Item.subject.in_(["Discard A", "Discard B"])
            )
        ).all()
        drafts_fid = role_fid(session, mailbox_id, SpecialFolder.DRAFTS)
        tombstones = session.scalars(
            select(ItemTombstone.id).where(
                ItemTombstone.mailbox_id == mailbox_id, ItemTombstone.folder_fid == drafts_fid
            )
        ).all()
        return list(subjects), len(tombstones)

    assert store.run(left) == ([], 2), "both are gone, each leaving its tombstone"
    gone = await world.iphone.sync("Drafts")
    assert len(gone.deleted) == 2, "the phone is told of both deletions"
    # what is not a draft, or not there, is not discarded
    assert store.run(drafts.discard_draft, 10**9) is False
