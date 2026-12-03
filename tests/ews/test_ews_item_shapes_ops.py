"""The response shape on every item-returning operation (m4c-01 .. m4c-03).

GetItem, FindItem and SyncFolderItems answer an ItemShape the same way: ``IdOnly`` is the ItemId
and exactly the requested properties; ``Default`` / ``AllProperties`` add the requested properties
to the server's Default set; a property of another item type, or one the item does not have, is
left out silently. Apple Mail's own GetItem shapes (the ``mail844-getitem-*`` fixtures) are
replayed too: they used to be widened to the whole Default item, and now get what they ask for.
"""

from __future__ import annotations

import base64
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from defusedxml import ElementTree as SafeET
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.itemshape import ItemShape
from pyexchangeserver.ews.serializers import serialize_item
from pyexchangeserver.ews.soap import NS_M, NS_SOAP, NS_T
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from xsd_sequences import in_schema_order

Fixture = tuple[sessionmaker[Session], TestClient]

FIXTURES = Path(__file__).parents[1] / "fixtures"
ALICE = "alice@example.com"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _names(node: Element) -> list[str]:
    return [child.tag.rsplit("}", 1)[-1] for child in node]


def _ews(client: TestClient) -> EwsClient:
    return EwsClient(client, username=ALICE, password="pw")


def _uris(*names: str) -> str:
    return "".join(f'<t:FieldURI FieldURI="{name}"/>' for name in names)


async def _get(client: TestClient, item_id: str, base: str, *uris: str, extra: str = "") -> Element:
    response = await _ews(client).call(
        f"<m:GetItem><m:ItemShape><t:BaseShape>{base}</t:BaseShape>"
        f"<t:AdditionalProperties>{_uris(*uris)}{extra}</t:AdditionalProperties></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    items = message.find(_m("Items"))
    assert items is not None
    return next(iter(items))


def _created_id(created: Element) -> str:
    node = created.find(f".//{_t('ItemId')}")
    assert node is not None
    return node.get("Id") or ""


def _message(subject: str = "Hello", body: str = "Hi there") -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Cc"] = "Carol <carol@example.net>"
    msg["Reply-To"] = "Lists <list@example.net>"
    msg["Subject"] = subject
    msg["Message-ID"] = "<one@example.net>"
    msg["Date"] = "Tue, 13 Oct 2026 10:00:00 +0000"
    msg["X-Custom"] = "one two"
    msg.set_content(body)
    return msg.as_bytes().replace(b"X-Custom: one two", b"X-Custom: one\n two")


def _deliver(factory: sessionmaker[Session], raw: bytes) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        return encode_item_id(mailbox.id, item.mid)


# --------------------------------------------------------------------------- #
# IdOnly / Default / AllProperties
# --------------------------------------------------------------------------- #


async def test_idonly_with_one_fielduri_is_the_itemid_and_that_field(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message())

    item = await _get(client, item_id, "IdOnly", "item:Subject")
    assert item.tag == _t("Message")
    assert _names(item) == ["ItemId", "Subject"]
    assert item.findtext(_t("Subject")) == "Hello"


async def test_idonly_children_follow_the_schema_not_the_request(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message())

    item = await _get(
        client, item_id, "IdOnly", "message:IsRead", "item:Size", "message:From", "item:Subject"
    )
    assert _names(item) == ["ItemId", "Subject", "Size", "From", "IsRead"]
    assert _names(item) == ["ItemId", *in_schema_order("MessageType", _names(item)[1:])]


async def test_a_bare_idonly_is_just_the_itemid(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message())
    item = await _get(client, item_id, "IdOnly")
    assert _names(item) == ["ItemId"]


@pytest.mark.parametrize("base", ["Default", "AllProperties"])
async def test_default_and_allproperties_add_the_requested_extras(ews: Fixture, base: str) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message())

    plain = await _get(client, item_id, base)
    extra = await _get(client, item_id, base, "item:InternetMessageHeaders", "item:EffectiveRights")

    # (ParentFolderId, DateTimeCreated and LastModifiedTime are among the Default set now;
    # what a request still adds is what Default leaves out.)
    assert {"ParentFolderId", "LastModifiedTime", "DateTimeCreated"} <= set(_names(plain))
    assert {"InternetMessageHeaders", "EffectiveRights"}.isdisjoint(_names(plain))
    assert set(_names(extra)) == set(_names(plain)) | {"InternetMessageHeaders", "EffectiveRights"}
    assert _names(extra) == ["ItemId", *in_schema_order("MessageType", _names(extra)[1:])]
    assert extra.findtext(_t("Subject")) == "Hello"  # the Default content is untouched


