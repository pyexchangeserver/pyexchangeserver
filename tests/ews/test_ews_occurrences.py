"""EWS recurring exceptions out, and occurrence addressing.

A recurring appointment is ONE item (the master). Out: its CalendarItem carries
``CalendarItemType`` RecurringMaster, ``FirstOccurrence`` / ``LastOccurrence`` /
``ModifiedOccurrences`` / ``DeletedOccurrences`` ([MS-OXWSMTGS] 2.2.4.6), each occurrence with an
ItemId. In: ``t:OccurrenceItemId`` (master + 1-based ``InstanceIndex``), an occurrence's own
ItemId and ``t:RecurringMasterItemId`` address one occurrence in GetItem / UpdateItem /
DeleteItem; an edit or delete lands as the same per-occurrence exception the EAS side stores.
Every response is validated against Microsoft's XSDs by the suite hook, which is what pins the
element order.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element
from xml.sax.saxutils import quoteattr

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.content.recurrence import DAILY, WEEKLY, Recurrence
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.oxwsitemid import decode_occurrence_id, encode_occurrence_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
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

Fixture = tuple[sessionmaker[Session], TestClient]

MONDAYS = Recurrence(type=WEEKLY, interval=1, day_of_week=2)


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _client(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _seed(
    factory: sessionmaker[Session],
    subject: str,
    start: str,
    end: str,
    *,
    recurrence: Recurrence | None = MONDAYS,
    exceptions: dict[str, object] | None = None,
    zone: str | None = None,
) -> tuple[int, int]:
    """Create an appointment in alice's calendar; returns (mailbox_id, mid)."""
    props = {"eas:Calendar:StartTime": start, "eas:Calendar:EndTime": end}
    if recurrence is not None:
        props["eas:Calendar:_recurrence"] = recurrence.to_json()
    if exceptions is not None:
        props["eas:Calendar:_exceptions"] = json.dumps(exceptions)
    if zone is not None:
        blob = zone_for_iana(zone, 2026)
        assert blob is not None
        props["eas:Calendar:Timezone"] = blob.blob
    with session_scope(factory) as store:
        mailbox = store.scalar(select(Mailbox))
        assert mailbox is not None
        calendar = folder_by_role(store, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        item = create_item(
            store,
            folder=calendar,
            message_class="IPM.Appointment",
            subject=subject,
            date_received=datetime.now(UTC),
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in props.items()
            ],
        )
        return item.mailbox_id, item.mid


def _stored_exceptions(factory: sessionmaker[Session], mid: int) -> dict[str, object]:
    with session_scope(factory) as store:
        item = store.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        raw = next(
            (p.value_text for p in item.properties if p.prop_key == "eas:Calendar:_exceptions"),
            None,
        )
        return json.loads(raw) if raw else {}


async def _get(client: TestClient, *references: str) -> list[Element]:
    body = (
        "<m:GetItem><m:ItemShape><t:BaseShape>AllProperties</t:BaseShape></m:ItemShape>"
        f"<m:ItemIds>{''.join(references)}</m:ItemIds></m:GetItem>"
    )
    response = await _client(client).call(body)
    return response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")


def occurrence_ref(master_id: str, index: int) -> str:
    return f'<t:OccurrenceItemId RecurringMasterId="{master_id}" InstanceIndex="{index}"/>'


def _code(message: Element) -> str:
    return message.findtext(_m("ResponseCode")) or ""


def _calendar_item(message: Element) -> Element:
    node = message.find(f"{_m('Items')}/{_t('CalendarItem')}")
    assert node is not None, "no CalendarItem in the response"
    return node


def _text(node: Element, path: str) -> str | None:
    return node.findtext("/".join(_t(part) for part in path.split("/")))


def _info(node: Element, tag: str) -> dict[str, str]:
    """The (ItemId, Start, End, OriginalStart) of an OccurrenceInfoType element."""
    info = node.find(_t(tag))
    assert info is not None, f"no {tag}"
    item_id = info.find(_t("ItemId"))
    assert item_id is not None
    return {
        "Id": item_id.get("Id") or "",
        "Start": info.findtext(_t("Start")) or "",
        "End": info.findtext(_t("End")) or "",
        "OriginalStart": info.findtext(_t("OriginalStart")) or "",
    }


# --- the master carries its occurrences ---------------------------------------------- #


async def test_a_single_appointment_is_type_single_and_has_no_occurrence_detail(
    ews: Fixture,
) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(
        factory, "Dentist", "20260804T130000Z", "20260804T140000Z", recurrence=None
    )
    (message,) = await _get(client, f'<t:ItemId Id="{encode_item_id(mailbox_id, mid)}"/>')
    node = _calendar_item(message)
    assert _text(node, "CalendarItemType") == "Single"
    assert _text(node, "IsRecurring") == "false"
    for absent in (
        "FirstOccurrence",
        "LastOccurrence",
        "ModifiedOccurrences",
        "DeletedOccurrences",
    ):
        assert node.find(_t(absent)) is None


