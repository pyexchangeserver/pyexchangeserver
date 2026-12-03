"""Parity: a draft made, edited, given a file and sent through the web's functions (item A)
against the same steps made over EWS by the Mac (item B), from the same start.

Compared: folder role, body type, body (trailing newline aside), preview, every recipient row (the
blind ones too), the threading properties, the attachment rows and bytes, and the headers of the
stored MIME; for a send also the Sent copy and the ``OutboundMessage`` (envelope and state).
Ignored, each for its reason: ``mid`` / change number / dates / ``Message-ID`` (server-made; the web
derives its Message-ID from the page's compose id), the subject (A and B need different ones),
the ORIGINATOR's display name (the web writes the user's own, EWS the account's), and the
**intended differences** the module docstring of ``drafts.py`` lists: the wire message is a
``multipart/alternative`` (plain text, then the same HTML) where EWS sends the single HTML part, and
the send identity gate rewrites where EWS rejects. Read back over EAS Sync and EWS GetItem.

The web's routes save and send in three steps each: ``read_save``, then
``plan_save``, then ``write_save``; ``read_send``, then ``prepare_web_send``, then
``commit_web_send``. ``save_draft`` and ``send_draft`` run them in one session, which is what the
tests above call; the last two tests drive the steps one by one, as the routes do (the reads on the
server's read-only engine), and hold what they store to the same EWS results.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from email import message_from_bytes
from email.policy import default as default_policy
from pathlib import Path
from xml.sax.saxutils import escape

import pytest
import pytest_asyncio
from sqlalchemy import select

from pyexchangeserver.compose import MSG_IN_REPLY_TO, MSG_REFERENCES
from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
from pyexchangeserver.replystate import LAST_VERB_KEY
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    session_scope,
    user_by_address,
)
from pyexchangeserver.web.apps.mail import drafts
from pyexchangeserver.web.apps.mail.drafts import DraftData, Person
from scenarios.devices import NS_M, NS_T, World, deliver_message, eas_text, start_world
from web.mail.helpers import PNG, build_message

BODY_HTML = "<p>Hello <b>world</b></p>"
COMPOSE = "ab" * 16


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    async with start_world(tmp_path / "server") as ready:
        yield ready


class Store:
    def __init__(self, world: World) -> None:
        self.world = world
        with session_scope(world.server.factory) as session:
            user = user_by_address(session, world.address)
            assert user is not None and user.mailbox is not None
            self.user_id, self.mailbox_id = user.id, user.mailbox.id

    def run(self, function, *args, **kwargs):  # noqa: ANN001, ANN201
        with session_scope(self.world.server.factory) as session:
            return function(session, self.mailbox_id, *args, **kwargs)

    def web(self, function, *args, **kwargs):  # noqa: ANN001, ANN201
        with session_scope(self.world.server.factory) as session:
            return function(session, self.mailbox_id, self.user_id, *args, **kwargs)

    def read(self, function, *args, **kwargs):  # noqa: ANN001, ANN201
        """``function`` on a session of the server's read-only engine: where the web's routes run
        the read step of a save and of a Send (``dbwork.read``)."""
        with self.world.server.read_factory() as session:
            return function(session, self.mailbox_id, self.user_id, *args, **kwargs)

    def next_change_number(self) -> int:
        """The mailbox's counter: the next change number any of its items is given."""
        with session_scope(self.world.server.factory) as session:
            mailbox = session.get(Mailbox, self.mailbox_id)
            assert mailbox is not None
            return mailbox.next_change_number

    def item(self, subject: str, role: SpecialFolder) -> dict:
        with session_scope(self.world.server.factory) as session:
            item = session.scalar(
                select(Item)
                .join(Folder, Folder.id == Item.folder_id)
                .where(
                    Item.mailbox_id == self.mailbox_id,
                    Item.subject == subject,
                    Folder.special_role == role.value,
                )
            )
            assert item is not None, f"no {subject!r} in {role.value}"
            raw = bytes(item.mime_blob or b"")
            message = message_from_bytes(raw)
            return {
                "mid": item.mid,
                "cn": item.change_number,
                "type": item.native_body_type,
                "body": (item.body or "").strip(),
                "preview": item.body_preview,
                "rows": sorted(
                    (int(r.recipient_type), r.email_address.lower()) for r in item.recipients
                ),
                "names": sorted(
                    (int(r.recipient_type), r.display_name)
                    for r in item.recipients
                    if r.recipient_type != 0
                ),
                "props": {
                    k: v
                    for k, v in ((p.prop_key, p.value_text) for p in item.properties)
                    if k in (MSG_REFERENCES, MSG_IN_REPLY_TO, LAST_VERB_KEY)
                },
                "files": sorted(
                    (a.name, a.content_type, bytes(a.content or b"")) for a in item.attachments
                ),
                "headers": {
                    name: str(message[name])
                    for name in ("To", "Cc", "References", "In-Reply-To")
                    if message[name] is not None
                },
                "has_bcc_header": message["Bcc"] is not None,
                "from": str(message["From"]),
                "raw": raw,
            }

    def outbound(self) -> list[tuple[str, list[str], str]]:
        with session_scope(self.world.server.factory) as session:
            return [
                (row.envelope_from, sorted(json.loads(row.envelope_to)), str(row.state))
                for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
            ]