async def test_a_property_of_another_type_or_unknown_is_left_out_silently(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message())

    item = await _get(
        client,
        item_id,
        "IdOnly",
        "item:Subject",
        "calendar:Start",  # a calendar property, on a message
        "task:Status",
        "contacts:GivenName",
        "item:NoSuchThing",  # not a property at all
    )
    assert _names(item) == ["ItemId", "Subject"]


async def test_extended_properties_ride_along_with_the_fielduris(ews: Fixture) -> None:
    factory, client = ews
    (created,) = await _ews(client).create_pim_item(
        "Task",
        "<t:Subject>Water</t:Subject><t:ExtendedProperty>"
        '<t:ExtendedFieldURI DistinguishedPropertySetId="PublicStrings" PropertyName="Colour" '
        'PropertyType="String"/><t:Value>red</t:Value></t:ExtendedProperty>',
    )
    item_id = _created_id(created)
    uri = (
        '<t:ExtendedFieldURI DistinguishedPropertySetId="PublicStrings" PropertyName="Colour" '
        'PropertyType="String"/>'
    )
    item = await _get(client, item_id, "IdOnly", "task:Status", "item:Subject", extra=uri)
    assert _names(item) == ["ItemId", "Subject", "ExtendedProperty", "Status"]


async def test_every_item_has_a_sensitivity_an_importance_a_body_and_no_reminder(
    ews: Fixture,
) -> None:
    """Properties every Exchange item has: served when asked, and in the Default set, even if
    nothing was stored."""
    factory, client = ews
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        contacts = folder_by_role(session, mailbox.id, SpecialFolder.CONTACTS)
        assert contacts is not None
        bare = create_item(session, folder=contacts, message_class="IPM.Contact", subject="")
        bare_id = encode_item_id(bare.mailbox_id, bare.mid)

    asked = ("item:Sensitivity", "item:Importance", "item:Body", "item:ReminderIsSet")
    contact = await _get(client, bare_id, "IdOnly", *asked)

    assert _names(contact) == ["ItemId", "Sensitivity", "Body", "Importance", "ReminderIsSet"]
    assert contact.findtext(_t("Sensitivity")) == "Normal"
    assert contact.findtext(_t("Importance")) == "Normal"
    assert contact.findtext(_t("ReminderIsSet")) == "false"
    body = contact.find(_t("Body"))
    assert body is not None and body.get("BodyType") == "Text" and not body.text

    default = await _get(client, bare_id, "Default")  # ... and so does Default
    assert {"Sensitivity", "Importance", "ReminderIsSet"} <= set(_names(default))
    assert default.findtext(_t("Sensitivity")) == "Normal"
    assert default.findtext(_t("Importance")) == "Normal"
    assert default.findtext(_t("ReminderIsSet")) == "false"


# --------------------------------------------------------------------------- #
# FindItem and SyncFolderItems
# --------------------------------------------------------------------------- #


async def test_finditem_honors_the_requested_properties(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, _message("First"))
    _deliver(factory, _message("Second"))

    response = await _ews(client).call(
        '<m:FindItem Traversal="Shallow"><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>'
        f"<t:AdditionalProperties>{_uris('item:Subject', 'item:ParentFolderId', 'message:IsRead')}"
        "</t:AdditionalProperties></m:ItemShape>"
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="inbox"/></m:ParentFolderIds></m:FindItem>'
    )
    items = response.findall(f".//{_t('Items')}/{_t('Message')}")
    assert len(items) == 2
    for item in items:
        assert _names(item) == ["ItemId", "ParentFolderId", "Subject", "IsRead"]
    assert sorted(i.findtext(_t("Subject")) or "" for i in items) == ["First", "Second"]


