"""End-to-end EWS PIM item tests: Contact / Task / CalendarItem read and write.

Driven by the Layer-2 synthetic EwsClient over an in-process aiohttp server:
real SOAP envelopes, Basic auth, and the item handlers over the store. Items
are seeded either through the store data-class layer (a property bag keyed by
EAS tag, exactly as the EAS Sync path stores them) or through the new EWS
CreateItem path for typed t:Contact elements.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import quoteattr

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.recurrence import WEEKLY, Recurrence
from pyexchangeserver.eas.dataclasses.calendar import EXCEPTIONS_KEY, RECURRENCE_KEY
from pyexchangeserver.eas.dataclasses.tasks import RECURRENCE_KEY as TASK_RECURRENCE_KEY
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.fieldmaps import PT_UNICODE, eas_task_local_date
from pyexchangeserver.ews.folders import decode_change_key
from pyexchangeserver.ews.items import decode_item_id, encode_item_id
from pyexchangeserver.ews.serializers import recurrence_to_ews
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Folder,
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

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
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


def _response_code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _single_item(message: Element) -> Element:
    """The single ``t:*`` item child of a response message's ``m:Items``."""
    items = message.find(_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    return item


def _item_id_attrs(item: Element) -> tuple[str, str]:
    """The ``(Id, ChangeKey)`` of an item element's ``t:ItemId``."""
    item_id = item.find(_t("ItemId"))
    assert item_id is not None, "missing <t:ItemId>"
    opaque = item_id.get("Id")
    change_key = item_id.get("ChangeKey")
    assert opaque and change_key
    return opaque, change_key


def _text(parent: Element, tag: str) -> str:
    node = parent.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _find(parent: Element, tag: str) -> Element:
    node = parent.find(tag)
    assert node is not None, f"missing <{tag}>"
    return node


def _folder(session: Session, role: SpecialFolder) -> Folder:
    mailbox = session.scalar(select(Mailbox))
    assert mailbox is not None
    folder = session.scalar(
        select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.special_role == role.value)
    )
    assert folder is not None
    return folder


def _seed(
    factory: sessionmaker[Session],
    role: SpecialFolder,
    message_class: str,
    subject: str,
    props: dict[str, str],
) -> str:
    """Create a PIM item with a stored property bag; return its opaque ItemId Id.

    The property keys are the EAS tags the data-class layer stores
    (``eas:{DataClass}:{Tag}``) — exactly what an EAS Sync Add would leave
    behind, so these tests read the same rows the phone writes.
    """
    with session_scope(factory) as session:
        folder = _folder(session, role)
        item = create_item(
            session,
            folder=folder,
            message_class=message_class,
            subject=subject,
            properties=[
                ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)
                for key, value in props.items()
            ],
        )
        return encode_item_id(folder.mailbox_id, item.mid)


def _db_item(session: Session, item_id: str) -> Item:
    """The store row behind an opaque ItemId Id."""
    decoded = decode_item_id(item_id)
    assert decoded is not None
    item = session.scalar(select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1]))
    assert item is not None
    return item


def _stored_property(factory: sessionmaker[Session], item_id: str, key: str) -> str | None:
    """The stored property-bag value behind an opaque ItemId Id, or None."""
    with session_scope(factory) as session:
        item = _db_item(session, item_id)
        return next((p.value_text for p in item.properties if p.prop_key == key), None)


def _item_folder_role(factory: sessionmaker[Session], item_id: str) -> str | None:
    """The special role of the folder currently holding the item."""
    with session_scope(factory) as session:
        item = _db_item(session, item_id)
        folder = session.scalar(select(Folder).where(Folder.id == item.folder_id))
        assert folder is not None
        return folder.special_role


# --------------------------------------------------------------------------- #
# GetItem: per-class read serialization
# --------------------------------------------------------------------------- #


async def test_get_contact_default_shape_returns_contact_fields(ews: Fixture) -> None:
    factory, client = ews
    item_id = _seed(
        factory,
        SpecialFolder.CONTACTS,
        "IPM.Contact",
        "Ada Lovelace",
        {
            "eas:Contacts:FileAs": "Lovelace, Ada",
            "eas:Contacts:FirstName": "Ada",
            "eas:Contacts:LastName": "Lovelace",
            "eas:Contacts:Email1Address": "ada@example.org",
        },
    )

    (message,) = await _make_client(client).get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    contact = _single_item(message)
    assert contact.tag == _t("Contact")  # IPM.Contact -> t:Contact
    assert _item_id_attrs(contact)[0] == item_id
    assert _text(contact, _t("GivenName")) == "Ada"
    assert _text(contact, _t("Surname")) == "Lovelace"
    entry = _find(_find(contact, _t("EmailAddresses")), _t("Entry"))
    assert entry.get("Key") == "EmailAddress1"
    assert entry.text == "ada@example.org"


