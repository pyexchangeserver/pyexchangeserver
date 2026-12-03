"""AdditionalProperties are honored property by property (m4c-01 / m4c-02).

macOS 27's ExchangeSync (Calendar, Reminders, Notes) and Mail fetch with ``GetItem`` BaseShape
``IdOnly`` plus a list of FieldURIs. The server used to widen that to its Default set and ignore
the list, so ``item:ParentFolderId``, ``item:LastModifiedTime``,
``calendar:AppointmentSequenceNumber`` ... never came back and the Mac committed none of the
fetched events, reminders or notes.
[MS-OXWSCORE] 3.1.4.4: the response carries the BaseShape's properties PLUS every requested
property the item has -- for IdOnly, the ItemId and exactly those.

The verbatim requests under ``tests/fixtures/`` are replayed against seeded items (only the ItemIds
and sync state are swapped for real ones). The suite hook validates every response against
Microsoft's XSDs, which pins the element order; the expectations below also sort by the XSD
sequence read from the vendored schemas, not from the code under test.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from defusedxml import ElementTree as SafeET
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.content.recurrence import WEEKLY, Recurrence
from pyexchangeserver.content.textconv import text_to_html
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_SOAP, NS_T
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    Attachment,
    Item,
    ItemProperty,
    Mailbox,
    Recipient,
    RecipientType,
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


# --------------------------------------------------------------------------- #
# Replaying a verbatim Apple request
# --------------------------------------------------------------------------- #


def _fixture(name: str, item_ids: list[str] | None = None) -> str:
    """A captured request with its ItemIds replaced by ``item_ids`` (everything else verbatim)."""
    text = (FIXTURES / name).read_text(encoding="utf-8")
    if item_ids is not None:
        ids = "".join(f'<t:ItemId Id="{item_id}"/>' for item_id in item_ids)
        text, count = re.subn(r"<m:ItemIds>.*?</m:ItemIds>", f"<m:ItemIds>{ids}</m:ItemIds>", text)
        assert count == 1
    return text


async def _post(client: TestClient, envelope: str) -> Element:
    """POST a whole SOAP envelope; return the response body's operation element."""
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


async def _replay(client: TestClient, name: str, *item_ids: str) -> list[Element]:
    """The items each GetItemResponseMessage of a replayed GetItem request carries."""
    operation = await _post(client, _fixture(name, list(item_ids)))
    messages = operation.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    assert [m.get("ResponseClass") for m in messages] == ["Success"] * len(item_ids)
    return [_only_item(m) for m in messages]


def _only_item(message: Element) -> Element:
    """The one item an ``m:Items`` holds."""
    items = message.find(_m("Items"))
    assert items is not None
    (item,) = list(items)
    return item


# --------------------------------------------------------------------------- #
# Seeding
# --------------------------------------------------------------------------- #


def _prop(key: str, value: str) -> ItemProperty:
    return ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)


def _seed(
    factory: sessionmaker[Session],
    role: SpecialFolder,
    message_class: str,
    subject: str,
    *,
    props: dict[str, str] | None = None,
    body: str | None = None,
    recipients: list[Recipient] | None = None,
    attachments: list[Attachment] | None = None,
) -> str:
    with session_scope(factory) as store:
        mailbox = store.scalar(select(Mailbox))
        assert mailbox is not None
        folder = folder_by_role(store, mailbox.id, role)
        assert folder is not None
        item = create_item(
            store,
            folder=folder,
            message_class=message_class,
            subject=subject,
            date_received=datetime(2026, 10, 1, 8, 0, tzinfo=UTC),
            native_body_type=1 if body is not None else None,
            body=body,
            recipients=recipients or [],
            attachments=attachments or [],
            properties=[_prop(key, value) for key, value in (props or {}).items()],
        )
        return encode_item_id(item.mailbox_id, item.mid)


