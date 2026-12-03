"""Flag, read, move, delete, Junk, Archive, empty, Undo and the folder operations, through
the POST endpoints a browser's gestures call (no browser needed)."""

from __future__ import annotations

import json
from types import SimpleNamespace

from lxml import html as lxml_html
from sqlalchemy import select

from pyexchangeserver.eas.dataclasses.email import FLAG_KEY
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemTombstone,
    SpecialFolder,
    session_scope,
)

from ..harness import ORIGIN
from ..helpers import assert_clean_markup, assert_cross_mailbox_404
from .helpers import Mail, fill_folder, mids_in, mids_in_fid


async def post(harness, path, data=None, *, htmx=True, **headers):  # noqa: ANN001, ANN201
    token = await harness.csrf_token(harness.client)
    send = {"Origin": ORIGIN, "X-CSRF-Token": token, **headers}
    if htmx:
        send["HX-Request"] = "true"
    return await harness.client.post(path, data=data or {}, headers=send, allow_redirects=False)


def acted(response) -> dict:  # noqa: ANN001
    return json.loads(response.headers["HX-Trigger"])["mail-acted"]


def flag_status(mail: Mail, mid: int) -> str | None:
    with session_scope(mail.harness.factory) as session:
        item = mail.item(session, mid)
        row = next((p for p in item.properties if p.prop_key == FLAG_KEY), None)
        return json.loads(row.value_text or "{}")["Status"] if row else None


def folder_fid_of(mail: Mail, mid: int) -> int:
    with session_scope(mail.harness.factory) as session:
        item = mail.item(session, mid)
        folder = session.get(Folder, item.folder_id)
        assert folder is not None
        return folder.fid


def exists(mail: Mail, mid: int) -> bool:
    with session_scope(mail.harness.factory) as session:
        return (
            session.scalar(
                select(Item.id).where(Item.mailbox_id == mail.mailbox_id, Item.mid == mid)
            )
            is not None
        )


async def test_flag_and_unflag_store_the_bag_every_client_reads(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="Flag me")
    response = await post(harness, "/mail/actions/flag", {"mids": str(mid)})
    assert response.status == 204 and acted(response)["action"] == "flag"
    assert flag_status(mail, mid) == "2"
    await post(harness, "/mail/actions/flag", {"mids": str(mid)})  # again: nothing changes
    assert flag_status(mail, mid) == "2"
    await post(harness, "/mail/actions/unflag", {"mids": str(mid)})
    assert flag_status(mail, mid) is None


async def test_read_and_unread_for_several_messages_at_once(mail_web) -> None:
    harness, mail = mail_web
    first, second = mail.deliver(subject="a"), mail.deliver(subject="b")
    await post(harness, "/mail/actions/read", {"mids": f"{first},{second}"})
    assert mail.is_read(first) and mail.is_read(second)
    await post(harness, "/mail/actions/unread", {"mids": f"{first},{second}"})
    assert not mail.is_read(first) and not mail.is_read(second)


async def test_an_action_on_a_conversation_covers_its_messages_in_the_folder_only(mail_web) -> None:
    harness, mail = mail_web
    root = mail.deliver(subject="Plan", message_id="<c1@t.invalid>")
    reply = mail.deliver(
        subject="Re: Plan", message_id="<c2@t.invalid>", in_reply_to="<c1@t.invalid>"
    )
    other_folder = mail.new_folder("Elsewhere")
    elsewhere = mail.deliver(
        subject="Re: Re: Plan",
        message_id="<c3@t.invalid>",
        in_reply_to="<c2@t.invalid>",
        fid=other_folder,
    )
    await post(harness, "/mail/actions/flag", {"mids": str(reply), "conversation": "1"})
    assert flag_status(mail, root) == flag_status(mail, reply) == "2"
    assert flag_status(mail, elsewhere) is None
    await post(harness, "/mail/actions/unflag", {"mids": str(reply)})  # one message only
    assert flag_status(mail, reply) is None and flag_status(mail, root) == "2"


