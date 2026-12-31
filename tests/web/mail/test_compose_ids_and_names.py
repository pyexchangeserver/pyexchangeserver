"""What an answer written in webmail says of the mail it answers: the ids that join it to its
conversation in the other person's mail program, and the names of the people as people read them.

The ids are compared as they stand in the message that is sent (``raw_fields``: nothing decoded).
The page is asked for and its form posted, as ``compose.js`` does.
"""

from __future__ import annotations

from typing import Any

import pytest
from lxml import html as lxml_html
from sqlalchemy import select

from pyexchangeserver.compose import MSG_IN_REPLY_TO, MSG_REFERENCES
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    OutboundMessage,
    SpecialFolder,
    session_scope,
    user_by_address,
)
from pyexchangeserver.web.apps.mail import drafts
from raw_fields import AMAZON_SES_ID, MICROSOFT_365_ID, OUTLOOK_ID, raw_fields

from .helpers import Mail, mids_in
from .test_compose import form, post, stored_draft

FAR = "far@example.net"


def letter(message_id: str, *, sender: str = f"Carol <{FAR}>", references: str = "") -> bytes:
    """A mail as it came, its id on one line however long it is."""
    thread = f"References: {references}\r\n" if references else ""
    return (
        f"From: {sender}\r\nTo: alice@example.invalid\r\nSubject: Offer\r\n"
        f"Date: Mon, 21 Dec 2026 10:00:00 +0000\r\nMessage-ID: {message_id}\r\n{thread}\r\n"
        "Is Monday fine?\r\n"
    ).encode()


async def panel(harness: Any, query: str) -> Any:
    return lxml_html.fromstring(await (await harness.client.get(f"/mail/compose?{query}")).text())


def answer_form(page: Any, **fields: Any) -> list[tuple[str, str]]:
    """The form of the panel ``page`` as the script posts it."""
    (compose,) = page.xpath('//*[@id="compose"]')

    def value(name: str) -> str:
        return page.xpath(f'//input[@name="{name}"]/@value')[0]

    base = {
        "compose_id": compose.get("data-compose-id"),
        "source": compose.get("data-source") or "",
        "subject": page.xpath('//*[@id="compose-subject"]/@value')[0],
        "in_reply_to": value("in_reply_to"),
        "references": value("references"),
        "body": page.xpath('//textarea[@id="compose-initial"]')[0].text,
    }
    return form(**{**base, **fields})


def went_out(harness: Any) -> bytes:
    """The one message queued for another server."""
    with session_scope(harness.factory) as session:
        (row,) = session.scalars(select(OutboundMessage)).all()
        return bytes(row.mime_blob or b"")


def conversation_of(mail: Mail, mid: int) -> str | None:
    with session_scope(mail.harness.factory) as session:
        return session.scalar(
            select(Item.conversation_id).where(Item.mailbox_id == mail.mailbox_id, Item.mid == mid)
        )


# --------------------------------------------------------------------------- #
# The ids
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "ident",
    [
        pytest.param(MICROSOFT_365_ID, id="Microsoft 365"),
        pytest.param(AMAZON_SES_ID, id="Amazon SES"),
        pytest.param(OUTLOOK_ID, id="desktop Outlook, two at signs"),
        pytest.param("<short@remote.example>", id="short"),
    ],
)
async def test_an_answer_names_the_very_id_of_the_mail_it_answers(mail_web, ident: str) -> None:
    """Every mail from Microsoft 365, Outlook.com or Amazon SES has an id of 78 characters or more.
    The answers to them named it in encoded words, and started a conversation of their own."""
    harness, mail = mail_web
    mid = mail.deliver(letter(ident, references="<first@remote.example>"))
    page = await panel(harness, f"reply={mid}")
    saved = await post(harness, "/mail/compose/save", answer_form(page, to=[FAR]))
    assert saved.status == 200
    draft = stored_draft(mail)
    assert raw_fields(draft["mime"], "In-Reply-To") == [ident]
    sent = await post(
        harness, "/mail/compose/send", answer_form(page, to=[FAR], mid=draft["mid"], cn=draft["cn"])
    )
    assert (await sent.json())["sent"]
    wire = went_out(harness)
    assert raw_fields(wire, "In-Reply-To") == [ident]
    assert raw_fields(wire, "References") == [f"<first@remote.example> {ident}"]
    (copy,) = mids_in(mail, SpecialFolder.SENT)
    assert conversation_of(mail, copy) == conversation_of(mail, mid)


async def test_a_long_thread_keeps_every_long_id(mail_web) -> None:
    harness, mail = mail_web
    chain = [MICROSOFT_365_ID.replace("6B7C2@", f"6B{n:03d}@") for n in range(9)]
    mid = mail.deliver(letter(chain[-1], references="\r\n ".join(chain[:-1])))
    page = await panel(harness, f"replyall={mid}")
    sent = await post(harness, "/mail/compose/send", answer_form(page, to=[FAR]))
    assert (await sent.json())["sent"]
    (references,) = raw_fields(went_out(harness), "References")
    assert references.split() == chain


