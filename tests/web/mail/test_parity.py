"""The web model reads what the iPhone (EAS) and the Mac (EWS) see for the same items.

Items arrive through delivery (HTML, Outlook TNEF, inline images, a meeting request) or are made by
the test clients (a draft the iPhone saves, a draft and a sent mail from the Mac). Each test lists
what it compares: the model's value must equal what the client shows. The one write the model
offers in stage A, read / unread, is checked both ways: the web's change reaches both clients and
theirs reaches the web.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio

import tnef_builder as tb
from pyexchangeserver import meetings
from pyexchangeserver.store import SpecialFolder, session_scope, user_by_address
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail import model
from scenarios.devices import World, deliver_message, draft, eas_text, start_world
from scenarios.mail_flows import (
    iphone_attachments,
    iphone_download,
    mac_attachments,
    mac_send_mail,
    outlook_mail,
)
from web.mail.helpers import PNG, build_message

PDF = b"%PDF-1.4\n% a small pretend document\n"
PHOTO = b"\xff\xd8\xff\xe0" + b"\x00" * 40 + b"\xff\xd9"


@pytest_asyncio.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    monkeypatch.setattr(meetings, "_now", lambda: datetime(2026, 7, 1, tzinfo=UTC))
    async with start_world(tmp_path / "server") as ready:
        yield ready


class Web:
    """The web model over the world's store, for its one mailbox."""

    def __init__(self, world: World) -> None:
        self.world = world
        with session_scope(world.server.factory) as session:
            user = user_by_address(session, world.address)
            assert user is not None and user.mailbox is not None
            self.user_id, self.mailbox_id = user.id, user.mailbox.id

    def folder(self, role: SpecialFolder) -> model.ListScope:
        with session_scope(self.world.server.factory) as session:
            folder = folder_by_role(session, self.mailbox_id, role)
            assert folder is not None
            scope = model.folder_scope(session, self.mailbox_id, str(folder.fid))
        assert scope is not None
        return scope

    def rows(self, role: SpecialFolder = SpecialFolder.INBOX) -> list[model.MessageSummary]:
        with session_scope(self.world.server.factory) as session:
            page = model.list_messages(
                session, self.mailbox_id, self.folder(role), limit=model.MAX_LIST_ROWS
            )
        return list(page.messages)

    def row(self, subject: str, role: SpecialFolder = SpecialFolder.INBOX) -> model.MessageSummary:
        (found,) = [r for r in self.rows(role) if r.subject == subject]
        return found

    def detail(self, mid: int) -> model.MessageDetail:
        with session_scope(self.world.server.factory) as session:
            found = model.message_detail(session, self.mailbox_id, self.user_id, mid)
        assert found is not None
        return found

    def set_read(self, mid: int, read: bool) -> None:
        with session_scope(self.world.server.factory) as session:
            assert model.set_read(session, self.mailbox_id, mid, read) is not None


def html_mail(subject: str, *, inline: bool = False) -> bytes:
    return build_message(
        sender="Carol Example <carol@remote.example>",
        to="user-a@example.org",
        subject=subject,
        html="<p>Hello <b>world</b></p>" + ("<img src='cid:logo'>" if inline else ""),
        inline_image=("logo", PNG) if inline else None,
        message_id=f"<{subject.replace(' ', '-')}@remote.example>",
    )


async def test_an_html_mail_reads_the_same_on_the_web_the_phone_and_the_mac(world: World) -> None:
    web = Web(world)
    await deliver_message(world, html_mail("HTML newsletter"))
    (phone,) = await world.iphone.sync("Inbox")
    mac = await world.mac.item("inbox", "HTML newsletter")
    row = web.row("HTML newsletter")
    assert row.subject == phone.subject == mac.subject
    assert row.unread is (phone.get("Read") == "0") is (not mac.is_read)
    assert "carol@remote.example" in (phone.get("From") or "")
    assert row.sender_address == "carol@remote.example" and row.sender_name == "Carol Example"
    assert row.preview == "Plain body."
    detail = web.detail(row.mid)
    assert detail.body_type == 2 and phone.get("NativeBodyType") == "2"
    assert eas_text(phone, "Body", "Data") is not None