async def test_trash_moves_with_a_new_mid_and_undo_puts_it_back(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="Throw away")
    inbox = mail.fid(SpecialFolder.INBOX)
    response = await post(harness, "/mail/actions/trash", {"mids": str(mid), "folder": str(inbox)})
    event = acted(response)
    assert response.status == 204 and event["text"] == "Moved to Trash"
    assert not exists(mail, mid), "the old mid is gone: a move gives a new one"
    (new_mid,) = mids_in(mail, SpecialFolder.DELETED)
    # the answer carries only an id; the server keeps what moved
    assert new_mid != mid and event["undo"] and ":" not in event["undo"]
    with session_scope(harness.factory) as session:
        assert session.scalar(
            select(ItemTombstone.mid).where(
                ItemTombstone.mailbox_id == mail.mailbox_id, ItemTombstone.mid == mid
            )
        )
    undo = await post(harness, "/mail/actions/undo", {"undo": event["undo"]})
    assert undo.status == 204
    (back,) = mids_in(mail, SpecialFolder.INBOX)
    assert folder_fid_of(mail, back) == inbox and not mids_in(mail, SpecialFolder.DELETED)


async def test_deleting_from_trash_is_for_good_and_needs_a_confirmation(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="Already binned", role=SpecialFolder.DELETED)
    refused = await post(harness, "/mail/actions/trash", {"mids": str(mid)})
    assert refused.status == 422 and acted(refused)["error"] is True
    assert exists(mail, mid), "nothing is touched without the confirmation"
    done = await post(harness, "/mail/actions/trash", {"mids": str(mid), "confirm": "1"})
    assert done.status == 204 and acted(done)["text"] == "Deleted" and acted(done)["undo"] == ""
    assert not exists(mail, mid)


async def test_junk_and_not_junk_move_between_inbox_and_junk(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="Spammy")
    await post(harness, "/mail/actions/junk", {"mids": str(mid)})
    (in_junk,) = mids_in(mail, SpecialFolder.JUNK)
    await post(harness, "/mail/actions/notjunk", {"mids": str(in_junk)})
    assert mids_in(mail, SpecialFolder.INBOX) and not mids_in(mail, SpecialFolder.JUNK)


async def test_archive_is_made_on_first_use_and_reused(mail_web) -> None:
    harness, mail = mail_web
    first, second = mail.deliver(subject="one"), mail.deliver(subject="two")
    await post(harness, "/mail/actions/archive", {"mids": str(first)})
    await post(harness, "/mail/actions/archive", {"mids": str(second)})
    with session_scope(harness.factory) as session:
        archives = session.scalars(
            select(Folder).where(
                Folder.mailbox_id == mail.mailbox_id, Folder.display_name == "Archive"
            )
        ).all()
        assert len(archives) == 1 and archives[0].special_role is None
        assert archives[0].folder_class == "IPF.Note"
        archive_fid = archives[0].fid
    assert len(mids_in_fid(mail, archive_fid)) == 2
    text = await (await harness.client.get("/mail")).text()
    assert text.count('sidebar-item-label">Archive') == 1


async def test_move_goes_to_a_folder_and_refuses_drafts_sent_and_other_mailboxes(mail_web) -> None:
    harness, mail = mail_web
    work = mail.new_folder("Work")
    mid = mail.deliver(subject="File me")
    drafts = mail.fid(SpecialFolder.DRAFTS)
    refused = await post(harness, "/mail/actions/move", {"mids": str(mid), "to": str(drafts)})
    assert refused.status == 422 and exists(mail, mid)
    ok = await post(harness, "/mail/actions/move", {"mids": str(mid), "to": str(work)})
    assert acted(ok)["text"] == "Moved to Work"
    assert len(mids_in_fid(mail, work)) == 1
    nowhere = await post(
        harness, "/mail/actions/move", {"mids": str(mids_in_fid(mail, work)[0]), "to": "99999"}
    )
    assert nowhere.status == 422


async def test_mark_all_read_and_empty_trash_and_junk(mail_web) -> None:
    harness, mail = mail_web
    inbox = mail.fid(SpecialFolder.INBOX)
    a, b = mail.deliver(subject="a"), mail.deliver(subject="b")
    await post(harness, "/mail/actions/mark-all-read", {"folder": str(inbox)})
    assert mail.is_read(a) and mail.is_read(b)
    mail.deliver(subject="t1", role=SpecialFolder.DELETED)
    mail.deliver(subject="j1", role=SpecialFolder.JUNK)
    trash, junk = mail.fid(SpecialFolder.DELETED), mail.fid(SpecialFolder.JUNK)
    refused = await post(harness, "/mail/actions/empty", {"folder": str(trash)})
    assert refused.status == 422 and mids_in(mail, SpecialFolder.DELETED)
    await post(harness, "/mail/actions/empty", {"folder": str(trash), "confirm": "1"})
    await post(harness, "/mail/actions/empty", {"folder": str(junk), "confirm": "1"})
    assert not mids_in(mail, SpecialFolder.DELETED) and not mids_in(mail, SpecialFolder.JUNK)
    assert mids_in(mail, SpecialFolder.INBOX), "the Inbox is not emptied"
    not_allowed = await post(harness, "/mail/actions/empty", {"folder": str(inbox), "confirm": "1"})
    assert not_allowed.status == 422 and mids_in(mail, SpecialFolder.INBOX)