async def test_finditem_default_plus_extras(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, _message())
    response = await _ews(client).call(
        '<m:FindItem Traversal="Shallow"><m:ItemShape><t:BaseShape>Default</t:BaseShape>'
        f"<t:AdditionalProperties>{_uris('item:DateTimeCreated')}</t:AdditionalProperties>"
        "</m:ItemShape>"
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="inbox"/></m:ParentFolderIds></m:FindItem>'
    )
    (item,) = response.findall(f".//{_t('Items')}/{_t('Message')}")
    assert {"DateTimeCreated", "Subject", "Body", "ConversationId"} <= set(_names(item))


async def test_a_finditem_sort_key_is_not_a_requested_property(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, _message())
    response = await _ews(client).call(
        '<m:FindItem Traversal="Shallow"><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>'
        "</m:ItemShape><m:SortOrder><t:FieldOrder Order='Descending'>"
        '<t:FieldURI FieldURI="item:DateTimeReceived"/></t:FieldOrder></m:SortOrder>'
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="inbox"/></m:ParentFolderIds></m:FindItem>'
    )
    (item,) = response.findall(f".//{_t('Items')}/{_t('Message')}")
    assert _names(item) == ["ItemId"]


async def test_syncfolderitems_honors_the_requested_properties(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message("First"))
    shape = (
        "<m:ItemShape><t:BaseShape>IdOnly</t:BaseShape><t:AdditionalProperties>"
        f"{_uris('item:Subject', 'item:LastModifiedTime', 'item:ParentFolderId')}"
        "</t:AdditionalProperties></m:ItemShape>"
    )

    def request(state: str) -> str:
        return (
            f'<m:SyncFolderItems>{shape}<m:SyncFolderId><t:DistinguishedFolderId Id="inbox"/>'
            f"</m:SyncFolderId>{state}<m:MaxChangesReturned>50</m:MaxChangesReturned>"
            "</m:SyncFolderItems>"
        )

    first = await _ews(client).call(request(""))
    (created,) = first.findall(f".//{_t('Create')}/{_t('Message')}")
    assert _names(created) == ["ItemId", "ParentFolderId", "Subject", "LastModifiedTime"]
    state = first.findtext(f".//{_m('SyncState')}") or ""

    # (a content change: a read-flag-only change is a t:ReadFlagChange, see test_read_flag_change)
    (message,) = await _ews(client).update_item(item_id, {"item:Subject": "Second"})
    assert message.findtext(_m("ResponseCode")) == "NoError"
    second = await _ews(client).call(request(f"<m:SyncState>{state}</m:SyncState>"))
    (updated,) = second.findall(f".//{_t('Update')}/{_t('Message')}")
    assert _names(updated) == ["ItemId", "ParentFolderId", "Subject", "LastModifiedTime"]


async def test_syncfolderitems_idonly_without_properties_is_unchanged(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, _message())
    response = await _ews(client).call(
        "<m:SyncFolderItems><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>"
        '<m:SyncFolderId><t:DistinguishedFolderId Id="inbox"/></m:SyncFolderId>'
        "<m:MaxChangesReturned>50</m:MaxChangesReturned></m:SyncFolderItems>"
    )
    (created,) = response.findall(f".//{_t('Create')}/{_t('Message')}")
    assert _names(created) == ["ItemId"]


async def test_the_verbatim_exchangesync_syncfolderitems_is_still_ids_only(
    ews: Fixture,
) -> None:
    """ExchangeSync syncs ids only and fetches the items with GetItem (no AdditionalProperties)."""
    factory, client = ews
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        create_item(session, folder=calendar, message_class="IPM.Appointment", subject="Event")
    text = (FIXTURES / "exchangesync844-syncfolderitems.req.xml").read_text(encoding="utf-8")
    text = re.sub(
        r"<m:SyncFolderId>.*?</m:SyncFolderId>",
        '<m:SyncFolderId><t:DistinguishedFolderId Id="calendar"/></m:SyncFolderId>',
        text,
    )
    text = re.sub(r"<m:SyncState>.*?</m:SyncState>", "", text)  # prime from zero

    operation = await _post(client, text)

    (created,) = operation.findall(f".//{_t('Create')}/{_t('CalendarItem')}")
    assert _names(created) == ["ItemId"]


# --------------------------------------------------------------------------- #
# Apple Mail's own shapes
# --------------------------------------------------------------------------- #


def _fixture_with(name: str, item_id: str) -> str:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    text, count = re.subn(
        r"<m:ItemIds>.*?</m:ItemIds>",
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds>',
        text,
    )
    assert count == 1
    return text


