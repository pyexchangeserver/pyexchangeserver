"""Replies and forwards, from the message to the wire: the original is found again wherever it was
put while the answer was written, a forward has every file the panel lists, and the original is
marked.

Most tests drive the shipped ``compose.js`` on the panel the server sent (``composer.py``)."""

from __future__ import annotations

import base64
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
from pyexchangeserver.web.apps.mail import drafts

from ..harness import WebHarness
from ..jsrunner import NO_RUNTIME, NODE
from .composer import REMOVE, SEND, Composer, composer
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


# --------------------------------------------------------------------------------------------
# A forward has every file of the original, and a draft keeps the pictures of its text
# --------------------------------------------------------------------------------------------

PHOTO = b"the bytes of the photo"


def part(kind: str, content: bytes, *headers: str) -> bytes:
    head = [f"Content-Type: {kind}", "Content-Transfer-Encoding: base64", *headers]
    return "\r\n".join([*head, "", base64.b64encode(content).decode(), ""]).encode()


def shown_in_text(name: str = "beach.jpeg", kind: str = "image/jpeg") -> bytes:
    """The part of a picture that stands in the text, as phones and Macs write it."""
    named = f'; filename="{name}"' if name else ""
    return part(
        kind, PHOTO, f"Content-Disposition: inline{named}", "Content-Id: <P1@phone.example>"
    )


TEXT = '<div>The beach:</div><img src="cid:P1@phone.example"><div>Lovely.</div>'


def mail_of(*parts: bytes, html: bool = True, text: str = TEXT, **headers: str) -> bytes:
    """A mail with a text that shows the picture ``P1@phone.example``, and ``parts``."""
    fields = {
        "From": "Ann <ann@example.net>",
        "To": "alice@example.invalid",
        "Subject": "Holiday",
        "Message-ID": "<h1@phone.example>",
        "MIME-Version": "1.0",
        "Content-Type": 'multipart/mixed; boundary="M"',
        **headers,
    }
    body = part("text/html; charset=utf-8", text.encode())
    if not html:
        body = part("text/plain; charset=utf-8", b"The beach. Lovely.")
    head = "".join(f"{name}: {value}\r\n" for name, value in fields.items()).encode()
    return head + b"\r\n" + b"".join(b"--M\r\n" + p for p in (body, *parts)) + b"--M--\r\n"


#: What the original has besides its text, and what the forward lists and brings: name and type.
ORIGINALS: dict[str, tuple[bytes, list[tuple[str, str]]]] = {
    "a photo in the text": (mail_of(shown_in_text()), [("beach.jpeg", "image/jpeg")]),
    "a photo in the text that has no name": (
        mail_of(shown_in_text("", "image/png")),
        [("picture.png", "image/png")],
    ),
    "a photo no browser shows": (
        mail_of(shown_in_text("image0.heic", "image/heic")),
        [("image0.heic", "image/heic")],
    ),
    "a photo in a mail of plain text": (
        mail_of(shown_in_text(), html=False),
        [("beach.jpeg", "image/jpeg")],
    ),
    "a photo in the text and a file": (
        mail_of(
            shown_in_text(),
            part("application/pdf", b"%PDF", 'Content-Disposition: attachment; filename="a.pdf"'),
        ),
        [("beach.jpeg", "image/jpeg"), ("a.pdf", "application/pdf")],
    ),
    "a pdf marked as part of the text": (
        mail_of(
            part(
                "application/pdf",
                b"%PDF",
                'Content-Disposition: inline; filename="a.pdf"',
                "Content-Id: <a@phone.example>",
            )
        ),
        [("a.pdf", "application/pdf")],
    ),
    "the report of a bounce": (
        mail_of(part("message/delivery-status", b"Status: 5.1.1"), html=False),
        [("attachment", "text/plain")],
    ),
}


@needs_page
@pytest.mark.parametrize("first", ["send", "save"])
@pytest.mark.parametrize("which", ORIGINALS)
async def test_a_forward_brings_every_file_the_panel_lists(mail_web, which, first) -> None:
    """The pictures that stood in the text were lost without a word: the editor shows none, and the
    list left them out. Others were in the list, and did not go."""
    harness, mail = mail_web
    raw, files = ORIGINALS[which]
    names = [name for name, _kind in files]
    async with composer(harness, f"forward={mail.deliver(raw=raw)}") as page:
        assert [f["name"] for f in page.files] == names
        assert "cid:" not in page.html, "the text shows no picture, not even an empty frame"
        await page.to(FAR)
        if first == "save":
            await page.tick(6)
            assert page.status == "Draft saved" and page.attached == names
            assert [f["failed"] for f in page.files] == [False] * len(files)
        await page.press("send")
        assert page.toasts == ["Message sent"]
    (wire,) = wires(harness)
    went = [
        (p.get_filename(), p.get_content_type(), p.get_content_disposition(), p["Content-ID"])
        for p in message_from_bytes(wire).walk()
        if p.get_filename()
    ]
    assert went == [(name, kind, "attachment", None) for name, kind in files]