async def test_select_all_lists_what_the_folder_or_a_search_shows(mail_web) -> None:
    harness, mail = mail_web
    inbox = mail.fid(SpecialFolder.INBOX)
    wanted = [mail.deliver(subject=f"invoice {n}") for n in range(3)]
    mail.deliver(subject="holiday")
    everything = await (await harness.client.get(f"/mail/mids?folder={inbox}")).text()
    assert len(everything.split(",")) == 4
    found = await (await harness.client.get(f"/mail/mids?folder={inbox}&q=invoice")).text()
    assert sorted(map(int, found.split(","))) == sorted(wanted)
    assert (await harness.client.get("/mail/mids?folder=99999")).status == 404


async def test_a_plain_form_goes_back_to_the_folder(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="Plain")
    inbox = mail.fid(SpecialFolder.INBOX)
    response = await post(
        harness, "/mail/actions/flag", {"mids": str(mid), "folder": str(inbox)}, htmx=False
    )
    assert response.status == 303 and response.headers["Location"] == f"/mail/folder/{inbox}"
    evil = await post(
        harness, "/mail/actions/flag", {"mids": str(mid), "back": "//evil.example"}, htmx=False
    )
    assert evil.headers["Location"] == "/mail"


async def test_bad_requests_are_404_or_refused_and_a_foreign_message_is_untouchable(
    mail_web,
) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="Mine")
    assert (await post(harness, "/mail/actions/explode", {"mids": str(mid)})).status == 404
    assert (await post(harness, "/mail/actions/flag", {"mids": "abc,,x"})).status == 404
    assert (await post(harness, "/mail/actions/flag", {})).status == 404
    assert (await post(harness, "/mail/actions/flag", {"mids": "999999"})).status == 404
    anything = await harness.client.post("/mail/actions/flag", data={"mids": str(mid)})
    assert anything.status in (400, 403), "no CSRF token, no action"
    assert flag_status(mail, mid) is None

    intruder_user = harness.add_user("mallory@example.invalid")
    intruder = harness.browser(intruder_user)
    token = await harness.csrf_token(intruder)
    headers = {"Origin": ORIGIN, "X-CSRF-Token": token}
    await assert_cross_mailbox_404(
        intruder,
        "/mail/actions/flag",
        "/mail/actions/flag",
        method="POST",
        headers=headers,
        data={"mids": str(mid)},
    )
    assert flag_status(mail, mid) is None


async def test_the_dialogs_are_pages_too_and_a_get_changes_nothing(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="Dialogs")
    binned = mail.deliver(subject="In the bin", role=SpecialFolder.DELETED)
    mail.new_folder("Work")
    inbox = mail.fid(SpecialFolder.INBOX)
    trash = mail.fid(SpecialFolder.DELETED)
    before = mids_in(mail, SpecialFolder.INBOX)
    for path in (
        f"/mail/move?folder={inbox}&mids={mid}",
        f"/mail/confirm/delete?folder={trash}&mids={binned}",
        "/mail/confirm/empty?role=deleted",
        "/mail/confirm/empty?role=junk",
        "/mail/folders/new",
    ):
        page = await harness.client.get(path)
        text = await page.text()
        assert page.status == 200, path
        assert "dialog-backdrop" in text and 'id="mail-list"' in text, "the page, with the dialog"
        assert_clean_markup(text)
        fragment = await harness.client.get(path, headers={"HX-Request": "true"})
        assert 'id="mail-list"' not in await fragment.text(), "htmx gets only the dialog"
    assert mids_in(mail, SpecialFolder.INBOX) == before
    move = await (await harness.client.get(f"/mail/move?folder={inbox}&mids={mid}")).text()
    tree = lxml_html.fromstring(move)
    labels = tree.xpath('//button[contains(@class, "dialog-move-button")]/text()')
    assert "Work" in labels and "Trash" in labels and "Junk" in labels and "Inbox" not in labels
    assert "Drafts" not in labels and "Sent" not in labels