async def test_a_draft_an_earlier_version_made_is_sent_with_plain_ids(mail_web) -> None:
    """The reply was begun before the update and sent after it, with nothing changed: what is
    stored is what goes out, and 0.1.7 had stored the ids as encoded words."""
    harness, mail = mail_web
    mid = mail.deliver(letter(MICROSOFT_365_ID))
    page = await panel(harness, f"reply={mid}")
    await post(harness, "/mail/compose/save", answer_form(page, to=[FAR]))
    encoded = (
        b"=?utf-8?q?=3CDB9PR08MB6732C1D2E3F405162738495A6B7C2=40DB9PR08MB?=\n"
        b" =?utf-8?q?6732=2Eeurprd08=2Eprod=2Eoutlook=2Eexample=3E?="
    )
    draft = stored_draft(mail)
    with session_scope(harness.factory) as session:
        item = session.scalar(
            select(Item).where(Item.mailbox_id == mail.mailbox_id, Item.mid == draft["mid"])
        )
        assert item is not None and item.mime_blob is not None
        before = item.mime_blob.replace(MICROSOFT_365_ID.encode(), encoded)
        assert before.count(encoded) == 2
        item.mime_blob = before
        item.size = len(before)
    sent = await post(
        harness, "/mail/compose/send", answer_form(page, to=[FAR], mid=draft["mid"], cn=draft["cn"])
    )
    assert (await sent.json())["sent"], await sent.text()
    wire = went_out(harness)
    assert raw_fields(wire, "In-Reply-To") == [MICROSOFT_365_ID]
    assert raw_fields(wire, "References") == [MICROSOFT_365_ID]
    (copy,) = mids_in(mail, SpecialFolder.SENT)
    assert conversation_of(mail, copy) == conversation_of(mail, mid)


@pytest.mark.parametrize("kind", ["text", "html"])
def test_only_the_ids_of_the_draft_itself_are_written_plain(kind: str) -> None:
    """The mail that is attached to it came with ids of the same kind, and may be signed."""
    encoded = (
        "=?utf-8?q?=3Cfirst=40remote=2Eexample=3E?=\r\n =?utf-8?q?_=3Croot=40remote=2Eexample=3E?="
    )
    fields = f"In-Reply-To: {encoded}\r\nReferences: {encoded}\r\n"
    attached = f"Content-Type: message/rfc822\r\n\r\nSubject: First\r\n{fields}\r\nattached\r\n"
    raw = (
        f"Subject: Re: First\r\n{fields}Date: Mon, 21 Dec 2026 10:00:00 +0000\r\n"
        'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="B"\r\n\r\n'
        f"--B\r\nContent-Type: text/{'html' if kind == 'html' else 'plain'}\r\n\r\n<p>Yes</p>\r\n"
        f"--B\r\n{attached}--B--\r\n"
    ).encode()
    wire = drafts.finalize_for_send(raw, "<new@example.invalid>")
    for name in ("In-Reply-To", "References"):
        assert raw_fields(wire, name) == ["<first@remote.example> <root@remote.example>"]
    assert attached.encode() in wire
    assert (b"multipart/alternative" in wire) is (kind == "html")


async def test_an_answer_to_an_old_sent_copy_reads_the_ids_it_holds(mail_web) -> None:
    """A Sent copy of 0.1.7 has no plain ids and no stored ones: its thread is read from the
    encoded words, and the next answer in the thread names it plainly."""
    harness, mail = mail_web
    old = (
        b"From: alice@example.invalid\r\nTo: " + FAR.encode() + b"\r\nSubject: Re: Offer\r\n"
        b"Message-ID: <web.0123456789abcdef@example.invalid>\r\n"
        b"References: =?utf-8?q?=3CDB9PR08MB6732C1D2E3F405162738495A6B7C2=40DB9PR08MB6?=\r\n"
        b" =?utf-8?q?732=2Eeurprd08=2Eprod=2Eoutlook=2Eexample=3E?=\r\n\r\nYes.\r\n"
    )
    original = mail.deliver(letter(MICROSOFT_365_ID))
    mid = mail.deliver(old, role=SpecialFolder.SENT)
    assert conversation_of(mail, mid) == conversation_of(mail, original)
    page = await panel(harness, f"reply={mid}")
    sent = await post(harness, "/mail/compose/send", answer_form(page, to=[FAR]))
    assert (await sent.json())["sent"]
    assert raw_fields(went_out(harness), "References") == [
        f"{MICROSOFT_365_ID} <web.0123456789abcdef@example.invalid>"
    ]