def person(address: str, name: str = "") -> Person:
    return Person(name, address)


def web_data(subject: str, **changes) -> DraftData:  # noqa: ANN003
    base = DraftData(
        compose_id=COMPOSE,
        sender="",
        to=(person("carol@remote.example", "Carol Example"),),
        cc=(person("dan@remote.example"),),
        bcc=(person("eve@remote.example"),),
        subject=subject,
        body=drafts.clean_body(BODY_HTML),
        in_reply_to="<orig@remote.example>",
        references="<root@remote.example> <orig@remote.example>",
    )
    return replace(base, **changes)


async def ews_draft(world: World, subject: str, *, body: str = BODY_HTML) -> str:
    """What the Mac sends to save a message (CreateItem ``SaveOnly`` into Drafts), HTML body."""
    response = await world.mac.ews.call(
        '<m:CreateItem MessageDisposition="SaveOnly">'
        '<m:SavedItemFolderId><t:DistinguishedFolderId Id="drafts"/></m:SavedItemFolderId>'
        "<m:Items><t:Message>"
        f"<t:Subject>{escape(subject)}</t:Subject>"
        f'<t:Body BodyType="HTML">{escape("<html><body>" + body + "</body></html>")}</t:Body>'
        "<t:ToRecipients><t:Mailbox><t:Name>Carol Example</t:Name>"
        "<t:EmailAddress>carol@remote.example</t:EmailAddress></t:Mailbox></t:ToRecipients>"
        "<t:CcRecipients><t:Mailbox><t:EmailAddress>dan@remote.example</t:EmailAddress>"
        "</t:Mailbox></t:CcRecipients>"
        "<t:BccRecipients><t:Mailbox><t:EmailAddress>eve@remote.example</t:EmailAddress>"
        "</t:Mailbox></t:BccRecipients>"
        "<t:InReplyTo>&lt;orig@remote.example&gt;</t:InReplyTo>"
        "<t:References>&lt;root@remote.example&gt; &lt;orig@remote.example&gt;</t:References>"
        "</t:Message></m:Items></m:CreateItem>"
    )
    message = response.find(f".//{{{NS_M}}}CreateItemResponseMessage")
    assert message is not None and message.get("ResponseClass") == "Success"
    item = await world.mac.item("drafts", subject)
    return item.item_id


def same_draft(a: dict, b: dict, *, files: bool = True) -> None:
    for key in ("type", "body", "preview", "rows", "headers", "props", "has_bcc_header"):
        assert a[key] == b[key], f"{key}: web {a[key]!r} != EWS {b[key]!r}"
    if files:
        assert a["files"] == b["files"], "attachments"
    assert a["names"] == b["names"]