async def test_folders_can_be_created_renamed_moved_and_deleted(mail_web) -> None:
    harness, mail = mail_web
    created = await post(harness, "/mail/folders/new", {"name": "  Projects "}, htmx=False)
    assert created.status == 303
    with session_scope(harness.factory) as session:
        projects = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mail.mailbox_id, Folder.display_name == "Projects"
            )
        )
        assert projects is not None and projects.folder_class == "IPF.Note"
        projects_fid = projects.fid
    duplicate = await post(harness, "/mail/folders/new", {"name": "projects"})
    assert duplicate.status == 422 and "already exists" in await duplicate.text()
    child = await post(
        harness, "/mail/folders/new", {"name": "Alpha", "parent": str(projects_fid)}, htmx=False
    )
    assert child.status == 303
    with session_scope(harness.factory) as session:
        alpha = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mail.mailbox_id, Folder.display_name == "Alpha"
            )
        )
        assert alpha is not None and alpha.parent_fid == projects_fid
        alpha_fid = alpha.fid
    renamed = await post(harness, f"/mail/folders/{alpha_fid}/rename", {"name": "Beta"}, htmx=False)
    assert renamed.status == 303
    moved = await post(harness, f"/mail/folders/{alpha_fid}/move", {"parent": ""}, htmx=False)
    assert moved.status == 303
    with session_scope(harness.factory) as session:
        beta = session.scalar(
            select(Folder).where(Folder.fid == alpha_fid, Folder.mailbox_id == mail.mailbox_id)
        )
        assert beta is not None and beta.display_name == "Beta"
        root = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mail.mailbox_id, Folder.special_role == "root"
            )
        )
        assert root is not None and beta.parent_fid == root.fid
    inside = await post(
        harness, f"/mail/folders/{projects_fid}/move", {"parent": str(projects_fid)}
    )
    assert inside.status == 422
    mail.deliver(subject="inside", fid=alpha_fid)
    deleted = await post(harness, f"/mail/folders/{alpha_fid}/delete", {}, htmx=False)
    assert deleted.status == 303
    with session_scope(harness.factory) as session:
        assert (
            session.scalar(
                select(Folder.id).where(
                    Folder.fid == alpha_fid, Folder.mailbox_id == mail.mailbox_id
                )
            )
            is None
        )
        assert not session.scalars(
            select(Item.id).where(Item.mailbox_id == mail.mailbox_id, Item.subject == "inside")
        ).all()


async def test_protected_folders_refuse_rename_move_and_delete(mail_web) -> None:
    harness, mail = mail_web
    inbox = mail.fid(SpecialFolder.INBOX)
    for path, data in (
        (f"/mail/folders/{inbox}/rename", {"name": "Mine"}),
        (f"/mail/folders/{inbox}/move", {"parent": ""}),
        (f"/mail/folders/{inbox}/delete", {}),
    ):
        response = await post(harness, path, data)
        assert response.status == 422, path
        assert (await harness.client.get(path)).status == 404
    with session_scope(harness.factory) as session:
        assert (
            session.scalar(
                select(Folder.display_name).where(
                    Folder.mailbox_id == mail.mailbox_id, Folder.fid == inbox
                )
            )
            == "Inbox"
        )


async def test_folder_names_are_validated(mail_web) -> None:
    harness, mail = mail_web
    for name in ("", "   ", "a/b", "a\\b", "x" * 300):
        response = await post(harness, "/mail/folders/new", {"name": name})
        assert response.status == 422, repr(name)
    nowhere = await post(harness, "/mail/folders/new", {"name": "Ok", "parent": "99999"})
    assert nowhere.status == 422


async def test_junk_moves_teach_the_spam_filter_through_the_web_route(mail_web) -> None:
    """With rspamd configured the Junk / Not-Junk actions dispatch their learning after the commit
    (one event per message), exactly the EWS dispatch; without it nothing is read."""
    from aiohttp.test_utils import TestClient, TestServer

    from fake_rspamd import FakeRspamd
    from pyexchangeserver.httpguard import HttpAuthGuard
    from pyexchangeserver.web.core.app import create_web_app

    harness, mail = mail_web
    async with FakeRspamd() as fake:
        client = fake.client()
        app = create_web_app(
            harness.factory,
            harness.read_factory,
            bus=harness.bus,
            guard=HttpAuthGuard(),
            rspamd=client,
            config=harness.config,
        )
        cookies = {c.key: c.value for c in harness.client.session.cookie_jar}
        async with TestClient(TestServer(app), cookies=cookies) as web_client:
            probe = SimpleNamespace(client=web_client, csrf_token=harness.csrf_token)
            mid = mail.deliver(subject="Is it spam")
            other = mail.deliver(subject="Also spam")
            response = await post(probe, "/mail/actions/junk", {"mids": f"{mid},{other}"})
            assert response.status == 204
            await client.drain()
            assert [r.path for r in fake.requests if r.path.startswith("/learn")] == [
                "/learnspam",
                "/learnspam",
            ]
            (junked, _second) = mids_in(mail, SpecialFolder.JUNK)
            await post(
                probe,
                "/mail/actions/move",
                {"mids": str(junked), "to": str(mail.fid(SpecialFolder.INBOX))},
            )
            await client.drain()
            assert [r.path for r in fake.requests if r.path.startswith("/learn")][-1] == "/learnham"
            before = len(fake.requests)
            work = mail.new_folder("Work")
            await post(
                probe,
                "/mail/actions/move",
                {"mids": str(mids_in(mail, SpecialFolder.INBOX)[0]), "to": str(work)},
            )
            await client.drain()
            assert len(fake.requests) == before, "a move between ordinary folders teaches nothing"


