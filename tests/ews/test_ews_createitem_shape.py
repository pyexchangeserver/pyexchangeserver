"""CreateItem item shape: bare ``t:Item``, ItemClass/element mismatch, read-only elements.

Each test pins one rule the Microsoft interop suites check and a real
client never trips over:

* a bare ``t:Item`` CreateItem is saved as an IPM.Note and answers as a ``t:Message``
  ([MS-OXWSCORE] R102000000);
* an ItemClass that contradicts the element carrying it is ``ErrorObjectTypeChanged``;
* the read-only elements [MS-OXWSCORE] lists are ``ErrorInvalidPropertySet`` on a create, while the
  shapes macOS really sends (``t:MimeContent``, ``t:Sender`` ...) still create.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews import fielduris
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import decode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Folder,
    Item,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'r6i.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _created(message: Element) -> Element:
    items = message.find(_m("Items"))
    assert items is not None
    item = next(iter(items), None)
    assert item is not None, "no item in <m:Items>"
    return item


def _item_id(item: Element) -> str:
    node = item.find(_t("ItemId"))
    assert node is not None and node.get("Id")
    return node.get("Id") or ""


def _count_items(factory: sessionmaker[Session], role: SpecialFolder) -> int:
    with session_scope(factory) as session:
        return (
            session.scalar(
                select(func.count())
                .select_from(Item)
                .join(Folder, Folder.id == Item.folder_id)
                .where(Folder.special_role == role.value)
            )
            or 0
        )


def _message_class(factory: sessionmaker[Session], item_id: str) -> str:
    decoded = decode_item_id(item_id)
    assert decoded is not None
    with session_scope(factory) as session:
        item = session.scalar(
            select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1])
        )
        assert item is not None
        return item.message_class


# --------------------------------------------------------------------------- #
# Bare t:Item
# --------------------------------------------------------------------------- #


async def test_bare_item_is_saved_as_a_note_message_and_round_trips(ews: Fixture) -> None:
    """[MS-OXWSCORE] CORE S01_TC01: a bare ItemType with a Subject, a Complete flag and no
    ItemClass is created in Drafts, answered as a t:Message, and read back as one."""
    factory, client = ews
    ews_client = _make_client(client)

    (created,) = await ews_client.create_pim_item(
        "Item",
        "<t:Subject>Base item</t:Subject>"
        "<t:Flag><t:FlagStatus>Complete</t:FlagStatus>"
        "<t:CompleteDate>2026-10-12T09:00:00Z</t:CompleteDate></t:Flag>",
        saved_folder="drafts",
    )
    assert created.get("ResponseClass") == "Success"
    assert _code(created) == "NoError"
    item = _created(created)
    assert item.tag == _t("Message")
    item_id = _item_id(item)
    assert _message_class(factory, item_id) == "IPM.Note"
    assert _count_items(factory, SpecialFolder.DRAFTS) == 1

    (fetched,) = await ews_client.get_item(item_id, shape="AllProperties")
    got = _created(fetched)
    assert got.tag == _t("Message")
    subject = got.find(_t("Subject"))
    assert subject is not None and subject.text == "Base item"
    complete = got.find(f"{_t('Flag')}/{_t('CompleteDate')}")
    assert complete is not None and (complete.text or "").startswith("2026-10-12")


async def test_bare_item_with_a_message_class_family_name_is_still_a_message(
    ews: Fixture,
) -> None:
    factory, client = ews
    (created,) = await _make_client(client).create_pim_item(
        "Item", "<t:ItemClass>IPM.Note.Custom</t:ItemClass><t:Subject>Custom note</t:Subject>"
    )
    assert created.get("ResponseClass") == "Success"
    assert _created(created).tag == _t("Message")
    assert _count_items(factory, SpecialFolder.DRAFTS) == 1


# --------------------------------------------------------------------------- #
# ErrorObjectTypeChanged
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("element", "item_class"),
    [
        ("Item", "IPM.Appointment"),
        ("Item", "IPM.Contact"),
        ("Message", "IPM.Task"),
        ("Contact", "IPM.Post"),
        ("Contact", "IPM.DistList"),
        ("Contact", "IPM.WrongMessage"),
        ("DistributionList", "IPM.Contact"),
        ("PostItem", "IPM.Contact"),
        ("Task", "IPM.Appointment"),
        ("CalendarItem", "IPM.Task"),
        ("CalendarItem", "random-string"),
    ],
)
async def test_item_class_that_contradicts_the_element_is_object_type_changed(
    ews: Fixture, element: str, item_class: str, caplog: pytest.LogCaptureFixture
) -> None:
    factory, client = ews
    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.ews.operations.createitem"):
        (message,) = await _make_client(client).create_pim_item(
            element, f"<t:ItemClass>{item_class}</t:ItemClass><t:Subject>Nope</t:Subject>"
        )
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorObjectTypeChanged"
    assert "ErrorObjectTypeChanged" in caplog.text and "Nope" not in caplog.text
    for role in (SpecialFolder.DRAFTS, SpecialFolder.CONTACTS, SpecialFolder.CALENDAR):
        assert _count_items(factory, role) == 0


@pytest.mark.parametrize(
    ("element", "item_class"),
    [
        ("Contact", "IPM.Contact"),
        ("Contact", "ipm.contact"),
        ("Contact", "IPM.Contact.Custom"),
        ("Task", "IPM.Task"),
        ("CalendarItem", "IPM.Appointment"),
        ("Message", "IPM.Note"),
        ("Message", "IPM.Schedule.Meeting.Request"),
    ],
)
async def test_item_class_of_the_right_family_creates(
    ews: Fixture, element: str, item_class: str
) -> None:
    _factory, client = ews
    (message,) = await _make_client(client).create_pim_item(
        element, f"<t:ItemClass>{item_class}</t:ItemClass><t:Subject>Yes</t:Subject>"
    )
    assert message.get("ResponseClass") == "Success", _code(message)


# --------------------------------------------------------------------------- #
# Read-only elements on CreateItem
# --------------------------------------------------------------------------- #

_BASE_ITEM_READ_ONLY = [
    "<t:ItemId Id='abc' ChangeKey='def'/>",
    "<t:ParentFolderId Id='abc'/>",
    "<t:DateTimeReceived>2026-10-12T09:00:00Z</t:DateTimeReceived>",
    "<t:Size>10</t:Size>",
    "<t:DateTimeSent>2026-10-12T09:00:00Z</t:DateTimeSent>",
    "<t:DateTimeCreated>2026-10-12T09:00:00Z</t:DateTimeCreated>",
    "<t:DisplayTo>Alice</t:DisplayTo>",
    "<t:EffectiveRights><t:Read>true</t:Read></t:EffectiveRights>",
    "<t:LastModifiedName>Alice</t:LastModifiedName>",
    "<t:InstanceKey>AQIDBAU=</t:InstanceKey>",
    "<t:NormalizedBody><t:Body BodyType='Text'>x</t:Body></t:NormalizedBody>",
    "<t:Preview>x</t:Preview>",
    "<t:TextBody BodyType='Text'>x</t:TextBody>",
    "<t:IconIndex>Default</t:IconIndex>",
    "<t:RightsManagementLicenseData/>",
    "<t:WebClientReadFormQueryString>x</t:WebClientReadFormQueryString>",
    "<t:WebClientEditFormQueryString>x</t:WebClientEditFormQueryString>",
    "<t:BlockStatus>true</t:BlockStatus>",
]


@pytest.mark.parametrize("fragment", _BASE_ITEM_READ_ONLY)
@pytest.mark.parametrize("element", ["Item", "Message"])
async def test_create_item_refuses_the_read_only_item_elements(
    ews: Fixture, element: str, fragment: str, caplog: pytest.LogCaptureFixture
) -> None:
    factory, client = ews
    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.ews.operations.createitem"):
        (message,) = await _make_client(client).create_pim_item(
            element, f"<t:Subject>Secret subject</t:Subject>{fragment}"
        )
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorInvalidPropertySet"
    assert _count_items(factory, SpecialFolder.DRAFTS) == 0, "a refused create stores nothing"
    assert "ErrorInvalidPropertySet" in caplog.text and "Secret subject" not in caplog.text


@pytest.mark.parametrize(
    "fragment",
    [
        "<t:ConversationIndex>AQIDBAU=</t:ConversationIndex>",
        "<t:ConversationTopic>x</t:ConversationTopic>",
        "<t:ReceivedBy><t:Mailbox><t:EmailAddress>a@b.c</t:EmailAddress></t:Mailbox></t:ReceivedBy>",
        "<t:ReceivedRepresenting><t:Mailbox><t:EmailAddress>a@b.c</t:EmailAddress></t:Mailbox>"
        "</t:ReceivedRepresenting>",
    ],
)
async def test_create_item_refuses_the_read_only_message_elements(
    ews: Fixture, fragment: str
) -> None:
    factory, client = ews
    (message,) = await _make_client(client).create_pim_item(
        "Message", f"<t:Subject>x</t:Subject>{fragment}"
    )
    assert _code(message) == "ErrorInvalidPropertySet"
    assert _count_items(factory, SpecialFolder.DRAFTS) == 0


async def test_create_item_refuses_a_contact_with_has_picture(ews: Fixture) -> None:
    factory, client = ews
    (message,) = await _make_client(client).create_pim_item(
        "Contact", "<t:GivenName>Ada</t:GivenName><t:HasPicture>true</t:HasPicture>"
    )
    assert _code(message) == "ErrorInvalidPropertySet"
    assert _count_items(factory, SpecialFolder.CONTACTS) == 0


@pytest.mark.parametrize("state", ["NoMatch", "OwnNew", "Owned", "Accepted", "Declined"])
async def test_create_item_refuses_a_task_with_a_delegation_state(ews: Fixture, state: str) -> None:
    """[MS-OXWSTASK] TASK S01_TC11: a task's DelegationState is the server's to set."""
    factory, client = ews
    (refused,) = await _make_client(client).create_pim_item(
        "Task", f"<t:Subject>Delegated</t:Subject><t:DelegationState>{state}</t:DelegationState>"
    )
    assert refused.get("ResponseClass") == "Error"
    assert _code(refused) == "ErrorInvalidPropertySet"
    (plain,) = await _make_client(client).create_pim_item("Task", "<t:Subject>Mine</t:Subject>")
    assert plain.get("ResponseClass") == "Success"


async def test_create_item_still_takes_what_a_create_legitimately_carries(ews: Fixture) -> None:
    """The refusal list is narrow: the MIME a Mac sends, a Sender, an InternetMessageId, a client
    UID and the StoreEntryId Exchange 2013 ignores all still create."""
    factory, client = ews
    ews_client = _make_client(client)

    mime = b"From: alice@example.com\r\nTo: bob@example.org\r\nSubject: Mac draft\r\n\r\nHi\r\n"
    (from_mime,) = await ews_client.create_item("SaveOnly", mime=mime)
    assert from_mime.get("ResponseClass") == "Success"

    (carries,) = await ews_client.create_pim_item(
        "Message",
        "<t:Subject>Carries</t:Subject>"
        "<t:Sender><t:Mailbox><t:EmailAddress>alice@example.com</t:EmailAddress></t:Mailbox>"
        "</t:Sender>"
        "<t:InternetMessageId>&lt;abc@example.com&gt;</t:InternetMessageId>"
        "<t:IsRead>false</t:IsRead>",
    )
    assert carries.get("ResponseClass") == "Success", _code(carries)

    (store_entry,) = await ews_client.create_pim_item(
        "Item",
        "<t:Subject>Entry</t:Subject>"
        f"<t:StoreEntryId>{base64.b64encode(b'12345').decode()}</t:StoreEntryId>",
    )
    assert store_entry.get("ResponseClass") == "Success", _code(store_entry)

    (appointment,) = await ews_client.create_pim_item(
        "CalendarItem",
        "<t:Subject>Mine</t:Subject><t:UID>client-uid-1</t:UID>"
        "<t:Start>2026-11-02T10:00:00Z</t:Start><t:End>2026-11-02T11:00:00Z</t:End>",
    )
    assert appointment.get("ResponseClass") == "Success", _code(appointment)
    assert _count_items(factory, SpecialFolder.DRAFTS) == 3


def test_create_read_only_is_a_subset_of_what_the_update_path_knows() -> None:
    """One read-only story: whatever CreateItem refuses, UpdateItem refuses too, except the one
    element ([MS-OXWSCORE] BlockStatus) an update may set."""
    only_on_create = set(fielduris.CREATE_READ_ONLY) - set(fielduris.READ_ONLY)
    assert only_on_create == {"item:BlockStatus"}
    assert "item:MimeContent" not in fielduris.CREATE_READ_ONLY
    assert "message:Sender" not in fielduris.CREATE_READ_ONLY
    assert fielduris.is_create_read_only("ReceivedBy", ("message",))
    assert not fielduris.is_create_read_only("ReceivedBy", ("contacts",))
    assert fielduris.is_create_read_only("HasPicture", ("contacts",))


async def test_contact_needs_a_contacts_folder(ews: Fixture) -> None:
    """[MS-OXWSCONT] CreateItem: a contact saved anywhere but a Contacts folder is
    ErrorCannotCreateContactInNonContactFolder; a Contacts subfolder is still a Contacts folder."""
    factory, client = ews
    ews_client = _make_client(client)
    for folder in ("drafts", "inbox"):
        (refused,) = await ews_client.create_pim_item(
            "Contact", "<t:GivenName>Ada</t:GivenName>", saved_folder=folder
        )
        assert _code(refused) == "ErrorCannotCreateContactInNonContactFolder", folder
    assert _count_items(factory, SpecialFolder.DRAFTS) == 0
    assert _count_items(factory, SpecialFolder.INBOX) == 0

    (default,) = await ews_client.create_pim_item("Contact", "<t:GivenName>Ada</t:GivenName>")
    assert default.get("ResponseClass") == "Success"
    (explicit,) = await ews_client.create_pim_item(
        "Contact", "<t:GivenName>Bea</t:GivenName>", saved_folder="contacts"
    )
    assert explicit.get("ResponseClass") == "Success"

    (made,) = await ews_client.create_folder("contacts", "Clients", "IPF.Contact")
    sub = made.find(f"{_m('Folders')}/{_t('ContactsFolder')}/{_t('FolderId')}")
    assert sub is not None, "the new IPF.Contact folder answers as a ContactsFolder"
    (in_sub,) = await ews_client.create_pim_item(
        "Contact", "<t:GivenName>Cy</t:GivenName>", saved_folder=sub.get("Id") or ""
    )
    assert in_sub.get("ResponseClass") == "Success", _code(in_sub)
