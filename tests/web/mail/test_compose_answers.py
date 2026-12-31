"""Replies and forwards, from the message to the wire: the original is found again wherever it was
put while the answer was written, a forward has every file the panel lists, and the original is
marked.

Most tests drive the shipped ``compose.js`` on the panel the server sent (``composer.py``)."""

from __future__ import annotations

from email import message_from_bytes
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from pyexchangeserver.replystate import LAST_VERB_KEY
from pyexchangeserver.store import (
    Folder,
    Item,
    OutboundMessage,
    SpecialFolder,
    copy_item,
    delete_item,
    move_item,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

from ..harness import WebHarness
from ..jsrunner import NO_RUNTIME, NODE
from .composer import SEND, Composer, composer
from .helpers import Mail, tomorrow
from .test_compose import form, post
from .test_compose_page import FAR, FILES, sent, stored

needs_page = pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)


def folder_of(session: Session, fid: int) -> Folder:
    folder = session.scalar(select(Folder).where(Folder.fid == fid))
    assert folder is not None
    return folder


async def file_away(harness: WebHarness, mail: Mail, mid: int, how: str) -> None:
    """The message leaves the Inbox: with a button of webmail, or on the Mac, which copies it into
    the other folder and deletes the first."""
    if how in ("archive", "trash"):
        done = await post(
            harness, f"/mail/actions/{how}", {"mids": str(mid)}, **{"HX-Request": "true"}
        )
        assert done.status == 204
    elif how == "the Mac":
        fid = mail.new_folder("House")
        with session_scope(harness.factory) as session:
            item = mail.item(session, mid)
            copy_item(session, item, folder_of(session, fid))
            delete_item(session, item)
    else:
        assert how == "deleted for good"
        with session_scope(harness.factory) as session:
            delete_item(session, mail.item(session, mid))


def marks(mail: Mail, subject: str) -> list[str | None]:
    """The replied / forwarded mark of every message with that subject."""
    with session_scope(mail.harness.factory) as session:
        return [
            next((p.value_text for p in item.properties if p.prop_key == LAST_VERB_KEY), None)
            for item in session.scalars(select(Item).where(Item.subject == subject))
        ]


def wires(harness: WebHarness) -> list[bytes]:
    with session_scope(harness.factory) as session:
        rows = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        return [bytes(row.mime_blob) for row in rows if row.mime_blob]


def files_of(wire: bytes) -> dict[str | None, Any]:
    return {
        part.get_filename(): part.get_payload(decode=True)
        for part in message_from_bytes(wire).walk()
        if part.get_filename()
    }


# --------------------------------------------------------------------------------------------
# The original was archived, moved or trashed meanwhile
# --------------------------------------------------------------------------------------------


@needs_page
@pytest.mark.parametrize("first", ["send", "save", "later"])
@pytest.mark.parametrize("how", ["archive", "trash", "the Mac"])
async def test_a_forward_has_its_files_wherever_the_original_is_by_now(
    mail_web, how, first
) -> None:
    """A move gives a message a new ``mid``, the panel knew the old one, and a message that is not
    there was taken for one without files: "Message sent"."""
    harness, mail = mail_web
    mid = mail.deliver(subject="Offer", text="see", attachments=FILES)
    async with composer(harness, f"forward={mid}") as page:
        await page.to(FAR)
        await file_away(harness, mail, mid, how)
        if first == "save":
            await page.tick(6)
            assert page.status == "Draft saved"
            assert page.attached == ["offer.pdf", "salaries.xlsx"]
        if first == "later":
            await page.schedule(tomorrow())
            assert page.toasts[0].startswith("Scheduled for")
        else:
            await page.press("send")
            assert page.toasts == ["Message sent"]
    (message,) = stored(mail, SpecialFolder.OUTBOX) if first == "later" else sent(mail)
    assert message["files"] == ["offer.pdf", "salaries.xlsx"]
    if first != "later":
        assert files_of(wires(harness)[0]) == {"offer.pdf": b"offer", "salaries.xlsx": b"salaries"}