def _event(
    factory: sessionmaker[Session],
    subject: str,
    *,
    props: dict[str, str] | None = None,
    body: str | None = None,
    recipients: list[Recipient] | None = None,
    attachments: list[Attachment] | None = None,
) -> str:
    """An appointment; ``props`` overlay the defaults (Mon 19 Oct 2026, 14:00-14:30 London)."""
    zone = zone_for_iana("Europe/London", 2026)
    assert zone is not None
    stored = {
        "eas:Calendar:StartTime": "20261019T130000Z",
        "eas:Calendar:EndTime": "20261019T133000Z",
        "eas:Calendar:Timezone": zone.blob,
        "eas:Calendar:UID": f"uid-{subject.replace(' ', '-')}",
        "eas:Calendar:AllDayEvent": "0",
        "eas:Calendar:BusyStatus": "2",
    }
    stored.update(props or {})
    return _seed(
        factory,
        SpecialFolder.CALENDAR,
        "IPM.Appointment",
        subject,
        props=stored,
        body=body,
        recipients=recipients,
        attachments=attachments,
    )


def _attendee(address: str, status: int | None, kind: int = 1) -> Recipient:
    return Recipient(
        recipient_type=RecipientType.TO,
        email_address=address,
        display_name="",
        attendee_status=status,
        attendee_type=kind,
    )


def _folder_attrs(folder: Element) -> tuple[str, str]:
    node = folder.find(_t("FolderId"))
    assert node is not None
    return node.get("Id") or "", node.get("ChangeKey") or ""


async def _folder_id(client: TestClient, name: str) -> tuple[str, str]:
    (message,) = await _ews(client).get_folder(name, shape="IdOnly")
    folder = message.find(_m("Folders"))
    assert folder is not None
    return _folder_attrs(next(iter(folder)))


def _parent(item: Element) -> tuple[str, str]:
    node = item.find(_t("ParentFolderId"))
    assert node is not None, "no ParentFolderId"
    return node.get("Id") or "", node.get("ChangeKey") or ""


def _text(item: Element, name: str) -> str | None:
    return item.findtext(_t(name))


def _assert_schema_order(type_name: str, item: Element) -> None:
    names = _names(item)
    assert names == in_schema_order(type_name, names), names


# The 38 properties ExchangeSync asks of an event
# (tests/fixtures/exchangesync844-getitem-calendar.req.xml)
# that a CalendarItem can answer without a stored zone or occurrence detail.
EXCHANGESYNC_EVENT = "exchangesync844-getitem-calendar.req.xml"

# --------------------------------------------------------------------------- #
# Calendar: ExchangeSync's GetItem, verbatim
# --------------------------------------------------------------------------- #


async def test_exchangesync_single_event_gets_everything_it_asks_for(ews: Fixture) -> None:
    factory, client = ews
    event_id = _event(
        factory,
        "Dentist",
        body="Bring the form",
        props={
            "eas:Calendar:Reminder": "15",
            "eas:Calendar:Location": "Surgery",
            "eas:Calendar:Sensitivity": "1",
            "eas:Calendar:Sequence": "4",
        },
        attachments=[
            Attachment(
                name="form.txt", content_type="text/plain", content=b"form", size=4, is_inline=False
            )
        ],
    )

    (event,) = await _replay(client, EXCHANGESYNC_EVENT, event_id)

    assert event.tag == _t("CalendarItem")
    assert _names(event) == [
        "ItemId",
        "ParentFolderId",
        "Subject",
        "Sensitivity",
        "Body",
        "Attachments",
        "DateTimeCreated",
        "ReminderDueBy",
        "ReminderIsSet",
        "ReminderMinutesBeforeStart",
        "HasAttachments",
        "LastModifiedTime",
        "Start",
        "End",
        "OriginalStart",
        "IsAllDayEvent",
        "LegacyFreeBusyStatus",
        "Location",
        "IsCancelled",
        "MeetingRequestWasSent",
        "IsResponseRequested",
        "CalendarItemType",
        "Organizer",
        "AppointmentSequenceNumber",
        "AppointmentState",
        "StartTimeZone",
        "EndTimeZone",
    ]
    _assert_schema_order("CalendarItemType", event)
    # (b8-02: an appointment nobody else organizes names the mailbox owner, as Exchange does on
    # every item; this one was stored with no organizer, and ExchangeSync asks for it)
    assert event.findtext(f"{_t('Organizer')}/{_t('Mailbox')}/{_t('EmailAddress')}") == ALICE
    assert _text(event, "Subject") == "Dentist"
    assert _text(event, "Sensitivity") == "Personal"
    body = event.find(_t("Body"))
    assert body is not None and body.get("BodyType") == "Text" and body.text == "Bring the form"
    assert _text(event, "HasAttachments") == "true"
    assert event.findtext(f"{_t('Attachments')}/{_t('FileAttachment')}/{_t('Name')}") == "form.txt"
    assert _text(event, "Start") == "2026-10-19T13:00:00Z"
    assert _text(event, "OriginalStart") == "2026-10-19T13:00:00Z"
    assert _text(event, "ReminderIsSet") == "true"
    assert _text(event, "ReminderMinutesBeforeStart") == "15"
    assert _text(event, "ReminderDueBy") == "2026-10-19T12:45:00Z"
    assert _text(event, "CalendarItemType") == "Single"
    assert _text(event, "AppointmentSequenceNumber") == "4"
    assert _text(event, "LegacyFreeBusyStatus") == "Busy"
    assert _text(event, "Location") == "Surgery"
    assert _text(event, "IsResponseRequested") == "true"  # asked for; an event's default
    assert event.find(_t("StartTimeZone")) is not None