# --------------------------------------------------------------------------------------------
# Bulk work in batches, the Undo ids, the delete card
# --------------------------------------------------------------------------------------------


def _writer_is_blocked(harness) -> bool:  # noqa: ANN001
    """Whether another connection can NOT take the database's write lock right now."""
    import sqlite3

    path = harness.write_engine.url.database
    connection = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError:
        return True
    finally:
        connection.close()


class _Batches:
    """Watches a bulk action: what each batch (one transaction) did, whether the write lock was
    held while it did it, and whether it was free in every pause between two batches."""

    def __init__(self, harness, monkeypatch, name: str, count) -> None:  # noqa: ANN001
        from pyexchangeserver.web.apps.mail import actions, actions_routes

        self.counts: list[int] = []
        self.held_in_batch: list[bool] = []
        self.free_in_pause: list[bool] = []
        self.pauses: list[float] = []
        original = getattr(actions, name)

        def spy(session, *args, **kwargs):  # noqa: ANN001, ANN202
            result = original(session, *args, **kwargs)
            self.counts.append(count(result))
            self.held_in_batch.append(_writer_is_blocked(harness))
            return result

        async def pause(delay: float) -> None:
            self.pauses.append(delay)
            self.free_in_pause.append(not _writer_is_blocked(harness))

        monkeypatch.setattr(actions, name, spy)
        monkeypatch.setattr(actions_routes, "asyncio", SimpleNamespace(sleep=pause))


async def test_empty_trash_works_in_batches_and_frees_the_writer_lock_between_them(
    mail_web, monkeypatch
) -> None:
    """Audit W1: one transaction over a whole folder held SQLite's only writer lock for seconds.
    Audit W9: the folders beneath Trash went on living with their messages."""
    from pyexchangeserver.store import FolderTombstone
    from pyexchangeserver.web.apps.mail import actions

    harness, mail = mail_web
    monkeypatch.setattr(actions, "BATCH_SIZE", 5)
    trash = mail.fid(SpecialFolder.DELETED)
    old = mail.new_folder("Old", trash)
    older = mail.new_folder("Older", old)
    fill_folder(mail, trash, 23)
    fill_folder(mail, old, 9, first_mid=200_000)
    fill_folder(mail, older, 4, first_mid=300_000)
    watch = _Batches(harness, monkeypatch, "empty_folder", lambda result: result.count)

    response = await post(harness, "/mail/actions/empty", {"folder": str(trash), "confirm": "1"})

    assert response.status == 204
    assert acted(response)["text"] == "36 messages deleted" and acted(response)["count"] == 36
    assert max(watch.counts) <= 5 and sum(watch.counts) == 36 and len(watch.counts) >= 8
    assert all(watch.held_in_batch), "the writer lock is held while a batch runs"
    assert watch.free_in_pause and all(watch.free_in_pause), "and free in every pause"
    assert all(delay >= 0.1 for delay in watch.pauses), "longer than SQLite's busy-handler sleep"
    with session_scope(harness.factory) as session:
        mailbox = mail.mailbox_id
        assert not session.scalars(select(Item.id).where(Item.mailbox_id == mailbox)).all()
        remaining = {
            f.fid for f in session.scalars(select(Folder).where(Folder.mailbox_id == mailbox))
        }
        assert trash in remaining and old not in remaining and older not in remaining
        assert {old, older} <= set(
            session.scalars(
                select(FolderTombstone.fid).where(FolderTombstone.mailbox_id == mailbox)
            )
        )
        # the messages of Trash itself leave tombstones (the folder stays), as EWS EmptyFolder
        # leaves them; so do the ones of a folder that goes with them (recorded as deleted
        # while their folder still exists, so the devices are told batch by batch)
        assert (
            len(
                session.scalars(
                    select(ItemTombstone.mid).where(
                        ItemTombstone.mailbox_id == mailbox, ItemTombstone.folder_fid == trash
                    )
                ).all()
            )
            == 23
        )


