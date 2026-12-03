"""EWS calendar time zones end to end: parse on CreateItem/UpdateItem, emit by RequestServerVersion.

Covers ``t:MeetingTimeZone`` (what macOS sends: ``RequestServerVersion Exchange2007_SP1``),
``t:StartTimeZone``/``t:EndTimeZone`` (2010+), ``t:StartTimeZoneId``/``t:EndTimeZoneId`` (2013+),
the ``t:TimeZoneContext`` header, the writable FieldURIs, and the downstream effects: the EAS
serializer emits the same stored blob, and an EWS-created recurring meeting's iMIP carries a
real TZID + VTIMEZONE. Every response is also XSD-validated (and element-order checked) by the
suite-wide hook.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from email import message_from_bytes
from email.policy import default as default_policy
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.calzone import identify, zone_from_blob
from pyexchangeserver.content.tzblob import encode_timezone, utc_blob
from pyexchangeserver.content.wintz import TimeZoneRules, TransitionRule, decode_timezone_blob
from pyexchangeserver.eas.dataclasses.calendar import CALENDAR, RECURRENCE_KEY
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.fieldmaps import PT_UNICODE
from pyexchangeserver.ews.items import decode_item_id, encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.timezones import definition_xml
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

TIMEZONE_KEY = "eas:Calendar:Timezone"

LONDON = TimeZoneRules(
    bias=0,
    standard_bias=0,
    daylight_bias=-60,
    standard_date=TransitionRule(month=10, day_of_week=0, week=5, hour=2, minute=0),
    daylight_date=TransitionRule(month=3, day_of_week=0, week=5, hour=1, minute=0),
)
PACIFIC = TimeZoneRules(
    bias=480,
    standard_bias=0,
    daylight_bias=-60,
    standard_date=TransitionRule(month=11, day_of_week=0, week=1, hour=2, minute=0),
    daylight_date=TransitionRule(month=3, day_of_week=0, week=2, hour=2, minute=0),
)
EASTERN = decode_timezone_blob(encode_timezone("America/New_York", year=2026))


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


def _as(client: TestClient, version: str) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw", version=version)


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _single_item(message: Element) -> Element:
    items = message.find(_m("Items"))
    assert items is not None
    item = next(iter(items), None)
    assert item is not None
    return item


def _item_id(item: Element) -> str:
    node = item.find(_t("ItemId"))
    assert node is not None and node.get("Id")
    return node.get("Id") or ""


def _children(item: Element) -> list[str]:
    return [_local(child.tag) for child in item]


def _text(parent: Element, tag: str) -> str:
    node = parent.find(_t(tag))
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _stored(factory: sessionmaker[Session], item_id: str, key: str) -> str | None:
    with session_scope(factory) as session:
        decoded = decode_item_id(item_id)
        assert decoded is not None
        item = session.scalar(
            select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1])
        )
        assert item is not None
        return next((p.value_text for p in item.properties if p.prop_key == key), None)


def _stored_rules(factory: sessionmaker[Session], item_id: str) -> TimeZoneRules:
    blob = _stored(factory, item_id, TIMEZONE_KEY)
    assert blob is not None
    return decode_timezone_blob(blob)


def _seed_event(
    factory: sessionmaker[Session], props: dict[str, str], subject: str = "Seeded"
) -> str:
    """An appointment as the EAS path stores it (an iPhone-made event); returns its ItemId."""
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


# --------------------------------------------------------------------------- #
# Wire fragments
# --------------------------------------------------------------------------- #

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
LONDON_ZONES = '<t:StartTimeZone Id="GMT Standard Time"/><t:EndTimeZone Id="GMT Standard Time"/>'
WEEKLY_MONDAY = (
    "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
    "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence>"
    "<t:NoEndRecurrence><t:StartDate>2026-07-13Z</t:StartDate></t:NoEndRecurrence></t:Recurrence>"
)
START, END = "2026-07-13T09:00:00Z", "2026-07-13T10:00:00Z"  # 10:00-11:00 BST


async def _create(
    client: EwsClient,
    *,
    zone_xml: str = "",
    zone_id_xml: str = "",
    recurrence_xml: str = "",
    header_xml: str = "",
    start: str = START,
    end: str = END,
    subject: str = "Zoned",
    required: Sequence[str] = (),
    allow_new_time_proposal: bool | None = None,
) -> Element:
    (message,) = await client.create_calendar_meeting(
        subject,
        start,
        end,
        send_meeting_invitations="SendToNone",
        zone_xml=zone_xml,
        zone_id_xml=zone_id_xml,
        recurrence_xml=recurrence_xml,
        header_xml=header_xml,
        required=required,
        allow_new_time_proposal=allow_new_time_proposal,
    )
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    return message


def _attr(item: Element, child: str, attribute: str) -> str | None:
    node = item.find(_t(child))
    assert node is not None, f"missing <{child}>"
    return node.get(attribute)


async def _get(client: EwsClient, item_id: str) -> Element:
    (message,) = await client.get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    return _single_item(message)


# --------------------------------------------------------------------------- #
# MeetingTimeZone (Exchange2007_SP1 — what macOS sends)
# --------------------------------------------------------------------------- #


async def test_meeting_timezone_is_stored_and_echoed_as_meeting_timezone(ews: Fixture) -> None:
    factory, client = ews
    mac = _as(client, "Exchange2007_SP1")
    item_id = _item_id(_single_item(await _create(mac, zone_xml=LONDON_MEETING_TZ)))

    assert _stored_rules(factory, item_id) == LONDON  # a London blob, in the EAS key
    blob = _stored(factory, item_id, TIMEZONE_KEY)
    zone = zone_from_blob(blob or "")
    assert zone is not None and zone.name == "GMT Standard Time"
    # The item datetimes stay UTC.
    stored_start = _stored(factory, item_id, "eas:Calendar:StartTime")
    assert stored_start == "20260713T090000Z"

    item = await _get(mac, item_id)
    zone_el = item.find(_t("MeetingTimeZone"))
    assert zone_el is not None
    assert zone_el.get("TimeZoneName") == "GMT Standard Time"
    assert [_local(c.tag) for c in zone_el] == ["BaseOffset", "Standard", "Daylight"]
    assert _text(item, "Start") == START
    # A 2007 client is not sent the 2010+/2013+ elements.
    for absent in ("StartTimeZone", "EndTimeZone", "StartTimeZoneId", "EndTimeZoneId"):
        assert item.find(_t(absent)) is None


async def test_meeting_timezone_numbers_alone_build_the_zone(ews: Fixture) -> None:
    """No recognised name: BaseOffset + Standard/Daylight carry the rules."""
    factory, client = ews
    mac = _as(client, "Exchange2007_SP1")
    pacific = (
        '<t:MeetingTimeZone TimeZoneName="Customized Time Zone"><t:BaseOffset>PT8H</t:BaseOffset>'
        "<t:Standard><t:Offset>PT0S</t:Offset><t:RelativeYearlyRecurrence>"
        "<t:DaysOfWeek>Sunday</t:DaysOfWeek><t:DayOfWeekIndex>First</t:DayOfWeekIndex>"
        "<t:Month>November</t:Month></t:RelativeYearlyRecurrence><t:Time>02:00:00</t:Time>"
        "</t:Standard><t:Daylight><t:Offset>-PT1H</t:Offset><t:RelativeYearlyRecurrence>"
        "<t:DaysOfWeek>Sunday</t:DaysOfWeek><t:DayOfWeekIndex>Second</t:DayOfWeekIndex>"
        "<t:Month>March</t:Month></t:RelativeYearlyRecurrence><t:Time>02:00:00</t:Time>"
        "</t:Daylight></t:MeetingTimeZone>"
    )
    item_id = _item_id(_single_item(await _create(mac, zone_xml=pacific)))
    assert _stored_rules(factory, item_id) == PACIFIC
    zone_el = (await _get(mac, item_id)).find(_t("MeetingTimeZone"))
    assert zone_el is not None
    # Recognised by its rules, the zone reads back under its Windows Id.
    assert zone_el.get("TimeZoneName") == "Pacific Standard Time"


# --------------------------------------------------------------------------- #
# StartTimeZone / EndTimeZone / *TimeZoneId (2010+, 2013+)
# --------------------------------------------------------------------------- #


async def test_start_timezone_id_under_2013_echoes_definitions_and_ids_in_schema_order(
    ews: Fixture,
) -> None:
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    item_id = _item_id(
        _single_item(
            await _create(
                modern,
                zone_xml=LONDON_ZONES,
                recurrence_xml=WEEKLY_MONDAY,
                required=["bob@example.net"],
                allow_new_time_proposal=True,
            )
        )
    )
    assert _stored_rules(factory, item_id) == LONDON

    item = await _get(modern, item_id)
    names = _children(item)
    # CalendarItemType sequence: Recurrence < StartTimeZone < EndTimeZone < AllowNewTimeProposal
    # < StartTimeZoneId < EndTimeZoneId (the suite's XSD hook enforces it; pinned here too).
    order = ["Recurrence", "StartTimeZone", "EndTimeZone", "AllowNewTimeProposal"]
    order += ["StartTimeZoneId", "EndTimeZoneId"]
    assert [n for n in names if n in order] == order
    start_zone = item.find(_t("StartTimeZone"))
    assert start_zone is not None
    assert start_zone.get("Id") == "GMT Standard Time"
    assert start_zone.get("Name") == "(UTC+00:00) Dublin, Edinburgh, Lisbon, London"
    assert start_zone.find(_t("Periods")) is not None  # a self-describing definition
    assert _text(item, "StartTimeZoneId") == "GMT Standard Time"
    assert _text(item, "EndTimeZoneId") == "GMT Standard Time"
    assert item.find(_t("MeetingTimeZone")) is None


async def test_the_same_item_reads_by_the_version_the_client_asked_for(ews: Fixture) -> None:
    factory, client = ews
    item_id = _item_id(
        _single_item(await _create(_as(client, "Exchange2013_SP1"), zone_xml=LONDON_ZONES))
    )
    seen = {}
    for version in ("Exchange2007", "Exchange2007_SP1", "Exchange2010_SP2", "Exchange2013"):
        seen[version] = [
            n
            for n in _children(await _get(_as(client, version), item_id))
            if n.endswith(("TimeZone", "TimeZoneId"))
        ]
    assert seen["Exchange2007"] == seen["Exchange2007_SP1"] == ["MeetingTimeZone"]
    assert seen["Exchange2010_SP2"] == ["StartTimeZone", "EndTimeZone"]
    assert seen["Exchange2013"] == [
        "StartTimeZone",
        "EndTimeZone",
        "StartTimeZoneId",
        "EndTimeZoneId",
    ]


async def test_start_timezone_id_only_creates_the_zone(ews: Fixture) -> None:
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    item_id = _item_id(
        _single_item(
            await _create(
                modern,
                zone_id_xml=(
                    "<t:StartTimeZoneId>Eastern Standard Time</t:StartTimeZoneId>"
                    "<t:EndTimeZoneId>Eastern Standard Time</t:EndTimeZoneId>"
                ),
            )
        )
    )
    assert _stored_rules(factory, item_id).bias == 300
    assert _text(await _get(modern, item_id), "StartTimeZoneId") == "Eastern Standard Time"


async def test_inline_definition_for_an_unlisted_zone_is_kept(ews: Fixture) -> None:
    """An Id we cannot resolve but whose Periods/Transitions are inline: use them."""
    factory, client = ews
    invented = TimeZoneRules(  # UTC+02:03, no DST: in no zone table
        bias=-123,
        standard_bias=0,
        daylight_bias=0,
        standard_date=TransitionRule(month=0, day_of_week=0, week=0, hour=0, minute=0),
        daylight_date=TransitionRule(month=0, day_of_week=0, week=0, hour=0, minute=0),
    )
    zone = definition_xml("t:StartTimeZone", "Nepal Custom", "(UTC+02:03) Custom", invented)
    modern = _as(client, "Exchange2013_SP1")
    item_id = _item_id(_single_item(await _create(modern, zone_xml=zone)))
    assert _stored_rules(factory, item_id) == invented
    start_zone = (await _get(modern, item_id)).find(_t("StartTimeZone"))
    assert start_zone is not None and start_zone.get("Id") == "Nepal Custom"
    assert start_zone.find(_t("Periods")) is not None


async def test_an_unknown_zone_id_never_fails_the_create(ews: Fixture) -> None:
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    item_id = _item_id(
        _single_item(await _create(modern, zone_xml='<t:StartTimeZone Id="Mars Standard Time"/>'))
    )
    # Times stay UTC and the Id is echoed back (name only: no invented rules).
    assert _stored(factory, item_id, "eas:Calendar:StartTime") == "20260713T090000Z"
    item = await _get(modern, item_id)
    start_zone = item.find(_t("StartTimeZone"))
    assert start_zone is not None
    assert start_zone.get("Id") == "Mars Standard Time" and len(start_zone) == 0
    assert _text(item, "StartTimeZoneId") == "Mars Standard Time"


@pytest.mark.parametrize(
    "bad_zone",
    [
        "<t:StartTimeZone/>",
        '<t:StartTimeZone Id=""/>',
        "<t:MeetingTimeZone/>",
        '<t:MeetingTimeZone TimeZoneName="Q"><t:BaseOffset>garbage</t:BaseOffset>'
        "</t:MeetingTimeZone>",
        '<t:StartTimeZone Id="Q"><t:Periods><t:Period Bias="x" Id="a"/></t:Periods>'
        "</t:StartTimeZone>",
    ],
)
async def test_garbage_zone_elements_do_not_fail_a_create(ews: Fixture, bad_zone: str) -> None:
    factory, client = ews
    item_id = _item_id(
        _single_item(await _create(_as(client, "Exchange2013_SP1"), zone_xml=bad_zone))
    )
    assert _stored(factory, item_id, "eas:Calendar:StartTime") == "20260713T090000Z"


# --------------------------------------------------------------------------- #
# Zone-less items stay as they were
# --------------------------------------------------------------------------- #


async def test_an_item_with_no_zone_information_is_in_utc_and_says_so(ews: Fixture) -> None:
    """Zone-less items stay as they were in the store (no blob), but the wire names the zone
    they are in: Exchange serves ``UTC`` for them (it used to serve no zone at all)."""
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    item_id = _item_id(_single_item(await _create(modern)))
    assert _stored(factory, item_id, TIMEZONE_KEY) is None
    item = await _get(modern, item_id)
    assert [n for n in _children(item) if "TimeZone" in n] == [
        "StartTimeZone",
        "EndTimeZone",
        "StartTimeZoneId",
        "EndTimeZoneId",
    ]
    assert _attr(item, "StartTimeZone", "Id") == "UTC"


async def test_the_legacy_utc_blob_is_utc_and_an_all_day_event_serves_the_zone_it_holds(
    ews: Fixture,
) -> None:
    """The anonymous UTC blob names ``UTC``. An all-day event that holds a zone (an EAS client's
    blob) serves it with the local midnights of its stored DATE -- it used to serve neither (the
    dates of a floating all-day event are no instants to speak of; X-01 changed that)."""
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    utc = _seed_event(
        factory,
        {"eas:Calendar:StartTime": "20260713T090000Z", "eas:Calendar:EndTime": "20260713T100000Z",
         TIMEZONE_KEY: utc_blob()},
    )  # fmt: skip
    all_day = _seed_event(
        factory,
        {
            "eas:Calendar:StartTime": "20260713T000000Z",
            "eas:Calendar:EndTime": "20260714T000000Z",
            "eas:Calendar:AllDayEvent": "1",
            TIMEZONE_KEY: encode_timezone("America/Los_Angeles", year=2026),
        },
    )
    item = await _get(modern, utc)
    assert _attr(item, "StartTimeZone", "Id") == "UTC"
    item = await _get(modern, all_day)
    assert _attr(item, "StartTimeZone", "Id") == "Pacific Standard Time"
    assert _text(item, "Start") == "2026-07-13T07:00:00Z"  # local midnight, PDT
    assert _text(item, "End") == "2026-07-14T07:00:00Z"


async def test_an_all_day_create_stores_the_zone_and_does_not_shift_the_date(
    ews: Fixture,
) -> None:
    """X-01: the zone the client gave is KEPT (it used to be discarded), and the date is the one
    the local midnight is on."""
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    fields = (
        "<t:Subject>Holiday</t:Subject><t:Start>2026-07-13T00:00:00</t:Start>"
        "<t:End>2026-07-14T00:00:00</t:End><t:IsAllDayEvent>true</t:IsAllDayEvent>"
        '<t:StartTimeZone Id="Pacific Standard Time"/>'
    )
    context = (
        '<t:TimeZoneContext><t:TimeZoneDefinition Id="Pacific Standard Time"/></t:TimeZoneContext>'
    )
    (message,) = await modern.create_pim_item("CalendarItem", fields, header_xml=context)
    item_id = _item_id(_single_item(message))
    zone = zone_from_blob(_stored(factory, item_id, TIMEZONE_KEY) or "")
    assert zone is not None and identify(zone, 2026).id == "Pacific Standard Time"
    assert _stored(factory, item_id, "eas:Calendar:StartTime") == "20260713T000000Z"


async def test_an_eas_made_blob_reads_back_under_its_windows_id(ews: Fixture) -> None:
    """An iPhone-created event (anonymous blob) is recognised by its rules."""
    factory, client = ews
    item_id = _seed_event(
        factory,
        {
            "eas:Calendar:StartTime": "20260713T170000Z",
            "eas:Calendar:EndTime": "20260713T180000Z",
            TIMEZONE_KEY: encode_timezone("America/Los_Angeles", year=2026),
        },
    )
    modern = await _get(_as(client, "Exchange2013_SP1"), item_id)
    start_zone = modern.find(_t("StartTimeZone"))
    assert start_zone is not None and start_zone.get("Id") == "Pacific Standard Time"
    legacy = await _get(_as(client, "Exchange2007_SP1"), item_id)
    meeting = legacy.find(_t("MeetingTimeZone"))
    assert meeting is not None and meeting.get("TimeZoneName") == "Pacific Standard Time"
    assert _text(meeting, "BaseOffset") == "PT8H0M"


# --------------------------------------------------------------------------- #
# UpdateItem
# --------------------------------------------------------------------------- #

SET_VALUES = {
    "calendar:MeetingTimeZone": LONDON_MEETING_TZ,
    "calendar:StartTimeZone": '<t:StartTimeZone Id="GMT Standard Time"/>',
    "calendar:EndTimeZone": '<t:EndTimeZone Id="GMT Standard Time"/>',
    "calendar:StartTimeZoneId": "<t:StartTimeZoneId>GMT Standard Time</t:StartTimeZoneId>",
    "calendar:EndTimeZoneId": "<t:EndTimeZoneId>GMT Standard Time</t:EndTimeZoneId>",
}


@pytest.mark.parametrize("field_uri", sorted(SET_VALUES))
async def test_update_set_item_field_on_a_zone_uri_succeeds(ews: Fixture, field_uri: str) -> None:
    """These FieldURIs used to fail the whole ItemChange with ErrorInvalidPropertySet."""
    factory, client = ews
    mac = _as(client, "Exchange2007_SP1")
    item_id = _item_id(_single_item(await _create(mac)))
    assert _stored(factory, item_id, TIMEZONE_KEY) is None

    (updated,) = await mac.update_item(item_id, {}, set_xml={field_uri: SET_VALUES[field_uri]})

    assert updated.get("ResponseClass") == "Success", updated.findtext(_m("ResponseCode"))
    assert _stored_rules(factory, item_id) == LONDON
    assert (await _get(mac, item_id)).find(_t("MeetingTimeZone")) is not None


async def test_update_zone_alongside_other_fields_is_atomic_and_start_side_wins(
    ews: Fixture,
) -> None:
    factory, client = ews
    mac = _as(client, "Exchange2007_SP1")
    item_id = _item_id(_single_item(await _create(mac)))
    (updated,) = await mac.update_item(
        item_id,
        {"item:Subject": "Renamed"},
        set_xml={
            "calendar:EndTimeZone": '<t:EndTimeZone Id="Pacific Standard Time"/>',
            "calendar:StartTimeZone": '<t:StartTimeZone Id="GMT Standard Time"/>',
        },
    )
    assert updated.get("ResponseClass") == "Success"
    assert _stored_rules(factory, item_id) == LONDON  # the start side anchors the one stored zone
    assert (await _get(mac, item_id)).findtext(_t("Subject")) == "Renamed"


async def test_update_delete_item_field_clears_the_zone(ews: Fixture) -> None:
    factory, client = ews
    mac = _as(client, "Exchange2007_SP1")
    item_id = _item_id(_single_item(await _create(mac, zone_xml=LONDON_MEETING_TZ)))
    assert _stored(factory, item_id, TIMEZONE_KEY) is not None

    (updated,) = await mac.update_item(item_id, {}, delete_fields=["calendar:StartTimeZone"])

    assert updated.get("ResponseClass") == "Success"
    assert _stored(factory, item_id, TIMEZONE_KEY) is None
    # no zone left to name: the item is in UTC, which a 2007 shape spells as a MeetingTimeZone
    item = await _get(mac, item_id)
    assert [n for n in _children(item) if "TimeZone" in n] == ["MeetingTimeZone"]
    assert _attr(item, "MeetingTimeZone", "TimeZoneName") == "UTC"


async def test_update_unknown_zone_and_unusable_value_are_accepted(ews: Fixture) -> None:
    factory, client = ews
    mac = _as(client, "Exchange2007_SP1")
    item_id = _item_id(_single_item(await _create(mac, zone_xml=LONDON_MEETING_TZ)))
    (named,) = await mac.update_item(
        item_id,
        {},
        set_xml={"calendar:StartTimeZone": '<t:StartTimeZone Id="Mars Standard Time"/>'},
    )
    assert named.get("ResponseClass") == "Success"
    (empty,) = await mac.update_item(
        item_id, {}, set_xml={"calendar:StartTimeZone": "<t:StartTimeZone/>"}
    )
    assert empty.get("ResponseClass") == "Success"  # nothing usable: a no-op, not a rejection


async def test_update_zone_on_an_all_day_event_is_stored(ews: Fixture) -> None:
    """X-01: it used to be accepted and discarded; the zone is what an all-day event's instants
    are spelled in, so it is kept (and the stored DATE does not move)."""
    factory, client = ews
    item_id = _seed_event(
        factory,
        {
            "eas:Calendar:StartTime": "20260713T000000Z",
            "eas:Calendar:EndTime": "20260714T000000Z",
            "eas:Calendar:AllDayEvent": "1",
        },
    )
    mac = _as(client, "Exchange2007_SP1")
    (updated,) = await mac.update_item(
        item_id, {}, set_xml={"calendar:StartTimeZone": SET_VALUES["calendar:StartTimeZone"]}
    )
    assert updated.get("ResponseClass") == "Success"
    assert _stored(factory, item_id, TIMEZONE_KEY) is not None
    assert _stored(factory, item_id, "eas:Calendar:StartTime") == "20260713T000000Z"


# --------------------------------------------------------------------------- #
# TimeZoneContext
# --------------------------------------------------------------------------- #

EASTERN_CONTEXT = (
    '<t:TimeZoneContext><t:TimeZoneDefinition Id="Eastern Standard Time"/></t:TimeZoneContext>'
)


async def test_time_zone_context_makes_naive_values_local_and_is_the_default_zone(
    ews: Fixture,
) -> None:
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    item_id = _item_id(
        _single_item(
            await _create(
                modern,
                start="2026-07-13T10:00:00",  # 10:00 EDT
                end="2026-07-13T11:00:00",
                header_xml=EASTERN_CONTEXT,
            )
        )
    )
    assert _stored(factory, item_id, "eas:Calendar:StartTime") == "20260713T140000Z"
    assert _stored(factory, item_id, "eas:Calendar:EndTime") == "20260713T150000Z"
    assert _stored_rules(factory, item_id).bias == 300  # the item has no zone of its own
    item = await _get(modern, item_id)
    assert _text(item, "Start") == "2026-07-13T14:00:00Z"  # item datetimes stay UTC
    start_zone = item.find(_t("StartTimeZone"))
    assert start_zone is not None and start_zone.get("Id") == "Eastern Standard Time"


async def test_absolute_values_ignore_the_context(ews: Fixture) -> None:
    factory, client = ews
    item_id = _item_id(
        _single_item(
            await _create(
                _as(client, "Exchange2013_SP1"),
                start="2026-07-13T09:00:00Z",
                end="2026-07-13T10:00:00+01:00",
                header_xml=EASTERN_CONTEXT,
            )
        )
    )
    assert _stored(factory, item_id, "eas:Calendar:StartTime") == "20260713T090000Z"
    assert _stored(factory, item_id, "eas:Calendar:EndTime") == "20260713T090000Z"


async def test_an_items_own_zone_localizes_naive_values_without_a_header(ews: Fixture) -> None:
    factory, client = ews
    item_id = _item_id(
        _single_item(
            await _create(
                _as(client, "Exchange2013_SP1"),
                zone_xml=LONDON_ZONES,
                start="2026-07-13T10:00:00",  # 10:00 BST
                end="2026-07-13T11:00:00",
            )
        )
    )
    assert _stored(factory, item_id, "eas:Calendar:StartTime") == "20260713T090000Z"
    assert _stored(factory, item_id, "eas:Calendar:EndTime") == "20260713T100000Z"


async def test_naive_values_without_any_zone_are_still_utc(ews: Fixture) -> None:
    factory, client = ews
    item_id = _item_id(
        _single_item(
            await _create(
                _as(client, "Exchange2013_SP1"),
                start="2026-07-13T10:00:00",
                end="2026-07-13T11:00:00",
            )
        )
    )
    assert _stored(factory, item_id, "eas:Calendar:StartTime") == "20260713T100000Z"
    assert _stored(factory, item_id, TIMEZONE_KEY) is None


async def test_time_zone_context_on_update(ews: Fixture) -> None:
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    item_id = _item_id(_single_item(await _create(modern)))
    (updated,) = await modern.update_item(
        item_id,
        {"calendar:Start": "2026-07-14T10:00:00", "calendar:End": "2026-07-14T11:00:00"},
        header_xml=EASTERN_CONTEXT,
    )
    assert updated.get("ResponseClass") == "Success"
    assert _stored(factory, item_id, "eas:Calendar:StartTime") == "20260714T140000Z"
    assert _stored(factory, item_id, "eas:Calendar:EndTime") == "20260714T150000Z"
    # Without the header the same naive value stays UTC (the pre-existing reading).
    (plain,) = await modern.update_item(item_id, {"calendar:Start": "2026-07-14T10:00:00"})
    assert plain.get("ResponseClass") == "Success"
    assert _stored(factory, item_id, "eas:Calendar:StartTime") == "20260714T100000Z"


async def test_unresolvable_context_is_ignored(ews: Fixture) -> None:
    factory, client = ews
    item_id = _item_id(
        _single_item(
            await _create(
                _as(client, "Exchange2013_SP1"),
                start="2026-07-13T10:00:00",
                end="2026-07-13T11:00:00",
                header_xml="<t:TimeZoneContext/>",
            )
        )
    )
    assert _stored(factory, item_id, "eas:Calendar:StartTime") == "20260713T100000Z"


# --------------------------------------------------------------------------- #
# Recurrence ranges are zone-local dates
# --------------------------------------------------------------------------- #


def _end_date_recurrence(end_date: str, start_date: str = "2026-01-05Z") -> str:
    return (
        "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
        "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence>"
        f"<t:EndDateRecurrence><t:StartDate>{start_date}</t:StartDate>"
        f"<t:EndDate>{end_date}</t:EndDate></t:EndDateRecurrence></t:Recurrence>"
    )


async def test_end_date_is_the_end_of_that_local_day_in_the_items_zone(ews: Fixture) -> None:
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    item_id = _item_id(
        _single_item(
            await _create(
                modern,
                zone_xml='<t:StartTimeZone Id="Eastern Standard Time"/>',
                recurrence_xml=_end_date_recurrence("2026-12-31Z"),
                start="2026-01-06T04:30:00Z",  # 23:30 on Mon 5 Jan in New York
                end="2026-01-06T05:30:00Z",
            )
        )
    )
    stored = json.loads(_stored(factory, item_id, RECURRENCE_KEY) or "{}")
    assert stored["until"] == "20270101T045959Z"  # 23:59:59 EST on the 31st
    recurrence = (await _get(modern, item_id)).find(_t("Recurrence"))
    assert recurrence is not None
    assert recurrence.findtext(f"{_t('EndDateRecurrence')}/{_t('StartDate')}") == "2026-01-05Z"
    assert recurrence.findtext(f"{_t('EndDateRecurrence')}/{_t('EndDate')}") == "2026-12-31Z"


async def test_end_date_without_a_zone_is_unchanged(ews: Fixture) -> None:
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    item_id = _item_id(
        _single_item(
            await _create(
                modern,
                recurrence_xml=_end_date_recurrence("2026-12-31Z"),
                start="2026-01-06T04:30:00Z",
                end="2026-01-06T05:30:00Z",
            )
        )
    )
    stored = json.loads(_stored(factory, item_id, RECURRENCE_KEY) or "{}")
    assert stored["until"] == "20261231T000000Z"  # the zone-less reading, as before
    recurrence = (await _get(modern, item_id)).find(_t("Recurrence"))
    assert recurrence is not None
    assert recurrence.findtext(f"{_t('EndDateRecurrence')}/{_t('StartDate')}") == "2026-01-06Z"


async def test_update_recurrence_end_date_uses_the_stored_zone(ews: Fixture) -> None:
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    item_id = _item_id(
        _single_item(
            await _create(
                modern,
                zone_xml='<t:StartTimeZone Id="Eastern Standard Time"/>',
                recurrence_xml=WEEKLY_MONDAY,
                start="2026-01-06T04:30:00Z",
                end="2026-01-06T05:30:00Z",
            )
        )
    )
    (updated,) = await modern.update_item(
        item_id, {}, set_xml={"calendar:Recurrence": _end_date_recurrence("2026-12-31Z")}
    )
    assert updated.get("ResponseClass") == "Success"
    stored = json.loads(_stored(factory, item_id, RECURRENCE_KEY) or "{}")
    assert stored["until"] == "20270101T045959Z"


# --------------------------------------------------------------------------- #
# Read paths and downstream consumers
# --------------------------------------------------------------------------- #


async def test_find_item_and_sync_folder_items_emit_the_zone_by_version(ews: Fixture) -> None:
    factory, client = ews
    item_id = _item_id(
        _single_item(await _create(_as(client, "Exchange2013_SP1"), zone_xml=LONDON_ZONES))
    )
    assert item_id
    mac = _as(client, "Exchange2007_SP1")
    (found,) = await mac.find_item("calendar", shape="AllProperties")
    root = found.find(f"{_m('RootFolder')}/{_t('Items')}")
    assert root is not None
    (calendar_item,) = list(root)
    assert "MeetingTimeZone" in _children(calendar_item)

    modern = _as(client, "Exchange2013_SP1")
    (synced,) = await modern.sync_folder_items("calendar")
    created = [e for e in synced.iter() if _local(e.tag) == "CalendarItem"]
    assert created and "StartTimeZone" in _children(created[0])
    assert "StartTimeZoneId" in _children(created[0])


async def test_the_eas_serializer_emits_the_blob_written_over_ews(
    ews: Fixture,
) -> None:
    factory, client = ews
    mac = _as(client, "Exchange2007_SP1")
    item_id = _item_id(_single_item(await _create(mac, zone_xml=LONDON_MEETING_TZ)))
    decoded = decode_item_id(item_id)
    assert decoded is not None
    with session_scope(factory) as session:
        item = session.scalar(
            select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1])
        )
        assert item is not None
        app = CALENDAR.serialize(item, [])
        blob = app.find("Timezone")
        assert blob is not None and blob.text
        assert decode_timezone_blob(blob.text) == LONDON
        stored = next(p.value_text for p in item.properties if p.prop_key == TIMEZONE_KEY)
        assert blob.text == stored  # the stored value, verbatim


async def test_ews_created_weekly_meeting_goes_out_with_tzid_and_vtimezone(ews: Fixture) -> None:
    """The Mac's recurring meeting is local-time + VTIMEZONE iMIP, not UTC-Z (DST-safe)."""
    factory, client = ews
    mac = _as(client, "Exchange2007_SP1")
    (message,) = await mac.create_calendar_meeting(
        "Weekly sent",
        START,
        END,
        required=["bob@remote.example"],
        send_meeting_invitations="SendToAllAndSaveCopy",
        recurrence_xml=WEEKLY_MONDAY,
        zone_xml=LONDON_MEETING_TZ,
    )
    assert message.get("ResponseClass") == "Success"
    with session_scope(factory) as session:
        queued = session.scalars(select(OutboundMessage)).all()
        assert len(queued) == 1
        mime = message_from_bytes(bytes(queued[0].mime_blob), policy=default_policy)
        part = next(p for p in mime.walk() if p.get_content_type() == "text/calendar")
        ical = part.get_content()
    assert "DTSTART;TZID=Europe/London:20260713T100000" in ical  # 10:00 on the London clock
    assert "DTEND;TZID=Europe/London:20260713T110000" in ical
    assert "BEGIN:VTIMEZONE" in ical and "TZID:Europe/London" in ical
    assert "RRULE:FREQ=WEEKLY;BYDAY=MO" in ical
    assert "DTSTART:20260713T090000Z" not in ical  # not the UTC form


