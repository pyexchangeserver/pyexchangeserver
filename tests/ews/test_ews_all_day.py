"""All-day events over EWS: the floating-date model end to end.

An all-day event is stored as a DATE RANGE (``eas:Calendar:StartTime`` / ``EndTime`` at midnight
``Z``) plus the zone the client gave (``eas:Calendar:Timezone``), and EWS serves the instants of
LOCAL midnight in that zone with that zone named. The shapes here are the real ones: the Mac's
CreateItem / UpdateItem of 2026-10-14 (captured on the test mailbox). Every instant is spelled
out from first principles: London 22 October 2026 is BST (UTC+1) so its local midnight is 23:00Z
the day before; 25 October is the 25-hour day the clocks go back on, 26 October 00:00Z is GMT
midnight.
"""

from __future__ import annotations

import base64
import re
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from defusedxml import ElementTree as SafeET
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.calzone import identify, zone_from_blob
from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.fieldmaps import PT_UNICODE
from pyexchangeserver.ews.items import decode_item_id, encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_SOAP, NS_T
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.freebusy import busy_events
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

FIXTURES = Path(__file__).parents[1] / "fixtures"
ALICE = "alice@example.com"
TIMEZONE_KEY = "eas:Calendar:Timezone"
START_KEY, END_KEY = "eas:Calendar:StartTime", "eas:Calendar:EndTime"
ALL_DAY_KEY = "eas:Calendar:AllDayEvent"

LONDON_ZONES = '<t:StartTimeZone Id="GMT Standard Time"/><t:EndTimeZone Id="GMT Standard Time"/>'
NEW_YORK_ZONES = (
    '<t:StartTimeZone Id="Eastern Standard Time"/><t:EndTimeZone Id="Eastern Standard Time"/>'
)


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


def _as(client: TestClient, version: str = "Exchange2013_SP1") -> EwsClient:
    return EwsClient(client, username=ALICE, password="pw", version=version)


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _names(node: Element) -> list[str]:
    return [child.tag.rsplit("}", 1)[-1] for child in node]


def _item(message: Element) -> Element:
    items = message.find(_m("Items"))
    assert items is not None
    (item,) = list(items)
    return item


def _item_id(item: Element) -> str:
    node = item.find(_t("ItemId"))
    assert node is not None and node.get("Id")
    return node.get("Id") or ""


def _text(item: Element, name: str) -> str:
    node = item.find(_t(name))
    assert node is not None and node.text is not None, f"missing <{name}>"
    return node.text


def _zone_id(item: Element, name: str) -> str | None:
    node = item.find(_t(name))
    if node is None:
        return None
    return node.get("Id") if node.get("Id") is not None else (node.text or "")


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


async def _replay_create(client: TestClient, fixture: str) -> Element:
    """A captured Mac CreateItem, replayed verbatim but for where it saves (the calendar)."""
    text = (FIXTURES / fixture).read_text(encoding="utf-8")
    text, count = re.subn(
        r"<m:SavedItemFolderId>.*?</m:SavedItemFolderId>",
        '<m:SavedItemFolderId><t:DistinguishedFolderId Id="calendar"/></m:SavedItemFolderId>',
        text,
    )
    assert count == 1
    operation = await _post(client, text)
    message = operation.find(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert message is not None and message.get("ResponseClass") == "Success"
    return _item(message)


def _stored(factory: sessionmaker[Session], item_id: str, key: str) -> str | None:
    with session_scope(factory) as session:
        decoded = decode_item_id(item_id)
        assert decoded is not None
        item = session.scalar(
            select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1])
        )
        assert item is not None
        return next((p.value_text for p in item.properties if p.prop_key == key), None)