@needs_page
@pytest.mark.parametrize("first", ["send", "save", "later"])
async def test_a_forward_whose_files_are_gone_does_not_go_without_them(mail_web, first) -> None:
    """They are named in red until the user has taken them off, or attached them again."""
    harness, mail = mail_web
    mid = mail.deliver(subject="Offer", text="see", attachments=FILES)
    gone = "2 attachments are not there any more: the original message was deleted."
    async with composer(harness, f"forward={mid}") as page:
        await page.to(FAR)
        await file_away(harness, mail, mid, "deleted for good")
        if first == "save":
            await page.tick(6)
            assert page.status == f"Draft saved. {gone}"
        elif first == "send":
            await page.press("send")
            assert page.status == gone
        else:
            await page.schedule(tomorrow())
            assert page.refusal == gone
            await page.key("Escape", "#compose-later-when")
        assert [f["line"] for f in page.files] == [
            "offer.pdf— not attached",
            "salaries.xlsx— not attached",
        ]
        await page.press("send")
        assert page.open and page.status == (
            "“offer.pdf” and 1 more are not attached. "
            "Attach them again or remove them from the list."
        )
        await page.attach(("offer.pdf", b"offer"))
        await page.take_off("salaries.xlsx")
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert [m["files"] for m in sent(mail)] == [["offer.pdf"]]


async def test_a_page_from_before_the_update_is_told_that_the_files_are_gone(mail_web) -> None:
    """It names the original by its ``mid`` alone. Send used to say "sent" to it, and a save said
    nothing about the files."""
    harness, mail = mail_web
    mid = mail.deliver(subject="Offer", text="see", attachments=FILES)
    await file_away(harness, mail, mid, "archive")
    fields = form(to=[FAR], forward=mid, forward_keep="0,1", source=f"104:{mid}")
    refused = await post(harness, "/mail/compose/send", fields)
    answer = await refused.json()
    assert refused.status == 422 and "2 attachments are not there" in answer["error"]
    assert answer["left_out"] == [0, 1] and stored(mail) == [] and sent(mail) == []
    saved = await (await post(harness, "/mail/compose/save", fields)).json()
    assert "2 attachments are not there" in saved["note"] and saved["attachments"] == []


async def test_a_file_the_original_lost_counts_as_left_out(mail_web) -> None:
    """A program took one of the files off the original while the forward was open."""
    harness, mail = mail_web
    mid = mail.deliver(subject="Offer", text="see", attachments=FILES)
    with session_scope(harness.factory) as session:
        item = mail.item(session, mid)
        item.attachments.remove(item.attachments[1])
    fields = form(to=[FAR], forward=mid, forward_keep="0,1", source=f"104:{mid}")
    saved = await (await post(harness, "/mail/compose/save", fields)).json()
    assert saved["note"] == "1 attachment is not in the original message any more."
    assert [a["name"] for a in saved["attachments"]] == ["offer.pdf"]


VERBS = {"reply": "102", "replyall": "103", "forward": "104"}


@needs_page
@pytest.mark.parametrize("finished", ["at once", "later"])
@pytest.mark.parametrize("how", ["archive", "trash", "the Mac", "nothing"])
@pytest.mark.parametrize("verb", VERBS)
async def test_the_original_is_marked_wherever_it_is_by_now(mail_web, verb, how, finished) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="Question", text="Noon?", message_id="<q@t.invalid>")

    async def finish(page: Composer) -> None:
        if verb == "forward":
            await page.to(FAR)
        await page.write("<div>Yes.</div>")
        await page.press("send")
        assert page.toasts == ["Message sent"]

    async with composer(harness, f"{verb}={mid}") as page:
        if finished == "at once":
            if how != "nothing":
                await file_away(harness, mail, mid, how)
            await finish(page)
        else:
            await page.write("<div>Yes</div>")
            await page.press("close")
            await page.choose("save")
    if finished == "later":
        if how != "nothing":
            await file_away(harness, mail, mid, how)
        (draft,) = stored(mail)
        async with composer(harness, f"draft={draft['mid']}") as page:
            await finish(page)
    assert marks(mail, "Question") == [VERBS[verb]]