async def test_zone_less_recurring_meeting_keeps_the_utc_form(ews: Fixture) -> None:
    factory, client = ews
    mac = _as(client, "Exchange2007_SP1")
    await mac.create_calendar_meeting(
        "Weekly utc",
        START,
        END,
        required=["bob@remote.example"],
        send_meeting_invitations="SendToAllAndSaveCopy",
        recurrence_xml=WEEKLY_MONDAY,
    )
    with session_scope(factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        mime = message_from_bytes(bytes(queued.mime_blob), policy=default_policy)
        ical = next(p for p in mime.walk() if p.get_content_type() == "text/calendar").get_content()
    assert "DTSTART:20260713T090000Z" in ical and "VTIMEZONE" not in ical


async def test_identify_agrees_with_what_ews_emits(ews: Fixture) -> None:
    """The Id a zone is presented under is the one EWS echoes (single source: calzone)."""
    factory, client = ews
    modern = _as(client, "Exchange2013_SP1")
    item_id = _item_id(_single_item(await _create(modern, zone_xml=LONDON_ZONES)))
    zone = zone_from_blob(_stored(factory, item_id, TIMEZONE_KEY) or "")
    assert zone is not None
    ident = identify(zone, 2026)
    start_zone = (await _get(modern, item_id)).find(_t("StartTimeZone"))
    assert start_zone is not None and start_zone.get("Id") == ident.id