def _seed(factory: sessionmaker[Session], props: dict[str, str], subject: str = "Seeded") -> str:
    """An appointment as the EAS path stores it; returns its ItemId."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.CALENDAR.value,
            )
        )
        assert folder is not None
        item = create_item(
            session,
            folder=folder,
            message_class="IPM.Appointment",
            subject=subject,
            properties=[
                ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)
                for key, value in props.items()
            ],
        )
        return encode_item_id(mailbox.id, item.mid)


async def _get(mac: EwsClient, item_id: str, shape: str = "AllProperties") -> Element:
    (message,) = await mac.get_item(item_id, shape=shape)
    assert message.get("ResponseClass") == "Success"
    return _item(message)


async def _create(mac: EwsClient, fields: str, *, header_xml: str = "") -> str:
    (message,) = await mac.create_pim_item(
        "CalendarItem", fields, saved_folder="calendar", header_xml=header_xml
    )
    assert message.get("ResponseClass") == "Success", message
    return _item_id(_item(message))


def _london(item_xml_start: str, item_xml_end: str, *, zones: str = LONDON_ZONES) -> str:
    return (
        f"<t:Subject>Day</t:Subject><t:Start>{item_xml_start}</t:Start>"
        f"<t:End>{item_xml_end}</t:End><t:IsAllDayEvent>true</t:IsAllDayEvent>{zones}"
    )


# --------------------------------------------------------------------------- #
# The Mac's own all-day events, as captured: store the date range and the zone
# --------------------------------------------------------------------------- #


async def test_the_macs_london_all_day_create_is_kept_as_its_dates_and_its_zone(
    ews: Fixture,
) -> None:
    """AD1: 22 October in London arrives as 21 Oct 23:00Z .. 22 Oct 23:00Z in GMT Standard Time.
    It used to be stored as those instants with no zone, and every other zone read the 21st."""
    factory, client = ews
    created = await _replay_create(client, "exchangesync844-createitem-allday-london.req.xml")
    item_id = _item_id(created)

    assert _stored(factory, item_id, START_KEY) == "20261022T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261023T000000Z"
    assert _stored(factory, item_id, ALL_DAY_KEY) == "1"
    blob = _stored(factory, item_id, TIMEZONE_KEY)
    assert blob is not None
    zone = zone_from_blob(blob)
    assert zone is not None and identify(zone, 2026).id == "GMT Standard Time"
    assert zone.rules.has_dst and zone.rules.bias == 0


async def test_the_macs_dst_change_day_all_day_create_is_one_date_that_is_25_hours_long(
    ews: Fixture,
) -> None:
    """AD2: Sunday 25 October, the day the clocks go back: 24 Oct 23:00Z .. 26 Oct 00:00Z."""
    factory, client = ews
    created = await _replay_create(
        client, "exchangesync844-createitem-allday-dst-change-day.req.xml"
    )
    item_id = _item_id(created)

    assert _stored(factory, item_id, START_KEY) == "20261025T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261026T000000Z"

    item = await _get(_as(client), item_id)
    assert _text(item, "Start") == "2026-10-24T23:00:00Z"
    assert _text(item, "End") == "2026-10-26T00:00:00Z"


async def test_the_mac_reads_its_all_day_event_back_as_it_sent_it(ews: Fixture) -> None:
    """The re-read the live repro failed: same instants, same zone, IsAllDayEvent true."""
    _factory, client = ews
    created = await _replay_create(client, "exchangesync844-createitem-allday-london.req.xml")
    mac = _as(client, "Exchange2010")

    item = await _get(mac, _item_id(created))

    assert _text(item, "Start") == "2026-10-21T23:00:00Z"
    assert _text(item, "End") == "2026-10-22T23:00:00Z"
    assert _text(item, "IsAllDayEvent") == "true"
    assert _text(item, "Duration") == "P1D"
    assert _zone_id(item, "StartTimeZone") == "GMT Standard Time"
    assert _zone_id(item, "EndTimeZone") == "GMT Standard Time"


@pytest.mark.parametrize(
    ("version", "zone_elements"),
    [
        ("Exchange2007_SP1", ["MeetingTimeZone"]),
        ("Exchange2010", ["StartTimeZone", "EndTimeZone"]),
        ("Exchange2010_SP2", ["StartTimeZone", "EndTimeZone"]),
        ("Exchange2013", ["StartTimeZone", "EndTimeZone", "StartTimeZoneId", "EndTimeZoneId"]),
        ("Exchange2013_SP1", ["StartTimeZone", "EndTimeZone", "StartTimeZoneId", "EndTimeZoneId"]),
    ],
)
async def test_every_request_version_gets_the_zone_its_shape_calls_for(
    ews: Fixture, version: str, zone_elements: list[str]
) -> None:
    _factory, client = ews
    created = await _replay_create(client, "exchangesync844-createitem-allday-london.req.xml")

    item = await _get(_as(client, version), _item_id(created))

    assert [n for n in _names(item) if "TimeZone" in n] == zone_elements
    assert _text(item, "Start") == "2026-10-21T23:00:00Z"  # the instants do not depend on the shape
    if version.startswith("Exchange2013"):
        assert _zone_id(item, "StartTimeZoneId") == "GMT Standard Time"
        assert _zone_id(item, "EndTimeZoneId") == "GMT Standard Time"
    if version == "Exchange2007_SP1":
        meeting_zone = item.find(_t("MeetingTimeZone"))
        assert meeting_zone is not None and meeting_zone.get("TimeZoneName") == "GMT Standard Time"


async def test_idonly_with_the_zone_properties_the_mac_asks_for(ews: Fixture) -> None:
    """The Mac's GetItem asks IdOnly + calendar:StartTimeZone / EndTimeZone; it used to get
    neither for an all-day event."""
    _factory, client = ews
    created = await _replay_create(client, "exchangesync844-createitem-allday-london.req.xml")
    mac = _as(client, "Exchange2013_SP1")
    body = (
        "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape><t:AdditionalProperties>"
        '<t:FieldURI FieldURI="calendar:Start"/><t:FieldURI FieldURI="calendar:End"/>'
        '<t:FieldURI FieldURI="calendar:IsAllDayEvent"/>'
        '<t:FieldURI FieldURI="calendar:OriginalStart"/>'
        '<t:FieldURI FieldURI="calendar:StartTimeZone"/>'
        '<t:FieldURI FieldURI="calendar:EndTimeZone"/>'
        "</t:AdditionalProperties></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{_item_id(created)}"/></m:ItemIds></m:GetItem>'
    )
    response = await mac.call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    item = _item(message)
    assert _names(item) == [
        "ItemId",
        "Start",
        "End",
        "OriginalStart",
        "IsAllDayEvent",
        "StartTimeZone",
        "EndTimeZone",
    ]
    assert _text(item, "Start") == "2026-10-21T23:00:00Z"
    assert _text(item, "OriginalStart") == "2026-10-21T23:00:00Z"


# --------------------------------------------------------------------------- #
# Writing: whatever the client names, the dates are what is kept
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("zones", "start", "end", "stored_zone"),
    [
        # a zone and its own local midnights (what the Mac sends)
        (NEW_YORK_ZONES, "2026-10-22T04:00:00Z", "2026-10-23T04:00:00Z", "Eastern Standard Time"),
        # Tokyo is nine hours east: its 22 October starts on the 21st in UTC
        (
            '<t:StartTimeZone Id="Tokyo Standard Time"/><t:EndTimeZone Id="Tokyo Standard Time"/>',
            "2026-10-21T15:00:00Z",
            "2026-10-22T15:00:00Z",
            "Tokyo Standard Time",
        ),
        # no zone anywhere: UTC midnights are the dates themselves (what a Mac sends in UTC)
        ("", "2026-10-22T00:00:00Z", "2026-10-23T00:00:00Z", None),
        # no zone, but the client's own local midnight: the nearest midnight is the day it means
        ("", "2026-10-21T23:00:00Z", "2026-10-22T23:00:00Z", None),
        ("", "2026-10-22T04:00:00Z", "2026-10-23T04:00:00Z", None),
        # an offset instead of Z
        (
            LONDON_ZONES,
            "2026-10-22T00:00:00+01:00",
            "2026-10-23T00:00:00+01:00",
            "GMT Standard Time",
        ),
        # bare dates
        (LONDON_ZONES, "2026-10-22", "2026-10-23", "GMT Standard Time"),
    ],
)
async def test_an_all_day_create_keeps_the_date_whatever_instants_name_it(
    ews: Fixture, zones: str, start: str, end: str, stored_zone: str | None
) -> None:
    factory, client = ews
    item_id = await _create(_as(client), _london(start, end, zones=zones))

    assert _stored(factory, item_id, START_KEY) == "20261022T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261023T000000Z"
    blob = _stored(factory, item_id, TIMEZONE_KEY)
    if stored_zone is None:
        assert blob is None
    else:
        zone = zone_from_blob(blob or "")
        assert zone is not None and identify(zone, 2026).id == stored_zone


async def test_a_zone_less_all_day_create_in_a_time_zone_context_is_local_to_it(
    ews: Fixture,
) -> None:
    """Naive local midnights and a TimeZoneContext header: the day is the one in the context."""
    factory, client = ews
    context = (
        '<t:TimeZoneContext><t:TimeZoneDefinition Id="Pacific Standard Time"/></t:TimeZoneContext>'
    )
    item_id = await _create(
        _as(client),
        "<t:Subject>Day</t:Subject><t:Start>2026-10-22T00:00:00</t:Start>"
        "<t:End>2026-10-23T00:00:00</t:End><t:IsAllDayEvent>true</t:IsAllDayEvent>",
        header_xml=context,
    )
    assert _stored(factory, item_id, START_KEY) == "20261022T000000Z"
    zone = zone_from_blob(_stored(factory, item_id, TIMEZONE_KEY) or "")
    assert zone is not None and identify(zone, 2026).id == "Pacific Standard Time"
    item = await _get(_as(client), item_id)
    assert _text(item, "Start") == "2026-10-22T07:00:00Z"  # PDT: local midnight is 07:00Z
    assert _zone_id(item, "StartTimeZone") == "Pacific Standard Time"


@pytest.mark.parametrize("end", ["2026-10-22T23:00:00Z", "2026-10-21T00:00:00Z"])
async def test_an_all_day_end_that_is_not_after_the_start_is_one_day(
    ews: Fixture, end: str
) -> None:
    factory, client = ews
    item_id = await _create(_as(client), _london("2026-10-21T23:00:00Z", end))
    assert _stored(factory, item_id, START_KEY) == "20261022T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261023T000000Z"


async def test_an_all_day_create_with_no_end_is_one_day(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _create(
        _as(client),
        "<t:Subject>Day</t:Subject><t:Start>2026-10-21T23:00:00Z</t:Start>"
        f"<t:IsAllDayEvent>true</t:IsAllDayEvent>{LONDON_ZONES}",
    )
    assert _stored(factory, item_id, END_KEY) == "20261023T000000Z"


async def test_a_multi_day_all_day_create_keeps_every_day(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _create(_as(client), _london("2026-10-21T23:00:00Z", "2026-10-25T00:00:00Z"))
    assert _stored(factory, item_id, START_KEY) == "20261022T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261025T000000Z"  # the 22nd, 23rd and 24th
    item = await _get(_as(client), item_id)
    assert _text(item, "End") == "2026-10-24T23:00:00Z"


async def test_a_timed_event_is_not_touched_by_the_all_day_model(ews: Fixture) -> None:
    """The Mac's captured timed create (same zones, IsAllDayEvent false) stores its instants."""
    factory, client = ews
    created = await _replay_create(client, "exchangesync844-createitem-timed-london.req.xml")
    item_id = _item_id(created)
    assert _stored(factory, item_id, START_KEY) == "20261022T140000Z"
    assert _stored(factory, item_id, END_KEY) == "20261022T143000Z"
    item = await _get(_as(client), item_id)
    assert _text(item, "Start") == "2026-10-22T14:00:00Z"
    assert _zone_id(item, "StartTimeZone") == "GMT Standard Time"