async def test_get_task_default_shape_returns_task_fields(ews: Fixture) -> None:
    factory, client = ews
    item_id = _seed(
        factory,
        SpecialFolder.TASKS,
        "IPM.Task",
        "File taxes",
        {
            # The Tasks data class stores its punctuated [MS-ASDTYPE] form.
            "eas:Tasks:UtcDueDate": "2026-08-01T12:00:00.000Z",
            "eas:Tasks:Complete": "0",
        },
    )

    (message,) = await _make_client(client).get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    task = _single_item(message)
    assert task.tag == _t("Task")  # IPM.Task -> t:Task
    assert _text(task, _t("Subject")) == "File taxes"
    assert _text(task, _t("DueDate")) == "2026-08-01T12:00:00Z"  # punctuated -> ISO 8601
    assert _text(task, _t("Status")) == "NotStarted"
    assert _text(task, _t("IsComplete")) == "false"


async def test_get_calendar_item_returns_start_end_and_free_busy(ews: Fixture) -> None:
    factory, client = ews
    item_id = _seed(
        factory,
        SpecialFolder.CALENDAR,
        "IPM.Appointment",
        "Design review",
        {
            # The Calendar data class stores compact UTC dateTimes.
            "eas:Calendar:StartTime": "20260710T140000Z",
            "eas:Calendar:EndTime": "20260710T150000Z",
            "eas:Calendar:BusyStatus": "2",
        },
    )

    (message,) = await _make_client(client).get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    event = _single_item(message)
    assert event.tag == _t("CalendarItem")  # IPM.Appointment -> t:CalendarItem
    assert _text(event, _t("Start")) == "2026-07-10T14:00:00Z"  # compact -> ISO 8601
    assert _text(event, _t("End")) == "2026-07-10T15:00:00Z"
    assert _text(event, _t("LegacyFreeBusyStatus")) == "Busy"
    assert _text(event, _t("IsRecurring")) == "false"
    assert event.find(_t("Recurrence")) is None


async def test_get_recurring_calendar_item_emits_weekly_recurrence(ews: Fixture) -> None:
    factory, client = ews
    weekly = Recurrence(type=WEEKLY, interval=1, day_of_week=4)  # bit 4 = Tuesday
    item_id = _seed(
        factory,
        SpecialFolder.CALENDAR,
        "IPM.Appointment",
        "Standup",
        {
            "eas:Calendar:StartTime": "20260707T090000Z",  # a Tuesday
            "eas:Calendar:EndTime": "20260707T091500Z",
            RECURRENCE_KEY: weekly.to_json(),
        },
    )

    (message,) = await _make_client(client).get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    event = _single_item(message)
    assert _text(event, _t("IsRecurring")) == "true"
    recurrence = _find(event, _t("Recurrence"))
    pattern = _find(recurrence, _t("WeeklyRecurrence"))
    assert _text(pattern, _t("Interval")) == "1"
    assert _text(pattern, _t("DaysOfWeek")) == "Tuesday"
    no_end = _find(recurrence, _t("NoEndRecurrence"))  # no Occurrences, no Until
    assert _text(no_end, _t("StartDate")) == "2026-07-07Z"  # derived from StartTime


# --------------------------------------------------------------------------- #
# CreateItem: typed t:Contact
# --------------------------------------------------------------------------- #


