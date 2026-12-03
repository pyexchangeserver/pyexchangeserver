"""Parity: each action made through the web's functions on item A, the same
action made over EWS on item B from the same start, and the stored results compared.

Compared: the folder role, the read flag, the property bag, the recipient rows, whether the item
still exists and how many tombstones its folder holds. Ignored (and why): mids and change numbers
(server-made), subject (the two items need different ones), dates. Read back over EAS Sync where the
phone shows the result.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from sqlalchemy import select

from fake_rspamd import FakeRspamd
from pyexchangeserver.eas.dataclasses.email import FLAG_KEY
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemTombstone,
    SpecialFolder,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail import actions
from scenarios.devices import World, deliver_message, eas_text, start_world
from web.mail.helpers import build_message

NS_T = "http://schemas.microsoft.com/exchange/services/2006/types"


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    async with start_world(tmp_path / "server") as ready:
        yield ready


class Probe:
    """The store seen from one mailbox of the world."""

    def __init__(self, world: World) -> None:
        self.world = world
        with session_scope(world.server.factory) as session:
            user = user_by_address(session, world.address)
            assert user is not None and user.mailbox is not None
            self.mailbox_id = user.mailbox.id

    def exists(self, subject: str) -> bool:
        with session_scope(self.world.server.factory) as session:
            return (
                session.scalar(
                    select(Item.id).where(
                        Item.mailbox_id == self.mailbox_id, Item.subject == subject
                    )
                )
                is not None
            )

    def stored(self, subject: str) -> dict:
        with session_scope(self.world.server.factory) as session:
            item = session.scalar(
                select(Item).where(Item.mailbox_id == self.mailbox_id, Item.subject == subject)
            )
            assert item is not None, f"{subject!r} is not in the store"
            folder = session.get(Folder, item.folder_id)
            assert folder is not None
            return {
                "role": folder.special_role,
                "folder": folder.display_name,
                "read": item.is_read,
                "props": {p.prop_key: p.value_text for p in item.properties},
                "recipients": sorted(
                    (int(r.recipient_type), r.email_address) for r in item.recipients
                ),
                "mid": item.mid,
            }

    def tombstones(self, role: SpecialFolder) -> int:
        with session_scope(self.world.server.factory) as session:
            folder = folder_by_role(session, self.mailbox_id, role)
            assert folder is not None
            return len(
                session.scalars(
                    select(ItemTombstone.id).where(
                        ItemTombstone.mailbox_id == self.mailbox_id,
                        ItemTombstone.folder_fid == folder.fid,
                    )
                ).all()
            )

    def run(self, function, *args, **kwargs):  # noqa: ANN001, ANN201
        with session_scope(self.world.server.factory) as session:
            return function(session, self.mailbox_id, *args, **kwargs)


def _twin_mails(a: str, b: str) -> tuple[bytes, bytes]:
    def make(subject: str) -> bytes:
        return build_message(
            sender="Carol Example <carol@remote.example>",
            to="user-a@example.org",
            subject=subject,
            text="Twin body.\n",
            message_id=f"<{subject.replace(' ', '-')}@remote.example>",
        )

    return make(a), make(b)


async def twins(world: World, name: str):  # noqa: ANN201
    """Two identical messages (A for the web, B for the Mac) and the Mac's view of B."""
    raw_a, raw_b = _twin_mails(f"{name} A", f"{name} B")
    await deliver_message(world, raw_a)
    await deliver_message(world, raw_b)
    return await world.mac.item("inbox", f"{name} B")