async def test_the_parent_folder_id_is_the_one_get_folder_answers(ews: Fixture) -> None:
    factory, client = ews
    event_id = _event(factory, "Dentist")
    (event,) = await _replay(client, EXCHANGESYNC_EVENT, event_id)

    folder = await _folder_id(client, "calendar")
    assert _parent(event) == folder
    assert folder[1], "the ChangeKey travels with the id"


async def test_last_modified_time_moves_when_the_item_is_updated(ews: Fixture) -> None:
    factory, client = ews
    event_id = _event(factory, "Dentist")
    with session_scope(factory) as store:  # as if it had been last touched long ago
        item = store.scalar(select(Item).where(Item.subject == "Dentist"))
        assert item is not None
        item.created_at = item.updated_at = datetime(2020, 1, 1, 9, 30, tzinfo=UTC)
    (before,) = await _replay(client, EXCHANGESYNC_EVENT, event_id)
    assert _text(before, "DateTimeCreated") == "2020-01-01T09:30:00Z"
    assert _text(before, "LastModifiedTime") == "2020-01-01T09:30:00Z"

    (message,) = await _ews(client).update_item(event_id, {"item:Subject": "Dentist (moved)"})
    assert message.findtext(_m("ResponseCode")) == "NoError"

    (after,) = await _replay(client, EXCHANGESYNC_EVENT, event_id)
    assert _text(after, "Subject") == "Dentist (moved)"
    assert _text(after, "DateTimeCreated") == "2020-01-01T09:30:00Z"  # creation does not move
    assert (_text(after, "LastModifiedTime") or "") > "2020-01-01T09:30:00Z"
    assert _text(after, "LastModifiedTime") != _text(after, "DateTimeCreated")


async def test_last_modified_time_moves_for_a_property_only_edit_too(ews: Fixture) -> None:
    factory, client = ews
    event_id = _event(factory, "Dentist", props={"eas:Calendar:Location": "Surgery"})
    with session_scope(factory) as store:
        item = store.scalar(select(Item).where(Item.subject == "Dentist"))
        assert item is not None
        item.updated_at = datetime(2020, 1, 1, 9, 30, tzinfo=UTC)

    (message,) = await _ews(client).update_item(event_id, {"calendar:Location": "Annex"})
    assert message.findtext(_m("ResponseCode")) == "NoError"

    (after,) = await _replay(client, EXCHANGESYNC_EVENT, event_id)
    assert _text(after, "Location") == "Annex"
    assert (_text(after, "LastModifiedTime") or "") > "2020-01-01T09:30:00Z"