async def test_the_files_of_an_outlook_winmail_dat_are_the_ones_both_devices_list(
    world: World,
) -> None:
    web = Web(world)
    stream = tb.tnef(
        tb.file_attachment("Quarterly report.pdf", PDF),
        tb.file_attachment("Team photo.jpg", PHOTO),
        message_props=[tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.HELLO_RTF_LZFU)],
    )
    await deliver_message(world, outlook_mail("Q3 numbers", stream, text="See attached."))
    (phone,) = await world.iphone.sync("Inbox")
    phone_files = iphone_attachments(phone)
    mac_files = await mac_attachments(world.mac, await world.mac.item("inbox", "Q3 numbers"))
    detail = web.detail(web.row("Q3 numbers").mid)
    names = [a.name for a in detail.files]
    assert names == [n for n, _ in phone_files] == [name for _id, name, _type in mac_files]
    assert "winmail.dat" not in names
    phone_bytes = [await iphone_download(world.iphone, ref) for _name, ref in phone_files]
    with session_scope(world.server.factory) as session:  # (after the downloads: a held session
        for attachment, expected in zip(detail.files, phone_bytes, strict=True):  # locks the store)
            stored = model.attachment_content(
                session, web.mailbox_id, detail.mid, attachment.number
            )
            assert stored is not None and stored.content == expected
    assert phone_bytes == [PDF, PHOTO]
    assert web.row("Q3 numbers").has_attachment


async def test_an_inline_image_is_inline_for_every_client(world: World) -> None:
    web = Web(world)
    await deliver_message(world, html_mail("With a picture", inline=True))
    (phone,) = await world.iphone.sync("Inbox")
    holder = phone.data.find("Attachments") if phone.data is not None else None
    assert holder is not None
    (eas_attachment,) = holder.children
    assert eas_text(phone, "Attachments", "Attachment", "IsInline") == "1"
    detail = web.detail(web.row("With a picture").mid)
    (stored,) = detail.attachments
    assert stored.inline and stored.content_id == "logo"
    content_id = eas_attachment.find("ContentId")
    assert content_id is not None
    assert (content_id.text or "").strip("<>") == stored.content_id
    assert detail.files == (), "an inline image is not a download chip"
    assert not web.row("With a picture").has_attachment


async def test_a_meeting_request_is_one_for_the_web_the_phone_and_the_mac(world: World) -> None:
    web = Web(world)
    world.deliver_request(uid="web-parity-1", summary="Design review")
    (phone,) = await world.iphone.sync("Inbox")
    assert phone.data is not None and phone.data.find("MeetingRequest") is not None
    mac = next(i for i in await world.mac.items("inbox") if "Design review" in (i.subject or ""))
    assert mac.item_class == "IPM.Schedule.Meeting.Request"
    detail = web.detail(web.row(phone.subject or "").mid)
    assert detail.meeting_request is True


async def test_read_on_the_web_reaches_the_phone_and_the_mac_and_back(world: World) -> None:
    web = Web(world)
    await world.deliver_mail("Read me")
    (phone,) = await world.iphone.sync("Inbox")
    mid = web.row("Read me").mid
    assert web.row("Read me").unread and phone.get("Read") == "0"

    web.set_read(mid, True)  # the web marks it read ...
    (changed,) = (await world.iphone.sync("Inbox")).changed
    assert changed.server_id == phone.server_id and changed.get("Read") == "1"
    assert (await world.mac.item("inbox", "Read me")).is_read

    await world.iphone.set_read("Inbox", phone.server_id, False)  # ... the phone unreads it ...
    assert web.row("Read me").unread
    await world.mac.mark_read(
        await world.mac.item("inbox", "Read me"), True
    )  # ... the Mac reads it
    assert not web.row("Read me").unread


async def test_drafts_made_by_the_phone_and_the_mac_list_alike(world: World) -> None:
    web = Web(world)
    await world.iphone.add(
        "Drafts", draft("Phone draft", "Written on the phone.", to="Dee <dee@remote.example>")
    )
    await mac_send_mail(
        world.mac,
        to="erin@remote.example",
        subject="Mac draft",
        body="Written on the Mac.",
        disposition="SaveOnly",
        folder="drafts",
    )
    rows = {r.subject: r for r in web.rows(SpecialFolder.DRAFTS)}
    assert set(rows) == {"Phone draft", "Mac draft"}
    assert all(r.draft for r in rows.values())
    assert rows["Phone draft"].people == "Dee"
    assert rows["Mac draft"].people == "erin@remote.example"
    assert "Written on the phone." in rows["Phone draft"].preview
    mac_drafts = {i.subject for i in await world.mac.items("drafts")}
    assert mac_drafts == set(rows)


async def test_a_mail_the_mac_sent_is_in_sent_with_its_recipient(world: World) -> None:
    web = Web(world)
    await mac_send_mail(
        world.mac, to="frank@remote.example", subject="Sent from the Mac", body="Hello Frank."
    )
    row = web.row("Sent from the Mac", SpecialFolder.SENT)
    assert row.people == "frank@remote.example" and not row.unread
    assert (await world.mac.item("sentitems", "Sent from the Mac")).is_read