async def test_the_series_range_of_an_all_day_create_is_dates(ews: Fixture) -> None:
    """A weekly all-day series ending on a date: the date is the last day, in no zone."""
    factory, client = ews
    item_id = await _create(
        _as(client),
        "<t:Subject>Chores</t:Subject><t:Start>2026-10-17T23:00:00Z</t:Start>"
        "<t:End>2026-10-18T23:00:00Z</t:End><t:IsAllDayEvent>true</t:IsAllDayEvent>"
        "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
        "<t:DaysOfWeek>Sunday</t:DaysOfWeek></t:WeeklyRecurrence>"
        "<t:EndDateRecurrence><t:StartDate>2026-10-18Z</t:StartDate>"
        f"<t:EndDate>2026-11-08Z</t:EndDate></t:EndDateRecurrence></t:Recurrence>{LONDON_ZONES}",
    )
    assert _stored(factory, item_id, START_KEY) == "20261018T000000Z"
    recurrence = _stored(factory, item_id, "eas:Calendar:_recurrence") or ""
    assert '"until": "20261108T000000Z"' in recurrence


# --------------------------------------------------------------------------- #
# Reading things that have no zone, and things made on the phone
# --------------------------------------------------------------------------- #


async def test_an_all_day_event_with_no_zone_is_served_in_utc_and_says_so(ews: Fixture) -> None:
    """An iPhone's all-day event names no zone: its dates are UTC midnights, in zone UTC."""
    _factory, client = ews
    item_id = _seed(
        _factory,
        {START_KEY: "20261025T000000Z", END_KEY: "20261026T000000Z", ALL_DAY_KEY: "1"},
    )
    for version, expected in (
        ("Exchange2007_SP1", ["MeetingTimeZone"]),
        ("Exchange2010", ["StartTimeZone", "EndTimeZone"]),
        ("Exchange2013_SP1", ["StartTimeZone", "EndTimeZone", "StartTimeZoneId", "EndTimeZoneId"]),
    ):
        item = await _get(_as(client, version), item_id)
        assert _text(item, "Start") == "2026-10-25T00:00:00Z"
        assert _text(item, "End") == "2026-10-26T00:00:00Z"
        assert [n for n in _names(item) if "TimeZone" in n] == expected
    modern = await _get(_as(client, "Exchange2013_SP1"), item_id)
    assert _zone_id(modern, "StartTimeZone") == "UTC"
    assert _zone_id(modern, "StartTimeZoneId") == "UTC"