async def test_a_new_draft_is_the_draft_ews_create_item_makes(world: World) -> None:
    store = Store(world)
    saved = store.web(drafts.save_draft, web_data("Parity A"), mid=None, change_number=None)
    assert saved.status == "ok"
    await ews_draft(world, "Parity B")
    a, b = (
        store.item("Parity A", SpecialFolder.DRAFTS),
        store.item("Parity B", SpecialFolder.DRAFTS),
    )
    same_draft(a, b)
    assert a["type"] == 2 and not a["has_bcc_header"]
    assert (4, "eve@remote.example") not in a["rows"] and (3, "eve@remote.example") in a["rows"]
    # read back: the phone and the Mac see the same two drafts
    phone = {i.subject: i for i in await world.iphone.sync("Drafts")}
    for subject in ("Parity A", "Parity B"):
        item = phone[subject]
        assert "carol@remote.example" in (item.get("To") or "")
        assert eas_text(item, "Body", "Type") == "2" or item.get("NativeBodyType") == "2"
    mac_a = await world.mac.item("drafts", "Parity A")
    (got,) = await world.mac.ews.get_item(mac_a.item_id)
    assert got.get("ResponseClass") == "Success"
    assert got.findtext(f".//{{{NS_T}}}BccRecipients/{{{NS_T}}}Mailbox/{{{NS_T}}}EmailAddress") == (
        "eve@remote.example"
    )