async def test_empty_stops_at_its_time_budget_and_says_what_is_left(mail_web, monkeypatch) -> None:
    from pyexchangeserver.web.apps.mail import actions, actions_routes

    harness, mail = mail_web
    monkeypatch.setattr(actions, "BATCH_SIZE", 5)
    monkeypatch.setattr(actions, "BATCH_PAUSE", 0)
    monkeypatch.setattr(actions_routes, "BULK_BUDGET", 0)
    junk = mail.fid(SpecialFolder.JUNK)
    fill_folder(mail, junk, 12)
    first = await post(harness, "/mail/actions/empty", {"folder": str(junk), "confirm": "1"})
    event = acted(first)
    assert first.status == 204 and not event["error"]
    assert event["text"].startswith("5 messages deleted so far") and "again" in event["text"]
    assert len(mids_in(mail, SpecialFolder.JUNK)) == 7
    monkeypatch.setattr(actions_routes, "BULK_BUDGET", 25.0)
    last = await post(harness, "/mail/actions/empty", {"folder": str(junk), "confirm": "1"})
    assert acted(last)["text"] == "7 messages deleted" and not mids_in(mail, SpecialFolder.JUNK)


async def test_mark_all_read_works_in_batches(mail_web, monkeypatch) -> None:
    from pyexchangeserver.web.apps.mail import actions

    harness, mail = mail_web
    monkeypatch.setattr(actions, "BATCH_SIZE", 5)
    inbox = mail.fid(SpecialFolder.INBOX)
    mids = fill_folder(mail, inbox, 12)
    watch = _Batches(harness, monkeypatch, "mark_folder_read", lambda changed: changed)
    response = await post(harness, "/mail/actions/mark-all-read", {"folder": str(inbox)})
    assert response.status == 204 and acted(response)["count"] == 12
    assert watch.counts == [5, 5, 2]
    assert all(watch.held_in_batch) and all(watch.free_in_pause) and len(watch.free_in_pause) == 2
    assert all(mail.is_read(mid) for mid in mids)
    gone = await post(harness, "/mail/actions/mark-all-read", {"folder": "99999"})
    assert gone.status == 404


async def test_deleting_a_big_folder_works_in_batches(mail_web, monkeypatch) -> None:
    from pyexchangeserver.store import FolderTombstone
    from pyexchangeserver.web.apps.mail import actions

    harness, mail = mail_web
    monkeypatch.setattr(actions, "BATCH_SIZE", 4)
    work = mail.new_folder("Work")
    inner = mail.new_folder("Inner", work)
    fill_folder(mail, work, 10)
    fill_folder(mail, inner, 5, first_mid=200_000)
    watch = _Batches(
        harness, monkeypatch, "delete_mail_folder", lambda result: 1 if result.more else 0
    )
    response = await post(harness, f"/mail/folders/{work}/delete", {}, htmx=False)
    assert response.status == 303
    assert sum(watch.counts) == 3, "15 messages in batches of 4: three batches say 'more'"
    assert all(watch.held_in_batch) and all(watch.free_in_pause) and len(watch.free_in_pause) == 3
    with session_scope(harness.factory) as session:
        mailbox = mail.mailbox_id
        assert not session.scalars(select(Item.id).where(Item.mailbox_id == mailbox)).all()
        assert not {work, inner} & {
            f.fid for f in session.scalars(select(Folder).where(Folder.mailbox_id == mailbox))
        }
        assert {work, inner} <= set(
            session.scalars(
                select(FolderTombstone.fid).where(FolderTombstone.mailbox_id == mailbox)
            )
        )
        tombstones = session.scalars(
            select(ItemTombstone).where(ItemTombstone.mailbox_id == mailbox)
        ).all()
        assert len(tombstones) == 15 and {t.folder_fid for t in tombstones} == {work, inner}, (
            "every message is recorded as deleted while its folder still exists"
        )