async def test_exchangesync_recurring_master_with_an_exception_and_a_deletion(
    ews: Fixture,
) -> None:
    factory, client = ews
    series_id = _event(
        factory,
        "Weekly sync",
        recipients=[_attendee("bob@example.net", 3), _attendee("eve@example.net", 2, kind=2)],
        props={
            "eas:Calendar:_recurrence": Recurrence(
                type=WEEKLY, interval=1, day_of_week=2, occurrences=4
            ).to_json(),
            "eas:Calendar:_exceptions": json.dumps(
                {
                    "20261026T130000Z": {  # moved to Tuesday, renamed
                        "StartTime": "20261027T150000Z",
                        "EndTime": "20261027T153000Z",
                        "Subject": "Weekly sync (moved)",
                    },
                    "20261102T130000Z": {"Deleted": True},
                }
            ),
            "eas:Calendar:MeetingStatus": "1",
            "eas:Calendar:ResponseType": "1",
            "eas:Calendar:OrganizerName": "Alice Example",
            "eas:Calendar:OrganizerEmail": ALICE,
            "eas:Calendar:Reminder": "10",
        },
    )

    (master,) = await _replay(client, EXCHANGESYNC_EVENT, series_id)

    assert _names(master) == [
        "ItemId",
        "ParentFolderId",
        "Subject",
        "Sensitivity",
        "Body",
        "DateTimeCreated",
        "ReminderDueBy",
        "ReminderIsSet",
        "ReminderMinutesBeforeStart",
        "HasAttachments",
        "LastModifiedTime",
        "Start",
        "End",
        "OriginalStart",
        "IsAllDayEvent",
        "LegacyFreeBusyStatus",
        "IsCancelled",
        "MeetingRequestWasSent",
        "IsResponseRequested",
        "CalendarItemType",
        "MyResponseType",
        "Organizer",
        "RequiredAttendees",
        "OptionalAttendees",
        "AppointmentSequenceNumber",
        "AppointmentState",
        "Recurrence",
        "ModifiedOccurrences",
        "DeletedOccurrences",
        "StartTimeZone",
        "EndTimeZone",
    ]
    _assert_schema_order("CalendarItemType", master)
    assert _text(master, "CalendarItemType") == "RecurringMaster"
    assert _text(master, "MyResponseType") == "Organizer"
    assert _text(master, "MeetingRequestWasSent") == "true"
    assert _text(master, "AppointmentState") == "1"
    assert master.find(f"{_t('Recurrence')}/{_t('WeeklyRecurrence')}") is not None
    occurrence = master.find(f"{_t('ModifiedOccurrences')}/{_t('Occurrence')}")
    assert occurrence is not None
    assert occurrence.findtext(_t("OriginalStart")) == "2026-10-26T13:00:00Z"
    assert occurrence.findtext(_t("Start")) == "2026-10-27T15:00:00Z"
    deleted = master.findall(f"{_t('DeletedOccurrences')}/{_t('DeletedOccurrence')}/{_t('Start')}")
    assert [d.text for d in deleted] == ["2026-11-02T13:00:00Z"]
    # asked for by FieldURI, so absent: First/LastOccurrence are other properties
    assert master.find(_t("FirstOccurrence")) is None and master.find(_t("LastOccurrence")) is None
    required = master.findall(f"{_t('RequiredAttendees')}/{_t('Attendee')}/{_t('Mailbox')}")
    assert [r.findtext(_t("EmailAddress")) for r in required] == ["bob@example.net"]


async def test_exchangesync_asks_for_one_occurrence_by_its_id(ews: Fixture) -> None:
    factory, client = ews
    series_id = _event(
        factory,
        "Weekly sync",
        props={
            "eas:Calendar:_recurrence": Recurrence(
                type=WEEKLY, interval=1, day_of_week=2, occurrences=3
            ).to_json(),
            "eas:Calendar:_exceptions": json.dumps({"20261026T130000Z": {"Subject": "Moved"}}),
        },
    )
    (master,) = await _replay(client, EXCHANGESYNC_EVENT, series_id)
    moved = master.find(f"{_t('ModifiedOccurrences')}/{_t('Occurrence')}/{_t('ItemId')}")
    assert moved is not None

    (occurrence,) = await _replay(client, EXCHANGESYNC_EVENT, moved.get("Id") or "")

    assert _text(occurrence, "CalendarItemType") == "Exception"
    assert _text(occurrence, "Subject") == "Moved"
    assert _text(occurrence, "OriginalStart") == "2026-10-26T13:00:00Z"
    assert occurrence.find(_t("Recurrence")) is None  # an occurrence carries no series detail
    assert occurrence.find(_t("ModifiedOccurrences")) is None
    _assert_schema_order("CalendarItemType", occurrence)