async def _post(client: TestClient, envelope: str) -> Element:
    token = base64.b64encode(f"{ALICE}:pw".encode()).decode("ascii")
    response = await client.post(
        EWS_PATH,
        data=envelope.encode("utf-8"),
        headers={"Authorization": f"Basic {token}", "Content-Type": 'text/xml; charset="utf-8"'},
    )
    assert response.status == 200
    body = SafeET.fromstring(await response.read()).find(f"{{{NS_SOAP}}}Body")
    assert body is not None
    return next(iter(body))


async def _replay_one(client: TestClient, name: str, item_id: str) -> Element:
    operation = await _post(client, _fixture_with(name, item_id))
    (message,) = operation.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    items = message.find(_m("Items"))
    assert items is not None
    return next(iter(items))


async def test_mail_844_message_shape_gets_what_it_asks_for(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message())

    item = await _replay_one(client, "mail844-getitem-message.req.xml", item_id)

    assert item.tag == _t("Message")
    assert _names(item) == [
        "ItemId",
        "ItemClass",
        "Subject",
        "DateTimeReceived",
        "Size",
        "Importance",
        "IsDraft",
        "InternetMessageHeaders",
        "DateTimeSent",
        "HasAttachments",
        "ToRecipients",
        "CcRecipients",
        "From",
        "InternetMessageId",
        "IsRead",
        "ReplyTo",
    ]
    assert _names(item) == ["ItemId", *in_schema_order("MessageType", _names(item)[1:])]
    assert item.findtext(_t("Importance")) == "Normal"
    assert item.findtext(_t("IsDraft")) == "false"
    assert item.findtext(_t("ItemClass")) == "IPM.Note"
    headers = {
        h.get("HeaderName"): h.text for h in item.findall(f"{_t('InternetMessageHeaders')}/*")
    }
    assert headers["Subject"] == "Hello"
    assert headers["Message-ID"] == "<one@example.net>"
    assert headers["X-Custom"] == "one two"  # folded lines are unfolded


async def test_a_message_in_drafts_is_a_draft(ews: Fixture) -> None:
    factory, client = ews
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        drafts = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
        assert drafts is not None
        item = create_item(session, folder=drafts, message_class="IPM.Note", subject="Half done")
        item_id = encode_item_id(item.mailbox_id, item.mid)
    item_element = await _get(client, item_id, "IdOnly", "item:IsDraft")
    assert item_element.findtext(_t("IsDraft")) == "true"


async def test_mail_844_mime_shape_is_mime_and_class_only(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message())

    item = await _replay_one(client, "mail844-getitem-mime.req.xml", item_id)

    assert _names(item) == ["MimeContent", "ItemId", "ItemClass"]
    assert base64.b64decode(item.findtext(_t("MimeContent")) or "").startswith(b"From:")


def _invite() -> bytes:
    organizer = Party(email="carol@remote.example", name="Carol")
    alice = Party(email=ALICE, name="Alice")
    vcalendar = build_vcalendar(
        uid="ext-uid-1",
        dtstamp="20260709T120000Z",
        dtstart="20261020T160000Z",
        dtend="20261020T170000Z",
        summary="Design review",
        organizer=organizer,
        attendees=[alice],
        location="Zoom",
    )
    return build_meeting_email(
        organizer=organizer, attendees=[alice], subject="Design review", vcalendar=vcalendar
    )


async def test_mail_844_meeting_request_shape(ews: Fixture) -> None:
    factory, client = ews
    request_id = _deliver(factory, _invite())

    item = await _replay_one(client, "mail844-getitem-meeting-request.req.xml", request_id)

    assert item.tag == _t("MeetingRequest")
    assert _names(item) == [
        "ItemId",
        "IsResponseRequested",
        "AssociatedCalendarItemId",
        "IsOutOfDate",
        "HasBeenProcessed",
        "ResponseType",
        "UID",
        "Start",
        "End",
        "IsAllDayEvent",
        "Location",
    ]
    assert _names(item) == [
        "ItemId",
        *in_schema_order("MeetingRequestMessageType", _names(item)[1:]),
    ]
    assert item.findtext(_t("IsOutOfDate")) == "false"
    assert item.findtext(_t("HasBeenProcessed")) == "false"  # not answered yet
    assert item.findtext(_t("ResponseType")) == "NoResponseReceived"
    assert item.findtext(_t("IsAllDayEvent")) == "false"
    assert item.findtext(_t("UID")) == "ext-uid-1"
    assert item.findtext(_t("Location")) == "Zoom"
    assert item.findtext(_t("Start")) == "2026-10-20T16:00:00Z"

    # Accepting it answers the invitation: the request is processed and says how.
    (answer,) = await _ews(client).accept_item(request_id)
    assert answer.findtext(_m("ResponseCode")) == "NoError"
    after = await _replay_one(client, "mail844-getitem-meeting-request.req.xml", request_id)
    assert after.findtext(_t("HasBeenProcessed")) == "true"
    assert after.findtext(_t("ResponseType")) == "Accept"


