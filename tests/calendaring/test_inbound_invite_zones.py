"""Inbound iMIP time zones: the invite's TZID becomes the item's EAS TimeZone blob.

``delivery.py`` used to store an all-zero UTC blob for every non-all-day invite, discarding the
TZID; iOS expands an EAS recurrence in the item's zone, so a weekly 10:00 London meeting accepted
in summer drifted an hour after the October DST change. These tests pin the new behaviour at three
levels: the iMIP parse (``parse_vcalendar``), placement/update on the calendar (``deliver``), and
what an EAS client is actually sent (Sync Calendar / the MeetingRequest email / MeetingResponse).
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.calzone import identify, zone_from_blob
from pyexchangeserver.content.imip import Party, build_meeting_email, parse_vcalendar
from pyexchangeserver.content.tzblob import blob_standard_name, utc_blob
from pyexchangeserver.content.wintz import TimeZoneRules, TransitionRule, decode_timezone_blob
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.email import serialize_email
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

#: Europe/London as Windows describes it: UTC+0, DST (-60) from the last Sunday of March at
#: 01:00 to the last Sunday of October at 02:00 (rule times are pre-transition wall times).
LONDON = TimeZoneRules(
    bias=0,
    standard_bias=0,
    daylight_bias=-60,
    standard_date=TransitionRule(month=10, day_of_week=0, week=5, hour=2, minute=0),
    daylight_date=TransitionRule(month=3, day_of_week=0, week=5, hour=1, minute=0),
)

#: What Outlook emits for "GMT Standard Time" (one STANDARD + one DAYLIGHT, 1601-based).
OUTLOOK_LONDON_VTIMEZONE = [
    "BEGIN:VTIMEZONE",
    "TZID:GMT Standard Time",
    "BEGIN:STANDARD",
    "DTSTART:16011028T020000",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=10",
    "TZOFFSETFROM:+0100",
    "TZOFFSETTO:+0000",
    "END:STANDARD",
    "BEGIN:DAYLIGHT",
    "DTSTART:16010325T010000",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=3",
    "TZOFFSETFROM:+0000",
    "TZOFFSETTO:+0100",
    "END:DAYLIGHT",
    "END:VTIMEZONE",
]


def _vcalendar(
    event: list[str], *, timezone: list[str] | None = None, method: str = "REQUEST"
) -> str:
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            f"METHOD:{method}",
            *(timezone or []),
            "BEGIN:VEVENT",
            "UID:zone-uid-1",
            "SUMMARY:Weekly sync",
            "ORGANIZER;CN=Carol:mailto:carol@remote.example",
            "ATTENDEE;CN=Alice;RSVP=TRUE:mailto:alice@example.com",
            *event,
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )


def _london_weekly(tzid: str = "Europe/London", *, sequence: int = 0) -> list[str]:
    return [
        f"DTSTART;TZID={tzid}:20260713T100000",  # Monday, BST: 09:00Z
        f"DTEND;TZID={tzid}:20260713T110000",
        "RRULE:FREQ=WEEKLY;BYDAY=MO",
        f"SEQUENCE:{sequence}",
    ]


def _mime(vcalendar: str) -> bytes:
    return build_meeting_email(
        organizer=Party(email="carol@remote.example", name="Carol"),
        attendees=[Party(email="alice@example.com", name="Alice")],
        subject="Weekly sync",
        vcalendar=vcalendar,
    )


def _assert_london(blob: str) -> None:
    rules = decode_timezone_blob(blob)
    assert rules.bias == 0 and rules.standard_bias == 0
    assert rules.daylight_bias == -60
    assert rules.has_dst
    assert rules.daylight_date == LONDON.daylight_date  # last Sunday of March, 01:00
    assert rules.standard_date == LONDON.standard_date  # last Sunday of October, 02:00


def _props(item: Item) -> dict[str, str | None]:
    return {p.prop_key: p.value_text for p in item.properties}


# --------------------------------------------------------------------------- #
# parse_vcalendar: TZID -> blob
# --------------------------------------------------------------------------- #


def test_iana_tzid_yields_a_london_blob_and_utc_instants() -> None:
    parsed = parse_vcalendar(_vcalendar(_london_weekly()))
    _assert_london(parsed["timezone"])
    # Times stay UTC instants (unchanged): 10:00 BST on Mon 13 Jul 2026 is 09:00Z.
    assert parsed["dtstart"] == "20260713T090000Z"
    assert parsed["dtend"] == "20260713T100000Z"
    zone = zone_from_blob(parsed["timezone"])
    assert zone is not None
    assert zone.name == "GMT Standard Time"
    assert identify(zone, 2026).id == "GMT Standard Time"


def test_outlook_windows_tzid_with_vtimezone_yields_a_london_blob() -> None:
    parsed = parse_vcalendar(
        _vcalendar(_london_weekly("GMT Standard Time"), timezone=OUTLOOK_LONDON_VTIMEZONE)
    )
    _assert_london(parsed["timezone"])
    assert parsed["dtstart"] == "20260713T090000Z"
    assert blob_standard_name(parsed["timezone"]) == "GMT Standard Time"


def test_windows_tzid_without_a_vtimezone_is_read_as_that_zone() -> None:
    """A bare Windows Id (no VTIMEZONE) is the Windows zone it names, not
    UTC -- the instants are right (10:00 London summer time is 09:00Z) and the item carries the
    zone, so instants and blob still agree. (This pinned the label-as-UTC fallback before; a name
    nothing knows keeps it, ``test_unresolvable_tzid_is_still_labelled_utc_not_a_crash``.)"""
    parsed = parse_vcalendar(_vcalendar(_london_weekly("GMT Standard Time")))
    assert parsed["dtstart"] == "20260713T090000Z"
    _assert_london(parsed["timezone"])
    assert blob_standard_name(parsed["timezone"]) == "GMT Standard Time"
    assert parsed["tzid"] == "GMT Standard Time"


def test_winter_start_converts_with_the_same_blob() -> None:
    event = [
        "DTSTART;TZID=Europe/London:20261026T100000",
        "DTEND;TZID=Europe/London:20261026T110000",
    ]
    parsed = parse_vcalendar(_vcalendar(event))
    assert parsed["dtstart"] == "20261026T100000Z"  # GMT: no offset after the 25 Oct change
    _assert_london(parsed["timezone"])


@pytest.mark.parametrize(
    "event",
    [
        ["DTSTART:20260713T090000Z", "DTEND:20260713T100000Z"],  # UTC
        ["DTSTART:20260713T100000", "DTEND:20260713T110000"],  # floating
        ["DTSTART;VALUE=DATE:20260713", "DTEND;VALUE=DATE:20260714"],  # all day
        ["DTSTART;TZID=Nowhere Standard Time:20260713T100000", "DTEND:20260713T110000Z"],  # unknown
        ["DTSTART;TZID=Etc/UTC:20260713T100000", "DTEND:20260713T110000Z"],  # UTC by name
        ["DTSTART;TZID=UTC:20260713T100000", "DTEND:20260713T110000Z"],
    ],
    ids=["utc", "floating", "all-day", "unknown-tzid", "etc-utc", "utc-name"],
)
def test_events_without_a_real_zone_carry_no_blob(event: list[str]) -> None:
    assert "timezone" not in parse_vcalendar(_vcalendar(event))


def test_unresolvable_tzid_is_still_labelled_utc_not_a_crash() -> None:
    parsed = parse_vcalendar(
        _vcalendar(["DTSTART;TZID=Nowhere Standard Time:20260713T100000", "DTEND:20260713T110000Z"])
    )
    assert parsed["dtstart"] == "20260713T100000Z"


def test_garbage_tzid_does_not_raise() -> None:
    for tzid in ("../../etc/passwd", "", "A" * 400, "Europe/London\x00"):
        parse_vcalendar(
            _vcalendar([f"DTSTART;TZID={tzid}:20260713T100000", "DTEND:20260713T110000Z"])
        )


def test_vtimezone_only_zone_becomes_a_rules_blob() -> None:
    """A custom TZID whose only definition is the invite's VTIMEZONE keeps its rules."""
    vtimezone = [
        "BEGIN:VTIMEZONE",
        "TZID:Customized Time Zone",
        "BEGIN:STANDARD",
        "DTSTART:16010101T030000",
        "RRULE:FREQ=YEARLY;BYDAY=1SU;BYMONTH=11",
        "TZOFFSETFROM:-0400",
        "TZOFFSETTO:-0500",
        "END:STANDARD",
        "BEGIN:DAYLIGHT",
        "DTSTART:16010101T010000",
        "RRULE:FREQ=YEARLY;BYDAY=2SU;BYMONTH=3",
        "TZOFFSETFROM:-0500",
        "TZOFFSETTO:-0400",
        "END:DAYLIGHT",
        "END:VTIMEZONE",
    ]
    parsed = parse_vcalendar(
        _vcalendar(
            ["DTSTART;TZID=Customized Time Zone:20260713T100000", "DTEND:20260713T110000Z"],
            timezone=vtimezone,
        )
    )
    rules = decode_timezone_blob(parsed["timezone"])
    assert (rules.bias, rules.daylight_bias) == (300, -60)
    assert (rules.daylight_date.month, rules.daylight_date.week, rules.daylight_date.hour) == (
        3,
        2,
        1,
    )
    assert (rules.standard_date.month, rules.standard_date.week, rules.standard_date.hour) == (
        11,
        1,
        3,
    )
    assert parsed["dtstart"] == "20260713T140000Z"  # 10:00 EDT