async def test_a_timed_event_with_no_zone_is_in_utc_too(ews: Fixture) -> None:
    """UTC is a zone, and Exchange serves it."""
    factory, client = ews
    item_id = _seed(factory, {START_KEY: "20261025T090000Z", END_KEY: "20261025T100000Z"})
    item = await _get(_as(client, "Exchange2013_SP1"), item_id)
    assert _text(item, "Start") == "2026-10-25T09:00:00Z"
    assert _zone_id(item, "StartTimeZone") == "UTC"
    assert _zone_id(item, "EndTimeZoneId") == "UTC"


async def test_an_all_day_event_made_on_the_phone_with_a_zone_blob_is_served_in_that_zone(
    ews: Fixture,
) -> None:
    """A phone that DID send a zone with its all-day event (a timed event made all-day keeps it):
    EWS shows its local midnights."""
    factory, client = ews
    item_id = _seed(
        factory,
        {
            START_KEY: "20261022T000000Z",
            END_KEY: "20261023T000000Z",
            ALL_DAY_KEY: "1",
            TIMEZONE_KEY: encode_timezone("Europe/London", year=2026),
        },
    )
    item = await _get(_as(client), item_id)
    assert _text(item, "Start") == "2026-10-21T23:00:00Z"
    assert _text(item, "End") == "2026-10-22T23:00:00Z"
    assert _zone_id(item, "StartTimeZone") == "GMT Standard Time"


# --------------------------------------------------------------------------- #
# Updating
# --------------------------------------------------------------------------- #


async def _london_all_day(client: TestClient) -> str:
    created = await _replay_create(client, "exchangesync844-createitem-allday-london.req.xml")
    return _item_id(created)


async def test_the_mac_moves_an_all_day_event_with_start_and_end_instants(ews: Fixture) -> None:
    """The Mac's UpdateItem shape (``calendar:Start`` + ``calendar:End`` and nothing else), on an
    all-day event: local midnights in the stored zone are the new dates."""
    factory, client = ews
    item_id = await _london_all_day(client)
    mac = _as(client, "Exchange2010")

    (updated,) = await mac.update_item(
        item_id,
        {"calendar:Start": "2026-10-24T23:00:00Z", "calendar:End": "2026-10-25T23:00:00Z"},
    )

    assert updated.get("ResponseClass") == "Success"
    assert _stored(factory, item_id, START_KEY) == "20261025T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261026T000000Z"
    assert _stored(factory, item_id, ALL_DAY_KEY) == "1"
    assert _stored(factory, item_id, TIMEZONE_KEY) is not None  # the zone stays
    item = await _get(mac, item_id)
    assert _text(item, "Start") == "2026-10-24T23:00:00Z"
    assert _text(item, "End") == "2026-10-26T00:00:00Z"  # the 25-hour day