async def test_exchangesync_meeting_from_an_external_organizer(ews: Fixture) -> None:
    factory, client = ews
    meeting_id = _event(
        factory,
        "Design review",
        recipients=[_attendee(ALICE, 3), _attendee("dave@remote.example", None, kind=2)],
        props={
            "eas:Calendar:MeetingStatus": "3",
            "eas:Calendar:ResponseType": "3",
            "eas:Calendar:AppointmentReplyTime": "20261013T200500Z",
            "eas:Calendar:ResponseRequested": "1",
            "eas:Calendar:Sequence": "2",
            "eas:Calendar:OrganizerName": "Carol",
            "eas:Calendar:OrganizerEmail": "carol@remote.example",
        },
    )

    (meeting,) = await _replay(client, EXCHANGESYNC_EVENT, meeting_id)

    assert _text(meeting, "IsResponseRequested") == "true"
    assert _text(meeting, "MyResponseType") == "Accept"
    assert _text(meeting, "AppointmentReplyTime") == "2026-10-13T20:05:00Z"
    assert _text(meeting, "AppointmentSequenceNumber") == "2"
    assert _text(meeting, "AppointmentState") == "3"
    assert _text(meeting, "MeetingRequestWasSent") == "false"  # carol sent it, not alice
    assert meeting.findtext(f"{_t('Organizer')}/{_t('Mailbox')}/{_t('EmailAddress')}") == (
        "carol@remote.example"
    )
    optional = meeting.findall(f"{_t('OptionalAttendees')}/{_t('Attendee')}")
    assert [a.findtext(f"{_t('Mailbox')}/{_t('EmailAddress')}") for a in optional] == [
        "dave@remote.example"
    ]
    names = _names(meeting)
    assert names.index("IsResponseRequested") < names.index("MyResponseType")
    assert names.index("MyResponseType") < names.index("Organizer")
    assert names.index("AppointmentReplyTime") < names.index("AppointmentSequenceNumber")
    _assert_schema_order("CalendarItemType", meeting)


# --------------------------------------------------------------------------- #
# Tasks (Reminders) and notes: the same three ItemType fields, every class
# --------------------------------------------------------------------------- #


async def _create_task(client: TestClient, fields: str) -> str:
    (message,) = await _ews(client).create_pim_item("Task", fields)
    node = message.find(f".//{_t('ItemId')}")
    assert node is not None
    return node.get("Id") or ""


async def test_exchangesync_task_gets_everything_it_asks_for(ews: Fixture) -> None:
    factory, client = ews
    task_id = await _create_task(
        client,
        "<t:Subject>Water the plants</t:Subject>"
        '<t:Body BodyType="Text">Front room first</t:Body>'
        "<t:Importance>High</t:Importance>"
        "<t:ReminderDueBy>2026-10-20T08:00:00Z</t:ReminderDueBy>"
        "<t:ReminderIsSet>true</t:ReminderIsSet>"
        "<t:StartDate>2026-10-19T00:00:00Z</t:StartDate>"
        "<t:DueDate>2026-10-20T00:00:00Z</t:DueDate>"
        "<t:Recurrence><t:DailyRecurrence><t:Interval>1</t:Interval></t:DailyRecurrence>"
        "<t:NumberedRecurrence><t:StartDate>2026-10-19Z</t:StartDate>"
        "<t:NumberOfOccurrences>5</t:NumberOfOccurrences></t:NumberedRecurrence></t:Recurrence>",
    )

    (task,) = await _replay(client, "exchangesync844-getitem-task.req.xml", task_id)

    assert task.tag == _t("Task")
    assert _names(task) == [
        "ItemId",
        "ParentFolderId",
        "Subject",
        "Body",
        "Importance",
        "DateTimeCreated",
        "ReminderDueBy",
        "ReminderIsSet",
        "HasAttachments",
        "LastModifiedTime",
        "DueDate",
        "IsRecurring",
        "Recurrence",
        "StartDate",
        "Status",
    ]
    _assert_schema_order("TaskType", task)
    assert _parent(task) == await _folder_id(client, "tasks")
    assert _text(task, "Importance") == "High"
    assert _text(task, "ReminderDueBy") == "2026-10-20T08:00:00Z"
    assert _text(task, "ReminderIsSet") == "true"
    assert _text(task, "IsRecurring") == "true"
    assert _text(task, "Status") == "NotStarted"
    assert _text(task, "DueDate") == "2026-10-20T00:00:00Z"
    assert _text(task, "HasAttachments") == "false"
    assert task.find(_t("CompleteDate")) is None  # not completed, so the property is not there
    assert task.find(_t("ReminderMinutesBeforeStart")) is None  # a task has no lead time stored