async def test_a_reopened_reply_keeps_its_ids(mail_web) -> None:
    """The draft is opened again, from its stored values or, for one that has none, from its
    message, and saved with another text."""
    harness, mail = mail_web
    mid = mail.deliver(letter(MICROSOFT_365_ID))
    page = await panel(harness, f"reply={mid}")
    await post(harness, "/mail/compose/save", answer_form(page, to=[FAR]))
    draft = stored_draft(mail)
    with session_scope(harness.factory) as session:
        for prop in session.scalars(
            select(ItemProperty).where(ItemProperty.prop_key.in_([MSG_REFERENCES, MSG_IN_REPLY_TO]))
        ):
            session.delete(prop)
    again = await panel(harness, f"draft={draft['mid']}")
    saved = await post(
        harness,
        "/mail/compose/save",
        answer_form(again, to=[FAR], mid=draft["mid"], cn=draft["cn"], body="<div>Tuesday</div>"),
    )
    assert saved.status == 200
    after = stored_draft(mail)
    assert "Tuesday" in after["body"]
    assert raw_fields(after["mime"], "In-Reply-To") == [MICROSOFT_365_ID]
    assert raw_fields(after["mime"], "References") == [MICROSOFT_365_ID]


# --------------------------------------------------------------------------- #
# The names
# --------------------------------------------------------------------------- #

#: A name as it is in the store, and as the header of the mail that brought it writes it.
NAMES = {
    "Zoë Doe": "=?utf-8?q?Zo=C3=AB_Doe?=",
    "李明": "=?utf-8?b?5p2O5piO?=",
    "Doe, Jane": '"Doe, Jane"',
    "Carol Example": "Carol Example",
}


@pytest.mark.parametrize("name", list(NAMES))
async def test_the_text_of_an_answer_names_people_as_people_read_them(mail_web, name: str) -> None:
    """The line above the quoted text said ``=?utf-8?b?...?= <far@example.net> wrote:``, on the
    page and in the mail that went out, for every name beyond ASCII."""
    harness, mail = mail_web
    mid = mail.deliver(letter("<n1@remote.example>", sender=f"{NAMES[name]} <{FAR}>"))
    page = await panel(harness, f"reply={mid}")
    quoted = lxml_html.fromstring(page.xpath('//textarea[@id="compose-initial"]')[0].text)
    assert f", {name} <{FAR}> wrote:" in quoted.text_content()
    recipient = f"{name} <{FAR}>" if "," not in name else FAR
    sent = await post(harness, "/mail/compose/send", answer_form(page, to=[recipient]))
    assert (await sent.json())["sent"]
    wire = went_out(harness)
    assert wire.count(b"wrote:") == 2  # the plain text and the HTML
    body = wire.partition(b"\r\n\r\n")[2]
    assert b"=?utf-8?" not in body
    # ... and in the header the name goes on being written in the way of a header
    (to,) = raw_fields(wire, "To")
    assert to.isascii() and FAR in to and (name.isascii() or "=?utf-8?" in to)


async def test_a_forward_names_people_as_people_read_them(mail_web) -> None:
    harness, mail = mail_web
    zoe, li, jane, carol = NAMES
    raw = (
        f"From: {NAMES[zoe]} <{FAR}>\r\nTo: {NAMES[li]} <li@example.net>,\r\n"
        f" {NAMES[jane]} <jane@example.net>, alice@example.invalid\r\n"
        f"Cc: {NAMES[carol]} <carol@example.net>, {NAMES[li]} <two@example.net>\r\n"
        "Subject: Offer\r\nMessage-ID: <n2@remote.example>\r\n\r\nhello\r\n"
    ).encode()
    page = await panel(harness, f"forward={mail.deliver(raw)}")
    text = page.xpath('//textarea[@id="compose-initial"]')[0].text
    lines = [div.text_content() for div in lxml_html.fromstring(text).xpath("//blockquote/div")]
    assert f"From: {zoe} <{FAR}>" in lines
    assert f"To: {li} <li@example.net>, {jane} <jane@example.net>, alice@example.invalid" in lines
    assert f"Cc: {carol} <carol@example.net>, {li} <two@example.net>" in lines


async def test_the_from_menu_shows_the_users_own_name(mail_web) -> None:
    harness, _mail = mail_web
    with session_scope(harness.factory) as session:
        user = user_by_address(session, "alice@example.invalid")
        assert user is not None
        user.display_name = "Zoë Doe"
    page = await panel(harness, "to=bob@example.net")
    shown = "Zoë Doe <alice@example.invalid>"
    assert page.xpath('//select[@id="compose-from"]/option/text()') == [shown]
    (more,) = page.xpath('//button[contains(@class, "compose-more")]')
    assert more.text_content() == f"Cc/Bcc, From: {shown}"
    # ... and the mail is from that name, written in the way of a header
    sent = await post(harness, "/mail/compose/send", answer_form(page, to=["bob@example.net"]))
    assert (await sent.json())["sent"]
    (sender,) = raw_fields(went_out(harness), "From")
    assert sender.startswith("=?utf-8?") and sender.endswith("<alice@example.invalid>")


async def test_a_name_cannot_put_markup_into_the_quote(mail_web) -> None:
    harness, mail = mail_web
    sender = f'"<img src=x onerror=a()> &amp; Co" <{FAR}>'
    page = await panel(
        harness, f"reply={mail.deliver(letter('<n3@remote.example>', sender=sender))}"
    )
    text = page.xpath('//textarea[@id="compose-initial"]')[0].text
    assert "&lt;img src=x onerror=a()&gt; &amp;amp; Co &lt;far@example.net&gt; wrote:" in text
    assert not lxml_html.fromstring(text).xpath("//img")