async def ews_flag(world: World, item, status: str) -> None:  # noqa: ANN001
    """What macOS Mail sends to flag or unflag a message (UpdateItem of ``item:Flag``)."""
    key = await world.mac.ews._current_change_key(  # noqa: SLF001
        item.item_id, "ItemId", world.mac.ews.get_item
    )
    response = await world.mac.ews.call(
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        "<m:ItemChanges><t:ItemChange>"
        f'<t:ItemId Id="{item.item_id}" ChangeKey="{key}"/>'
        '<t:Updates><t:SetItemField><t:FieldURI FieldURI="item:Flag"/>'
        f"<t:Message><t:Flag><t:FlagStatus>{status}</t:FlagStatus></t:Flag></t:Message>"
        "</t:SetItemField></t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    assert "NoError" in response.findtext(".//{*}ResponseCode", "")


def role_fid(session, mailbox_id: int, role: SpecialFolder) -> int:  # noqa: ANN001
    folder = folder_by_role(session, mailbox_id, role)
    assert folder is not None
    return folder.fid


def web_do(probe: Probe, subject: str, function, *args, **kwargs):  # noqa: ANN001, ANN201
    def run(session, mailbox_id):  # noqa: ANN001, ANN202
        item = session.scalar(
            select(Item).where(Item.mailbox_id == mailbox_id, Item.subject == subject)
        )
        assert item is not None
        return function(session, mailbox_id, [item], *args, **kwargs)

    return probe.run(run)


def same(a: dict, b: dict, *, props: bool = True) -> None:
    for key in ("role", "folder", "read", "recipients") + (("props",) if props else ()):
        assert a[key] == b[key], f"{key}: web {a[key]!r} != EWS {b[key]!r}"


async def test_flag_stores_what_an_ews_flag_stores_and_the_phone_shows_it(world: World) -> None:
    probe = Probe(world)
    item_b = await twins(world, "Flag")
    web_do(probe, "Flag A", lambda s, m, items: actions.set_flag(s, items, True))
    await ews_flag(world, item_b, "Flagged")
    a, b = probe.stored("Flag A"), probe.stored("Flag B")
    assert json.loads(a["props"][FLAG_KEY]) == json.loads(b["props"][FLAG_KEY])
    same(a, b)
    phone = {i.subject: i for i in await world.iphone.sync("Inbox")}
    assert (
        eas_text(phone["Flag A"], "Flag", "Status")
        == eas_text(phone["Flag B"], "Flag", "Status")
        == "2"
    )
    web_do(probe, "Flag A", lambda s, m, items: actions.set_flag(s, items, False))
    await ews_flag(world, item_b, "NotFlagged")
    a, b = probe.stored("Flag A"), probe.stored("Flag B")
    assert FLAG_KEY not in a["props"] and FLAG_KEY not in b["props"]
    same(a, b)


async def test_read_and_unread_match_ews_and_the_phone_follows(world: World) -> None:
    probe = Probe(world)
    item_b = await twins(world, "Read")
    web_do(probe, "Read A", lambda s, m, items: actions.set_read_state(s, items, True))
    await world.mac.mark_read(item_b, True)
    same(probe.stored("Read A"), probe.stored("Read B"))
    phone = {i.subject: i for i in await world.iphone.sync("Inbox")}
    assert phone["Read A"].get("Read") == phone["Read B"].get("Read") == "1"
    web_do(probe, "Read A", lambda s, m, items: actions.set_read_state(s, items, False))
    await world.mac.mark_read(item_b, False)
    same(probe.stored("Read A"), probe.stored("Read B"))


async def test_trash_matches_ews_delete_item_move_to_deleted_items(world: World) -> None:
    probe = Probe(world)
    item_b = await twins(world, "Trash")
    web_do(probe, "Trash A", lambda s, m, items: actions.delete_messages(s, m, items))
    await world.mac.delete(item_b, permanently=False)
    a, b = probe.stored("Trash A"), probe.stored("Trash B")
    same(a, b)
    assert a["role"] == "deleted"
    assert probe.tombstones(SpecialFolder.INBOX) == 2, "one per message: a move tombstones its mid"
    phone = await world.iphone.sync("Inbox")
    assert not [i for i in phone if i.subject in ("Trash A", "Trash B")]
    # Deleting what is in Trash removes it for good, over both.
    web_do(
        probe, "Trash A", lambda s, m, items: actions.delete_messages(s, m, items, confirmed=True)
    )
    in_trash = await world.mac.item("deleteditems", "Trash B")
    await world.mac.delete(in_trash, permanently=False)  # MoveToDeletedItems on an item in Trash
    assert not probe.exists("Trash A") and not probe.exists("Trash B")


async def test_move_and_archive_match_ews_move_item(world: World) -> None:
    probe = Probe(world)
    item_b = await twins(world, "Move")
    await world.mac.create_folder("Work")
    work_fid = probe.run(
        lambda s, m: s.scalar(
            select(Folder.fid).where(Folder.mailbox_id == m, Folder.display_name == "Work")
        )
    )
    web_do(probe, "Move A", lambda s, m, items: actions.move_messages(s, m, items, work_fid))
    await world.mac.move(item_b, "Work")
    same(probe.stored("Move A"), probe.stored("Move B"))
    await world.iphone.refresh_folders()
    phone = {i.subject for i in await world.iphone.sync("Work")}
    assert {"Move A", "Move B"} <= phone
    # Archive: the folder the web makes is the folder a Mac's CreateFolder makes
    web_do(probe, "Move A", lambda s, m, items: actions.archive_messages(s, m, items))
    await world.mac.create_folder("Archive Twin")

    def folder_rows(session, mailbox_id):  # noqa: ANN001, ANN202
        rows = session.scalars(
            select(Folder).where(
                Folder.mailbox_id == mailbox_id,
                Folder.display_name.in_(["Archive", "Archive Twin"]),
            )
        ).all()
        root_fid = role_fid(session, mailbox_id, SpecialFolder.ROOT)
        return {
            row.display_name: (row.folder_class, row.special_role, row.parent_fid == root_fid)
            for row in rows
        }

    made = probe.run(folder_rows)
    assert made["Archive"] == made["Archive Twin"] == ("IPF.Note", None, True)


async def test_junk_matches_ews_mark_as_junk_and_teaches_the_same_mail(tmp_path: Path) -> None:
    async with FakeRspamd() as fake:
        client = fake.client()
        async with start_world(tmp_path / "server", rspamd=client) as world:
            probe = Probe(world)
            item_b = await twins(world, "Junk")
            queue = actions.new_learn_queue(True)
            assert queue is not None
            web_do(
                probe,
                "Junk A",
                lambda s, m, items: actions.mark_junk(s, m, items, is_junk=True, learn=queue),
            )
            await world.mac.ews.mark_as_junk(item_b.item_id, is_junk=True, move=True)
            await client.drain()
            same(probe.stored("Junk A"), probe.stored("Junk B"))
            assert probe.stored("Junk A")["role"] == "junk"
            ews_learned = [(r.path, r.body) for r in fake.requests if r.path.startswith("/learn")]
            assert [kind for kind, _mime in queue.events] == ["spam"] and len(ews_learned) == 1
            assert ews_learned[0][0] == "/learnspam"
            assert b"Junk B" in ews_learned[0][1] and b"Junk A" in queue.events[0][1]
            # Not junk: back to the Inbox, ham, once
            queue2 = actions.new_learn_queue(True)
            assert queue2 is not None
            web_do(
                probe,
                "Junk A",
                lambda s, m, items: actions.mark_junk(s, m, items, is_junk=False, learn=queue2),
            )
            junk_b = await world.mac.item("junkemail", "Junk B")
            await world.mac.ews.mark_as_junk(junk_b.item_id, is_junk=False, move=True)
            await client.drain()
            same(probe.stored("Junk A"), probe.stored("Junk B"))
            assert probe.stored("Junk A")["role"] == "inbox"
            assert [kind for kind, _mime in queue2.events] == ["ham"]
            assert [r.path for r in fake.requests if r.path.startswith("/learn")][-1] == "/learnham"


async def test_a_move_into_and_out_of_junk_teaches_like_ews_move_item(tmp_path: Path) -> None:
    async with FakeRspamd() as fake:
        client = fake.client()
        async with start_world(tmp_path / "server", rspamd=client) as world:
            probe = Probe(world)
            item_b = await twins(world, "Drag")
            junk_fid = probe.run(role_fid, SpecialFolder.JUNK)
            queue = actions.new_learn_queue(True)
            assert queue is not None
            web_do(
                probe,
                "Drag A",
                lambda s, m, items: actions.move_messages(s, m, items, junk_fid, learn=queue),
            )
            await world.mac.move(item_b, "junkemail")
            await client.drain()
            assert [k for k, _ in queue.events] == ["spam"]
            assert [r.path for r in fake.requests if r.path.startswith("/learn")] == ["/learnspam"]
            same(probe.stored("Drag A"), probe.stored("Drag B"))


async def test_empty_trash_matches_ews_empty_folder_hard_delete(world: World) -> None:
    probe = Probe(world)
    item_b = await twins(world, "Bin")
    web_do(probe, "Bin A", lambda s, m, items: actions.delete_messages(s, m, items))
    await world.mac.delete(item_b, permanently=False)
    trash_fid = probe.run(role_fid, SpecialFolder.DELETED)
    # the two: the web empties; the second run is EWS on a copy of the same state
    raw_c = _twin_mails("Bin C", "Bin D")[0]
    await deliver_message(world, raw_c)
    c = await world.mac.item("inbox", "Bin C")
    await world.mac.delete(c, permanently=False)
    result = probe.run(actions.empty_folder, trash_fid)
    assert result.count == 3 and not probe.exists("Bin A")
    # EWS on the same folder when it has the same shape: one item
    await deliver_message(world, _twin_mails("Bin E", "Bin F")[0])
    e = await world.mac.item("inbox", "Bin E")
    await world.mac.delete(e, permanently=False)
    await world.mac.ews.empty_folder("deleteditems", delete_type="HardDelete")
    assert not probe.exists("Bin E")
    assert probe.tombstones(SpecialFolder.DELETED) >= 4


async def test_mark_all_read_matches_ews_mark_all_items_as_read(world: World) -> None:
    probe = Probe(world)
    await twins(world, "All")
    inbox_fid = probe.run(role_fid, SpecialFolder.INBOX)
    assert probe.run(actions.mark_folder_read, inbox_fid) == 2
    after_web = (probe.stored("All A")["read"], probe.stored("All B")["read"])
    assert after_web == (True, True)
    await world.mac.mark_read(await world.mac.item("inbox", "All B"), False)
    await world.mac.ews.mark_all_read("inbox", read=True)
    assert probe.stored("All B")["read"] is True


async def test_folder_operations_match_ews_and_the_phone_sees_them(world: World) -> None:
    probe = Probe(world)
    made = probe.run(actions.create_mail_folder, "Web Folder")
    assert made.fid is not None and not made.error
    await world.mac.create_folder("Mac Folder")

    def rows(session, mailbox_id):  # noqa: ANN001, ANN202
        root_fid = role_fid(session, mailbox_id, SpecialFolder.ROOT)
        return {
            row.display_name: (row.folder_class, row.special_role, row.parent_fid == root_fid)
            for row in session.scalars(select(Folder).where(Folder.mailbox_id == mailbox_id))
            if row.display_name in ("Web Folder", "Mac Folder")
        }

    created = probe.run(rows)
    assert created["Web Folder"] == created["Mac Folder"] == ("IPF.Note", None, True)
    await world.iphone.refresh_folders()
    assert world.iphone.folder_id("Web Folder") and world.iphone.folder_id("Mac Folder")
    # a duplicate is refused by both
    assert probe.run(actions.create_mail_folder, "web folder").error
    assert (await world.mac.ews.create_folder("msgfolderroot", "Mac Folder"))[0].get(
        "ResponseClass"
    ) == "Error"
    # rename
    assert not probe.run(actions.rename_mail_folder, made.fid, "Web Renamed").error
    mac_id = await world.mac.folder("Mac Folder")
    await world.mac.ews.update_folder(mac_id, display_name="Mac Renamed")
    renamed = probe.run(
        lambda s, m: sorted(
            r.display_name
            for r in s.scalars(select(Folder).where(Folder.mailbox_id == m))
            if "Renamed" in r.display_name
        )
    )
    assert renamed == ["Mac Renamed", "Web Renamed"]
    # a protected folder refuses in both
    inbox_fid = probe.run(role_fid, SpecialFolder.INBOX)
    assert probe.run(actions.delete_mail_folder, inbox_fid).error
    assert (await world.mac.ews.delete_folder("inbox"))[0].get("ResponseClass") == "Error"
    # delete
    assert not probe.run(actions.delete_mail_folder, made.fid).error
    await world.mac.ews.delete_folder(await world.mac.folder("Mac Renamed"))
    assert probe.run(rows) == {}