@needs_page
async def test_a_picture_can_be_taken_off_a_forward(mail_web) -> None:
    harness, mail = mail_web
    raw, _files = ORIGINALS["a photo in the text and a file"]
    async with composer(harness, f"forward={mail.deliver(raw=raw)}") as page:
        await page.take_off("beach.jpeg")
        await page.to(FAR)
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert files_of(wires(harness)[0]) == {"a.pdf": b"%PDF"}


def drafted(mail: Mail, raw: bytes) -> int:
    """A draft another device made: a whole message put into Drafts, as an iPhone and a Mac do."""
    return mail.deliver(raw=raw, role=SpecialFolder.DRAFTS, read=True)


DRAFT = mail_of(shown_in_text(), From="alice@example.invalid", To=FAR)
UNNAMED = mail_of(shown_in_text("", "image/png"), From="alice@example.invalid", To=FAR)


@needs_page
@pytest.mark.parametrize("change", ["the text", "the subject", "a file", "nothing"])
@pytest.mark.parametrize("raw", [DRAFT, UNNAMED], ids=["", "no name"])
async def test_a_picture_in_the_text_of_a_draft_does_not_vanish(mail_web, raw, change) -> None:
    """A draft begun on a phone or a Mac was opened in webmail and changed by a word. The picture
    was gone from its text on every device, and from the mail that was sent. It is a file of the
    draft now, listed from the start."""
    harness, mail = mail_web
    name = "beach.jpeg" if raw is DRAFT else "picture.png"
    mid = drafted(mail, raw)
    async with composer(harness, f"draft={mid}") as page:
        assert page.attached == [name]
        if change == "the text":
            await page.write(page.html.replace("Lovely", "Very lovely"))
        elif change == "the subject":
            await page.subject("Holiday photo")
        elif change == "a file":
            await page.attach(("tide.txt", b"tide"))
            assert page.attached == [name, "tide.txt"]
        await page.tick(31)
        assert page.steps == {"nothing": [], "a file": ["attach"]}.get(change, ["save"])
        assert page.attached[0] == name and not any(f["failed"] for f in page.files)
        await page.press("send")
        assert page.toasts == ["Message sent"]
    (wire,) = wires(harness)
    pictures = [
        part.get_payload(decode=True)
        for part in message_from_bytes(wire).walk()
        if part.get_content_maintype() == "image"
    ]
    assert pictures == [PHOTO]


TIDE = 'Content-Disposition: inline; filename="tide.png"', "Content-Id: <P2@phone.example>"
#: How a text shows the picture that is taken off (``P1@phone.example``), and what must stay.
FRAMES = {
    "a phone": '<img src="cid:P1@phone.example">',
    "a Mac": '<img apple-inline="yes" id="x" class="Apple-web-attachment" alt="a > b" '
    "width='640' src=\"cid:P1@phone.example\">",
    "with an escaped address": "<IMG width=640 SRC='cid:P1%40PHONE.example' >",
    "without quotes": "<img src=cid:P1&#64;phone.example>",
    "a file that is shown": '<object type="application/pdf" data="cid:P1@phone.example" '
    'height="100%"></object>',
}
OTHERS = (
    '<img alt="cid:P1@phone.example" src="cid:P2@phone.example">'
    '<img src="cid:P1@phone.example.net"><img src="https://pics.example/P1@phone.example">'
)