async def test_master_lists_first_last_modified_and_deleted_occurrences(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(
        factory,
        "Weekly sync",
        "20261012T080000Z",  # Monday 09:00 BST
        "20261012T090000Z",
        recurrence=Recurrence(type=WEEKLY, day_of_week=2, occurrences=5),
        zone="Europe/London",
        exceptions={
            "20261012T080000Z": {"Deleted": True},  # the first one is gone
            "20261026T090000Z": {  # 09:00 GMT, moved to Tuesday and renamed
                "StartTime": "20261027T140000Z",
                "EndTime": "20261027T150000Z",
                "Subject": "Weekly sync (moved)",
            },
        },
    )
    master_id = encode_item_id(mailbox_id, mid)
    (message,) = await _get(client, f'<t:ItemId Id="{master_id}"/>')
    node = _calendar_item(message)
    assert _text(node, "CalendarItemType") == "RecurringMaster"
    assert _text(node, "IsRecurring") == "true"

    first = _info(node, "FirstOccurrence")  # 19 Oct: the 12th is deleted
    assert (first["Start"], first["End"], first["OriginalStart"]) == (
        "2026-10-19T08:00:00Z",
        "2026-10-19T09:00:00Z",
        "2026-10-19T08:00:00Z",
    )
    last = _info(node, "LastOccurrence")  # the 5th of 5: 9 Nov, 09:00 GMT
    assert (last["Start"], last["OriginalStart"]) == ("2026-11-09T09:00:00Z",) * 2

    (modified,) = node.findall(f"{_t('ModifiedOccurrences')}/{_t('Occurrence')}")
    info = {child.tag.rsplit("}", 1)[1]: child for child in modified}
    assert info["Start"].text == "2026-10-27T14:00:00Z"
    assert info["End"].text == "2026-10-27T15:00:00Z"
    assert info["OriginalStart"].text == "2026-10-26T09:00:00Z"
    assert decode_occurrence_id(info["ItemId"].get("Id") or "") == (
        mailbox_id,
        mid,
        int(datetime(2026, 10, 26, 9, tzinfo=UTC).timestamp()),
    )

    deleted = [n.text for n in node.findall(f"{_t('DeletedOccurrences')}/*/{_t('Start')}")]
    assert deleted == ["2026-10-12T08:00:00Z"]
    # Order is the CalendarItemType sequence (the XSD hook validates it too).
    names = [child.tag.rsplit("}", 1)[1] for child in node]
    recurrence_at = names.index("Recurrence")
    assert names[recurrence_at : recurrence_at + 5] == [
        "Recurrence",
        "FirstOccurrence",
        "LastOccurrence",
        "ModifiedOccurrences",
        "DeletedOccurrences",
    ]


async def test_an_open_ended_series_has_a_first_but_no_last_occurrence(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Forever", "20260105T100000Z", "20260105T103000Z")
    (message,) = await _get(client, f'<t:ItemId Id="{encode_item_id(mailbox_id, mid)}"/>')
    node = _calendar_item(message)
    assert _info(node, "FirstOccurrence")["OriginalStart"] == "2026-01-05T10:00:00Z"
    assert node.find(_t("LastOccurrence")) is None
    assert node.find(_t("ModifiedOccurrences")) is None


async def test_a_series_ending_on_a_date_has_its_last_occurrence(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(
        factory,
        "Term",
        "20260105T100000Z",
        "20260105T103000Z",
        recurrence=Recurrence(type=WEEKLY, day_of_week=2, until="20260301T000000Z"),
    )
    (message,) = await _get(client, f'<t:ItemId Id="{encode_item_id(mailbox_id, mid)}"/>')
    assert _info(_calendar_item(message), "LastOccurrence")["OriginalStart"] == (
        "2026-02-23T10:00:00Z"
    )


# --- addressing one occurrence --------------------------------------------------------- #


async def test_get_item_by_instance_index_is_that_occurrence_across_a_dst_change(
    ews: Fixture,
) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(
        factory,
        "Weekly sync",
        "20261012T080000Z",
        "20261012T090000Z",
        zone="Europe/London",
        exceptions={"20261026T090000Z": {"Subject": "Moved sync", "Location": "Room 9"}},
    )
    master_id = encode_item_id(mailbox_id, mid)
    messages = await _get(client, occurrence_ref(master_id, 1), occurrence_ref(master_id, 3))
    plain, edited = (_calendar_item(m) for m in messages)

    assert _text(plain, "CalendarItemType") == "Occurrence"
    assert _text(plain, "Subject") == "Weekly sync"
    assert (_text(plain, "Start"), _text(plain, "End")) == (
        "2026-10-12T08:00:00Z",
        "2026-10-12T09:00:00Z",
    )
    assert _text(plain, "OriginalStart") == "2026-10-12T08:00:00Z"
    assert plain.find(_t("Recurrence")) is None  # only a master carries the pattern

    assert _text(edited, "CalendarItemType") == "Exception"
    assert _text(edited, "Subject") == "Moved sync"
    assert _text(edited, "Location") == "Room 9"
    # The 26 Oct occurrence is after the clocks went back: 09:00 GMT.
    assert (_text(edited, "Start"), _text(edited, "OriginalStart")) == (
        "2026-10-26T09:00:00Z",
        "2026-10-26T09:00:00Z",
    )
    assert _text(edited, "RecurrenceId") == "2026-10-26T09:00:00Z"
    # Each occurrence has its own ItemId, which GetItem also accepts.
    plain_id = plain.find(_t("ItemId"))
    assert plain_id is not None and plain_id.get("Id") != master_id
    (again,) = await _get(client, f'<t:ItemId Id="{plain_id.get("Id")}"/>')
    assert _text(_calendar_item(again), "OriginalStart") == "2026-10-12T08:00:00Z"


async def test_the_ids_on_the_master_resolve_and_a_recurring_master_item_id_leads_back(
    ews: Fixture,
) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(
        factory,
        "Weekly sync",
        "20260706T090000Z",
        "20260706T100000Z",
        recurrence=Recurrence(type=WEEKLY, day_of_week=2, occurrences=3),
    )
    master_id = encode_item_id(mailbox_id, mid)
    (message,) = await _get(client, f'<t:ItemId Id="{master_id}"/>')
    last = _info(_calendar_item(message), "LastOccurrence")
    (occurrence,) = await _get(client, f'<t:ItemId Id="{last["Id"]}"/>')
    assert _text(_calendar_item(occurrence), "OriginalStart") == "2026-07-20T09:00:00Z"
    (master,) = await _get(client, f'<t:RecurringMasterItemId OccurrenceId="{last["Id"]}"/>')
    node = _calendar_item(master)
    returned = node.find(_t("ItemId"))
    assert returned is not None and returned.get("Id") == master_id
    assert _text(node, "CalendarItemType") == "RecurringMaster"
    # RecurringMasterItemIdRanges names the master; ranges themselves are not expanded.
    (ranges,) = await _get(
        client,
        f'<t:RecurringMasterItemIdRanges Id="{master_id}"><t:Ranges>'
        '<t:Range Start="2026-07-01T00:00:00Z" End="2026-08-01T00:00:00Z"/></t:Ranges>'
        "</t:RecurringMasterItemIdRanges>",
    )
    assert _text(_calendar_item(ranges), "CalendarItemType") == "RecurringMaster"


async def test_occurrence_addressing_errors(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(
        factory,
        "Weekly sync",
        "20260706T090000Z",
        "20260706T100000Z",
        recurrence=Recurrence(type=WEEKLY, day_of_week=2, occurrences=3),
        exceptions={"20260713T090000Z": {"Deleted": True}},
    )
    master_id = encode_item_id(mailbox_id, mid)
    (single_box, single_mid) = _seed(
        factory, "Dentist", "20260804T130000Z", "20260804T140000Z", recurrence=None
    )
    single_id = encode_item_id(single_box, single_mid)
    results = await _get(
        client,
        occurrence_ref(master_id, 0),
        occurrence_ref(master_id, 4),  # the series has 3
        occurrence_ref(master_id, 2),  # deleted: its index is kept, but it is gone
        occurrence_ref(single_id, 1),  # not a recurring master
        f'<t:RecurringMasterItemId OccurrenceId="{single_id}"/>',  # a real item, not an occurrence
        f'<t:RecurringMasterItemId OccurrenceId="{master_id}"/>',  # the master's own id
        '<t:RecurringMasterItemId OccurrenceId="bm9wZQ=="/>',  # nonsense
        occurrence_ref("bm9wZQ==", 1),
        f'<t:ItemId Id="{encode_occurrence_id(mailbox_id, mid, 1)}"/>',  # not a real occurrence
        f'<t:ItemId Id="{encode_occurrence_id(mailbox_id, mid + 999, 1)}"/>',  # no such master
    )
    assert [_code(m) for m in results] == [
        "ErrorCalendarOccurrenceIndexIsOutOfRecurrenceRange",
        "ErrorCalendarOccurrenceIndexIsOutOfRecurrenceRange",
        "ErrorCalendarOccurrenceIsDeletedFromRecurrence",
        "ErrorCalendarCannotUseIdForRecurringMasterId",
        "ErrorCalendarCannotUseIdForOccurrenceId",
        "ErrorCalendarCannotUseIdForOccurrenceId",
        "ErrorInvalidIdMalformed",  # "bm9wZQ==" is not an id at all (it was ErrorItemNotFound)
        "ErrorInvalidIdMalformed",
        "ErrorItemNotFound",
        "ErrorItemNotFound",
    ]


async def test_occurrence_ids_are_scoped_to_their_mailbox(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly sync", "20260706T090000Z", "20260706T100000Z")
    elsewhere = encode_occurrence_id(
        mailbox_id + 1, mid, int(datetime(2026, 7, 6, 9, tzinfo=UTC).timestamp())
    )
    (message,) = await _get(client, f'<t:ItemId Id="{elsewhere}"/>')
    assert _code(message) == "ErrorItemNotFound"


# --- writing one occurrence --------------------------------------------------------------------- #


async def _update(
    client: TestClient, reference: str, *updates: str, master_id: str, send: str = ""
) -> Element:
    """UpdateItem with one ItemChange; ``reference`` gets the master's current ChangeKey (the
    key an occurrence's ItemId carries, and the strict concurrency check wants)."""
    (current,) = await _get(client, f'<t:ItemId Id="{master_id}"/>')
    node = current.find(f"{_m('Items')}/{_t('CalendarItem')}/{_t('ItemId')}")
    assert node is not None
    reference = reference.replace("/>", f' ChangeKey="{node.get("ChangeKey")}"/>', 1)
    send_attr = f" SendMeetingInvitationsOrCancellations={quoteattr(send)}" if send else ""
    body = (
        f'<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly"{send_attr}>'
        f"<m:ItemChanges><t:ItemChange>{reference}"
        f"<t:Updates>{''.join(updates)}</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    response = await _client(client).call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('UpdateItemResponseMessage')}")
    return message


def set_calendar_field(uri: str, value_xml: str) -> str:
    return (
        f'<t:SetItemField><t:FieldURI FieldURI="{uri}"/>'
        f"<t:CalendarItem>{value_xml}</t:CalendarItem></t:SetItemField>"
    )


async def test_update_item_on_one_occurrence_writes_an_exception_and_leaves_the_series(
    ews: Fixture,
) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly sync", "20260706T090000Z", "20260706T100000Z")
    master_id = encode_item_id(mailbox_id, mid)
    message = await _update(
        client,
        f'<t:OccurrenceItemId RecurringMasterId="{master_id}" InstanceIndex="3"/>',
        set_calendar_field("item:Subject", "<t:Subject>Sync, one-off</t:Subject>"),
        set_calendar_field("calendar:Start", "<t:Start>2026-07-21T15:00:00Z</t:Start>"),
        set_calendar_field("calendar:End", "<t:End>2026-07-21T16:30:00Z</t:End>"),
        set_calendar_field("calendar:Location", "<t:Location>Room 9</t:Location>"),
        master_id=master_id,
    )
    assert _code(message) == "NoError", _code(message)
    answered = message.find(f"{_m('Items')}/{_t('CalendarItem')}/{_t('ItemId')}")
    assert answered is not None
    assert decode_occurrence_id(answered.get("Id") or "") is not None  # the occurrence's id

    assert _stored_exceptions(factory, mid) == {
        "20260720T090000Z": {
            "Subject": "Sync, one-off",
            "StartTime": "20260721T150000Z",
            "EndTime": "20260721T163000Z",
            "Location": "Room 9",
        }
    }
    # The series is as it was; the occurrence is now an Exception at its new time.
    (master, edited) = await _get(
        client, f'<t:ItemId Id="{master_id}"/>', occurrence_ref(master_id, 3)
    )
    assert _text(_calendar_item(master), "Subject") == "Weekly sync"
    assert _text(_calendar_item(master), "Start") == "2026-07-06T09:00:00Z"
    node = _calendar_item(edited)
    assert _text(node, "CalendarItemType") == "Exception"
    assert (_text(node, "Subject"), _text(node, "Start"), _text(node, "Location")) == (
        "Sync, one-off",
        "2026-07-21T15:00:00Z",
        "Room 9",
    )
    assert _text(node, "OriginalStart") == "2026-07-20T09:00:00Z"
    (modified,) = _calendar_item(master).findall(f"{_t('ModifiedOccurrences')}/{_t('Occurrence')}")
    assert modified.findtext(_t("OriginalStart")) == "2026-07-20T09:00:00Z"
    assert modified.findtext(_t("Start")) == "2026-07-21T15:00:00Z"


async def test_a_second_edit_of_the_same_occurrence_merges_into_its_exception(
    ews: Fixture,
) -> None:
    factory, client = ews
    _box, mid = _seed(
        factory,
        "Weekly sync",
        "20260706T090000Z",
        "20260706T100000Z",
        exceptions={"2026-07-13T09:00:00.000Z": {"Subject": "First edit", "BusyStatus": "1"}},
    )
    message = await _update(
        client,
        f'<t:ItemId Id="{occurrence_id_of(_box, mid, datetime(2026, 7, 13, 9, tzinfo=UTC))}"/>',
        set_calendar_field("calendar:Location", "<t:Location>Annex</t:Location>"),
        master_id=encode_item_id(_box, mid),
    )
    assert _code(message) == "NoError"
    # The device's dotted key is the SAME occurrence: one entry, both edits, in canonical form.
    assert _stored_exceptions(factory, mid) == {
        "20260713T090000Z": {"Subject": "First edit", "BusyStatus": "1", "Location": "Annex"}
    }


async def test_update_item_on_an_occurrence_rejects_what_it_rejects_elsewhere(
    ews: Fixture,
) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly sync", "20260706T090000Z", "20260706T100000Z")
    master_id = encode_item_id(mailbox_id, mid)
    reference = f'<t:OccurrenceItemId RecurringMasterId="{master_id}" InstanceIndex="2"/>'
    read_only = await _update(
        client,
        reference,
        set_calendar_field("calendar:IsRecurring", "<t:IsRecurring>false</t:IsRecurring>"),
        master_id=master_id,
    )
    assert _code(read_only) == "ErrorInvalidPropertySet"
    out_of_range = await _update(
        client,
        f'<t:OccurrenceItemId RecurringMasterId="{master_id}" InstanceIndex="0"/>',
        set_calendar_field("item:Subject", "<t:Subject>x</t:Subject>"),
        master_id=master_id,
    )
    assert _code(out_of_range) == "ErrorCalendarOccurrenceIndexIsOutOfRecurrenceRange"
    assert _stored_exceptions(factory, mid) == {}


async def test_start_only_moves_of_one_occurrence_keep_its_current_length(ews: Fixture) -> None:
    """A second start-only move keeps the length the first one left, not the end it set."""
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly", "20260706T100000Z", "20260706T110000Z")
    master_id = encode_item_id(mailbox_id, mid)
    reference = f'<t:OccurrenceItemId RecurringMasterId="{master_id}" InstanceIndex="2"/>'
    for start in ("2026-07-13T12:00:00Z", "2026-07-13T15:00:00Z"):
        moved = await _update(
            client,
            reference,
            set_calendar_field("calendar:Start", f"<t:Start>{start}</t:Start>"),
            master_id=master_id,
        )
        assert _code(moved) == "NoError"
    assert _stored_exceptions(factory, mid) == {
        "20260713T100000Z": {"StartTime": "20260713T150000Z", "EndTime": "20260713T160000Z"}
    }


async def test_end_only_move_of_an_edited_occurrence_keeps_its_current_start(
    ews: Fixture,
) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly", "20260706T100000Z", "20260706T110000Z")
    master_id = encode_item_id(mailbox_id, mid)
    reference = f'<t:OccurrenceItemId RecurringMasterId="{master_id}" InstanceIndex="2"/>'
    await _update(
        client,
        reference,
        set_calendar_field("calendar:Start", "<t:Start>2026-07-13T12:00:00Z</t:Start>"),
        master_id=master_id,
    )
    moved = await _update(
        client,
        reference,
        set_calendar_field("calendar:End", "<t:End>2026-07-13T14:00:00Z</t:End>"),
        master_id=master_id,
    )
    assert _code(moved) == "NoError"
    assert _stored_exceptions(factory, mid) == {
        "20260713T100000Z": {"StartTime": "20260713T120000Z", "EndTime": "20260713T140000Z"}
    }


async def test_a_resize_of_a_moved_occurrence_is_stored_as_stated(ews: Fixture) -> None:
    """An edit that states both ends where only the start differs (dragging the top edge) keeps
    the end it states; only a start-only edit takes the occurrence's length."""
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly", "20260706T100000Z", "20260706T110000Z")
    master_id = encode_item_id(mailbox_id, mid)
    reference = f'<t:OccurrenceItemId RecurringMasterId="{master_id}" InstanceIndex="2"/>'
    await _update(
        client,
        reference,
        set_calendar_field("calendar:Start", "<t:Start>2026-07-13T12:00:00Z</t:Start>"),
        master_id=master_id,
    )
    resized = await _update(
        client,
        reference,
        set_calendar_field("calendar:Start", "<t:Start>2026-07-13T11:00:00Z</t:Start>"),
        set_calendar_field("calendar:End", "<t:End>2026-07-13T13:00:00Z</t:End>"),
        master_id=master_id,
    )
    assert _code(resized) == "NoError"
    assert _stored_exceptions(factory, mid) == {
        "20260713T100000Z": {"StartTime": "20260713T110000Z", "EndTime": "20260713T130000Z"}
    }


async def test_an_occurrence_edit_that_ends_before_it_starts_is_refused(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly", "20260706T100000Z", "20260706T110000Z")
    master_id = encode_item_id(mailbox_id, mid)
    reference = f'<t:OccurrenceItemId RecurringMasterId="{master_id}" InstanceIndex="2"/>'
    refused = await _update(
        client,
        reference,
        set_calendar_field("calendar:End", "<t:End>2026-07-13T09:00:00Z</t:End>"),
        master_id=master_id,
    )
    assert _code(refused) == "ErrorCalendarEndDateIsEarlierThanStartDate"
    both = await _update(
        client,
        reference,
        set_calendar_field("calendar:Start", "<t:Start>2026-07-13T15:00:00Z</t:Start>"),
        set_calendar_field("calendar:End", "<t:End>2026-07-13T14:00:00Z</t:End>"),
        master_id=master_id,
    )
    assert _code(both) == "ErrorCalendarEndDateIsEarlierThanStartDate"
    assert _stored_exceptions(factory, mid) == {}


async def test_update_item_through_a_recurring_master_item_id_edits_the_series(
    ews: Fixture,
) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly sync", "20260706T090000Z", "20260706T100000Z")
    master_id = encode_item_id(mailbox_id, mid)
    occurrence = occurrence_id_of(mailbox_id, mid, datetime(2026, 7, 13, 9, tzinfo=UTC))
    message = await _update(
        client,
        f'<t:RecurringMasterItemId OccurrenceId="{occurrence}"/>',
        set_calendar_field("item:Subject", "<t:Subject>Renamed series</t:Subject>"),
        master_id=master_id,
    )
    assert _code(message) == "NoError"
    (master,) = await _get(client, f'<t:ItemId Id="{master_id}"/>')
    assert _text(_calendar_item(master), "Subject") == "Renamed series"
    assert _stored_exceptions(factory, mid) == {}


def occurrence_id_of(mailbox_id: int, mid: int, original: datetime) -> str:
    return encode_occurrence_id(mailbox_id, mid, int(original.timestamp()))


async def _delete(client: TestClient, reference: str, **attrs: str) -> Element:
    rendered = "".join(f" {name}={quoteattr(value)}" for name, value in attrs.items())
    body = (
        f'<m:DeleteItem DeleteType="HardDelete"{rendered}>'
        f"<m:ItemIds>{reference}</m:ItemIds></m:DeleteItem>"
    )
    response = await _client(client).call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('DeleteItemResponseMessage')}")
    return message


async def test_delete_item_on_one_occurrence_records_a_deleted_exception(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(
        factory,
        "Weekly sync",
        "20260706T090000Z",
        "20260706T100000Z",
        recurrence=Recurrence(type=WEEKLY, day_of_week=2, occurrences=4),
    )
    master_id = encode_item_id(mailbox_id, mid)
    message = await _delete(
        client, occurrence_ref(master_id, 2), SendMeetingCancellations="SendToNone"
    )
    assert _code(message) == "NoError"
    assert _stored_exceptions(factory, mid) == {"20260713T090000Z": {"Deleted": True}}
    # The master is still there and says which occurrence went; the others are untouched.
    (master, third) = await _get(
        client, f'<t:ItemId Id="{master_id}"/>', occurrence_ref(master_id, 3)
    )
    deleted = [
        n.text
        for n in _calendar_item(master).findall(f"{_t('DeletedOccurrences')}/*/{_t('Start')}")
    ]
    assert deleted == ["2026-07-13T09:00:00Z"]
    assert _text(_calendar_item(third), "OriginalStart") == "2026-07-20T09:00:00Z"
    # It cannot be addressed, edited or deleted again.
    (again,) = await _get(client, occurrence_ref(master_id, 2))
    assert _code(again) == "ErrorCalendarOccurrenceIsDeletedFromRecurrence"
    twice = await _delete(
        client, occurrence_ref(master_id, 2), SendMeetingCancellations="SendToNone"
    )
    assert _code(twice) == "ErrorCalendarOccurrenceIsDeletedFromRecurrence"


async def test_delete_item_by_a_plain_id_in_recurring_master_item_id_is_refused(
    ews: Fixture,
) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly sync", "20260706T090000Z", "20260706T100000Z")
    refused = await _delete(
        client, f'<t:RecurringMasterItemId OccurrenceId="{encode_item_id(mailbox_id, mid)}"/>'
    )
    assert _code(refused) == "ErrorCalendarCannotUseIdForOccurrenceId"
    (master,) = await _get(client, f'<t:ItemId Id="{encode_item_id(mailbox_id, mid)}"/>')
    assert _code(master) == "NoError"  # the series was not deleted


async def test_delete_item_by_recurring_master_item_id_deletes_the_series(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly sync", "20260706T090000Z", "20260706T100000Z")
    occurrence = occurrence_id_of(mailbox_id, mid, datetime(2026, 7, 13, 9, tzinfo=UTC))
    message = await _delete(
        client,
        f'<t:RecurringMasterItemId OccurrenceId="{occurrence}"/>',
        SendMeetingCancellations="SendToNone",
    )
    assert _code(message) == "NoError"
    (gone,) = await _get(client, f'<t:ItemId Id="{encode_item_id(mailbox_id, mid)}"/>')
    assert _code(gone) == "ErrorItemNotFound"


# --- the id codec ------------------------------------------------------------------------------- #


def test_occurrence_ids_round_trip_and_are_never_item_ids() -> None:
    from pyexchangeserver.ews.items import decode_item_id

    original = int(datetime(2026, 10, 26, 9, tzinfo=UTC).timestamp())
    encoded = encode_occurrence_id(7, 123_456, original)
    assert decode_occurrence_id(encoded) == (7, 123_456, original)
    assert decode_item_id(encoded) is None  # a different kind of id
    assert decode_occurrence_id(encode_item_id(7, 123_456)) is None
    assert decode_occurrence_id("not base64!") is None
    assert decode_occurrence_id("") is None


def test_occurrence_ids_survive_the_suite_s_id_checks() -> None:
    """The MS-OXWSCORE suite walks every Id it is handed (ParseItemId) and asserts the blob is
    not RLE-compressible (R19); an occurrence id must pass both like any other id."""
    from ews.test_ews_itemid import _suite_parse_item_id, _suite_rle_compress

    for mailbox_id in (1, 7, 255, 65_536):
        for mid in (1, 2, 1_000_003):
            for stamp in (0, 1_788_000_000, 1_788_003_600, 253_402_300_799):
                encoded = encode_occurrence_id(mailbox_id, mid, stamp)
                parsed = _suite_parse_item_id(encoded)
                assert len(parsed.store_id) == 17
                # [MS-OXWSITEMID] IdProcessingInstruction.Recurrence: "the Id represents an
                # OccurenceStoreObjectId" (MS-OXWSCORE S05_TC17 reads it off a GetItem answer).
                assert parsed.processing_instruction == 1
                import base64

                blob = base64.b64decode(encoded)
                assert len(_suite_rle_compress(blob, 1)) == len(blob), f"R19: {encoded}"


async def test_instance_index_counts_from_the_series_start_for_other_patterns(
    ews: Fixture,
) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(
        factory,
        "Daily",
        "20260706T090000Z",
        "20260706T093000Z",
        recurrence=Recurrence(type=DAILY, interval=3),
    )
    (message,) = await _get(client, occurrence_ref(encode_item_id(mailbox_id, mid), 4))
    assert _text(_calendar_item(message), "OriginalStart") == "2026-07-15T09:00:00Z"


async def test_an_edit_that_moves_one_end_names_the_other_end_too(ews: Fixture) -> None:
    """A device is sent the exception with both times, as an EAS edit always has them."""
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly sync", "20260706T090000Z", "20260706T103000Z")
    master_id = encode_item_id(mailbox_id, mid)
    only_start = await _update(
        client,
        f'<t:OccurrenceItemId RecurringMasterId="{master_id}" InstanceIndex="2"/>',
        set_calendar_field("calendar:Start", "<t:Start>2026-07-13T11:00:00Z</t:Start>"),
        master_id=master_id,
    )
    only_end = await _update(
        client,
        f'<t:OccurrenceItemId RecurringMasterId="{master_id}" InstanceIndex="3"/>',
        set_calendar_field("calendar:End", "<t:End>2026-07-20T12:00:00Z</t:End>"),
        master_id=master_id,
    )
    assert _code(only_start) == _code(only_end) == "NoError"
    assert _stored_exceptions(factory, mid) == {
        # starts two hours later and is still 90 minutes long
        "20260713T090000Z": {"StartTime": "20260713T110000Z", "EndTime": "20260713T123000Z"},
        # ends later; still starts when the series says
        "20260720T090000Z": {"StartTime": "20260720T090000Z", "EndTime": "20260720T120000Z"},
    }


# --- MoveItem / CopyItem of one occurrence --------------------------------------------- #

_ToDeleted = '<m:ToFolderId><t:DistinguishedFolderId Id="deleteditems"/></m:ToFolderId>'


async def _move_or_copy(client: TestClient, operation: str, *references: str) -> list[Element]:
    body = (
        f"<m:{operation}>{_ToDeleted}<m:ItemIds>{''.join(references)}</m:ItemIds></m:{operation}>"
    )
    response = await _client(client).call(body)
    return response.findall(f"{_m('ResponseMessages')}/{_m(operation + 'ResponseMessage')}")


async def test_move_and_copy_of_one_occurrence_are_refused_whatever_names_it(
    ews: Fixture,
) -> None:
    """An occurrence is not an item of its own: [MS-OXWSMTGS] MoveItem / CopyItem answer
    ErrorCalendarCannotMoveOrCopyOccurrence for an OccurrenceItemId and for an occurrence's ItemId,
    where both used to be dropped (no response message at all) or not found."""
    factory, client = ews
    mailbox_id, mid = _seed(
        factory,
        "Weekly sync",
        "20260706T090000Z",
        "20260706T100000Z",
        recurrence=Recurrence(type=WEEKLY, day_of_week=2, occurrences=3),
    )
    master_id = encode_item_id(mailbox_id, mid)
    (master,) = await _get(client, f'<t:ItemId Id="{master_id}"/>')
    last = _info(_calendar_item(master), "LastOccurrence")

    for operation in ("MoveItem", "CopyItem"):
        results = await _move_or_copy(
            client,
            operation,
            occurrence_ref(master_id, 2),
            f'<t:ItemId Id="{last["Id"]}"/>',
        )
        assert [(m.get("ResponseClass"), _code(m)) for m in results] == [
            ("Error", "ErrorCalendarCannotMoveOrCopyOccurrence")
        ] * 2, operation
    # Nothing moved, nothing copied: the series is where it was, once.
    (still,) = await _get(client, f'<t:ItemId Id="{master_id}"/>')
    assert _code(still) == "NoError"
    with session_scope(factory) as store:
        assert len(store.scalars(select(Item).where(Item.subject == "Weekly sync")).all()) == 1


async def test_a_batch_answers_each_reference_on_its_own(ews: Fixture) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly sync", "20260706T090000Z", "20260706T100000Z")
    single_box, single_mid = _seed(
        factory, "Dentist", "20260804T130000Z", "20260804T140000Z", recurrence=None
    )
    master_id = encode_item_id(mailbox_id, mid)
    single_id = encode_item_id(single_box, single_mid)

    moved, refused, unknown = await _move_or_copy(
        client,
        "MoveItem",
        f'<t:ItemId Id="{single_id}"/>',  # a plain ItemId: moved as ever
        occurrence_ref(master_id, 2),
        occurrence_ref("bm9wZQ==", 1),
    )
    assert (moved.get("ResponseClass"), _code(moved)) == ("Success", "NoError")
    assert _code(refused) == "ErrorCalendarCannotMoveOrCopyOccurrence"
    assert _code(unknown) == "ErrorInvalidIdMalformed"  # not an id at all (was ErrorItemNotFound)
    (gone,) = await _get(client, f'<t:ItemId Id="{single_id}"/>')
    assert _code(gone) == "ErrorItemNotFound"  # the old id is invalidated by the move, as before

    (copied,) = await _move_or_copy(client, "CopyItem", f'<t:ItemId Id="{master_id}"/>')
    assert _code(copied) == "NoError"
    new_id = copied.find(f"{_m('Items')}/{_t('CalendarItem')}/{_t('ItemId')}")
    assert new_id is not None and new_id.get("Id") != master_id


async def test_move_and_copy_through_the_master_take_the_whole_series(ews: Fixture) -> None:
    """A RecurringMasterItemId names the series of an occurrence, so moving or copying through it
    moves or copies the series; the wrong kind of id keeps its own error code."""
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly sync", "20260706T090000Z", "20260706T100000Z")
    single_box, single_mid = _seed(
        factory, "Dentist", "20260804T130000Z", "20260804T140000Z", recurrence=None
    )
    master_id = encode_item_id(mailbox_id, mid)
    single_id = encode_item_id(single_box, single_mid)
    occurrence = occurrence_id_of(mailbox_id, mid, datetime(2026, 7, 13, 9, tzinfo=UTC))

    (copied,) = await _move_or_copy(
        client, "CopyItem", f'<t:RecurringMasterItemId OccurrenceId="{occurrence}"/>'
    )
    assert _code(copied) == "NoError"
    (moved,) = await _move_or_copy(
        client, "MoveItem", f'<t:RecurringMasterItemId OccurrenceId="{occurrence}"/>'
    )
    assert _code(moved) == "NoError"
    (old,) = await _get(client, f'<t:ItemId Id="{master_id}"/>')
    assert _code(old) == "ErrorItemNotFound"  # moved: a new id in the new folder
    with session_scope(factory) as store:
        found = store.scalars(select(Item).where(Item.subject == "Weekly sync")).all()
        assert len(found) == 2  # the copy and the moved original

    for operation in ("MoveItem", "CopyItem"):
        wrong_master, wrong_occurrence = await _move_or_copy(
            client,
            operation,
            occurrence_ref(single_id, 1),  # not a recurring master
            f'<t:RecurringMasterItemId OccurrenceId="{single_id}"/>',  # not an occurrence's id
        )
        assert _code(wrong_master) == "ErrorCalendarCannotUseIdForRecurringMasterId"
        assert _code(wrong_occurrence) == "ErrorCalendarCannotUseIdForOccurrenceId"


async def test_move_and_copy_of_an_occurrence_still_fail_on_an_unresolvable_destination(
    ews: Fixture,
) -> None:
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly sync", "20260706T090000Z", "20260706T100000Z")
    body = (
        '<m:CopyItem><m:ToFolderId><t:FolderId Id="bm9wZQ=="/></m:ToFolderId><m:ItemIds>'
        f"{occurrence_ref(encode_item_id(mailbox_id, mid), 2)}</m:ItemIds></m:CopyItem>"
    )
    response = await _client(client).call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('CopyItemResponseMessage')}")
    # The destination is judged first, as for any id. "bm9wZQ==" is not an id of this server at all,
    # which is ErrorInvalidIdMalformed (this said ErrorMoveCopyFailed).
    assert _code(message) == "ErrorInvalidIdMalformed"


# --- an append onto an occurrence's notes ----------------------------------------------- #


def _notes(directive: str, text: str) -> str:
    return (
        f'<t:{directive}><t:FieldURI FieldURI="item:Body"/>'
        f'<t:CalendarItem><t:Body BodyType="Text">{text}</t:Body></t:CalendarItem></t:{directive}>'
    )


async def test_an_append_on_an_occurrence_extends_the_notes_that_occurrence_has(
    ews: Fixture,
) -> None:
    """The notes in effect for an occurrence are its own, once an edit gave it some: appending
    again goes onto those, not onto the series' (which would silently throw them away)."""
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Weekly sync", "20260706T090000Z", "20260706T100000Z")
    master_id = encode_item_id(mailbox_id, mid)
    reference = occurrence_ref(master_id, 2)
    await _update(
        client,
        f'<t:ItemId Id="{master_id}"/>',
        _notes("SetItemField", "Series"),
        master_id=master_id,
    )

    for text in (" +room", " +coffee"):
        message = await _update(
            client, reference, _notes("AppendToItemField", text), master_id=master_id
        )
        assert _code(message) == "NoError"

    entry = _stored_exceptions(factory, mid)["20260713T090000Z"]
    assert entry == {"Body": {"Data": "Series +room +coffee", "Type": 1}}
    (series,) = await _get(client, f'<t:ItemId Id="{master_id}"/>')
    assert _text(_calendar_item(series), "Body") == "Series"  # the series' own notes stand


def _reminder_updates(is_set: str | None, minutes: str | None) -> list[str]:
    out = []
    if is_set is not None:
        out.append(
            '<t:SetItemField><t:FieldURI FieldURI="item:ReminderIsSet"/><t:CalendarItem>'
            f"<t:ReminderIsSet>{is_set}</t:ReminderIsSet></t:CalendarItem></t:SetItemField>"
        )
    if minutes is not None:
        out.append(
            '<t:SetItemField><t:FieldURI FieldURI="item:ReminderMinutesBeforeStart"/>'
            "<t:CalendarItem>"
            f"<t:ReminderMinutesBeforeStart>{minutes}</t:ReminderMinutesBeforeStart>"
            "</t:CalendarItem></t:SetItemField>"
        )
    return out


async def test_an_occurrences_reminder_off_stores_kept_minutes_only_when_they_are_its_own(
    ews: Fixture,
) -> None:
    """The exception entry gets the EWS-only ``ReminderKept`` only while the alert is off and the
    occurrence has minutes of its own; every other write stores the entry exactly as before."""
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Standup", "20260706T090000Z", "20260706T093000Z")
    with session_scope(factory) as store:
        item = store.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        item.properties.append(
            ItemProperty(prop_key="eas:Calendar:Reminder", prop_type=0x1F, value_text="15")
        )
    master_id = encode_item_id(mailbox_id, mid)
    second = occurrence_ref(master_id, 2)

    async def entry() -> dict[str, Any]:
        stored = _stored_exceptions(factory, mid)
        (value,) = stored.values()
        assert isinstance(value, dict)
        return {str(k): v for k, v in value.items()}

    async def update(is_set: str | None, minutes: str | None) -> None:
        message = await _update(
            client, second, *_reminder_updates(is_set, minutes), master_id=master_id
        )
        assert _code(message) == "NoError"

    await update(None, "30")  # an own alert: as it was stored before this field existed
    assert await entry() == {"Reminder": "30"}
    await update("false", None)  # off, with own minutes: they are kept
    assert await entry() == {"Reminder": "", "ReminderKept": "30"}
    await update("true", None)  # on again: its own 30
    assert (await entry())["Reminder"] == "30"
    (message,) = await _get(client, second)
    node = _calendar_item(message)
    assert (_text(node, "ReminderIsSet"), _text(node, "ReminderMinutesBeforeStart")) == (
        "true",
        "30",
    )
    await update("true", "15")  # the series' own minutes are not the occurrence's to keep
    await update("false", None)
    assert await entry() == {"Reminder": "", "ReminderKept": ""}  # (the stale 30 is emptied)
    (message,) = await _get(client, occurrence_ref(master_id, 3))
    assert _text(_calendar_item(message), "ReminderMinutesBeforeStart") == "15"


@pytest.mark.parametrize("field", ["Subject", "Location", "Start"])
async def test_an_unrelated_occurrence_edit_leaves_the_kept_reminder_minutes_as_stored(
    ews: Fixture, field: str
) -> None:
    """A request that says nothing about the reminder (a subject, a location, a start) neither
    empties nor rewrites ``ReminderKept``; one that turns the alert on does empty it."""
    factory, client = ews
    mailbox_id, mid = _seed(factory, "Standup", "20260706T090000Z", "20260706T093000Z")
    with session_scope(factory) as store:
        item = store.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        item.properties.append(
            ItemProperty(prop_key="eas:Calendar:Reminder", prop_type=0x1F, value_text="15")
        )
    master_id = encode_item_id(mailbox_id, mid)
    second = occurrence_ref(master_id, 2)
    uri = {"Subject": "item:Subject", "Location": "calendar:Location", "Start": "calendar:Start"}
    value = {"Subject": "Standup!", "Location": "Annex", "Start": "2026-07-13T10:00:00Z"}[field]
    edit = (
        f'<t:SetItemField><t:FieldURI FieldURI="{uri[field]}"/><t:CalendarItem>'
        f"<t:{field}>{value}</t:{field}></t:CalendarItem></t:SetItemField>"
    )

    def entry() -> dict[str, Any]:
        (stored,) = _stored_exceptions(factory, mid).values()
        assert isinstance(stored, dict)
        return {str(k): v for k, v in stored.items()}

    for updates in (_reminder_updates(None, "30"), _reminder_updates("false", None)):
        message = await _update(client, second, *updates, master_id=master_id)
        assert _code(message) == "NoError"
    before = entry()
    assert before["Reminder"] == "" and before["ReminderKept"] == "30"

    message = await _update(client, second, edit, master_id=master_id)
    assert _code(message) == "NoError"
    after = entry()
    assert {k: v for k, v in after.items() if k in before} == before  # nothing it had was touched
    assert after["ReminderKept"] == "30"

    message = await _update(client, second, *_reminder_updates("true", None), master_id=master_id)
    assert _code(message) == "NoError"
    assert entry()["Reminder"] == "30"
    assert not entry().get("ReminderKept")
    (message,) = await _get(client, second)
    assert _text(_calendar_item(message), "ReminderMinutesBeforeStart") == "30"