async def test_an_edit_is_the_edit_ews_update_item_makes(world: World) -> None:
    store = Store(world)
    saved = store.web(drafts.save_draft, web_data("Edit A"), mid=None, change_number=None)
    item_b = await world.mac.item("drafts", await _make(world, "Edit B"))
    changed = web_data("Edit A 2", cc=(), body=drafts.clean_body("<p>Rewritten</p>"))
    store.web(drafts.save_draft, changed, mid=saved.mid, change_number=saved.change_number)
    response = await world.mac.ews.call(
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        "<m:ItemChanges><t:ItemChange>"
        f'<t:ItemId Id="{item_b.item_id}" ChangeKey="{item_b.change_key}"/><t:Updates>'
        '<t:SetItemField><t:FieldURI FieldURI="item:Subject"/><t:Message>'
        "<t:Subject>Edit B 2</t:Subject></t:Message></t:SetItemField>"
        '<t:SetItemField><t:FieldURI FieldURI="item:Body"/><t:Message>'
        '<t:Body BodyType="HTML">&lt;html&gt;&lt;body&gt;&lt;p&gt;Rewritten&lt;/p&gt;'
        "&lt;/body&gt;&lt;/html&gt;</t:Body></t:Message></t:SetItemField>"
        '<t:DeleteItemField><t:FieldURI FieldURI="message:CcRecipients"/></t:DeleteItemField>'
        "</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    assert "NoError" in (response.findtext(f".//{{{NS_M}}}ResponseCode") or "")
    a, b = (
        store.item("Edit A 2", SpecialFolder.DRAFTS),
        store.item("Edit B 2", SpecialFolder.DRAFTS),
    )
    same_draft(a, b)
    assert (2, "dan@remote.example") not in a["rows"] and "Cc" not in a["headers"]
    assert b"Rewritten" in a["raw"] and b"Rewritten" in b["raw"], "the MIME is kept current"
    assert a["preview"] == b["preview"] == "Rewritten"


async def _make(world: World, subject: str) -> str:
    await ews_draft(world, subject)
    return subject


async def test_an_attachment_is_the_attachment_ews_create_attachment_makes(world: World) -> None:
    store = Store(world)
    saved = store.web(drafts.save_draft, web_data("File A"), mid=None, change_number=None)
    item_b = await world.mac.item("drafts", await _make(world, "File B"))
    store.run(
        drafts.add_file,
        saved.mid,
        name="pic.png",
        content_type="image/png",
        content=PNG,
        change_number=None,
        cap=10**7,
    )
    await world.mac.ews.create_attachment(item_b.item_id, "pic.png", "image/png", PNG)
    a, b = store.item("File A", SpecialFolder.DRAFTS), store.item("File B", SpecialFolder.DRAFTS)
    assert a["files"] == b["files"] == [("pic.png", "image/png", PNG)]
    assert b"pic.png" in a["raw"] and b"pic.png" in b["raw"]
    same_draft(a, b)
    # the phone and the Mac list the web's file
    (phone,) = [i for i in await world.iphone.sync("Drafts") if i.subject == "File A"]
    assert eas_text(phone, "Attachments", "Attachment", "DisplayName") == "pic.png"
    mac_a = await world.mac.item("drafts", "File A")
    names = [att.name for att in await world.mac.attachments(mac_a)]
    assert names == ["pic.png"]
    # removed: gone from the rows and the MIME, as EWS DeleteAttachment leaves them
    store.run(drafts.remove_file, saved.mid, 0, None)
    assert store.item("File A", SpecialFolder.DRAFTS)["files"] == []
    assert b"pic.png" not in store.item("File A", SpecialFolder.DRAFTS)["raw"]


async def test_send_is_what_ews_send_item_does_with_the_wire_message_the_one_difference(
    world: World,
) -> None:
    store = Store(world)
    saved = store.web(drafts.save_draft, web_data("Send A"), mid=None, change_number=None)
    item_b = await world.mac.item("drafts", await _make(world, "Send B"))
    store.run(
        drafts.add_file, saved.mid, name="pic.png", content_type="image/png", content=PNG,
        change_number=None, cap=10**7,
    )  # fmt: skip
    await world.mac.ews.create_attachment(item_b.item_id, "pic.png", "image/png", PNG)
    current = store.item("Send A", SpecialFolder.DRAFTS)
    outcome = store.web(
        drafts.send_draft,
        web_data("Send A"),
        mid=saved.mid,
        change_number=current["cn"],
    )
    assert outcome.status == "sent"
    sent = await world.mac.ews.send_item(item_b.item_id, save_to_sent=True)
    assert sent[0].get("ResponseClass") == "Success"
    a, b = store.item("Send A", SpecialFolder.SENT), store.item("Send B", SpecialFolder.SENT)
    # The Sent copy: the same rows (Bcc rows kept), the same file, the same address headers.
    assert a["rows"] == b["rows"] and (3, "eve@remote.example") in a["rows"]
    assert a["names"] == b["names"] and a["files"] == b["files"]
    assert not a["has_bcc_header"] and not b["has_bcc_header"]
    for header in ("To", "Cc", "References", "In-Reply-To"):
        assert a["headers"][header] == b["headers"][header], header
    # The one intended difference: web = plain part then the same HTML (multipart/alternative)
    parsed_a = message_from_bytes(a["raw"], policy=default_policy)
    parsed_b = message_from_bytes(b["raw"], policy=default_policy)
    plain_a = parsed_a.get_body(preferencelist=("plain",))
    html_a = parsed_a.get_body(preferencelist=("html",))
    html_b = parsed_b.get_body(preferencelist=("html",))
    assert plain_a is not None and "Hello world" in plain_a.get_content()
    assert html_a is not None and html_b is not None
    assert html_a.get_content().strip() == html_b.get_content().strip()
    assert parsed_a.get_content_type() == "multipart/mixed"
    # The drafts are consumed; one OutboundMessage each, to the same envelope.
    for subject in ("Send A", "Send B"):
        with pytest.raises(AssertionError):
            store.item(subject, SpecialFolder.DRAFTS)
    out = store.outbound()
    assert len(out) == 2 and out[0][1] == out[1][1] == [
        "carol@remote.example", "dan@remote.example", "eve@remote.example",
    ]  # fmt: skip
    assert out[0][0] == out[1][0] and out[0][2] == out[1][2]
    # read back: the phone's Sent folder lists both, the Mac's too
    phone = {i.subject for i in await world.iphone.sync("Sent Items")}
    assert {"Send A", "Send B"} <= phone
    assert {i.subject for i in await world.mac.items("sentitems")} >= {"Send A", "Send B"}


async def test_a_web_reply_marks_the_original_as_the_phone_shows_a_replied_mail(
    world: World,
) -> None:
    store = Store(world)
    raw = build_message(
        sender="Carol Example <carol@remote.example>", to="user-a@example.org", subject="Question",
        message_id="<orig@remote.example>",
    )  # fmt: skip
    await deliver_message(world, raw)
    (original,) = [i for i in await world.iphone.sync("Inbox") if i.subject == "Question"]
    mid = store.run(
        lambda s, m: s.scalar(
            select(Item.mid).where(Item.mailbox_id == m, Item.subject == "Question")
        )
    )
    outcome = store.web(
        drafts.send_draft,
        web_data("Re: Question", source=f"102:{mid}", bcc=(), cc=()),
        mid=None,
        change_number=None,
    )
    assert outcome.status == "sent"
    assert store.item("Question", SpecialFolder.INBOX)["props"][LAST_VERB_KEY] == "102"
    again = {i.subject: i for i in await world.iphone.resync("Inbox")}
    assert original.subject == "Question"
    assert again["Question"].get("LastVerbExecuted") == "1", "the phone shows the replied arrow"


async def ews_rewrite(world: World, subject: str, html: str) -> None:
    """What the Mac sends to edit its draft ``subject`` (UpdateItem): a new subject (``subject`` and
    " 2"), a new HTML body and no Cc. The item is looked up again, since earlier steps moved its
    change key."""
    item = await world.mac.item("drafts", subject)
    response = await world.mac.ews.call(
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        "<m:ItemChanges><t:ItemChange>"
        f'<t:ItemId Id="{item.item_id}" ChangeKey="{item.change_key}"/><t:Updates>'
        '<t:SetItemField><t:FieldURI FieldURI="item:Subject"/><t:Message>'
        f"<t:Subject>{escape(subject)} 2</t:Subject></t:Message></t:SetItemField>"
        '<t:SetItemField><t:FieldURI FieldURI="item:Body"/><t:Message>'
        f'<t:Body BodyType="HTML">{escape("<html><body>" + html + "</body></html>")}</t:Body>'
        "</t:Message></t:SetItemField>"
        '<t:DeleteItemField><t:FieldURI FieldURI="message:CcRecipients"/></t:DeleteItemField>'
        "</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    assert "NoError" in (response.findtext(f".//{{{NS_M}}}ResponseCode") or "")


async def test_an_edit_made_in_the_routes_three_steps_is_the_edit_ews_update_item_makes(
    world: World,
) -> None:
    """``read_save`` (on the read-only engine), ``plan_save`` (no session) and ``write_save`` (the
    short write), one after the other as the autosave route runs them, on a draft that has a file:
    the result is the draft the same edit over EWS UpdateItem leaves, and the MIME stored is the
    one the compute step composed (a message with a file has a random boundary, so a second compose
    would show)."""
    store = Store(world)
    saved = store.web(drafts.save_draft, web_data("Steps A"), mid=None, change_number=None)
    await _make(world, "Steps B")
    store.run(
        drafts.add_file, saved.mid, name="pic.png", content_type="image/png", content=PNG,
        change_number=None, cap=10**7,
    )  # fmt: skip
    item_b = await world.mac.item("drafts", "Steps B")
    await world.mac.ews.create_attachment(item_b.item_id, "pic.png", "image/png", PNG)
    before = store.item("Steps A", SpecialFolder.DRAFTS)

    changed = web_data("Steps A 2", cc=(), body=drafts.clean_body("<p>Rewritten</p>"))
    facts = store.read(drafts.read_save, changed, mid=saved.mid, change_number=before["cn"])
    assert facts.outcome is None and facts.snapshot is not None, "there is something to write"
    plan = drafts.plan_save(facts, changed)
    assert plan is not None and plan.mime is not None
    outcome = store.web(
        drafts.write_save,
        changed,
        mid=saved.mid,
        change_number=before["cn"],
        forward=facts.forward,
        plan=plan,
    )
    await ews_rewrite(world, "Steps B", "<p>Rewritten</p>")

    assert outcome.status == "ok" and outcome.mid == saved.mid
    a, b = (
        store.item("Steps A 2", SpecialFolder.DRAFTS),
        store.item("Steps B 2", SpecialFolder.DRAFTS),
    )
    same_draft(a, b)
    assert (2, "dan@remote.example") not in a["rows"] and "Cc" not in a["headers"]
    assert a["files"] == b["files"] == [("pic.png", "image/png", PNG)]
    assert b"Rewritten" in a["raw"] and b"Rewritten" in b["raw"], "the MIME is kept current"
    assert a["preview"] == b["preview"] == "Rewritten"
    assert a["raw"] == plan.mime, "the write stored the MIME that was composed before it"
    assert a["cn"] == outcome.change_number > before["cn"]


async def test_a_send_made_in_the_routes_three_steps_is_what_ews_send_item_does(
    world: World,
) -> None:
    """``read_send`` (on the read-only engine), ``prepare_web_send`` (no session) and
    ``commit_web_send`` (the short write), one after the other as the Send route runs them: the
    Sent copy, the local and queued rows and the consumed draft are those of EWS SendItem from the
    same start (the one intended difference, the wire message's plain-text part, aside), and the
    message stored is the one that was prepared."""
    store = Store(world)
    saved = store.web(drafts.save_draft, web_data("Steps Send A"), mid=None, change_number=None)
    item_b = await world.mac.item("drafts", await _make(world, "Steps Send B"))
    store.run(
        drafts.add_file, saved.mid, name="pic.png", content_type="image/png", content=PNG,
        change_number=None, cap=10**7,
    )  # fmt: skip
    await world.mac.ews.create_attachment(item_b.item_id, "pic.png", "image/png", PNG)

    data = web_data("Steps Send A")
    facts = store.read(drafts.read_send, data, saved.mid)
    assert facts.outcome is None and facts.snapshot is not None and facts.identity is not None
    prepared = drafts.prepare_web_send(facts, DEFAULT_LIMITS)
    assert prepared.refusal is None and prepared.submission is not None
    # (the commit takes the message out of the prepared send, which the route and the worker's call
    # hold until the request ends; the bytes are kept here to compare)
    wire = prepared.submission.wire_mime
    outcome = store.web(drafts.commit_web_send, data, prepared)
    assert outcome.status == "sent"
    sent = await world.mac.ews.send_item(item_b.item_id, save_to_sent=True)
    assert sent[0].get("ResponseClass") == "Success"

    a = store.item("Steps Send A", SpecialFolder.SENT)
    b = store.item("Steps Send B", SpecialFolder.SENT)
    # The Sent copy: the same rows (Bcc rows kept), the same file, the same address headers.
    assert a["rows"] == b["rows"] and (3, "eve@remote.example") in a["rows"]
    assert a["names"] == b["names"] and a["files"] == b["files"] == [("pic.png", "image/png", PNG)]
    assert not a["has_bcc_header"] and not b["has_bcc_header"]
    for header in ("To", "Cc", "References", "In-Reply-To"):
        assert a["headers"][header] == b["headers"][header], header
    parsed_a = message_from_bytes(a["raw"], policy=default_policy)
    parsed_b = message_from_bytes(b["raw"], policy=default_policy)
    plain_a = parsed_a.get_body(preferencelist=("plain",))
    html_a = parsed_a.get_body(preferencelist=("html",))
    html_b = parsed_b.get_body(preferencelist=("html",))
    assert plain_a is not None and "Hello world" in plain_a.get_content()
    assert html_a is not None and html_b is not None
    assert html_a.get_content().strip() == html_b.get_content().strip()
    assert parsed_a.get_content_type() == "multipart/mixed"
    # The drafts are consumed; one OutboundMessage each, to the same envelope.
    for subject in ("Steps Send A", "Steps Send B"):
        with pytest.raises(AssertionError):
            store.item(subject, SpecialFolder.DRAFTS)
    out = store.outbound()
    assert len(out) == 2 and out[0][1] == out[1][1] == [
        "carol@remote.example", "dan@remote.example", "eve@remote.example",
    ]  # fmt: skip
    assert out[0][0] == out[1][0] and out[0][2] == out[1][2]
    # The message stored is the message prepared: the Sent copy and the queued row are its bytes
    # (a second preparation would give another boundary).
    assert a["raw"] == wire
    with session_scope(world.server.factory) as session:
        first = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)).first()
        assert first is not None and bytes(first.mime_blob) == wire
    # read back: the phone's Sent folder lists both, the Mac's too
    phone = {i.subject for i in await world.iphone.sync("Sent Items")}
    assert {"Steps Send A", "Steps Send B"} <= phone
    assert {i.subject for i in await world.mac.items("sentitems")} >= {
        "Steps Send A",
        "Steps Send B",
    }