async def test_a_task_that_does_not_repeat_says_so_only_when_asked(ews: Fixture) -> None:
    factory, client = ews
    task_id = await _create_task(client, "<t:Subject>Bins</t:Subject>")

    (task,) = await _replay(client, "exchangesync844-getitem-task.req.xml", task_id)
    assert _text(task, "IsRecurring") == "false"
    assert task.find(_t("Recurrence")) is None
    assert _text(task, "Importance") == "Normal"  # every item has an importance

    (plain,) = await _get_default(client, task_id)
    assert plain.find(_t("IsRecurring")) is None  # Default is unchanged


async def _get_default(client: TestClient, *item_ids: str) -> list[Element]:
    ids = "".join(f'<t:ItemId Id="{i}"/>' for i in item_ids)
    response = await _ews(client).call(
        "<m:GetItem><m:ItemShape><t:BaseShape>Default</t:BaseShape></m:ItemShape>"
        f"<m:ItemIds>{ids}</m:ItemIds></m:GetItem>"
    )
    messages = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    return [_only_item(m) for m in messages]


async def test_exchangesync_note_gets_exactly_the_five_fields_it_asks_for(ews: Fixture) -> None:
    factory, client = ews
    note_id = _seed(
        factory, SpecialFolder.NOTES, "IPM.StickyNote", "Shopping", body="milk, eggs, bread"
    )

    (note,) = await _replay(client, "exchangesync844-getitem-note.req.xml", note_id)

    assert note.tag == _t("Message")
    assert _names(note) == [
        "ItemId",
        "ParentFolderId",
        "Subject",
        "Body",
        "DateTimeCreated",
        "LastModifiedTime",
    ]
    _assert_schema_order("MessageType", note)
    assert _text(note, "Subject") == "Shopping"
    body = note.find(_t("Body"))
    # The ExchangeSync request asks for HTML; the note is stored as plain text, so it is converted
    # (escaped, wrapped in <html><body>) rather than served raw under the HTML label.
    assert body is not None and body.get("BodyType") == "HTML"
    assert body.text == text_to_html("milk, eggs, bread")
    assert _parent(note) == await _folder_id(client, "notes")


async def test_the_three_item_fields_work_for_every_class(ews: Fixture) -> None:
    factory, client = ews
    ids = {
        "Message": _seed(factory, SpecialFolder.INBOX, "IPM.Note", "Hello", body="hi"),
        "CalendarItem": _event(factory, "Event"),
        "Contact": _seed(
            factory,
            SpecialFolder.CONTACTS,
            "IPM.Contact",
            "",
            props={"eas:Contacts:FirstName": "A"},
        ),
        "Task": _seed(factory, SpecialFolder.TASKS, "IPM.Task", "Task"),
    }
    folders = {
        "Message": "inbox",
        "CalendarItem": "calendar",
        "Contact": "contacts",
        "Task": "tasks",
    }
    for element, item_id in ids.items():
        response = await _ews(client).call(
            "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape><t:AdditionalProperties>"
            '<t:FieldURI FieldURI="item:LastModifiedTime"/>'
            '<t:FieldURI FieldURI="item:DateTimeCreated"/>'
            '<t:FieldURI FieldURI="item:ParentFolderId"/>'
            "</t:AdditionalProperties></m:ItemShape>"
            f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
        )
        (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
        item = _only_item(message)
        assert item.tag == _t(element)
        assert _names(item) == ["ItemId", "ParentFolderId", "DateTimeCreated", "LastModifiedTime"]
        assert _parent(item) == await _folder_id(client, folders[element])