async def test_mail_844_asks_a_calendar_copy_for_its_response(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, _invite())
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        copy = session.scalar(select(Item).where(Item.folder_id == calendar.id))
        assert copy is not None
        copy_id = encode_item_id(copy.mailbox_id, copy.mid)

    item = await _replay_one(client, "mail844-getitem-calendar-uid.req.xml", copy_id)

    assert item.tag == _t("CalendarItem")
    assert _names(item) == [
        "ItemId",
        "UID",
        "Start",
        "End",
        "IsAllDayEvent",
        "Location",
        "MyResponseType",
    ]
    assert item.findtext(_t("MyResponseType")) == "NoResponseReceived"


# --------------------------------------------------------------------------- #
# Contacts: dictionaries and IndexedFieldURI
# --------------------------------------------------------------------------- #


async def _contact(client: TestClient) -> str:
    (created,) = await _ews(client).create_pim_item(
        "Contact",
        "<t:GivenName>Ada</t:GivenName><t:Surname>Lovelace</t:Surname>"
        '<t:EmailAddresses><t:Entry Key="EmailAddress1">ada@example.org</t:Entry>'
        '<t:Entry Key="EmailAddress2">ada@home.example</t:Entry></t:EmailAddresses>'
        '<t:PhoneNumbers><t:Entry Key="MobilePhone">+44 1</t:Entry>'
        '<t:Entry Key="HomePhone">+44 2</t:Entry></t:PhoneNumbers>'
        '<t:PhysicalAddresses><t:Entry Key="Home"><t:Street>1 Lane</t:Street>'
        "<t:City>London</t:City></t:Entry>"
        '<t:Entry Key="Business"><t:Street>2 Road</t:Street></t:Entry></t:PhysicalAddresses>',
    )
    return _created_id(created)


async def test_an_indexed_fielduri_returns_only_the_entry_asked_for(ews: Fixture) -> None:
    factory, client = ews
    contact_id = await _contact(client)

    contact = await _get(
        client,
        contact_id,
        "IdOnly",
        extra=(
            '<t:IndexedFieldURI FieldURI="contacts:EmailAddress" FieldIndex="EmailAddress2"/>'
            '<t:IndexedFieldURI FieldURI="contacts:PhoneNumber" FieldIndex="MobilePhone"/>'
            '<t:IndexedFieldURI FieldURI="contacts:PhysicalAddress:Street" FieldIndex="Home"/>'
        ),
    )

    assert contact.tag == _t("Contact")
    assert _names(contact) == ["ItemId", "EmailAddresses", "PhysicalAddresses", "PhoneNumbers"]
    emails = contact.findall(f"{_t('EmailAddresses')}/{_t('Entry')}")
    assert [(e.get("Key"), e.text) for e in emails] == [("EmailAddress2", "ada@home.example")]
    phones = contact.findall(f"{_t('PhoneNumbers')}/{_t('Entry')}")
    assert [(p.get("Key"), p.text) for p in phones] == [("MobilePhone", "+44 1")]
    (home,) = contact.findall(f"{_t('PhysicalAddresses')}/{_t('Entry')}")
    assert home.get("Key") == "Home" and _names(home) == ["Street"]  # not the City, not Business


async def test_a_dictionary_asked_for_whole_returns_every_entry(ews: Fixture) -> None:
    factory, client = ews
    contact_id = await _contact(client)
    contact = await _get(
        client, contact_id, "IdOnly", "contacts:EmailAddresses", "contacts:Surname"
    )
    assert _names(contact) == ["ItemId", "EmailAddresses", "Surname"]
    assert len(contact.findall(f"{_t('EmailAddresses')}/{_t('Entry')}")) == 2


