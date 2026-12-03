"""The per-pane refresh rule: ``204`` when the pane's folder has no change since ``?since=``."""

from __future__ import annotations

from email.message import EmailMessage

import pytest
from aiohttp import web
from sqlalchemy import select

from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    current_watermark,
    delete_item,
    move_item,
    session_scope,
    update_item,
)
from pyexchangeserver.web.core.dbwork import DbWork
from pyexchangeserver.web.core.panes import since_of, unchanged_response
from pyexchangeserver.web.core.sessions import session_of

from .harness import WebFactory, WebHarness


def _message(subject: str) -> bytes:
    message = EmailMessage()
    message["From"] = "bob@example.net"
    message["To"] = "alice@example.invalid"
    message["Subject"] = subject
    message.set_content("hi")
    return message.as_bytes()


class Mail:
    """The store seen the way a test of the 204 rule needs it."""

    def __init__(self, harness: WebHarness) -> None:
        assert harness.user is not None
        self.harness = harness
        self.mailbox_id = harness.user.mailbox_id
        with session_scope(harness.factory) as session:
            self.inbox = self._fid(session, SpecialFolder.INBOX)
            self.sent = self._fid(session, SpecialFolder.SENT)

    def _fid(self, session, role: SpecialFolder) -> int:  # noqa: ANN001
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == self.mailbox_id, Folder.special_role == role.value
            )
        )
        assert fid is not None
        return fid

    def watermark(self) -> int:
        with session_scope(self.harness.factory) as session:
            return current_watermark(session, self.mailbox_id)

    def deliver(self, subject: str, role: SpecialFolder = SpecialFolder.INBOX) -> int:
        with session_scope(self.harness.factory) as session:
            mailbox = session.get(Mailbox, self.mailbox_id)
            assert mailbox is not None
            return deliver(session, mailbox, _message(subject), folder_role=role).mid

    def _item(self, session, mid: int) -> Item:  # noqa: ANN001
        item = session.scalar(
            select(Item).where(Item.mailbox_id == self.mailbox_id, Item.mid == mid)
        )
        assert item is not None
        return item

    def mark_read(self, mid: int) -> None:
        with session_scope(self.harness.factory) as session:
            update_item(session, self._item(session, mid), is_read=True)

    def delete(self, mid: int) -> None:
        with session_scope(self.harness.factory) as session:
            delete_item(session, self._item(session, mid))

    def move_to_sent(self, mid: int) -> None:
        with session_scope(self.harness.factory) as session:
            sent = session.scalar(
                select(Folder).where(Folder.mailbox_id == self.mailbox_id, Folder.fid == self.sent)
            )
            assert sent is not None
            move_item(session, self._item(session, mid), sent)


async def pane_harness(make_web: WebFactory) -> tuple[WebHarness, Mail]:
    """An app with ``/pane/{fid}`` (one folder) and ``/pane`` (the whole mailbox)."""
    holder: list[DbWork] = []

    async def pane(request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        fid = request.match_info.get("fid")
        fids = [int(fid)] if fid else []
        answer = await unchanged_response(
            request, holder[0], info.mailbox_id, folder_fids=fids, key=info.id_hash
        )
        return answer or web.Response(text="rendered")

    harness = await make_web(
        routes=[("GET", "/pane/{fid}", pane), ("GET", "/pane", pane)],
    )
    from pyexchangeserver.web.core.app import DBWORK_KEY

    holder.append(harness.app[DBWORK_KEY])
    return harness, Mail(harness)


async def status(harness: WebHarness, path: str) -> int:
    return (await harness.client.get(path)).status


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("since=12", 12),
        ("since=0", 0),
        ("since=", None),
        ("since=abc", None),
        ("", None),
        ("since=-1", None),
        ("since=1.5", None),
        ("since=" + "9" * 40, None),
        ("since=%C2%B2", None),
    ],
)
async def test_since_is_a_plain_watermark_or_nothing(
    make_web: WebFactory, query: str, expected: int | None
) -> None:
    seen: list[int | None] = []

    async def probe(request: web.Request) -> web.Response:
        seen.append(since_of(request))
        return web.Response(text="ok")

    harness = await make_web(routes=[("GET", "/probe", probe)])
    await harness.client.get(f"/probe?{query}")
    assert seen == [expected]