async def test_the_empty_dialog_counts_what_the_empty_deletes(mail_web) -> None:
    """Audit W9: the card said N messages counting the folders beneath; the empty left them."""
    harness, mail = mail_web
    trash = mail.fid(SpecialFolder.DELETED)
    inner = mail.new_folder("Inner", trash)
    fill_folder(mail, trash, 3)
    fill_folder(mail, inner, 2, first_mid=200_000)
    text = await (await harness.client.get("/mail/confirm/empty?role=deleted")).text()
    assert "The 5 messages in Trash will be deleted for good." in text
    await post(harness, "/mail/actions/empty", {"folder": str(trash), "confirm": "1"})
    assert not mids_in(mail, SpecialFolder.DELETED)
    with session_scope(harness.factory) as session:
        assert not session.scalars(select(Item.id).where(Item.mailbox_id == mail.mailbox_id)).all()


def _headers_size(response) -> int:  # noqa: ANN001
    return sum(len(key) + len(value) + 4 for key, value in response.headers.items())


async def test_every_action_answers_with_small_headers_for_500_messages(mail_web) -> None:
    """The answer's HX-Trigger carried every moved message's id pair (4.6 KB for 500),
    past the 4 KB buffer a reverse proxy reads response headers into: the proxy answered 502
    after the action was done. Now the header carries one id whatever was moved."""
    harness, mail = mail_web
    inbox, junk = mail.fid(SpecialFolder.INBOX), mail.fid(SpecialFolder.JUNK)
    long_name = "é" * 255  # six bytes each once JSON escapes them
    folder = mail.new_folder(long_name)
    sizes = {}
    base = 1_000_000
    for number, (action, extra) in enumerate(
        [
            ("flag", {}),
            ("unflag", {}),
            ("read", {}),
            ("unread", {}),
            ("trash", {}),
            ("junk", {}),
            ("archive", {}),
            ("move", {"to": str(folder)}),
        ]
    ):
        mids = fill_folder(mail, inbox, 500, first_mid=base + number * 10_000)
        response = await post(
            harness,
            f"/mail/actions/{action}",
            {"mids": ",".join(map(str, mids)), "folder": str(inbox), **extra},
        )
        assert response.status == 204, action
        sizes[action] = _headers_size(response)
        if action in ("trash", "junk", "archive", "move"):
            assert acted(response)["count"] == 500
            undo = await post(harness, "/mail/actions/undo", {"undo": acted(response)["undo"]})
            assert undo.status == 204, action
            sizes[f"undo {action}"] = _headers_size(undo)
    assert max(sizes.values()) < 2048, sizes  # well under a proxy's 4 KB header buffer
    assert junk  # the Junk folder exists for the junk action


async def test_undo_only_does_what_the_action_it_undoes_did(mail_web) -> None:
    """Audit W8: Undo took the destinations from the request, so any signed-in page could file a
    message into Drafts, Sent or Outbox. Now the server keeps what each action moved."""
    harness, mail = mail_web
    inbox = mail.fid(SpecialFolder.INBOX)
    drafts = mail.fid(SpecialFolder.DRAFTS)
    mid = mail.deliver(subject="Throw away")
    trashed = await post(harness, "/mail/actions/trash", {"mids": str(mid), "folder": str(inbox)})
    (binned,) = mids_in(mail, SpecialFolder.DELETED)
    undo_id = acted(trashed)["undo"]
    # what the old request shape did: name the destination
    forged = await post(harness, "/mail/actions/undo", {"pairs": f"{binned}:{drafts}"})
    assert forged.status == 422 and acted(forged)["error"] is True
    assert mids_in(mail, SpecialFolder.DELETED) == [binned] and not mids_in(
        mail, SpecialFolder.DRAFTS
    )
    guessed = await post(harness, "/mail/actions/undo", {"undo": "not-an-id"})
    assert guessed.status == 422
    # another signed-in user cannot use the id
    other = harness.add_user("mallory@example.invalid")
    intruder = harness.browser(other)
    token = await harness.csrf_token(intruder)
    taken = await intruder.post(
        "/mail/actions/undo",
        data={"undo": undo_id},
        headers={"Origin": ORIGIN, "X-CSRF-Token": token, "HX-Request": "true"},
        allow_redirects=False,
    )
    assert taken.status == 422
    assert mids_in(mail, SpecialFolder.DELETED) == [binned]
    done = await post(harness, "/mail/actions/undo", {"undo": undo_id})
    assert (
        done.status == 204
        and mids_in(mail, SpecialFolder.INBOX)
        and not mids_in(mail, SpecialFolder.DELETED)
    )
    again = await post(harness, "/mail/actions/undo", {"undo": undo_id})
    assert again.status == 422, "an Undo is used once"