@needs_page
@pytest.mark.parametrize("then", ["send", "close"])
@pytest.mark.parametrize("frame", FRAMES)
async def test_a_picture_that_is_taken_off_a_draft_leaves_no_empty_frame(
    mail_web, frame, then
) -> None:
    """The text of the draft, which nobody had changed, was as the phone wrote it."""
    harness, mail = mail_web
    text = "<div>The beach:</div>{}<div>Lovely.</div>" + OTHERS
    raw = mail_of(
        shown_in_text(),
        part("image/png", b"the tide", *TIDE),
        text=text.format(FRAMES[frame]),
        From="alice@example.invalid",
        To=FAR,
    )
    mid = drafted(mail, raw)
    async with composer(harness, f"draft={mid}") as page:
        assert page.attached == ["beach.jpeg", "tide.png"]
        await page.take_off("beach.jpeg")
        assert page.attached == ["tide.png"] and page.steps == ["remove"]
        await page.press(then)
        assert not page.open
    if then == "send":
        (written,) = wires(harness)
    else:
        with session_scope(harness.factory) as session:
            item = mail.item(session, mid)
            written = item.mime_blob or b""
            assert item.body is not None and text.format("") in item.body
    parts = [p for p in message_from_bytes(written).walk() if not p.is_multipart()]
    (html,) = [p for p in parts if p.get_content_type() == "text/html"]
    shown = html.get_payload(decode=True)
    assert isinstance(shown, bytes) and text.format("") in shown.decode()
    assert [p["Content-ID"] for p in parts if p.get_content_maintype() == "image"] == [
        "<P2@phone.example>"
    ]


async def test_a_picture_that_two_windows_take_off_at_once_is_gone(mail_web, monkeypatch) -> None:
    """The file goes while the second window's request is on its way to the draft."""
    harness, mail = mail_web
    mid = drafted(mail, DRAFT)
    read = drafts._read_for_plan  # noqa: SLF001

    def overtaken(factory, facts):
        with session_scope(harness.factory) as session:
            assert drafts.remove_file(session, mail.mailbox_id, mid, 0, None).status == "ok"
        return read(factory, facts)

    monkeypatch.setattr(drafts, "_read_for_plan", overtaken)
    answer = await post(harness, REMOVE, {"mid": str(mid), "number": "0"})
    assert answer.status == 200 and (await answer.json())["attachments"] == []
    with session_scope(harness.factory) as session:
        item = mail.item(session, mid)
        assert item.attachments == [] and item.body is not None
        assert "Lovely." in item.body and "<img" not in item.body


async def test_the_picture_of_a_changed_draft_is_a_file_on_every_device(mail_web) -> None:
    """The rows and the message agree: no name for a text that does not use it any more."""
    harness, mail = mail_web
    mid = drafted(mail, UNNAMED)
    saved = await post(harness, "/mail/compose/save", form(mid=mid, to=[FAR], subject="Photo"))
    assert (await saved.json())["attachments"] == [
        {"number": 0, "name": "picture.png", "size": len(PHOTO), "type": "image/png"}
    ]
    with session_scope(harness.factory) as session:
        item = mail.item(session, mid)
        (row,) = item.attachments
        assert (row.name, row.is_inline, row.content_id) == ("picture.png", False, None)
        assert row.content == PHOTO
        raw = item.mime_blob
        assert raw is not None
        (picture,) = [p for p in message_from_bytes(raw).walk() if p.get_filename()]
    assert picture.get_content_disposition() == "attachment" and picture["Content-ID"] is None


@needs_page
async def test_a_name_that_is_shown_without_its_marks_is_still_that_of_its_file(mail_web) -> None:
    """Marks for the direction of writing are left out of a name on the page. The file was taken for
    another one, its line turned red, and the mail could not be sent."""
    harness, mail = mail_web
    name = "plan\u200f 2.pdf"
    mid = mail.deliver(subject="Plan", text="see", attachments=[(name, "application/pdf", b"%PDF")])
    async with composer(harness, f"forward={mid}") as page:
        await page.to(FAR)
        await page.tick(6)
        assert page.attached == ["plan 2.pdf"] and len(page.files) == 1
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert files_of(wires(harness)[0]) == {name: b"%PDF"}


# --------------------------------------------------------------------------------------------
# Invitations, updates, cancellations and answers
# --------------------------------------------------------------------------------------------

ANN = "Ann Example <ann@example.net>"