# --------------------------------------------------------------------------- #
# Recurrence UNTIL / exception conventions relative to the zone
# --------------------------------------------------------------------------- #


def test_utc_until_passes_through_unchanged() -> None:
    event = _london_weekly()
    event[2] = "RRULE:FREQ=WEEKLY;BYDAY=MO;UNTIL=20261221T100000Z"
    assert parse_vcalendar(_vcalendar(event))["rrule"].endswith("UNTIL=20261221T100000Z")


def test_local_until_is_read_in_the_events_zone() -> None:
    """A lenient sender's local UNTIL names the END of that local moment/day in the zone."""
    event = _london_weekly()
    event[2] = "RRULE:FREQ=WEEKLY;BYDAY=MO;UNTIL=20260720T100000"  # 10:00 BST = 09:00Z
    assert parse_vcalendar(_vcalendar(event))["rrule"].endswith("UNTIL=20260720T090000Z")
    event[2] = "RRULE:FREQ=WEEKLY;BYDAY=MO;UNTIL=20260720"  # DATE: end of that London day
    assert parse_vcalendar(_vcalendar(event))["rrule"].endswith("UNTIL=20260720T225959Z")


def test_until_is_untouched_without_a_zone() -> None:
    event = ["DTSTART:20260713T090000Z", "DTEND:20260713T100000Z"]
    event.append("RRULE:FREQ=WEEKLY;BYDAY=MO;UNTIL=20260720")
    assert parse_vcalendar(_vcalendar(event))["rrule"].endswith("UNTIL=20260720")


