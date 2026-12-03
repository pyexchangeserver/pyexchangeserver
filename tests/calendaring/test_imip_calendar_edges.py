"""An inbound invite at the edge of the calendar is malformed input, never an error.

``parse_vcalendar`` converts a ``TZID``'d DTSTART/DTEND/RECURRENCE-ID/EXDATE to a UTC instant. At
year 1 or year 9999 the zone's offset pushes that instant off the calendar: ``datetime`` raised an
``OverflowError`` (an IANA zone) or ``wintz`` a ``ValueError`` (the invite's own VTIMEZONE), neither
of which ``delivery.deliver`` catches -- one hostile (or merely odd: ``UNTIL=99991231`` as
"forever") invite made the mail undeliverable. A time that has no instant in its zone is now
treated like a zone the server cannot place: the local time labelled UTC and no zone blob, so a
client is never sent anything but a valid compact dateTime, and the mail is delivered as ever.

Only cases that fail the conversion on EVERY platform are pinned as "labelled UTC": New York at
year 1 converts where ``strftime`` pads the year (Windows) and not on glibc, so for it the tests
only require a valid compact result (see ``tests/timezones/test_dst_range_edges.py``).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, parse_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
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

COMPACT_UTC = re.compile(r"\d{8}T\d{6}Z")

#: A fixed +0900 / +1400 / -0500 zone as an invite's own VTIMEZONE (a Windows Id, no IANA name).
_FIXED_VTIMEZONE = [
    "BEGIN:VTIMEZONE",
    "TZID:{tzid}",
    "BEGIN:STANDARD",
    "DTSTART:16010101T000000",
    "TZOFFSETFROM:{offset}",
    "TZOFFSETTO:{offset}",
    "END:STANDARD",
    "END:VTIMEZONE",
]
TOKYO_VT = [line.format(tzid="Tokyo Standard Time", offset="+0900") for line in _FIXED_VTIMEZONE]
EAST_VT = [line.format(tzid="Custom Eastern", offset="-0500") for line in _FIXED_VTIMEZONE]

#: (id, TZID, the invite's VTIMEZONE, local DTSTART) -- each one has NO UTC instant on any platform.
EDGE_CASES = [
    ("year1-iana", "Asia/Tokyo", None, "00010101T000000"),
    ("year1-iana-india", "Asia/Kolkata", None, "00010101T020000"),
    ("year9999-iana", "America/New_York", None, "99991231T235900"),
    ("year9999-iana-far-west", "Pacific/Pago_Pago", None, "99991231T230000"),
    ("year1-vtimezone", "Tokyo Standard Time", TOKYO_VT, "00010101T000000"),
    ("year9999-vtimezone", "Custom Eastern", EAST_VT, "99991231T235900"),
]
_EDGE = pytest.mark.parametrize(
    ("tzid", "vtimezone", "local"),
    [pytest.param(tz, vt, local, id=name) for name, tz, vt, local in EDGE_CASES],
)


def _vcalendar(event: list[str], *, timezone: list[str] | None = None) -> str:
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "METHOD:REQUEST",
            *(timezone or []),
            "BEGIN:VEVENT",
            "UID:edge-uid-1",
            "SUMMARY:Edge of time",
            "ORGANIZER;CN=Carol:mailto:carol@remote.example",
            "ATTENDEE;CN=Alice;RSVP=TRUE:mailto:alice@example.com",
            "DTSTAMP:20261001T000000Z",
            *event,
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )


def _at(tzid: str, local: str, *extra: str) -> list[str]:
    return [f"DTSTART;TZID={tzid}:{local}", f"DTEND;TZID={tzid}:{local}", *extra]


def _mime(vcalendar: str) -> bytes:
    return build_meeting_email(
        organizer=Party(email="carol@remote.example", name="Carol"),
        attendees=[Party(email="alice@example.com", name="Alice")],
        subject="Edge of time",
        vcalendar=vcalendar,
    )


# --------------------------------------------------------------------------- #
# parse_vcalendar
# --------------------------------------------------------------------------- #


@_EDGE
def test_a_time_off_the_calendar_in_its_zone_is_read_as_utc_not_an_error(
    tzid: str, vtimezone: list[str] | None, local: str
) -> None:
    parsed = parse_vcalendar(_vcalendar(_at(tzid, local), timezone=vtimezone))
    assert parsed["dtstart"] == parsed["dtend"] == f"{local}Z"
    assert "timezone" not in parsed  # no instant in the zone, so no zone for a client to expand by


@pytest.mark.parametrize(
    ("tzid", "vtimezone", "local", "utc", "has_blob"),
    [
        ("Asia/Tokyo", None, "99991231T230000", "99991231T140000Z", True),
        ("America/New_York", None, "99991231T185959", "99991231T235959Z", False),  # the last moment
        ("Tokyo Standard Time", TOKYO_VT, "00010101T090000", "00010101T000000Z", True),  # the first
        ("Custom Eastern", EAST_VT, "99991231T185959", "99991231T235959Z", True),
    ],
)
def test_the_last_convertible_moments_still_convert(
    tzid: str, vtimezone: list[str] | None, local: str, utc: str, has_blob: bool
) -> None:
    """(New York in year 9999 has never had a blob: its rule is not derivable from the table.)"""
    parsed = parse_vcalendar(_vcalendar(_at(tzid, local), timezone=vtimezone))
    assert parsed["dtstart"] == utc
    assert ("timezone" in parsed) is has_blob


@pytest.mark.parametrize(
    ("tzid", "vtimezone"),
    [
        ("America/New_York", None),  # year 1 converts on Windows, not on glibc: only require sanity
        ("Europe/London", None),
        ("Eastern Standard Time", None),  # a Windows Id with no VTIMEZONE: read as the zone
    ],
)
@pytest.mark.parametrize("local", ["00010101T000000", "99991231T120000"])
def test_whatever_a_platform_makes_of_the_edge_is_a_valid_compact_instant(
    tzid: str, vtimezone: list[str] | None, local: str
) -> None:
    parsed = parse_vcalendar(_vcalendar(_at(tzid, local), timezone=vtimezone))
    assert COMPACT_UTC.fullmatch(parsed["dtstart"]) and COMPACT_UTC.fullmatch(parsed["dtend"])


def test_a_floating_time_in_year_1_keeps_its_four_digit_year() -> None:
    """``strftime("%Y")`` on glibc made it ``10101T000000Z``, which no parser accepts."""
    parsed = parse_vcalendar(_vcalendar(["DTSTART:00010101T000000", "DTEND:00010101T010000"]))
    assert (parsed["dtstart"], parsed["dtend"]) == ("00010101T000000Z", "00010101T010000Z")


@pytest.mark.parametrize(
    ("tzid", "vtimezone"),
    [("America/New_York", None), ("Custom Eastern", EAST_VT), ("Tokyo Standard Time", TOKYO_VT)],
    ids=["iana", "vtimezone-west", "vtimezone-east"],
)
def test_a_series_that_runs_to_the_end_of_the_calendar_does_not_raise(
    tzid: str, vtimezone: list[str] | None
) -> None:
    """``UNTIL=99991231`` as "forever", an EXDATE and an override at the edge, DTSTART well inside
    the calendar: every one of those values goes through the same conversion as DTSTART."""
    text = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "METHOD:REQUEST",
            *(vtimezone or []),
            "BEGIN:VEVENT",
            "UID:edge-series",
            "SUMMARY:Forever",
            "ORGANIZER;CN=Carol:mailto:carol@remote.example",
            "ATTENDEE;CN=Alice:mailto:alice@example.com",
            f"DTSTART;TZID={tzid}:20261021T100000",
            f"DTEND;TZID={tzid}:20261021T110000",
            "RRULE:FREQ=YEARLY;UNTIL=99991231",
            f"EXDATE;TZID={tzid}:99991231T235900",
            f"EXDATE;TZID={tzid}:00010101T000000",
            "SEQUENCE:1",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:edge-series",
            "SUMMARY:Forever (moved)",
            "ORGANIZER;CN=Carol:mailto:carol@remote.example",
            f"RECURRENCE-ID;TZID={tzid}:99991231T235900",
            f"DTSTART;TZID={tzid}:99991231T235900",
            f"DTEND;TZID={tzid}:99991231T235900",
            "SEQUENCE:1",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )
    parsed = parse_vcalendar(text)
    assert parsed["summary"] == "Forever"
    assert COMPACT_UTC.fullmatch(parsed["dtstart"])
    assert all(COMPACT_UTC.fullmatch(instant) for instant in parsed["exdate"].split(","))
    assert all(COMPACT_UTC.fullmatch(key) for key in json.loads(parsed["exceptions"]))


def _spelled_all_day_ending_in_9999() -> str:
    """An all-day event written as date-times (the Outlook flag) whose end is 9999-12-31 in the
    afternoon: the nearest midnight to the end is off the calendar."""
    return _vcalendar(
        [
            "X-MICROSOFT-CDO-ALLDAYEVENT:TRUE",
            "DTSTART:20261026T130000Z",
            "DTEND:99991231T130000Z",
        ]
    )


def test_an_all_day_event_ending_in_9999_is_read_not_an_overflow() -> None:
    """``allday.day_of_instant`` added a day to 9999-12-31 and raised ``OverflowError`` (uncaught:
    ``deliver`` raised, SMTP answered ``500``, the sender bounced the invite)."""
    parsed = parse_vcalendar(_spelled_all_day_ending_in_9999())
    assert parsed["allday"] == "1"
    assert parsed["dtstart"] == "20261027T000000Z"  # the nearest midnight to 13:00, as ever
    assert parsed["dtend"] == "99991231T000000Z"  # no next midnight: the last day stands


# --------------------------------------------------------------------------- #
# deliver()
# --------------------------------------------------------------------------- #


@pytest.fixture
def alice(factory: sessionmaker[Session]) -> sessionmaker[Session]:
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    return factory


@_EDGE
def test_an_invite_at_the_edge_of_the_calendar_is_still_delivered(
    alice: sessionmaker[Session], tzid: str, vtimezone: list[str] | None, local: str
) -> None:
    with session_scope(alice) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _mime(_vcalendar(_at(tzid, local), timezone=vtimezone)))
    with session_scope(alice) as session:
        classes = set(session.scalars(select(Item.message_class)))
        assert "IPM.Schedule.Meeting.Request" in classes  # the mail is in the Inbox, as ever


def test_a_series_to_the_end_of_the_calendar_is_still_delivered(
    alice: sessionmaker[Session],
) -> None:
    event = _at("America/New_York", "20261021T100000", "RRULE:FREQ=YEARLY;UNTIL=99991231")
    with session_scope(alice) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _mime(_vcalendar(event)))
    with session_scope(alice) as session:
        assert "IPM.Schedule.Meeting.Request" in set(session.scalars(select(Item.message_class)))


def test_an_all_day_invite_ending_in_9999_is_still_delivered(
    alice: sessionmaker[Session],
) -> None:
    with session_scope(alice) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _mime(_spelled_all_day_ending_in_9999()))
    with session_scope(alice) as session:
        assert "IPM.Schedule.Meeting.Request" in set(session.scalars(select(Item.message_class)))


# --------------------------------------------------------------------------- #
# What a client is sent (the Layer-1 harness checks the response against the XSD at teardown).
# Year 1 included: the EAS serializers used to format it with an unpadded ``%Y`` on glibc
# (``1-01-01T00:00:00.000Z``, not an xs:dateTime); the server now pads
# every served year to four digits.
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[tuple[sessionmaker[Session], TestClient]]:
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


#: The edge cases above plus the ones that convert (or are floating) at year 1 on every platform.
_SYNCED = [
    *[(name, tz, vt, local) for name, tz, vt, local in EDGE_CASES],
    ("year1-new-york", "America/New_York", None, "00010101T120000"),
    ("year1-floating", "", None, "00010101T120000"),
]
_FOUR_DIGIT_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")


@pytest.mark.parametrize(
    ("tzid", "vtimezone", "local"),
    [pytest.param(tz, vt, local, id=name) for name, tz, vt, local in _SYNCED],
)
async def test_a_device_syncs_an_invite_at_the_edge_with_valid_four_digit_times(
    eas: tuple[sessionmaker[Session], TestClient],
    tzid: str,
    vtimezone: list[str] | None,
    local: str,
) -> None:
    factory, client = eas
    event = _at(tzid, local) if tzid else [f"DTSTART:{local}", f"DTEND:{local}"]
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _mime(_vcalendar(event, timezone=vtimezone)))
        folders = {
            role: session.scalar(
                select(Folder.fid).where(
                    Folder.mailbox_id == mailbox.id, Folder.special_role == role.value
                )
            )
            for role in (SpecialFolder.INBOX, SpecialFolder.CALENDAR)
        }
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    served: dict[SpecialFolder, Element] = {}
    for role, fid in folders.items():
        assert fid is not None
        first = await eas_client.sync(str(fid), "0")
        key = first.find("SyncKey")
        assert key is not None and key.text, role
        read = await eas_client.sync(str(fid), key.text, body_type=1)
        # The item is served; the harness (tests/schemas) validates its times as xs:dateTime when
        # the test ends.
        commands = read.find("Commands")
        add = commands.find("Add") if commands is not None else None
        data = add.find("ApplicationData") if add is not None else None
        assert data is not None, role
        served[role] = data
    request = served[SpecialFolder.INBOX].find("MeetingRequest")
    assert request is not None
    for tag in ("StartTime", "EndTime"):
        node = request.find(tag)
        assert node is not None and node.text is not None
        assert _FOUR_DIGIT_DATETIME.fullmatch(node.text), node.text
    # ... and the calendar copy's compact StartTime keeps its four digits as well.
    start = served[SpecialFolder.CALENDAR].find("StartTime")
    assert start is not None and start.text is not None
    assert COMPACT_UTC.fullmatch(start.text), start.text