async def test_a_header_index_returns_only_that_header(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message())
    item = await _get(
        client,
        item_id,
        "IdOnly",
        extra='<t:IndexedFieldURI FieldURI="item:InternetMessageHeader" FieldIndex="x-custom"/>',
    )
    assert _names(item) == ["ItemId", "InternetMessageHeaders"]
    (header,) = item.findall(f"{_t('InternetMessageHeaders')}/*")
    assert header.get("HeaderName") == "X-Custom" and header.text == "one two"


async def test_references_and_in_reply_to_come_from_the_received_headers(ews: Fixture) -> None:
    factory, client = ews
    threading = b"In-Reply-To: <a@example.net>\nReferences: <root@example.net>\n <a@example.net>\n"
    raw = _message().replace(b"X-Custom:", threading + b"X-Custom:")
    item_id = _deliver(factory, raw)

    item = await _get(client, item_id, "IdOnly", "message:References", "item:InReplyTo")

    assert _names(item) == ["ItemId", "InReplyTo", "References"]
    assert item.findtext(_t("InReplyTo")) == "<a@example.net>"
    assert item.findtext(_t("References")) == "<root@example.net> <a@example.net>"
    plain = await _get(client, _deliver(factory, _message()), "IdOnly", "message:References")
    assert _names(plain) == ["ItemId"]  # a message without the header has no References


async def test_a_header_with_bytes_xml_cannot_carry_still_answers(ews: Fixture) -> None:
    factory, client = ews
    raw = _message().replace(b"X-Custom: one\n two", b"X-Custom: caf\xe9 \x01 <&>")
    item_id = _deliver(factory, raw)
    item = await _get(
        client,
        item_id,
        "IdOnly",
        extra='<t:IndexedFieldURI FieldURI="item:InternetMessageHeader" FieldIndex="X-Custom"/>',
    )
    (header,) = item.findall(f"{_t('InternetMessageHeaders')}/*")
    assert header.text == "caf\ufffd  <&>"


# --------------------------------------------------------------------------- #
# Private items stay masked whatever the shape asks
# --------------------------------------------------------------------------- #


def test_a_masked_private_item_reveals_only_the_stub(ews: Fixture) -> None:
    factory, _client = ews
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        item = create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="Therapy",
            body="private notes",
            native_body_type=1,
            date_received=datetime(2026, 10, 1, tzinfo=UTC),
            properties=[
                ItemProperty(prop_key="eas:Calendar:Sensitivity", prop_type=0x1F, value_text="2")
            ],
        )

        def shape(base: str, *uris: str) -> ItemShape:
            return ItemShape(base=base, fields=frozenset(uris))

        asked = ("item:Subject", "item:Body", "item:ParentFolderId", "calendar:Start")
        stub = serialize_item(item, shape("IdOnly", *asked), mask_private=True)
        assert "Therapy" not in stub and "private notes" not in stub
        assert "<t:Subject>Private Appointment</t:Subject>" in stub
        assert "ParentFolderId" not in stub and "<t:Start>" not in stub

        default = serialize_item(item, shape("Default"), mask_private=True)
        assert "<t:ItemClass>IPM.Appointment</t:ItemClass>" in default
        assert "<t:Subject>Private Appointment</t:Subject>" in default

        nothing = serialize_item(item, shape("IdOnly"), mask_private=True)
        assert "Subject" not in nothing and "<t:ItemId " in nothing

        only_class = serialize_item(item, shape("IdOnly", "item:ItemClass"), mask_private=True)
        assert "<t:ItemClass>" in only_class and "Subject" not in only_class

        # IncludeMimeContent does not lift the mask: the stored MIME holds the private subject
        # and body, so a masked item never carries MimeContent.
        for base in ("IdOnly", "Default"):
            with_mime = serialize_item(item, shape(base), include_mime=True, mask_private=True)
            assert "MimeContent" not in with_mime
            assert "Therapy" not in with_mime
        by_uri = serialize_item(item, shape("IdOnly", "item:MimeContent"), mask_private=True)
        assert "MimeContent" not in by_uri