def test_exception_instance_ids_stay_utc_instants_of_the_original_start() -> None:
    """RECURRENCE-ID/EXDATE keys are the occurrence's ORIGINAL UTC start — across the DST
    change the same local 10:00 is 09:00Z in October (BST) and 10:00Z in December (GMT) — which
    is exactly how the blob-bearing master addresses them (airsyncbase:InstanceId)."""
    event = [
        *_london_weekly(),
        "EXDATE;TZID=Europe/London:20261026T100000,20261102T100000",
    ]
    parsed = parse_vcalendar(_vcalendar(event))
    exceptions = json.loads(parsed["exceptions"])
    assert sorted(exceptions) == ["20261026T100000Z", "20261102T100000Z"]
    assert all(entry == {"Deleted": True} for entry in exceptions.values())
    _assert_london(parsed["timezone"])


# --------------------------------------------------------------------------- #
# Delivery: placement and update
# --------------------------------------------------------------------------- #


def _calendar_item(session: Session) -> Item:
    item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
    assert item is not None
    return item


@pytest.fixture
def alice(factory: sessionmaker[Session]) -> sessionmaker[Session]:
    """The test database with alice's mailbox provisioned."""
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    return factory


def test_placement_stores_the_invites_zone(alice: sessionmaker[Session]) -> None:
    factory = alice
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _mime(_vcalendar(_london_weekly())))
    with session_scope(factory) as session:
        props = _props(_calendar_item(session))
        _assert_london(props["eas:Calendar:Timezone"] or "")
        assert props["eas:Calendar:StartTime"] == "20260713T090000Z"  # UTC instant, unchanged
        assert props["eas:Calendar:_recurrence"]
        request = session.scalar(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        )
        assert request is not None
        _assert_london(_props(request)["eas:Calendar:Timezone"] or "")
        # The EAS MeetingRequest email carries the same zone (it was always the UTC blob).
        mr = serialize_email(request, []).find("MeetingRequest")
        assert mr is not None
        timezone = mr.find("TimeZone")
        assert timezone is not None and timezone.text is not None
        _assert_london(timezone.text)


def test_outlook_style_invite_places_the_same_london_blob(alice: sessionmaker[Session]) -> None:
    factory = alice
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        vcalendar = _vcalendar(
            _london_weekly("GMT Standard Time"), timezone=OUTLOOK_LONDON_VTIMEZONE
        )
        deliver(session, mailbox, _mime(vcalendar))
    with session_scope(factory) as session:
        _assert_london(_props(_calendar_item(session))["eas:Calendar:Timezone"] or "")