def meeting(method: str, subject: str, **event: str) -> bytes:
    """A meeting message as a calendar program sends it, with the calendar file listed as well."""
    ann, alice = "mailto:ann@example.net", "mailto:alice@example.invalid"
    answer = method == "REPLY"
    lines = {
        "UID": "lunch@example.net",
        "DTSTAMP": "20260701T100000Z",
        "DTSTART": "20260710T110000Z",
        "DTEND": "20260710T120000Z",
        "SUMMARY": "Lunch",
        "ORGANIZER": alice if answer else ann,
        "ATTENDEE;PARTSTAT=ACCEPTED" if answer else "ATTENDEE;RSVP=TRUE": ann if answer else alice,
        **event,
    }
    calendar = "".join(f"{name}:{value}\r\n" for name, value in lines.items())
    ics = (
        f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//t\r\nMETHOD:{method}\r\n"
        f"BEGIN:VEVENT\r\n{calendar}END:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()
    fields = {
        "From": ANN,
        "To": "alice@example.invalid",
        "Cc": "Cy <cy@example.net>",
        "Subject": subject,
        "Message-ID": f"<{method.lower()}@example.net>",
        "MIME-Version": "1.0",
        "Content-Type": 'multipart/mixed; boundary="M"',
    }
    head = "".join(f"{name}: {value}\r\n" for name, value in fields.items()).encode()
    parts = (
        part("text/plain; charset=utf-8", b"Shall we have lunch?"),
        part(f'text/calendar; charset=utf-8; method={method}; name="invite.ics"', ics),
        part("application/pdf", b"%PDF", 'Content-Disposition: attachment; filename="menu.pdf"'),
    )
    return head + b"\r\n" + b"".join(b"--M\r\n" + p for p in parts) + b"--M--\r\n"


MEETINGS = {
    "an invitation": ("IPM.Schedule.Meeting.Request", meeting("REQUEST", "Lunch")),
    "an update": ("IPM.Schedule.Meeting.Request", meeting("REQUEST", "Lunch", SEQUENCE="2")),
    "a cancellation": (
        "IPM.Schedule.Meeting.Canceled",
        meeting("CANCEL", "Cancelled: Lunch", STATUS="CANCELLED"),
    ),
    "an answer": ("IPM.Schedule.Meeting.Resp.Pos", meeting("REPLY", "Accepted: Lunch")),
}


@needs_page
@pytest.mark.parametrize("verb", VERBS)
@pytest.mark.parametrize("which", MEETINGS)
async def test_a_meeting_message_is_answered_and_forwarded_like_any_mail(
    mail_web, which, verb
) -> None:
    """The buttons were there and did nothing: the request for the panel was a 404, which htmx does
    not show."""
    harness, mail = mail_web
    kind, raw = MEETINGS[which]
    mid = mail.deliver(raw=raw)
    with session_scope(harness.factory) as session:
        item = mail.item(session, mid)
        assert item.message_class == kind
        subject = item.subject
        listed = [a.name for a in item.attachments]
    assert listed == ["invite.ics", "menu.pdf"]
    async with composer(harness, f"{verb}={mid}") as page:
        assert "Shall we have lunch?" in page.html and "Ann Example" in page.html
        if verb == "forward":
            assert page.chips["to"] == [] and [f["name"] for f in page.files] == listed
            await page.to(FAR)
        else:
            assert page.chips["to"] == ["Ann Example"] and page.files == []
            assert page.chips["cc"] == (["Cy"] if verb == "replyall" else [])
        await page.press("send")
        assert page.toasts == ["Message sent"]
    (message,) = sent(mail)
    assert message["subject"] == ("Fwd: " if verb == "forward" else "Re: ") + subject
    assert message["files"] == (listed if verb == "forward" else [])
    assert VERBS[verb] in marks(mail, subject)
    if verb != "forward":
        wire = message_from_bytes(wires(harness)[0])
        assert wire["In-Reply-To"] == message_from_bytes(raw)["Message-ID"]


async def test_the_forward_of_an_invitation_is_a_mail_and_invites_nobody(mail_web) -> None:
    """Bob has a mailbox here. He gets the text and the calendar file, and nothing in his calendar:
    whoever invited Alice does not know of him."""
    harness, mail = mail_web
    bob = harness.add_user("bob@example.invalid")
    mid = mail.deliver(raw=MEETINGS["an invitation"][1])
    fields = form(to=["bob@example.invalid"], forward=mid, forward_keep="0,1", source=f"104:{mid}")
    assert (await post(harness, "/mail/compose/send", fields)).status == 200
    with session_scope(harness.factory) as session:
        items = session.scalars(select(Item).where(Item.mailbox_id == bob.mailbox_id)).all()
        assert [item.message_class for item in items] == ["IPM.Note"]
        assert [(a.name, a.content_type) for a in items[0].attachments] == [
            ("invite.ics", "application/ics"),
            ("menu.pdf", "application/pdf"),
        ]
        assert b"METHOD:REQUEST" in (items[0].attachments[0].content or b"")