async def test_an_upload_in_the_routes_three_steps_is_what_ews_create_attachment_does(
    world: World,
) -> None:
    """``read_upload`` (on the read-only engine), ``plan_upload`` (no session) and ``add_file``
    given the plan (the short write), one after the other as the upload route runs them, on a draft
    that already has a file: the result is the draft the same file added over EWS CreateAttachment
    leaves (the rows, the files' bytes, the headers), and the MIME stored is the one the compute
    step composed (a message with files has a random boundary, so a second compose would show)."""
    store = Store(world)
    saved = store.web(drafts.save_draft, web_data("Steps File A"), mid=None, change_number=None)
    await _make(world, "Steps File B")
    store.run(
        drafts.add_file, saved.mid, name="pic.png", content_type="image/png", content=PNG,
        change_number=None, cap=10**7,
    )  # fmt: skip
    item_b = await world.mac.item("drafts", "Steps File B")
    await world.mac.ews.create_attachment(item_b.item_id, "pic.png", "image/png", PNG)
    before = store.item("Steps File A", SpecialFolder.DRAFTS)

    document = b"%PDF-1.4 the file of the steps"
    with world.server.read_factory() as session:
        facts = drafts.read_upload(
            session,
            store.mailbox_id,
            saved.mid,
            size=len(document),
            change_number=before["cn"],
            cap=10**7,
        )
    assert facts.outcome is None and facts.snapshot is not None, "there is something to write"
    plan = drafts.plan_upload(facts, "doc.pdf", "application/pdf", document)
    assert plan.mime is not None
    counter = store.next_change_number()
    outcome = store.run(
        drafts.add_file, saved.mid, name="doc.pdf", content_type="application/pdf",
        content=document, change_number=before["cn"], cap=10**7, plan=plan,
    )  # fmt: skip
    after = store.next_change_number()
    await world.mac.ews.create_attachment(item_b.item_id, "doc.pdf", "application/pdf", document)

    assert outcome.status == "ok" and outcome.mid == saved.mid
    a, b = (
        store.item("Steps File A", SpecialFolder.DRAFTS),
        store.item("Steps File B", SpecialFolder.DRAFTS),
    )
    same_draft(a, b)
    files = [("doc.pdf", "application/pdf", document), ("pic.png", "image/png", PNG)]
    assert a["files"] == b["files"] == files
    assert b"doc.pdf" in a["raw"] and b"doc.pdf" in b["raw"], "the MIME is kept current"
    assert a["raw"] == plan.mime, "the write stored the MIME that was composed before it"
    assert after == counter + 2, "two change numbers are given, as ever"
    assert a["cn"] == outcome.change_number == counter + 1 and a["cn"] > before["cn"]