@pytest.mark.parametrize(
    "event",
    [
        ["DTSTART:20260713T090000Z", "DTEND:20260713T100000Z"],
        ["DTSTART:20260713T100000", "DTEND:20260713T110000"],
    ],
    ids=["utc", "floating"],
)
def test_utc_and_floating_invites_keep_the_utc_blob(
    alice: sessionmaker[Session], event: list[str]
) -> None:
    factory = alice
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _mime(_vcalendar(event)))
    with session_scope(factory) as session:
        assert _props(_calendar_item(session))["eas:Calendar:Timezone"] == utc_blob()


def test_all_day_invite_is_unchanged(alice: sessionmaker[Session]) -> None:
    factory = alice
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        event = ["DTSTART;VALUE=DATE:20260713", "DTEND;VALUE=DATE:20260714"]
        deliver(session, mailbox, _mime(_vcalendar(event)))
    with session_scope(factory) as session:
        props = _props(_calendar_item(session))
        assert props["eas:Calendar:AllDayEvent"] == "1"
        assert "eas:Calendar:Timezone" not in props  # no zone shift for all-day events
        assert props["eas:Calendar:StartTime"] == "20260713T000000Z"


def test_update_with_a_later_sequence_refreshes_the_zone(alice: sessionmaker[Session]) -> None:
    """A re-sent REQUEST rebuilds the appointment: London -> New York -> back to a UTC time."""
    factory = alice

    def deliver_invite(event: list[str]) -> None:
        with session_scope(factory) as session:
            mailbox = session.scalar(select(Mailbox))
            assert mailbox is not None
            deliver(session, mailbox, _mime(_vcalendar(event)))

    deliver_invite(_london_weekly())
    with session_scope(factory) as session:
        _assert_london(_props(_calendar_item(session))["eas:Calendar:Timezone"] or "")

    deliver_invite(
        [
            "DTSTART;TZID=America/New_York:20260713T100000",
            "DTEND;TZID=America/New_York:20260713T110000",
            "RRULE:FREQ=WEEKLY;BYDAY=MO",
            "SEQUENCE:1",
        ]
    )
    with session_scope(factory) as session:
        items = list(session.scalars(select(Item).where(Item.message_class == "IPM.Appointment")))
        assert len(items) == 1  # refreshed in place, not duplicated
        rules = decode_timezone_blob(_props(items[0])["eas:Calendar:Timezone"] or "")
        assert (rules.bias, rules.daylight_bias, rules.daylight_date.month) == (300, -60, 3)
        assert _props(items[0])["eas:Calendar:StartTime"] == "20260713T140000Z"

    deliver_invite(["DTSTART:20260713T140000Z", "DTEND:20260713T150000Z", "SEQUENCE:2"])
    with session_scope(factory) as session:
        assert _props(_calendar_item(session))["eas:Calendar:Timezone"] == utc_blob()


# --------------------------------------------------------------------------- #
# What an EAS client is sent
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _fid(factory: sessionmaker[Session], role: SpecialFolder) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == role.value
            )
        )
        assert fid is not None
        return str(fid)


def _child(element: Element, *tags: str) -> Element:
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    return node


def _text(element: Element, tag: str) -> str:
    value = _child(element, tag).text
    assert value is not None
    return value


async def test_eas_sync_emits_the_stored_london_blob(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _mime(_vcalendar(_london_weekly())))
    fid = _fid(factory, SpecialFolder.CALENDAR)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key0 = _text(await eas_client.sync(fid, "0"), "SyncKey")
    read = await eas_client.sync(fid, key0, body_type=1)
    app = _child(read, "Commands", "Add", "ApplicationData")
    blob = _text(app, "Timezone")
    _assert_london(blob)
    assert len(base64.b64decode(blob)) == 172
    assert _text(app, "StartTime") == "20260713T090000Z"
    assert _text(_child(app, "Recurrence"), "Type") == "1"  # weekly


async def test_accepting_the_invite_keeps_the_zone(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _mime(_vcalendar(_london_weekly())))
        # Drop the auto-placed tentative copy so the accept materialises the appointment
        # from the request (the MeetingResponse path in meetings.appointment_properties).
        placed = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert placed is not None
        session.delete(placed)
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key0 = _text(await eas_client.sync(inbox, "0"), "SyncKey")
    read = await eas_client.sync(inbox, key0, body_type=1)
    server_id = _text(_child(read, "Commands", "Add"), "ServerId")

    response = await eas_client.meeting_response(inbox, server_id, 1)
    assert _text(_child(response, "Result"), "Status") == "1"
    with session_scope(factory) as session:
        _assert_london(_props(_calendar_item(session))["eas:Calendar:Timezone"] or "")