async def test_a_start_only_update_of_an_all_day_event_keeps_the_end_date_if_it_is_still_after(
    ews: Fixture,
) -> None:
    factory, client = ews
    item_id = _seed(
        factory,
        {
            START_KEY: "20261022T000000Z",
            END_KEY: "20261026T000000Z",
            ALL_DAY_KEY: "1",
            TIMEZONE_KEY: encode_timezone("Europe/London", year=2026),
        },
    )
    mac = _as(client)

    await mac.update_item(item_id, {"calendar:Start": "2026-10-22T23:00:00Z"})  # the 23rd
    assert _stored(factory, item_id, START_KEY) == "20261023T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261026T000000Z"

    await mac.update_item(item_id, {"calendar:Start": "2026-10-26T23:00:00Z"})  # past the end
    assert _stored(factory, item_id, START_KEY) == "20261027T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261028T000000Z"  # a one-day event


async def test_moving_a_zone_less_all_day_event_with_the_clients_own_midnights(
    ews: Fixture,
) -> None:
    """An event no zone was ever named for (an iPhone's) moved from a Mac in New York: the Mac
    sends its own local midnights (04:00Z), which are the day it means."""
    factory, client = ews
    item_id = _seed(
        factory, {START_KEY: "20261022T000000Z", END_KEY: "20261023T000000Z", ALL_DAY_KEY: "1"}
    )
    await _as(client).update_item(
        item_id, {"calendar:Start": "2026-10-24T04:00:00Z", "calendar:End": "2026-10-25T04:00:00Z"}
    )
    assert _stored(factory, item_id, START_KEY) == "20261024T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261025T000000Z"


async def test_setting_a_zone_on_an_all_day_event_is_stored_and_the_dates_stay(
    ews: Fixture,
) -> None:
    """It used to be accepted and discarded; the zone is what the instants are spelled in."""
    factory, client = ews
    item_id = _seed(
        factory, {START_KEY: "20261022T000000Z", END_KEY: "20261023T000000Z", ALL_DAY_KEY: "1"}
    )
    mac = _as(client, "Exchange2010")

    (updated,) = await mac.update_item(
        item_id, {}, set_xml={"calendar:StartTimeZone": '<t:StartTimeZone Id="GMT Standard Time"/>'}
    )

    assert updated.get("ResponseClass") == "Success"
    assert _stored(factory, item_id, START_KEY) == "20261022T000000Z"
    zone = zone_from_blob(_stored(factory, item_id, TIMEZONE_KEY) or "")
    assert zone is not None and identify(zone, 2026).id == "GMT Standard Time"
    item = await _get(mac, item_id)
    assert _text(item, "Start") == "2026-10-21T23:00:00Z"


async def test_a_timed_event_made_all_day_with_its_new_times(ews: Fixture) -> None:
    """Toggling IsAllDayEvent on the usual way: with the all-day Start / End the client computed."""
    factory, client = ews
    created = await _replay_create(client, "exchangesync844-createitem-timed-london.req.xml")
    item_id = _item_id(created)
    mac = _as(client)

    await mac.update_item(
        item_id,
        {
            "calendar:IsAllDayEvent": "true",
            "calendar:Start": "2026-10-21T23:00:00Z",
            "calendar:End": "2026-10-22T23:00:00Z",
        },
    )

    assert _stored(factory, item_id, ALL_DAY_KEY) == "1"
    assert _stored(factory, item_id, START_KEY) == "20261022T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261023T000000Z"
    zone = zone_from_blob(_stored(factory, item_id, TIMEZONE_KEY) or "")
    assert zone is not None and identify(zone, 2026).id == "GMT Standard Time"  # kept
    item = await _get(mac, item_id)
    assert (_text(item, "Start"), _text(item, "End")) == (
        "2026-10-21T23:00:00Z",
        "2026-10-22T23:00:00Z",
    )


async def test_a_timed_event_made_all_day_with_no_new_times_takes_its_day(ews: Fixture) -> None:
    """The toggle alone: the 22nd 15:00-15:30 London becomes the whole of the 22nd."""
    factory, client = ews
    created = await _replay_create(client, "exchangesync844-createitem-timed-london.req.xml")
    item_id = _item_id(created)  # 22 Oct 14:00Z-14:30Z = 15:00-15:30 BST

    await _as(client).update_item(item_id, {"calendar:IsAllDayEvent": "true"})

    assert _stored(factory, item_id, START_KEY) == "20261022T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261023T000000Z"