async def test_create_contact_round_trips_through_get_item(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _make_client(client)

    (message,) = await ews_client.create_pim_item(
        "Contact",
        "<t:GivenName>Grace</t:GivenName>"
        "<t:CompanyName>US Navy</t:CompanyName>"
        '<t:EmailAddresses><t:Entry Key="EmailAddress1">grace@example.org</t:Entry>'
        "</t:EmailAddresses>"
        "<t:Surname>Hopper</t:Surname>",
    )
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    created = _single_item(message)
    assert created.tag == _t("Contact")
    item_id = _item_id_attrs(created)[0]
    # No m:SavedItemFolderId -> the class's well-known folder.
    assert _item_folder_role(factory, item_id) == SpecialFolder.CONTACTS.value
    assert _stored_property(factory, item_id, "eas:Contacts:FirstName") == "Grace"

    (fetched,) = await ews_client.get_item(item_id)
    assert fetched.get("ResponseClass") == "Success"
    contact = _single_item(fetched)
    assert _text(contact, _t("GivenName")) == "Grace"
    assert _text(contact, _t("Surname")) == "Hopper"
    assert _text(contact, _t("CompanyName")) == "US Navy"
    entry = _find(_find(contact, _t("EmailAddresses")), _t("Entry"))
    assert entry.get("Key") == "EmailAddress1"
    assert entry.text == "grace@example.org"


async def test_create_contact_display_name_only_stores_file_as(ews: Fixture) -> None:
    """Wire-captured macOS Contacts bug: a name typed as one string (not split into
    First/Last) is created via a t:Contact carrying only t:DisplayName. Before the
    fix, _CONTACT_WRITE_ELEMENTS (derived from CONTACT_WRITE_URIS) had no entry for
    DisplayName, so the child was dropped and the contact synced with no name at
    all. The write mirrors the read side, which already serializes t:DisplayName
    from eas:Contacts:FileAs."""
    factory, client = ews
    ews_client = _make_client(client)

    (message,) = await ews_client.create_pim_item(
        "Contact", "<t:DisplayName>Grace Hopper</t:DisplayName>"
    )
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    created = _single_item(message)
    item_id = _item_id_attrs(created)[0]
    assert _stored_property(factory, item_id, "eas:Contacts:FileAs") == "Grace Hopper"

    (fetched,) = await ews_client.get_item(item_id)
    assert fetched.get("ResponseClass") == "Success"
    contact = _single_item(fetched)
    assert _text(contact, _t("DisplayName")) == "Grace Hopper"


async def test_create_contact_display_name_only_synthesizes_first_name(ews: Fixture) -> None:
    """R879-safe write-side synthesis ([MS-ASCNTC]): a contact created via EWS
    (macOS Contacts) with only DisplayName -- no GivenName/Surname/CompanyName --
    also stores eas:Contacts:FirstName = the DisplayName text, so a client that
    builds the display name from structured fields still renders it. This is
    EWS-write-time only (CreateItem never overlaps EAS Sync), so it cannot
    resurrect a name MS-ASCMD R879's Sync Change deliberately cleared."""
    factory, client = ews
    ews_client = _make_client(client)

    (message,) = await ews_client.create_pim_item(
        "Contact", "<t:DisplayName>Grace Hopper</t:DisplayName>"
    )
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    item_id = _item_id_attrs(_single_item(message))[0]

    assert _stored_property(factory, item_id, "eas:Contacts:FirstName") == "Grace Hopper"
    assert _stored_property(factory, item_id, "eas:Contacts:FileAs") == "Grace Hopper"


async def test_create_contact_given_name_and_display_name_keeps_given_name(ews: Fixture) -> None:
    """A contact created with GivenName/Surname AND DisplayName keeps GivenName as
    FirstName -- the DisplayName-fallback synthesis only fires when the contact
    would otherwise have no First/Last/CompanyName."""
    factory, client = ews
    ews_client = _make_client(client)

    (message,) = await ews_client.create_pim_item(
        "Contact",
        "<t:GivenName>Grace</t:GivenName>"
        "<t:Surname>Hopper</t:Surname>"
        "<t:DisplayName>Rear Admiral Hopper</t:DisplayName>",
    )
    assert message.get("ResponseClass") == "Success"
    item_id = _item_id_attrs(_single_item(message))[0]

    assert _stored_property(factory, item_id, "eas:Contacts:FirstName") == "Grace"
    assert _stored_property(factory, item_id, "eas:Contacts:FileAs") == "Rear Admiral Hopper"


async def test_create_contact_display_name_and_company_name_skips_synthesis(ews: Fixture) -> None:
    """A DisplayName-only-looking contact that also carries CompanyName is not
    name-only -- CompanyName alone lets clients render it, so no FirstName is
    synthesized."""
    factory, client = ews
    ews_client = _make_client(client)

    (message,) = await ews_client.create_pim_item(
        "Contact",
        "<t:CompanyName>US Navy</t:CompanyName><t:DisplayName>US Navy</t:DisplayName>",
    )
    assert message.get("ResponseClass") == "Success"
    item_id = _item_id_attrs(_single_item(message))[0]

    assert _stored_property(factory, item_id, "eas:Contacts:FirstName") is None
    assert _stored_property(factory, item_id, "eas:Contacts:CompanyName") == "US Navy"


# --------------------------------------------------------------------------- #
# CreateItem: generic t:Item note (macOS Notes, IPM.StickyNote)
# --------------------------------------------------------------------------- #

#: Mirrors one of the six macOS Notes cosmetic (color/size/position)
#: ExtendedProperty rows captured on the wire. Stored like any item's extended property
#: ([MS-OXWSXPROP]); it used to be dropped.
_NOTE_APPEARANCE_EXTENDED_PROPERTY = (
    "<t:ExtendedProperty>"
    '<t:ExtendedFieldURI PropertyId="35584" '
    'PropertySetId="0006200E-0000-0000-c000-000000000046" PropertyType="Integer"/>'
    "<t:Value>3</t:Value>"
    "</t:ExtendedProperty>"
)


def _note_item_xml(item_class: str = "IPM.StickyNote") -> str:
    """The wire-captured macOS Notes CreateItem shape: a bare <t:Item>, not a
    typed <t:Contact>/<t:Task>, carrying ItemClass + Subject + HTML Body plus a
    cosmetic note-appearance ExtendedProperty."""
    return (
        f"<t:ItemClass>{item_class}</t:ItemClass>"
        "<t:Subject>Grocery</t:Subject>"
        '<t:Body BodyType="HTML">'
        "&lt;html&gt;&lt;body&gt;milk&lt;/body&gt;&lt;/html&gt;"
        "</t:Body>" + _NOTE_APPEARANCE_EXTENDED_PROPERTY
    )


async def test_create_note_from_generic_item_stores_as_sticky_note(ews: Fixture) -> None:
    """The wire-captured macOS Notes bug: CreateItem sends a bare <t:Item> whose
    <t:ItemClass> is IPM.StickyNote (never a typed <t:Contact>/<t:Task>). Before
    the fix, fieldmaps.parse_pim_item's element-name dispatch found no entry for
    "Item" and returned None, so the handler answered
    ErrorInvalidItemForOperationCreateItem and macOS retried forever."""
    factory, client = ews
    ews_client = _make_client(client)

    (message,) = await ews_client.create_pim_item("Item", _note_item_xml())
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    item_id = _item_id_attrs(_single_item(message))[0]

    # No m:SavedItemFolderId -> the class's well-known folder (Notes).
    assert _item_folder_role(factory, item_id) == SpecialFolder.NOTES.value
    with session_scope(factory) as session:
        item = _db_item(session, item_id)
        assert item.message_class == "IPM.StickyNote"
        assert item.subject == "Grocery"
        assert item.body is not None and "milk" in item.body
        # The macOS note-appearance ExtendedProperty is kept: one raw xprop row holding
        # the value the Mac set, nothing else, and it did not fault the create.
        (row,) = item.properties
        assert row.value_text == "3"
        assert "35584" in row.prop_key


async def test_get_note_round_trips_item_class_subject_and_body(ews: Fixture) -> None:
    """GetItem confirms the (already-working) read side: a stored IPM.StickyNote
    serializes with its ItemClass, Subject and Body (falling through to the
    Message element, same as any other unrecognized/note class)."""
    _factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item("Item", _note_item_xml())
    item_id = _item_id_attrs(_single_item(created))[0]

    (fetched,) = await ews_client.get_item(item_id)
    assert fetched.get("ResponseClass") == "Success"
    note = _single_item(fetched)
    assert note.tag == _t("Message")  # IPM.StickyNote falls through to Message
    assert _text(note, _t("ItemClass")) == "IPM.StickyNote"
    assert _text(note, _t("Subject")) == "Grocery"
    body = _find(note, _t("Body"))
    assert body.text is not None and "milk" in body.text


async def test_create_generic_item_without_sticky_note_class_is_a_message(ews: Fixture) -> None:
    """A bare <t:Item> only becomes a note for ItemClass IPM.StickyNote. Any other bare item is the
    base ItemType, which [MS-OXWSCORE] R102000000 has the server save as a message (IPM.Note) and
    answer as a t:Message -- it is not broadened into a note, and not rejected either. (This was
    ErrorInvalidItemForOperationCreateItem before the conformance fixes.)"""
    factory, client = ews
    ews_client = _make_client(client)

    # No <t:ItemClass> at all, then an explicit IPM.Note.
    for fields in ("<t:Subject>Untyped</t:Subject>", _note_item_xml("IPM.Note")):
        (message,) = await ews_client.create_pim_item("Item", fields)
        assert message.get("ResponseClass") == "Success"
        assert _response_code(message) == "NoError"
        created = _single_item(message)
        assert created.tag == _t("Message")
        item_id = _item_id_attrs(created)[0]
        # No m:SavedItemFolderId: a message goes to Drafts, never the Notes folder.
        assert _item_folder_role(factory, item_id) == SpecialFolder.DRAFTS.value
        with session_scope(factory) as session:
            assert _db_item(session, item_id).message_class == "IPM.Note"

    # A class that belongs to another family contradicts the base type.
    (other_family,) = await ews_client.create_pim_item("Item", _note_item_xml("IPM.Appointment"))
    assert other_family.get("ResponseClass") == "Error"
    assert _response_code(other_family) == "ErrorObjectTypeChanged"


def _task_fields_xml(status: str) -> str:
    """A t:Task body mirroring [MS-OXWSTASK] DefineTaskItem(subject, status).

    Children are in TaskType schema order (CompleteDate < PercentComplete <
    Status): a fixed PercentComplete=50 alongside the Status, plus a CompleteDate
    only when Completed — so the last-processed Status must win the derivation.
    """
    complete_date = (
        "<t:CompleteDate>2026-07-11T00:00:00Z</t:CompleteDate>" if status == "Completed" else ""
    )
    return (
        f"<t:Subject>This is a task</t:Subject>"
        f"{complete_date}"
        f"<t:PercentComplete>50</t:PercentComplete>"
        f"<t:Status>{status}</t:Status>"
    )


async def test_create_task_status_round_trips_all_values(ews: Fixture) -> None:
    """[MS-OXWSTASK] S01_TC12: every TaskStatusType echoes through Create+Get.

    Status is the last completion element in the schema sequence, so it wins
    over the PercentComplete=50 (and any CompleteDate) the same request carries.
    """
    factory, client = ews
    ews_client = _make_client(client)
    for status in ("NotStarted", "Completed", "InProgress", "Deferred", "WaitingOnOthers"):
        (message,) = await ews_client.create_pim_item("Task", _task_fields_xml(status))
        assert message.get("ResponseClass") == "Success", status
        item_id = _item_id_attrs(_single_item(message))[0]

        (fetched,) = await ews_client.get_item(item_id)
        task = _single_item(fetched)
        assert _text(task, _t("Status")) == status
        # The canonical Complete flag stays coherent with the echoed status.
        assert _stored_property(factory, item_id, "eas:Tasks:Complete") == (
            "1" if status == "Completed" else "0"
        )


async def test_update_task_status_transitions_derive_completion(ews: Fixture) -> None:
    """Task Status round-trips Create -> Update -> Get, deriving the linked fields."""
    factory, client = ews
    ews_client = _make_client(client)

    (created,) = await ews_client.create_pim_item("Task", _task_fields_xml("NotStarted"))
    item_id = _item_id_attrs(_single_item(created))[0]
    (fetched,) = await ews_client.get_item(item_id)
    assert _text(_single_item(fetched), _t("Status")) == "NotStarted"

    # NotStarted -> InProgress: still not complete, no CompleteDate.
    (updated,) = await ews_client.update_item(item_id, {"task:Status": "InProgress"})
    assert _response_code(updated) == "NoError"
    (fetched,) = await ews_client.get_item(item_id)
    task = _single_item(fetched)
    assert _text(task, _t("Status")) == "InProgress"
    assert _text(task, _t("IsComplete")) == "false"
    assert task.find(_t("CompleteDate")) is None
    assert _stored_property(factory, item_id, "eas:Tasks:_status") == "InProgress"

    # InProgress -> Completed: PercentComplete forced to 100, CompleteDate set.
    (updated,) = await ews_client.update_item(item_id, {"task:Status": "Completed"})
    assert _response_code(updated) == "NoError"
    (fetched,) = await ews_client.get_item(item_id)
    task = _single_item(fetched)
    assert _text(task, _t("Status")) == "Completed"
    assert _text(task, _t("IsComplete")) == "true"
    assert _text(task, _t("PercentComplete")) == "100"
    assert task.find(_t("CompleteDate")) is not None
    assert _stored_property(factory, item_id, "eas:Tasks:Complete") == "1"


async def test_update_task_percent_complete_sets_in_progress(ews: Fixture) -> None:
    """A fractional PercentComplete derives Status=InProgress and round-trips."""
    _, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item("Task", _task_fields_xml("NotStarted"))
    item_id = _item_id_attrs(_single_item(created))[0]

    (updated,) = await ews_client.update_item(item_id, {"task:PercentComplete": "42"})
    assert _response_code(updated) == "NoError"
    (fetched,) = await ews_client.get_item(item_id)
    task = _single_item(fetched)
    assert _text(task, _t("Status")) == "InProgress"
    assert _text(task, _t("PercentComplete")) == "42"
    assert _text(task, _t("IsComplete")) == "false"


async def test_create_task_recurrence_is_stored_not_dropped(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """A CreateItem IPM.Task carrying t:Recurrence used to drop it unstored (with a WARNING
    announcing the deferral). It is stored now, on the keys the EAS Tasks:Recurrence uses -- the
    shared pattern, plus the Tasks-only ``Start`` that the range's StartDate becomes -- and
    nothing is logged."""
    factory, client = ews
    ews_client = _make_client(client)
    weekly = Recurrence(type=WEEKLY, interval=1, day_of_week=4, occurrences=10)
    recurrence_xml = recurrence_to_ews(weekly, "2026-07-11")
    assert recurrence_xml is not None
    fields_xml = _task_fields_xml("NotStarted") + recurrence_xml

    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.ews.fieldmaps"):
        (created,) = await ews_client.create_pim_item("Task", fields_xml)
    assert created.get("ResponseClass") == "Success"
    item_id = _item_id_attrs(_single_item(created))[0]
    stored = _stored_property(factory, item_id, TASK_RECURRENCE_KEY)
    assert stored is not None and Recurrence.from_json(stored) == weekly
    assert _stored_property(factory, item_id, "eas:Tasks:_recurrence_ext") == (
        '{"start": "2026-07-11T00:00:00.000Z"}'
    )
    assert not [r for r in caplog.records if "Recurrence" in r.getMessage()]


async def test_create_task_without_recurrence_emits_no_recurrence_warning(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """Log-stability guard: a recurrence-less Task create (the common case)
    must not trip the deferral WARNING."""
    _, client = ews
    ews_client = _make_client(client)

    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.ews.fieldmaps"):
        (created,) = await ews_client.create_pim_item("Task", _task_fields_xml("NotStarted"))
    assert created.get("ResponseClass") == "Success"
    assert not [r for r in caplog.records if "Recurrence" in r.getMessage()]


# --------------------------------------------------------------------------- #
# eas_task_local_date: EWS UTC task Due/StartDate -> stored EAS local midnight
# --------------------------------------------------------------------------- #

#: (EWS UTC dateTime, stored local-midnight date) — [MS-ASTASK] 2.2.2.9/2.2.2.36.
_TASK_LOCAL_DATE_CASES = (
    # UTC+1's local midnight of 27 Jul sits at 26 Jul 23:00 UTC (the live
    # macOS Reminders repro: stored DueDate == UtcDueDate showed 26 Jul).
    ("2026-07-26T23:00:00Z", "2026-07-27T00:00:00.000Z"),
    # UTC-8's local midnight of 27 Jul sits at 27 Jul 08:00 UTC.
    ("2026-07-27T08:00:00Z", "2026-07-27T00:00:00.000Z"),
    # Exact UTC midnight: the local and UTC dates already agree.
    ("2026-07-27T00:00:00Z", "2026-07-27T00:00:00.000Z"),
)


@pytest.mark.parametrize(("ews_value", "expected"), _TASK_LOCAL_DATE_CASES)
def test_eas_task_local_date_recovers_local_midnight_from_utc_instant(
    ews_value: str, expected: str
) -> None:
    assert eas_task_local_date(ews_value) == expected


async def test_create_task_due_and_start_date_store_utc_instant_and_local_date_separately(
    ews: Fixture,
) -> None:
    """The bug fix: an EWS task create must store the UTC instant into
    UtcDueDate/UtcStartDate and the *local* nominal date into DueDate/StartDate
    — not the same UTC text into both ([MS-ASTASK] 2.2.2.9/2.2.2.36). Before the
    fix, every case here left the stored DueDate == UtcDueDate, showing the
    wrong day to an EAS reader for any timezone that crosses UTC midnight.
    """
    factory, client = ews
    ews_client = _make_client(client)

    for ews_value, expected_local in _TASK_LOCAL_DATE_CASES:
        (created,) = await ews_client.create_pim_item(
            "Task",
            "<t:Subject>Renew passport</t:Subject>"
            f"<t:DueDate>{ews_value}</t:DueDate>"
            f"<t:StartDate>{ews_value}</t:StartDate>",
        )
        assert created.get("ResponseClass") == "Success", ews_value
        item_id = _item_id_attrs(_single_item(created))[0]

        # UTC key: the exact instant the client sent, unchanged.
        expected_utc = ews_value[:-1] + ".000Z"  # "...:00Z" -> "...:00.000Z"
        assert _stored_property(factory, item_id, "eas:Tasks:UtcDueDate") == expected_utc
        assert _stored_property(factory, item_id, "eas:Tasks:UtcStartDate") == expected_utc
        # Local key: the nominal calendar date at midnight, distinct from the
        # UTC key whenever the instant isn't already UTC midnight.
        assert _stored_property(factory, item_id, "eas:Tasks:DueDate") == expected_local
        assert _stored_property(factory, item_id, "eas:Tasks:StartDate") == expected_local

        # EWS read is unaffected: GetItem still prefers UtcDueDate (exact).
        (fetched,) = await ews_client.get_item(item_id)
        task = _single_item(fetched)
        assert _text(task, _t("DueDate")) == ews_value


async def test_update_task_due_and_start_date_store_utc_instant_and_local_date_separately(
    ews: Fixture,
) -> None:
    """The same UTC-instant-vs-local-midnight split, over the UpdateItem
    (SetItemField) apply path rather than CreateItem."""
    factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item("Task", _task_fields_xml("NotStarted"))
    item_id = _item_id_attrs(_single_item(created))[0]

    # UTC-8's local midnight of 28 Jul sits at 28 Jul 08:00 UTC.
    (updated,) = await ews_client.update_item(
        item_id,
        {"task:DueDate": "2026-07-28T08:00:00Z", "task:StartDate": "2026-07-28T08:00:00Z"},
    )
    assert _response_code(updated) == "NoError"

    assert _stored_property(factory, item_id, "eas:Tasks:UtcDueDate") == "2026-07-28T08:00:00.000Z"
    assert _stored_property(factory, item_id, "eas:Tasks:DueDate") == "2026-07-28T00:00:00.000Z"
    assert (
        _stored_property(factory, item_id, "eas:Tasks:UtcStartDate") == "2026-07-28T08:00:00.000Z"
    )
    assert _stored_property(factory, item_id, "eas:Tasks:StartDate") == "2026-07-28T00:00:00.000Z"


# --------------------------------------------------------------------------- #
# UpdateItem: class field paths
# --------------------------------------------------------------------------- #


async def test_update_contact_given_name_rewrites_property_and_change_key(ews: Fixture) -> None:
    factory, client = ews
    item_id = _seed(
        factory,
        SpecialFolder.CONTACTS,
        "IPM.Contact",
        "Ada Lovelace",
        {"eas:Contacts:FirstName": "Ada", "eas:Contacts:LastName": "Lovelace"},
    )
    ews_client = _make_client(client)
    (before,) = await ews_client.get_item(item_id, shape="IdOnly")
    old_key = _item_id_attrs(_single_item(before))[1]

    (updated,) = await ews_client.update_item(item_id, {"contacts:GivenName": "Augusta"})
    assert updated.get("ResponseClass") == "Success"
    assert _response_code(updated) == "NoError"
    returned_id, new_key = _item_id_attrs(_single_item(updated))
    assert returned_id == item_id  # the Id is update-stable
    old_cn, new_cn = decode_change_key(old_key), decode_change_key(new_key)
    assert old_cn is not None and new_cn is not None and new_cn > old_cn

    assert _stored_property(factory, item_id, "eas:Contacts:FirstName") == "Augusta"
    (after,) = await ews_client.get_item(item_id)
    assert _text(_single_item(after), _t("GivenName")) == "Augusta"


async def test_update_contact_display_name_rewrites_file_as(ews: Fixture) -> None:
    """Wire-captured macOS Contacts bug: a bare contact filled in via UpdateItem
    SetItemField carries contacts:DisplayName (never split into GivenName/Surname).
    Before the fix, CONTACT_WRITE_URIS had no entry for it, so the directive hit
    _UnsupportedFieldError and the name was silently dropped. The write mirrors
    the read side, which already serializes t:DisplayName from eas:Contacts:FileAs."""
    factory, client = ews
    item_id = _seed(
        factory,
        SpecialFolder.CONTACTS,
        "IPM.Contact",
        "New Contact",
        {},
    )
    ews_client = _make_client(client)

    (updated,) = await ews_client.update_item(item_id, {"contacts:DisplayName": "Grace Hopper"})
    assert updated.get("ResponseClass") == "Success"
    assert _response_code(updated) == "NoError"

    assert _stored_property(factory, item_id, "eas:Contacts:FileAs") == "Grace Hopper"
    (after,) = await ews_client.get_item(item_id)
    assert _text(_single_item(after), _t("DisplayName")) == "Grace Hopper"


async def test_update_contact_display_name_synthesizes_first_name_on_bare_contact(
    ews: Fixture,
) -> None:
    """R879-safe write-side synthesis ([MS-ASCNTC]): an UpdateItem SetItemField
    carrying contacts:DisplayName on a contact with no First/Last/CompanyName also
    stores eas:Contacts:FirstName = the DisplayName text. UpdateItem is the EWS
    write path, never touched by EAS Sync, so this cannot resurrect a name a Sync
    Change (MS-ASCMD R879) deliberately cleared."""
    factory, client = ews
    item_id = _seed(factory, SpecialFolder.CONTACTS, "IPM.Contact", "New Contact", {})
    ews_client = _make_client(client)

    (updated,) = await ews_client.update_item(item_id, {"contacts:DisplayName": "Grace Hopper"})
    assert updated.get("ResponseClass") == "Success"
    assert _response_code(updated) == "NoError"

    assert _stored_property(factory, item_id, "eas:Contacts:FirstName") == "Grace Hopper"
    assert _stored_property(factory, item_id, "eas:Contacts:FileAs") == "Grace Hopper"


async def test_update_contact_display_name_keeps_existing_first_name(ews: Fixture) -> None:
    """A contact that already has a FirstName is not name-only, so a DisplayName
    SetItemField must not overwrite it -- only the merged post-update name state
    being empty triggers the synthesis."""
    factory, client = ews
    item_id = _seed(
        factory,
        SpecialFolder.CONTACTS,
        "IPM.Contact",
        "Ada Lovelace",
        {"eas:Contacts:FirstName": "Ada", "eas:Contacts:LastName": "Lovelace"},
    )
    ews_client = _make_client(client)

    (updated,) = await ews_client.update_item(
        item_id, {"contacts:DisplayName": "Countess of Lovelace"}
    )
    assert updated.get("ResponseClass") == "Success"

    assert _stored_property(factory, item_id, "eas:Contacts:FirstName") == "Ada"
    assert _stored_property(factory, item_id, "eas:Contacts:FileAs") == "Countess of Lovelace"


async def test_update_contact_file_as_alone_does_not_synthesize_first_name(ews: Fixture) -> None:
    """Only a DisplayName WRITE triggers the synthesis -- a direct contacts:FileAs
    SetItemField (no DisplayName, no First/Last/Company) stores FileAs alone."""
    factory, client = ews
    item_id = _seed(factory, SpecialFolder.CONTACTS, "IPM.Contact", "New Contact", {})
    ews_client = _make_client(client)

    (updated,) = await ews_client.update_item(item_id, {"contacts:FileAs": "Grace Hopper"})
    assert updated.get("ResponseClass") == "Success"
    assert _response_code(updated) == "NoError"

    assert _stored_property(factory, item_id, "eas:Contacts:FileAs") == "Grace Hopper"
    assert _stored_property(factory, item_id, "eas:Contacts:FirstName") is None


async def test_update_calendar_location_rewrites_property(ews: Fixture) -> None:
    factory, client = ews
    item_id = _seed(
        factory,
        SpecialFolder.CALENDAR,
        "IPM.Appointment",
        "Design review",
        {
            "eas:Calendar:StartTime": "20260710T140000Z",
            "eas:Calendar:EndTime": "20260710T150000Z",
            "eas:Calendar:Location": "Room 1",
        },
    )
    ews_client = _make_client(client)

    (updated,) = await ews_client.update_item(item_id, {"calendar:Location": "Room 42"})
    assert updated.get("ResponseClass") == "Success"
    assert _response_code(updated) == "NoError"
    assert _stored_property(factory, item_id, "eas:Calendar:Location") == "Room 42"
    (after,) = await ews_client.get_item(item_id)
    assert _text(_single_item(after), _t("Location")) == "Room 42"


def _seed_recurring_with_exception(factory: sessionmaker[Session], rec: Recurrence) -> str:
    """A recurring appointment carrying a stored per-occurrence exception."""
    return _seed(
        factory,
        SpecialFolder.CALENDAR,
        "IPM.Appointment",
        "Standup",
        {
            "eas:Calendar:StartTime": "20260707T090000Z",
            "eas:Calendar:EndTime": "20260707T091500Z",
            RECURRENCE_KEY: rec.to_json(),
            EXCEPTIONS_KEY: json.dumps({"20260714T090000Z": {"Subject": "moved"}}),
        },
    )


async def _set_recurrence(
    ews_client: EwsClient, item_id: str, rec: Recurrence, start_date: str
) -> Element:
    """Issue an UpdateItem SetItemField rewriting calendar:Recurrence — a complex value
    the simple text-escaping ``update_item`` helper cannot express."""
    (before,) = await ews_client.get_item(item_id, shape="IdOnly")
    change_key = _item_id_attrs(_single_item(before))[1]
    body_xml = (
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        "<m:ItemChanges><t:ItemChange>"
        f"<t:ItemId Id={quoteattr(item_id)} ChangeKey={quoteattr(change_key)}/>"
        '<t:Updates><t:SetItemField><t:FieldURI FieldURI="calendar:Recurrence"/>'
        f"<t:CalendarItem>{recurrence_to_ews(rec, start_date)}</t:CalendarItem>"
        "</t:SetItemField></t:Updates>"
        "</t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    response = await ews_client.call(body_xml)
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")
    return message


async def test_update_delete_recurrence_drops_stored_exceptions(ews: Fixture) -> None:
    """Clearing calendar:Recurrence turns the series into a single
    appointment, so its stored per-occurrence exceptions no longer name valid
    occurrences and are dropped alongside the recurrence."""
    factory, client = ews
    weekly = Recurrence(type=WEEKLY, interval=1, day_of_week=4, occurrences=10)
    item_id = _seed_recurring_with_exception(factory, weekly)
    ews_client = _make_client(client)

    (updated,) = await ews_client.update_item(item_id, {}, delete_fields=["calendar:Recurrence"])
    assert updated.get("ResponseClass") == "Success"
    assert _stored_property(factory, item_id, RECURRENCE_KEY) is None
    assert _stored_property(factory, item_id, EXCEPTIONS_KEY) is None


async def test_update_set_same_recurrence_keeps_stored_exceptions(ews: Fixture) -> None:
    """A SetItemField that rewrites the recurrence to the SAME pattern
    keeps the stored exceptions."""
    factory, client = ews
    weekly = Recurrence(type=WEEKLY, interval=1, day_of_week=4, occurrences=10)
    item_id = _seed_recurring_with_exception(factory, weekly)
    ews_client = _make_client(client)

    updated = await _set_recurrence(ews_client, item_id, weekly, "2026-07-07Z")
    assert updated.get("ResponseClass") == "Success"
    stored = _stored_property(factory, item_id, EXCEPTIONS_KEY)
    assert stored is not None and json.loads(stored) == {"20260714T090000Z": {"Subject": "moved"}}


async def test_update_set_different_recurrence_drops_stored_exceptions(ews: Fixture) -> None:
    """A SetItemField rewriting the recurrence to a DIFFERENT pattern
    renames every occurrence, so the stored exceptions (stale InstanceIds would
    serialize against the wrong master) are dropped."""
    factory, client = ews
    weekly = Recurrence(type=WEEKLY, interval=1, day_of_week=4, occurrences=10)
    changed = Recurrence(type=WEEKLY, interval=2, day_of_week=4, occurrences=5)
    item_id = _seed_recurring_with_exception(factory, weekly)
    ews_client = _make_client(client)

    updated = await _set_recurrence(ews_client, item_id, changed, "2026-07-07Z")
    assert updated.get("ResponseClass") == "Success"
    rewritten = _stored_property(factory, item_id, RECURRENCE_KEY)
    assert rewritten is not None and json.loads(rewritten)["interval"] == 2
    assert _stored_property(factory, item_id, EXCEPTIONS_KEY) is None


async def test_update_contact_unmapped_field_uri_is_invalid_property_set(ews: Fixture) -> None:
    """A FieldURI that is not a property of the contact (read-only, or another class's) fails
    the whole ItemChange. (a valid *writable* property with no stored form, like
    item:Sensitivity on a contact, no longer does -- it is skipped; see test_ews_update_policy.)"""
    factory, client = ews
    item_id = _seed(
        factory,
        SpecialFolder.CONTACTS,
        "IPM.Contact",
        "Ada Lovelace",
        {"eas:Contacts:FirstName": "Ada"},
    )
    ews_client = _make_client(client)

    for field_uri in ("item:DateTimeReceived", "task:Status"):  # read-only / wrong class
        (message,) = await ews_client.update_item(
            item_id, {field_uri: "Private", "contacts:GivenName": "Byron"}
        )
        assert message.get("ResponseClass") == "Error"
        assert _response_code(message) == "ErrorInvalidPropertySet"

    # Atomic per ItemChange: the valid GivenName directive was not applied.
    assert _stored_property(factory, item_id, "eas:Contacts:FirstName") == "Ada"