async def test_a_reply_begun_before_the_update_still_marks_its_original(mail_web) -> None:
    """Its draft has the ``mid`` of the original alone. It names it in its In-Reply-To as well."""
    harness, mail = mail_web
    mid = mail.deliver(subject="Question", text="Noon?", message_id="<q@t.invalid>")
    fields = {"to": [FAR], "source": f"102:{mid}", "in_reply_to": "<q@t.invalid>"}
    saved = await (await post(harness, "/mail/compose/save", form(**fields))).json()
    await file_away(harness, mail, mid, "archive")
    named = {"mid": saved["mid"], "cn": saved["cn"]}
    assert (await post(harness, "/mail/compose/send", form(**named, **fields))).status == 200
    assert marks(mail, "Question") == ["102"]


async def test_of_several_copies_the_one_that_was_moved_last_is_the_original(mail_web) -> None:
    """A mail to oneself is in the Inbox and in Sent under one Message-ID. A draft made of a copy of
    it is another message by now."""
    harness, mail = mail_web
    one = {"subject": "Note", "message_id": "<note@t.invalid>", "attachments": FILES[:1]}
    mid = mail.deliver(text="to me", **one)
    copy = mail.deliver(text="to me", role=SpecialFolder.SENT, **one)
    template = mail.deliver(text="changed since", role=SpecialFolder.DRAFTS, **one)
    source = {"source": f"104:{mid}", "source_id": "<note@t.invalid>"}
    house = mail.new_folder("House")
    with session_scope(harness.factory) as session:
        item = mail.item(session, mid)
        moved = move_item(session, item, folder_of(session, house), assign_new_mid=True).mid
    fields = form(to=[FAR], forward=mid, forward_keep="0", **source)
    assert (await post(harness, "/mail/compose/send", fields)).status == 200
    with session_scope(harness.factory) as session:
        marked = {
            n: any(p.prop_key == LAST_VERB_KEY for p in mail.item(session, n).properties)
            for n in (moved, copy, template)
        }
    assert marked == {moved: True, copy: False, template: False}


async def test_nothing_but_mail_is_taken_for_an_original(mail_web) -> None:
    """The ``mid`` in a request may be that of a contact."""
    from pyexchangeserver.store import create_item

    harness, mail = mail_web
    with session_scope(harness.factory) as session:
        folder = folder_by_role(session, mail.mailbox_id, SpecialFolder.CONTACTS)
        assert folder is not None
        contact = create_item(
            session, folder=folder, message_class="IPM.Contact", subject="Ann"
        ).mid
    fields = form(to=[FAR], source=f"102:{contact}")
    assert (await post(harness, "/mail/compose/send", fields)).status == 200
    assert marks(mail, "Ann") == [None]


@needs_page
async def test_the_page_gives_back_the_message_id_it_was_given(mail_web) -> None:
    harness, mail = mail_web
    odd = '<a"b&amp;c=?utf-8?q?x?=@t.invalid>'
    mid = mail.deliver(subject="Odd", text="see", message_id=odd, attachments=FILES[:1])
    with session_scope(harness.factory) as session:
        kept = mail.item(session, mid).internet_message_id
    async with composer(harness, f"forward={mid}") as page:
        await page.to(FAR)
        await file_away(harness, mail, mid, "archive")
        await page.press("send")
        assert page.posted(SEND)[0].fields["source_id"] == kept
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == ["offer.pdf"] and marks(mail, "Odd") == ["104"]
