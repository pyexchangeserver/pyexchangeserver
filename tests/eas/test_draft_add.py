"""What the server tells the phone about a draft it just saved, and what a draft may carry.

[MS-ASEMAIL] 2.2.2.19 / 2.2.2.20: "In protocol versions 16.0 and 16.1: When the client adds a new
draft item, the server response will contain the email2:ConversationId [and ConversationIndex]
element for that draft item" -- the 4.4 example shows both inside ``Responses > Add >
ApplicationData``. Section 3.1.5.4 lists what a draft Add/Change may carry besides the compose
fields: ``Importance`` and ``ReplyTo`` (with a plain or HTML body), and -- for a draft whose Body is
MIME (Type 4) -- the whole message in that body. All three were refused or dropped
when a draft was added. Whether iOS ever sends Importance, ReplyTo or a Type 4
body is not yet known from a capture; the spec is unambiguous about each, so each is implemented.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as default_policy
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.email import IMPORTANCE_KEY
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    RecipientType,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from raw_fields import MICROSOFT_365_ID, raw_fields

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'drafts.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _text(element: Element, tag: str) -> str:
    found = element.find(tag)
    assert found is not None and found.text is not None, f"missing <{tag}>"
    return found.text


def _drafts(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.DRAFTS.value,
            )
        )
        assert fid is not None
        return str(fid)


def _draft(
    *,
    importance: str | None = None,
    reply_to: str | None = None,
    to: str | None = "Bob <bob@corp.example>",
    subject: str = "Plans",
    body: str = "See you Saturday.",
) -> Element:
    app = Element("AirSync", "ApplicationData")
    if to is not None:
        app.add(Element("Email", "To", text=to))
    if reply_to is not None:
        app.add(Element("Email", "ReplyTo", text=reply_to))
    app.add(Element("Email", "Subject", text=subject))
    holder = app.add(Element("AirSyncBase", "Body"))
    holder.add(Element("AirSyncBase", "Type", text="1"))
    holder.add(Element("AirSyncBase", "Data", text=body))
    if importance is not None:
        app.add(Element("Email", "Importance", text=importance))
    return app


def _mime_draft(
    *,
    importance_header: str | None = None,
    frm: str | None = None,
    bcc: str | None = None,
    attachment: bytes | None = None,
) -> Element:
    """A draft whose airsyncbase:Body is Type 4: the whole message, as a phone would save it."""
    message = EmailMessage()
    message["From"] = frm or "Alice Example <alice@example.com>"
    message["To"] = "Bob <bob@corp.example>, carol@corp.example"
    message["Cc"] = "Dave <dave@corp.example>"
    if bcc:
        message["Bcc"] = bcc
    message["Reply-To"] = "Team <team@corp.example>"
    message["Subject"] = "Mime draft"
    if importance_header:
        message["Importance"] = importance_header
    message.set_content("From the MIME body.")
    if attachment is not None:
        message.add_attachment(
            attachment, maintype="application", subtype="pdf", filename="plan.pdf"
        )
    app = Element("AirSync", "ApplicationData")
    holder = app.add(Element("AirSyncBase", "Body"))
    holder.add(Element("AirSyncBase", "Type", text="4"))
    holder.add(Element("AirSyncBase", "Data", data=message.as_bytes()))
    return app


async def _add(client: EasClient, fid: str, app: Element) -> tuple[Element, str]:
    """Add a draft; returns (the Responses>Add element, the next SyncKey)."""
    key = _text(await client.sync(fid, "0"), "SyncKey")
    result = await client.sync_add(fid, key, "cli-1", app)
    responses = result.find("Responses")
    assert responses is not None
    add = responses.find("Add")
    assert add is not None
    return add, _text(result, "SyncKey")


async def _change(client: EasClient, fid: str, key: str, server_id: str, app: Element) -> Element:
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(app)
    return await client.sync(fid, key, commands=commands, body_type=1)


def _stored(factory: sessionmaker[Session], server_id: str):
    """(item, mime message, {role: [addresses]}, {prop: value}) of a draft."""
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        assert item.mime_blob is not None
        people: dict[str, list[str]] = {}
        for row in item.recipients:
            people.setdefault(RecipientType(row.recipient_type).name, []).append(row.email_address)
        props = {p.prop_key: p.value_text for p in item.properties}
        message = message_from_bytes(item.mime_blob, policy=default_policy)
        session.expunge(item)
        return item, message, people, props


# --------------------------------------------------------------------------- #
# The Add response
# --------------------------------------------------------------------------- #


async def test_a_new_draft_is_answered_with_its_conversation_identity(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)

    add, key = await _add(client, fid, _draft())

    assert [c.tag for c in add.children] == ["ClientId", "ServerId", "Status", "ApplicationData"]
    data = add.find("ApplicationData")
    assert data is not None
    assert [c.tag for c in data.children] == ["ConversationId", "ConversationIndex"]
    cid, index = data.children
    assert cid.data is not None and len(cid.data) == 16  # [MS-ASEMAIL] 2.2.2.19: a GUID
    assert index.data is not None and len(index.data) >= 22  # 2.2.2.20: the 22-byte header

    # ... and they are the very values every later Sync of the draft serves.
    fresh = _text(await client.sync(fid, "0"), "SyncKey")
    read = await client.sync(fid, fresh, body_type=1)
    commands = read.find("Commands")
    assert commands is not None
    served = commands.find("Add")
    assert served is not None
    served_data = served.find("ApplicationData")
    assert served_data is not None
    for tag, wire in (("ConversationId", cid), ("ConversationIndex", index)):
        found = served_data.find(tag)
        assert found is not None and found.data == wire.data
    assert key  # the Sync key moved on


async def test_the_conversation_identity_precedes_the_attachment_references(eas: Fixture) -> None:
    """The [MS-ASEMAIL] 4.4 order: ConversationId, ConversationIndex, then Attachments."""
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)
    app = _draft()
    attachments = app.add(Element("AirSyncBase", "Attachments"))
    add_el = attachments.add(Element("AirSyncBase", "Add"))
    for tag, value in (("ClientId", "att-1"), ("Method", "1"), ("ContentType", "text/plain")):
        add_el.add(Element("AirSyncBase", tag, text=value))
    add_el.add(Element("AirSyncBase", "Content", data=b"hello"))
    add_el.add(Element("AirSyncBase", "DisplayName", text="a.txt"))

    add, _key = await _add(client, fid, app)

    data = add.find("ApplicationData")
    assert data is not None
    assert [c.tag for c in data.children] == ["ConversationId", "ConversationIndex", "Attachments"]


async def test_a_replayed_draft_add_is_answered_with_the_same_identity(eas: Fixture) -> None:
    """A retransmitted Add (the same ClientId) gets the original answer, identity included."""
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)
    key = _text(await client.sync(fid, "0"), "SyncKey")
    first = await client.sync_add(fid, key, "cli-1", _draft())
    again = await client.sync_add(fid, key, "cli-1", _draft())

    def answer(collection: Element) -> Element:
        responses = collection.find("Responses")
        assert responses is not None
        found = responses.find("Add")
        assert found is not None
        return found

    one, two = answer(first), answer(again)
    assert _text(one, "ServerId") == _text(two, "ServerId")
    first_data, second_data = one.find("ApplicationData"), two.find("ApplicationData")
    assert first_data is not None and second_data is not None
    assert [c.data for c in first_data.children] == [c.data for c in second_data.children]


# --------------------------------------------------------------------------- #
# Importance and ReplyTo
# --------------------------------------------------------------------------- #


async def test_a_draft_keeps_its_importance_and_reply_to(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)

    add, _key = await _add(
        client, fid, _draft(importance="2", reply_to="Team <team@corp.example>; ops@corp.example")
    )

    server_id = _text(add, "ServerId")
    _item, message, people, props = _stored(factory, server_id)
    assert props[IMPORTANCE_KEY] == "2"  # PidTagImportance: high
    assert message["Importance"] == "high" and message["X-Priority"].startswith("1")
    assert people["REPLY_TO"] == ["team@corp.example", "ops@corp.example"]
    assert "team@corp.example" in message["Reply-To"]

    fresh = _text(await client.sync(fid, "0"), "SyncKey")
    read = await client.sync(fid, fresh, body_type=1)
    commands = read.find("Commands")
    assert commands is not None
    data = commands.find("Add")
    assert data is not None
    app = data.find("ApplicationData")
    assert app is not None
    assert _text(app, "Importance") == "2"
    assert "team@corp.example" in _text(app, "ReplyTo")


async def test_low_importance_and_the_default(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)
    add, _ = await _add(client, fid, _draft(importance="0"))
    _item, message, _people, props = _stored(factory, _text(add, "ServerId"))
    assert props[IMPORTANCE_KEY] == "0"
    assert message["Importance"] == "low" and message["X-Priority"].startswith("5")

    plain = EasClient(http, username=ALICE, password="pw", device_id="Second")
    other, _ = await _add(plain, fid, _draft(importance="1", subject="Normal"))
    _item, message, _people, props = _stored(factory, _text(other, "ServerId"))
    assert IMPORTANCE_KEY not in props  # normal stores nothing
    assert message["Importance"] is None and message["X-Priority"] is None


async def test_an_importance_that_is_not_0_1_or_2_is_status_6(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)
    add, _ = await _add(client, fid, _draft(importance="7"))
    assert _text(add, "Status") == "6"
    with session_scope(factory) as session:
        assert session.scalar(select(Item)) is None


async def test_a_draft_change_updates_importance_and_a_phone_that_never_sends_it_keeps_it(
    eas: Fixture,
) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)
    add, key = await _add(client, fid, _draft(importance="2", reply_to="team@corp.example"))
    server_id = _text(add, "ServerId")

    # A snapshot that does not mention either (a phone that never sends them) wipes neither.
    await _change(client, fid, key, server_id, _draft(subject="Plans v2"))
    _item, message, people, props = _stored(factory, server_id)
    assert props[IMPORTANCE_KEY] == "2"
    assert people["REPLY_TO"] == ["team@corp.example"]
    assert message["Subject"] == "Plans v2"
    assert message["Importance"] == "high"  # the recompose kept it

    # A snapshot that names them replaces them.
    key = _text(await client.sync(fid, "0"), "SyncKey")
    await _change(
        client,
        fid,
        key,
        server_id,
        _draft(importance="1", reply_to="other@corp.example", subject="Plans v3"),
    )
    _item, message, people, props = _stored(factory, server_id)
    assert IMPORTANCE_KEY not in props
    assert people["REPLY_TO"] == ["other@corp.example"]
    assert message["Importance"] is None


async def test_a_change_that_only_sets_the_importance_applies(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)
    add, key = await _add(client, fid, _draft())
    server_id = _text(add, "ServerId")

    only = Element("AirSync", "ApplicationData")
    only.add(Element("Email", "Importance", text="2"))
    await _change(client, fid, key, server_id, only)

    _item, message, people, props = _stored(factory, server_id)
    assert props[IMPORTANCE_KEY] == "2"
    assert message["Subject"] == "Plans"  # nothing else touched
    assert people["TO"] == ["bob@corp.example"]


# --------------------------------------------------------------------------- #
# Type 4 (MIME) drafts
# --------------------------------------------------------------------------- #


async def test_a_mime_draft_is_stored_as_the_message_it_is(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)

    add, _key = await _add(client, fid, _mime_draft(bcc="Eve <eve@corp.example>"))

    assert _text(add, "Status") == "1"
    server_id = _text(add, "ServerId")
    item, message, people, _props = _stored(factory, server_id)
    assert item.subject == "Mime draft"
    assert item.is_read is True and item.message_class == "IPM.Note"
    assert people["TO"] == ["bob@corp.example", "carol@corp.example"]
    assert people["CC"] == ["dave@corp.example"]
    assert people["BCC"] == ["eve@corp.example"]
    assert people["REPLY_TO"] == ["team@corp.example"]
    assert message["Bcc"] is None  # a stored draft carries its Bcc as rows only
    assert "From the MIME body." in message.get_content()


async def test_a_mime_draft_of_an_answer_keeps_the_ids_it_names(eas: Fixture) -> None:
    """The draft is written again as it is stored, and a Mac or webmail may go on with it: the ids
    stand in its bytes as the phone wrote them, however long they are."""
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    mime = (
        "From: alice@example.com\r\nTo: carol@corp.example\r\nSubject: Re: Offer\r\n"
        f"References: <first@corp.example>\r\n {MICROSOFT_365_ID}\r\n"
        f"In-Reply-To: {MICROSOFT_365_ID}\r\n\r\nyes\r\n"
    ).encode()
    app = Element("AirSync", "ApplicationData")
    holder = app.add(Element("AirSyncBase", "Body"))
    holder.add(Element("AirSyncBase", "Type", text="4"))
    holder.add(Element("AirSyncBase", "Data", data=mime))
    app.add(Element("Email", "Importance", text="2"))
    add, _key = await _add(client, _drafts(factory), app)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(_text(add, "ServerId"))))
        assert item is not None and item.mime_blob is not None
        assert raw_fields(item.mime_blob, "In-Reply-To") == [MICROSOFT_365_ID]
        assert raw_fields(item.mime_blob, "References") == [
            f"<first@corp.example> {MICROSOFT_365_ID}"
        ]


async def test_a_mime_draft_cannot_be_written_from_somebody_elses_address(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)
    add, _key = await _add(client, fid, _mime_draft(frm="Boss <boss@corp.example>"))
    _item, message, _people, _props = _stored(factory, _text(add, "ServerId"))
    assert "alice@example.com" in message["From"]
    assert "boss@corp.example" not in message["From"]


async def test_a_mime_draft_takes_its_importance_from_the_element_or_the_message(
    eas: Fixture,
) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)
    from_header, _ = await _add(client, fid, _mime_draft(importance_header="high"))
    _i, _m, _p, props = _stored(factory, _text(from_header, "ServerId"))
    assert props[IMPORTANCE_KEY] == "2"

    other = EasClient(http, username=ALICE, password="pw", device_id="Second")
    app = _mime_draft(importance_header="high")
    app.add(Element("Email", "Importance", text="0"))  # the element wins
    from_element, _ = await _add(other, fid, app)
    _i, _m, _p, props = _stored(factory, _text(from_element, "ServerId"))
    assert props[IMPORTANCE_KEY] == "0"


async def test_a_mime_draft_with_an_attachment_has_the_row(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)
    add, _key = await _add(client, fid, _mime_draft(attachment=b"%PDF-1.4 plan"))
    server_id = _text(add, "ServerId")
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        assert [(a.name, a.content_type, a.content) for a in item.attachments] == [
            ("plan.pdf", "application/pdf", b"%PDF-1.4 plan")
        ]


async def test_a_body_of_type_4_that_is_no_message_is_status_6(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)
    app = Element("AirSync", "ApplicationData")
    holder = app.add(Element("AirSyncBase", "Body"))
    holder.add(Element("AirSyncBase", "Type", text="4"))
    holder.add(Element("AirSyncBase", "Data", text="Let's meet Saturday."))
    add, _ = await _add(client, fid, app)
    assert _text(add, "Status") == "6"
    with session_scope(factory) as session:
        assert session.scalar(select(Item)) is None


async def test_a_body_of_type_3_is_still_refused(eas: Fixture) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)
    app = _draft()
    body = app.find("Body")
    assert body is not None
    type_el = body.find("Type")
    assert type_el is not None
    type_el.text = "3"
    add, _ = await _add(client, fid, app)
    assert _text(add, "Status") == "6"


async def test_a_mime_change_replaces_the_drafts_content_and_keeps_its_identity(
    eas: Fixture,
) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)
    add, key = await _add(client, fid, _draft(importance="2"))
    server_id = _text(add, "ServerId")
    before, _m, _p, _props = _stored(factory, server_id)

    await _change(client, fid, key, server_id, _mime_draft(attachment=b"%PDF new"))

    after, message, people, props = _stored(factory, server_id)
    assert after.mid == before.mid and after.conversation_id == before.conversation_id
    assert after.subject == "Mime draft"
    assert people["TO"] == ["bob@corp.example", "carol@corp.example"]
    assert people["REPLY_TO"] == ["team@corp.example"]
    assert after.change_number > before.change_number
    assert IMPORTANCE_KEY not in props  # the replacement said nothing of it: back to normal
    body = message.get_body(preferencelist=("plain",))
    assert body is not None and "From the MIME body." in body.get_content()
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        assert [a.name for a in item.attachments] == ["plan.pdf"]


async def test_a_mime_change_that_is_no_message_is_status_6_and_changes_nothing(
    eas: Fixture,
) -> None:
    factory, http = eas
    client = EasClient(http, username=ALICE, password="pw")
    fid = _drafts(factory)
    add, key = await _add(client, fid, _draft())
    server_id = _text(add, "ServerId")

    app = Element("AirSync", "ApplicationData")
    holder = app.add(Element("AirSyncBase", "Body"))
    holder.add(Element("AirSyncBase", "Type", text="4"))
    holder.add(Element("AirSyncBase", "Data", text="no headers here"))
    result = await _change(client, fid, key, server_id, app)

    responses = result.find("Responses")
    assert responses is not None
    change = responses.find("Change")
    assert change is not None and _text(change, "Status") == "6"
    item, message, _people, _props = _stored(factory, server_id)
    assert item.subject == "Plans" and message["Subject"] == "Plans"