async def test_a_removal_in_the_routes_three_steps_is_what_ews_delete_attachment_does(
    world: World,
) -> None:
    """``read_removal``, ``plan_removal`` and ``remove_file`` given the plan, one after the other as
    the removal route runs them: the draft is what EWS DeleteAttachment leaves of a twin (the file
    gone from the rows and from the MIME), and the MIME stored is the one the compute step
    composed."""
    store = Store(world)
    saved = store.web(drafts.save_draft, web_data("Steps Drop A"), mid=None, change_number=None)
    await _make(world, "Steps Drop B")
    item_b = await world.mac.item("drafts", "Steps Drop B")
    for name, data in (("one.png", PNG), ("two.png", PNG + b"2")):
        store.run(
            drafts.add_file, saved.mid, name=name, content_type="image/png", content=data,
            change_number=None, cap=10**7,
        )  # fmt: skip
        await world.mac.ews.create_attachment(item_b.item_id, name, "image/png", data)
    before = store.item("Steps Drop A", SpecialFolder.DRAFTS)
    assert [f[0] for f in before["files"]] == ["one.png", "two.png"]

    with world.server.read_factory() as session:
        facts = drafts.read_removal(session, store.mailbox_id, saved.mid, 0, before["cn"])
    assert facts.outcome is None and facts.snapshot is not None, "there is something to write"
    plan = drafts.plan_removal(facts, 0)
    assert plan.mime is not None
    counter = store.next_change_number()
    outcome = store.run(drafts.remove_file, saved.mid, 0, before["cn"], plan=plan)
    after = store.next_change_number()
    (message,) = await world.mac.ews.get_item(item_b.item_id)
    first = message.find(
        f".//{{{NS_T}}}Attachments/{{{NS_T}}}FileAttachment/{{{NS_T}}}AttachmentId"
    )
    assert first is not None
    deleted = await world.mac.ews.delete_attachment(first.get("Id") or "")
    assert deleted[0].get("ResponseClass") == "Success"

    assert outcome.status == "ok" and [a.name for a in outcome.attachments] == ["two.png"]
    a, b = (
        store.item("Steps Drop A", SpecialFolder.DRAFTS),
        store.item("Steps Drop B", SpecialFolder.DRAFTS),
    )
    same_draft(a, b)
    assert a["files"] == b["files"] == [("two.png", "image/png", PNG + b"2")]
    assert b"one.png" not in a["raw"] and b"one.png" not in b["raw"], "gone from the MIME too"
    assert b"two.png" in a["raw"] and b"two.png" in b["raw"]
    assert a["raw"] == plan.mime, "the write stored the MIME that was composed before it"
    assert after == counter + 2 and a["cn"] == outcome.change_number == counter + 1