async def test_the_delete_card_names_what_it_deletes_and_refuses_what_is_not_in_the_folder(
    mail_web,
) -> None:
    """Audit W10: GET /mail/confirm/delete?mids=1,2,...&folder=<trash> from any link opened a card
    that deletes for good whatever the address named, saying only "these messages"."""
    harness, mail = mail_web
    trash = mail.fid(SpecialFolder.DELETED)
    inbox = mail.fid(SpecialFolder.INBOX)
    in_bin = [mail.deliver(subject=f"Bin {n}", role=SpecialFolder.DELETED) for n in range(5)]
    precious = mail.deliver(subject="Precious")
    mids = ",".join(map(str, [*in_bin, precious, 987654]))
    page = await harness.client.get(f"/mail/confirm/delete?folder={trash}&mids={mids}")
    text = await page.text()
    assert page.status == 200
    tree = lxml_html.fromstring(text)
    card = '//div[contains(@class, "dialog-backdrop")]//input[@name="mids"]/@value'
    assert tree.xpath(card) == [",".join(map(str, in_bin))], (
        "only what is in that folder and in Trash is on the card"
    )
    assert "Delete these messages for good?" in text
    assert "Bin 0" in text and "and 2 more" in text and "Precious" not in text
    # the Inbox's message, or a folder it is not in: nothing to confirm
    for query in (
        f"folder={trash}&mids={precious}",
        f"folder={inbox}&mids={in_bin[0]}",
        f"folder={trash}",
        f"folder={trash}&mids=999999",
    ):
        assert (await harness.client.get(f"/mail/confirm/delete?{query}")).status == 404, query
    mail_ids = mids_in(mail, SpecialFolder.INBOX)
    assert mail_ids == [precious]


async def test_a_folder_name_holds_no_character_xml_cannot(mail_web) -> None:
    """Audit W7: a folder named with a control character made the Mac's FindFolder /
    SyncFolderHierarchy answer malformed XML."""
    from xml.etree import ElementTree

    from pyexchangeserver.ews.serializers import serialize_folder

    harness, mail = mail_web
    created = await post(
        harness, "/mail/folders/new", {"name": "Receipts\x02 2026\x0b"}, htmx=False
    )
    assert created.status == 303
    with session_scope(harness.factory) as session:
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mail.mailbox_id, Folder.display_name.like("Receipts%")
            )
        )
        assert folder is not None and folder.display_name == "Receipts 2026"
        fid = folder.fid
        xml = serialize_folder(session, folder, "Default")
    ElementTree.fromstring(
        '<r xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types">' + xml + "</r>"
    )
    renamed = await post(harness, f"/mail/folders/{fid}/rename", {"name": "A\x01\x1fB"}, htmx=False)
    assert renamed.status == 303
    with session_scope(harness.factory) as session:
        assert session.scalar(select(Folder.display_name).where(Folder.fid == fid)) == "AB"
    for name in ("\x01\x02", "a\x00b", "a/b"):
        assert (await post(harness, "/mail/folders/new", {"name": name})).status == 422, name


async def test_archive_does_not_make_a_second_folder_named_archive(mail_web) -> None:
    """Audit W13: when a folder named Archive that is not a mail folder already sat at the root,
    Archive made another "Archive" next to it (and again on every use)."""
    harness, mail = mail_web
    with session_scope(harness.factory) as session:
        from pyexchangeserver.store import create_folder
        from pyexchangeserver.store.service import folder_by_role

        root = folder_by_role(session, mail.mailbox_id, SpecialFolder.ROOT)
        assert root is not None
        create_folder(
            session,
            mailbox_id=mail.mailbox_id,
            parent_fid=root.fid,
            display_name="Archive",
            folder_class="IPF.StickyNote",
        )
    first, second, third = (mail.deliver(subject=f"m{n}") for n in range(3))
    await post(harness, "/mail/actions/archive", {"mids": f"{first},{second}"})
    await post(harness, "/mail/actions/archive", {"mids": str(third)})
    with session_scope(harness.factory) as session:
        folders = session.scalars(
            select(Folder).where(
                Folder.mailbox_id == mail.mailbox_id, Folder.display_name.like("Archive%")
            )
        ).all()
        names = sorted((f.display_name, f.folder_class) for f in folders)
        assert names == [("Archive", "IPF.StickyNote"), ("Archive (2)", "IPF.Note")], names
        mail_archive = next(f for f in folders if f.folder_class == "IPF.Note")
        archive_fid = mail_archive.fid
    assert len(mids_in_fid(mail, archive_fid)) == 3, "the second Archive reused the first one"