async def test_a_pane_without_since_is_rendered(make_web: WebFactory) -> None:
    harness, mail = await pane_harness(make_web)
    assert await status(harness, f"/pane/{mail.inbox}") == 200
    assert await status(harness, f"/pane/{mail.inbox}?since=") == 200  # the Reload button


async def test_a_folder_with_no_change_since_the_watermark_answers_204(
    make_web: WebFactory,
) -> None:
    harness, mail = await pane_harness(make_web)
    mail.deliver("already there")
    rendered_at = mail.watermark()
    assert await status(harness, f"/pane/{mail.inbox}?since={rendered_at}") == 204
    assert await status(harness, f"/pane/{mail.sent}?since={rendered_at}") == 204


async def test_a_new_item_changes_its_folder_and_only_its_folder(make_web: WebFactory) -> None:
    harness, mail = await pane_harness(make_web)
    rendered_at = mail.watermark()
    mail.deliver("arrives in the inbox")
    assert await status(harness, f"/pane/{mail.inbox}?since={rendered_at}") == 200
    assert await status(harness, f"/pane/{mail.sent}?since={rendered_at}") == 204
    mail.deliver("goes to sent", SpecialFolder.SENT)
    assert await status(harness, f"/pane/{mail.sent}?since={rendered_at}") == 200


async def test_an_edit_changes_the_folder(make_web: WebFactory) -> None:
    harness, mail = await pane_harness(make_web)
    mid = mail.deliver("to be read")
    rendered_at = mail.watermark()
    mail.mark_read(mid)
    assert await status(harness, f"/pane/{mail.inbox}?since={rendered_at}") == 200


async def test_a_delete_changes_the_folder_through_its_tombstone(make_web: WebFactory) -> None:
    harness, mail = await pane_harness(make_web)
    mid = mail.deliver("to be deleted")
    rendered_at = mail.watermark()
    mail.delete(mid)
    assert await status(harness, f"/pane/{mail.inbox}?since={rendered_at}") == 200


async def test_a_move_changes_both_folders(make_web: WebFactory) -> None:
    harness, mail = await pane_harness(make_web)
    mid = mail.deliver("to be moved")
    rendered_at = mail.watermark()
    mail.move_to_sent(mid)
    assert await status(harness, f"/pane/{mail.inbox}?since={rendered_at}") == 200  # tombstone
    assert await status(harness, f"/pane/{mail.sent}?since={rendered_at}") == 200  # arrival


async def test_a_pane_rendered_after_the_change_is_unchanged(make_web: WebFactory) -> None:
    harness, mail = await pane_harness(make_web)
    mail.deliver("one")
    rendered_at = mail.watermark()
    mail.deliver("two")
    assert await status(harness, f"/pane/{mail.inbox}?since={rendered_at}") == 200
    assert await status(harness, f"/pane/{mail.inbox}?since={mail.watermark()}") == 204


async def test_a_whole_mailbox_pane_changes_with_any_commit(make_web: WebFactory) -> None:
    harness, mail = await pane_harness(make_web)
    rendered_at = mail.watermark()
    assert await status(harness, f"/pane?since={rendered_at}") == 204
    mail.deliver("anywhere", SpecialFolder.SENT)
    assert await status(harness, f"/pane?since={rendered_at}") == 200


async def test_a_folder_that_does_not_exist_is_left_to_the_handler(make_web: WebFactory) -> None:
    harness, mail = await pane_harness(make_web)
    assert await status(harness, f"/pane/999999999?since={mail.watermark()}") == 200


async def test_the_answer_is_read_only_work_that_never_blocks_a_writer(
    make_web: WebFactory,
) -> None:
    """The 204 check runs on the read-only engine: it does not need the write lock."""
    harness, mail = await pane_harness(make_web)
    rendered_at = mail.watermark()
    with session_scope(harness.factory) as session:
        # BEGIN IMMEDIATE: this writer holds the database's write lock while the pane answers
        session.execute(select(Mailbox.id)).all()
        assert await status(harness, f"/pane/{mail.inbox}?since={rendered_at}") == 204