async def test_an_all_day_event_made_timed_with_no_new_times_keeps_midnight_to_midnight(
    ews: Fixture,
) -> None:
    """Toggled off alone: the event keeps the hours it was shown (local midnight to local
    midnight), not two UTC midnights."""
    factory, client = ews
    item_id = await _london_all_day(client)

    await _as(client).update_item(item_id, {"calendar:IsAllDayEvent": "false"})

    assert _stored(factory, item_id, ALL_DAY_KEY) == "0"
    assert _stored(factory, item_id, START_KEY) == "20261021T230000Z"
    assert _stored(factory, item_id, END_KEY) == "20261022T230000Z"
    assert _stored(factory, item_id, TIMEZONE_KEY) is not None


async def test_an_all_day_event_made_timed_with_new_times_takes_them(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _london_all_day(client)

    await _as(client).update_item(
        item_id,
        {
            "calendar:IsAllDayEvent": "false",
            "calendar:Start": "2026-10-22T09:00:00Z",
            "calendar:End": "2026-10-22T10:00:00Z",
        },
    )

    assert _stored(factory, item_id, START_KEY) == "20261022T090000Z"
    assert _stored(factory, item_id, END_KEY) == "20261022T100000Z"


async def test_a_toggle_to_all_day_and_back_round_trips_the_day(ews: Fixture) -> None:
    factory, client = ews
    item_id = await _london_all_day(client)
    mac = _as(client)

    await mac.update_item(item_id, {"calendar:IsAllDayEvent": "false"})
    await mac.update_item(item_id, {"calendar:IsAllDayEvent": "true"})

    assert _stored(factory, item_id, START_KEY) == "20261022T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261023T000000Z"


async def test_deleting_the_zone_of_an_all_day_event_leaves_it_in_utc(ews: Fixture) -> None:
    factory, client = ews
    item_id = _seed(
        factory,
        {
            START_KEY: "20261022T000000Z",
            END_KEY: "20261023T000000Z",
            ALL_DAY_KEY: "1",
            TIMEZONE_KEY: encode_timezone("Europe/London", year=2026),
        },
    )
    mac = _as(client, "Exchange2010")

    (updated,) = await mac.update_item(item_id, {}, delete_fields=["calendar:StartTimeZone"])

    assert updated.get("ResponseClass") == "Success"
    assert _stored(factory, item_id, TIMEZONE_KEY) is None
    assert _stored(factory, item_id, START_KEY) == "20261022T000000Z"
    item = await _get(mac, item_id)
    assert _text(item, "Start") == "2026-10-22T00:00:00Z"  # the same date, in UTC now
    assert _zone_id(item, "StartTimeZone") == "UTC"


# --------------------------------------------------------------------------- #
# Rows from before the model: they keep working
# --------------------------------------------------------------------------- #

APPLE_ZONE = "ews:xprop:|A7B529B5-4B75-47A7-A24F-20743D6C55CD||CalendarTimeZone|"


async def test_a_legacy_mac_all_day_row_is_served_exactly_as_it_always_was(ews: Fixture) -> None:
    """Stored before the model: the Mac's own local-midnight instants, no zone -- but the Mac's own
    record of its zone beside them. The Mac reads the same instants, now with the zone named."""
    factory, client = ews
    item_id = _seed(
        factory,
        {
            START_KEY: "20261021T230000Z",
            END_KEY: "20261022T230000Z",
            ALL_DAY_KEY: "1",
            APPLE_ZONE: "Europe/London",
        },
    )
    item = await _get(_as(client), item_id)
    assert _text(item, "Start") == "2026-10-21T23:00:00Z"
    assert _text(item, "End") == "2026-10-22T23:00:00Z"
    assert _zone_id(item, "StartTimeZone") == "GMT Standard Time"


async def test_a_legacy_all_day_row_with_no_zone_record_is_the_date_in_utc(ews: Fixture) -> None:
    factory, client = ews
    item_id = _seed(
        factory,
        {START_KEY: "20261021T230000Z", END_KEY: "20261022T230000Z", ALL_DAY_KEY: "1"},
    )
    item = await _get(_as(client), item_id)
    assert _text(item, "Start") == "2026-10-22T00:00:00Z"  # the nearest midnight: the 22nd
    assert _text(item, "End") == "2026-10-23T00:00:00Z"
    assert _zone_id(item, "StartTimeZone") == "UTC"


async def test_a_legacy_all_day_row_is_moved_by_the_mac_like_any_other(ews: Fixture) -> None:
    factory, client = ews
    item_id = _seed(
        factory,
        {
            START_KEY: "20261021T230000Z",
            END_KEY: "20261022T230000Z",
            ALL_DAY_KEY: "1",
            APPLE_ZONE: "Europe/London",
        },
    )
    await _as(client).update_item(
        item_id, {"calendar:Start": "2026-10-24T23:00:00Z", "calendar:End": "2026-10-25T23:00:00Z"}
    )
    assert _stored(factory, item_id, START_KEY) == "20261025T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261026T000000Z"


# --------------------------------------------------------------------------- #
# Calendar view and free/busy: the day the zone has
# --------------------------------------------------------------------------- #


async def _view(client: TestClient, start: str, end: str) -> list[Element]:
    body = (
        '<m:FindItem Traversal="Shallow"><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>'
        '<t:AdditionalProperties><t:FieldURI FieldURI="calendar:Start"/>'
        '<t:FieldURI FieldURI="calendar:End"/></t:AdditionalProperties></m:ItemShape>'
        f'<m:CalendarView StartDate="{start}" EndDate="{end}"/>'
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="calendar"/></m:ParentFolderIds>'
        "</m:FindItem>"
    )
    response = await _as(client).call(body)
    message = response.find(f"{_m('ResponseMessages')}/{_m('FindItemResponseMessage')}")
    assert message is not None and message.get("ResponseClass") == "Success"
    root = message.find(_m("RootFolder"))
    assert root is not None
    items = root.find(_t("Items"))
    return list(items) if items is not None else []


@pytest.mark.parametrize(
    ("start", "end", "present"),
    [
        ("2026-10-21T20:00:00Z", "2026-10-21T22:59:00Z", False),  # before London's 22nd begins
        ("2026-10-21T20:00:00Z", "2026-10-21T23:30:00Z", True),  # ...which it overlaps from 23:00Z
        ("2026-10-22T22:00:00Z", "2026-10-22T23:00:00Z", True),
        ("2026-10-22T23:00:00Z", "2026-10-23T05:00:00Z", False),  # after the 22nd has ended
    ],
)
async def test_a_calendar_view_places_an_all_day_event_on_the_days_its_zone_has(
    ews: Fixture, start: str, end: str, present: bool
) -> None:
    _factory, client = ews
    await _london_all_day(client)

    rows = await _view(client, start, end)

    assert len(rows) == (1 if present else 0)
    if present:
        assert _text(rows[0], "Start") == "2026-10-21T23:00:00Z"
        assert _text(rows[0], "End") == "2026-10-22T23:00:00Z"


async def test_free_busy_blocks_the_zones_day_not_the_utc_one(ews: Fixture) -> None:
    factory, client = ews
    await _london_all_day(client)
    with session_scope(factory) as session:
        folder = session.scalar(
            select(Folder).where(Folder.special_role == SpecialFolder.CALENDAR.value)
        )
        assert folder is not None
        assert busy_events(session, folder, None, None) == [
            ("2026-10-21T23:00:00Z", "2026-10-22T23:00:00Z", "Busy")
        ]


# --------------------------------------------------------------------------- #
# A series: its end is a date
# --------------------------------------------------------------------------- #

WEEKLY_NO_END = (
    "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
    "<t:DaysOfWeek>Sunday</t:DaysOfWeek></t:WeeklyRecurrence><t:NoEndRecurrence>"
    "<t:StartDate>2026-10-18Z</t:StartDate></t:NoEndRecurrence></t:Recurrence>"
)
WEEKLY_TO_8_NOV = (
    "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
    "<t:DaysOfWeek>Sunday</t:DaysOfWeek></t:WeeklyRecurrence><t:EndDateRecurrence>"
    "<t:StartDate>2026-10-18Z</t:StartDate><t:EndDate>2026-11-08Z</t:EndDate>"
    "</t:EndDateRecurrence></t:Recurrence>"
)


async def test_an_all_day_series_cut_off_over_ews_ends_on_that_date(ews: Fixture) -> None:
    """UpdateItem with an EndDateRecurrence on an all-day series (macOS's "this and all future
    events" shape): the stored end is the date, not the end of the day in the zone."""
    factory, client = ews
    mac = _as(client)
    item_id = await _create(
        mac,
        "<t:Subject>Chores</t:Subject><t:Start>2026-10-17T23:00:00Z</t:Start>"
        "<t:End>2026-10-18T23:00:00Z</t:End><t:IsAllDayEvent>true</t:IsAllDayEvent>"
        f"{WEEKLY_NO_END}{LONDON_ZONES}",
    )

    (updated,) = await mac.update_item(
        item_id, {}, set_xml={"calendar:Recurrence": WEEKLY_TO_8_NOV}
    )

    assert updated.get("ResponseClass") == "Success"
    assert '"until": "20261108T000000Z"' in (
        _stored(factory, item_id, "eas:Calendar:_recurrence") or ""
    )
    item = await _get(mac, item_id)
    end = item.find(f"{_t('Recurrence')}/{_t('EndDateRecurrence')}/{_t('EndDate')}")
    assert end is not None and end.text == "2026-11-08Z"


async def test_find_item_orders_all_day_events_by_their_instants(ews: Fixture) -> None:
    """Two all-day events on the same date: London's starts an hour earlier on the wire (23:00Z
    the night before) than the phone-made one whose zone is UTC, so ``calendar:Start`` orders
    them that way -- not as the two equal stored dates."""
    factory, client = ews
    _seed(
        factory,
        {START_KEY: "20261022T000000Z", END_KEY: "20261023T000000Z", ALL_DAY_KEY: "1"},
        subject="A phone's (UTC)",
    )
    _seed(
        factory,
        {
            START_KEY: "20261022T000000Z",
            END_KEY: "20261023T000000Z",
            ALL_DAY_KEY: "1",
            TIMEZONE_KEY: encode_timezone("Europe/London", year=2026),
        },
        subject="The Mac's (London)",
    )
    mac = _as(client)

    (message,) = await mac.find_item(
        "calendar", shape="AllProperties", sort_order=[("calendar:Start", "Ascending")]
    )

    root = message.find(_m("RootFolder"))
    assert root is not None
    items = root.find(_t("Items"))
    assert items is not None
    assert [_text(i, "Subject") for i in items] == ["The Mac's (London)", "A phone's (UTC)"]


async def test_the_macs_captured_update_shape_moves_an_all_day_event(ews: Fixture) -> None:
    """The Mac's UpdateItem of 2026-10-14 (``calendar:Start`` and ``calendar:End`` in two
    SetItemFields, ConflictResolution AutoResolve, SendToNone), verbatim but for the item and the
    two instants -- here the local midnights of Saturday 24 October, the day before the clocks
    go back."""
    factory, client = ews
    item_id = await _london_all_day(client)
    (message,) = await _as(client).get_item(item_id)  # (a current ChangeKey is what a client holds)
    id_node = _item(message).find(_t("ItemId"))
    assert id_node is not None
    change_key = id_node.get("ChangeKey")
    text = (FIXTURES / "exchangesync844-updateitem-start-end.req.xml").read_text("utf-8")
    text = re.sub(
        r'<t:ItemId Id="[^"]*" ChangeKey="[^"]*"/>',
        f'<t:ItemId Id="{item_id}" ChangeKey="{change_key}"/>',
        text,
    )
    text = text.replace("2026-10-21T08:00:00Z", "2026-10-23T23:00:00Z")
    text = text.replace("2026-10-21T09:30:00Z", "2026-10-24T23:00:00Z")

    operation = await _post(client, text)

    response = operation.find(f"{_m('ResponseMessages')}/{_m('UpdateItemResponseMessage')}")
    assert response is not None and response.get("ResponseClass") == "Success"
    assert _stored(factory, item_id, START_KEY) == "20261024T000000Z"
    assert _stored(factory, item_id, END_KEY) == "20261025T000000Z"


async def test_a_legacy_series_is_read_as_stored_until_it_is_repaired(ews: Fixture) -> None:
    """A series from before the model: its occurrences were stepped from the stored instants, so
    nothing may move them -- not the zone the Mac recorded, not the nearest-midnight reading --
    until ``pyexchange-admin repair-all-day`` moves the whole series at once."""
    from pyexchangeserver.content.recurrence import Recurrence

    factory, client = ews
    weekly = Recurrence(type=1, interval=1, day_of_week=1, occurrences=4, first_day_of_week=0)
    item_id = _seed(
        factory,
        {
            START_KEY: "20261017T230000Z",
            END_KEY: "20261018T230000Z",
            ALL_DAY_KEY: "1",
            APPLE_ZONE: "Europe/London",
            "eas:Calendar:_recurrence": weekly.to_json(),
        },
        subject="Legacy series",
    )
    mac = _as(client)

    item = await _get(mac, item_id)

    assert (_text(item, "Start"), _text(item, "End")) == (
        "2026-10-17T23:00:00Z",
        "2026-10-18T23:00:00Z",
    )
    assert _zone_id(item, "StartTimeZone") == "GMT Standard Time"


LONDON_MEETING_TZ = (
    '<t:MeetingTimeZone TimeZoneName="GMT Standard Time"><t:BaseOffset>PT0S</t:BaseOffset>'
    "<t:Standard><t:Offset>PT0S</t:Offset><t:RelativeYearlyRecurrence>"
    "<t:DaysOfWeek>Sunday</t:DaysOfWeek><t:DayOfWeekIndex>Last</t:DayOfWeekIndex>"
    "<t:Month>October</t:Month></t:RelativeYearlyRecurrence><t:Time>02:00:00</t:Time></t:Standard>"
    "<t:Daylight><t:Offset>-PT1H</t:Offset><t:RelativeYearlyRecurrence>"
    "<t:DaysOfWeek>Sunday</t:DaysOfWeek><t:DayOfWeekIndex>Last</t:DayOfWeekIndex>"
    "<t:Month>March</t:Month></t:RelativeYearlyRecurrence><t:Time>01:00:00</t:Time></t:Daylight>"
    "</t:MeetingTimeZone>"
)


async def test_an_exchange_2007_all_day_create_names_its_zone_by_meeting_time_zone(
    ews: Fixture,
) -> None:
    factory, client = ews
    item_id = await _create(
        _as(client, "Exchange2007_SP1"),
        "<t:Subject>Day</t:Subject><t:Start>2026-10-21T23:00:00Z</t:Start>"
        "<t:End>2026-10-22T23:00:00Z</t:End><t:IsAllDayEvent>true</t:IsAllDayEvent>"
        f"{LONDON_MEETING_TZ}",
    )
    assert _stored(factory, item_id, START_KEY) == "20261022T000000Z"
    zone = zone_from_blob(_stored(factory, item_id, TIMEZONE_KEY) or "")
    assert zone is not None and identify(zone, 2026).id == "GMT Standard Time"
    item = await _get(_as(client, "Exchange2007_SP1"), item_id)
    assert _text(item, "Start") == "2026-10-21T23:00:00Z"
    assert [n for n in _names(item) if "TimeZone" in n] == ["MeetingTimeZone"]
