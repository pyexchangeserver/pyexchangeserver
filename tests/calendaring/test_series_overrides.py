"""A series-level REQUEST carries the occurrence edits made before it (RFC 5546 §3.2.2).

``meetings.enqueue_invite`` used to write ONE master VEVENT, so every series-level REQUEST (a
reschedule, a new invitee, a "this and all future events" cut, a new place or notes) dropped the
occurrences the organizer had moved or deleted: an external attendee, and a local one under the
strict iMIP merge, saw the plain series again. Now the REQUEST is the master plus one
``RECURRENCE-ID`` VEVENT per edited occurrence, and each deleted occurrence is an ``EXDATE`` on the
master, all in the master's own form (UTC, TZID or VALUE=DATE).

The REQUEST text is read back with a small content-line parser of this file's own, not with the
parser under test (``content.imip.parse_vcalendar``, checked separately below for the round trip):
the ``icalendar`` library is not a dependency of this project and adding one for tests alone is not
worth it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email import message_from_bytes
from email.policy import default as default_policy
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import meetings
from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.content.imip import Party, build_meeting_email, parse_vcalendar
from pyexchangeserver.content.recurrence import Recurrence
from pyexchangeserver.delivery import deliver, restated_exceptions
from pyexchangeserver.eas.dataclasses.calendar import CALENDAR, deleted_instances
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.serializers import serialize_item
from pyexchangeserver.meetings import calendar_prop, enqueue_invite, materialise_appointment
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

ALICE = "alice@example.com"  # the organizer
BOB = "bob@example.com"  # a LOCAL attendee
CAROL = "carol@remote.example"
DAVE = "dave@remote.example"

START, END = "20260706T090000Z", "20260706T093000Z"  # a Monday
# The Mondays of the series, as the phone spells an InstanceId, and as the store keys them.
SECOND_DOTTED, SECOND = "2026-07-13T09:00:00.000Z", "20260713T090000Z"
THIRD_DOTTED, THIRD = "2026-07-20T09:00:00.000Z", "20260720T090000Z"
SIXTH_DOTTED, SIXTH = "2026-08-10T09:00:00.000Z", "20260810T090000Z"
SEVENTH_DOTTED, SEVENTH = "2026-08-17T09:00:00.000Z", "20260817T090000Z"
MONDAYS = {"Type": "1", "Interval": "1", "DayOfWeek": "2"}
_london = zone_for_iana("Europe/London", 2026)
assert _london is not None
LONDON_BLOB = _london.blob  # carries the zone's name, so the TZID is Europe/London
ALL_DAY_START, ALL_DAY_END = "20260706T000000Z", "20260707T000000Z"


@pytest.fixture(autouse=True)
def _before_the_meetings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The meetings are in July 2026; an occurrence already over is deleted quietly, so
    the clock stands before them."""
    monkeypatch.setattr(meetings, "_now", lambda: datetime(2026, 7, 1, tzinfo=UTC))


# --------------------------------------------------------------------------- #
# the iCalendar text, read back
# --------------------------------------------------------------------------- #


def _split_unquoted(text: str, sep: str) -> tuple[str, str]:
    quoted = False
    for index, char in enumerate(text):
        if char == '"':
            quoted = not quoted
        elif char == sep and not quoted:
            return text[:index], text[index + 1 :]
    return text, ""


@dataclass
class Event:
    """One VEVENT: its content lines as ``(NAME, {PARAM: value}, value)``."""

    lines: list[tuple[str, dict[str, str], str]]

    def values(self, name: str) -> list[str]:
        return [value for key, _params, value in self.lines if key == name]

    def params(self, name: str) -> list[dict[str, str]]:
        return [params for key, params, _value in self.lines if key == name]

    def one(self, name: str) -> str:
        (value,) = self.values(name)
        return value

    def has(self, name: str) -> bool:
        return bool(self.values(name))


@dataclass
class Calendar:
    method: str
    events: list[Event]
    timezones: list[str]  # the TZID of every VTIMEZONE

    @property
    def master(self) -> Event:
        (master,) = [e for e in self.events if not e.has("RECURRENCE-ID")]
        return master

    @property
    def overrides(self) -> list[Event]:
        return [e for e in self.events if e.has("RECURRENCE-ID")]


def parse(ical: str) -> Calendar:
    """A VCALENDAR as components and content lines (RFC 5545 §3.1 unfolding, quote-aware)."""
    unfolded = re.sub(r"\r?\n[ \t]", "", ical)
    stack: list[str] = []
    events: list[Event] = []
    timezones: list[str] = []
    method = ""
    for raw in unfolded.splitlines():
        if not raw.strip():
            continue
        head, value = _split_unquoted(raw, ":")
        name, rest = _split_unquoted(head, ";")
        name = name.upper()
        params: dict[str, str] = {}
        while rest:
            part, rest = _split_unquoted(rest, ";")
            key, _eq, val = part.partition("=")
            params[key.upper()] = val.strip('"')
        if name == "BEGIN":
            stack.append(value.upper())
            if value.upper() == "VEVENT":
                events.append(Event([]))
        elif name == "END":
            stack.pop()
        elif stack[-1:] == ["VEVENT"]:
            events[-1].lines.append((name, params, value))
        elif stack[-1:] == ["VTIMEZONE"] and name == "TZID":
            timezones.append(value)
        elif stack == ["VCALENDAR"] and name == "METHOD":
            method = value
    return Calendar(method, events, timezones)


def _vcalendar_of(event: Sequence[str]) -> str:
    """A minimal REQUEST around the given VEVENT lines (an inbound invite from outside)."""
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            "UID:until-series-1",
            "SUMMARY:Weekly",
            f"ORGANIZER;CN=Carol:mailto:{CAROL}",
            *event,
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )


# --------------------------------------------------------------------------- #
# the organizer's world
# --------------------------------------------------------------------------- #


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'series.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
        create_user(session, BOB, "pw", display_name="Bob Example")
    return factory


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _calendar(session: Session, address: str = ALICE) -> Folder:
    folder = folder_by_role(session, _mailbox(session, address).id, SpecialFolder.CALENDAR)
    assert folder is not None
    return folder


def _app(
    subject: str = "Review",
    *,
    start: str = START,
    end: str = END,
    all_day: bool = False,
    location: str = "Room 1",
    attendees: Sequence[str] = (CAROL,),
    recurrence: dict[str, str] | None = MONDAYS,
    timezone: str | None = None,
) -> Element:
    """The whole item as an iPhone (16.x) sends it, on an Add or on any Change of it."""
    app = Element("AirSync", "ApplicationData")
    if timezone is not None:
        app.add(Element("Calendar", "Timezone", text=timezone))
    for tag, value in (
        ("AllDayEvent", "1" if all_day else "0"),
        ("BusyStatus", "2"),
        ("Subject", subject),
        ("StartTime", start),
        ("EndTime", end),
        ("Sensitivity", "0"),
    ):
        app.add(Element("Calendar", tag, text=value))
    app.add(Element("AirSyncBase", "Location")).add(
        Element("AirSyncBase", "DisplayName", text=location)
    )
    if recurrence is not None:
        holder = app.add(Element("Calendar", "Recurrence"))
        for tag, value in recurrence.items():
            holder.add(Element("Calendar", tag, text=value))
    people = app.add(Element("Calendar", "Attendees"))
    for address in attendees:
        person = people.add(Element("Calendar", "Attendee"))
        person.add(Element("Calendar", "Email", text=address))
        person.add(Element("Calendar", "Name", text=address.split("@")[0]))
        person.add(Element("Calendar", "AttendeeType", text="1"))
    return app


def _occurrence(instance_id: str, **fields: str) -> Element:
    """A 16.x one-occurrence Change: ``airsyncbase:InstanceId`` plus the changed Calendar fields."""
    app = Element("AirSync", "ApplicationData")
    app.add(Element("AirSyncBase", "InstanceId", text=instance_id))
    for tag, value in fields.items():
        app.add(Element("Calendar", tag, text=value))
    return app


def _add(session: Session, app: Element) -> Item:
    item = CALENDAR.create(session, _calendar(session), app, protocol_version="16.1")
    session.flush()
    return item


def _edit(session: Session, item: Item, instance_id: str, **fields: str) -> None:
    CALENDAR.update(session, item, _occurrence(instance_id, **fields), protocol_version="16.1")
    session.flush()


def _delete(session: Session, item: Item, instance_id: str) -> None:
    CALENDAR.delete_occurrence(session, item, instance_id, protocol_version="16.1")
    session.flush()


def _change(session: Session, item: Item, app: Element) -> None:
    CALENDAR.update(session, item, app, protocol_version="16.1")
    session.flush()


@dataclass
class Sent:
    method: str
    to: list[str]
    ical: str

    @property
    def calendar(self) -> Calendar:
        return parse(self.ical)


def _sent(session: Session) -> list[Sent]:
    """Every iMIP message queued for a REMOTE recipient, oldest first."""
    out: list[Sent] = []
    for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)):
        message = message_from_bytes(bytes(row.mime_blob), policy=default_policy)
        part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
        out.append(
            Sent(str(part.get_param("method")), json.loads(row.envelope_to), part.get_content())
        )
    return out


def _stored_exceptions(item: Item) -> dict[str, dict[str, object]]:
    return json.loads(calendar_prop(item, "_exceptions") or "{}")


# --------------------------------------------------------------------------- #
# the REQUEST: master + overrides + EXDATEs
# --------------------------------------------------------------------------- #


def test_a_series_request_restates_the_moved_and_the_deleted_occurrence(tmp_path: Path) -> None:
    """Occurrence 2 moved, occurrence 3 deleted, the series then given a place and a longer slot."""
    with session_scope(_factory(tmp_path)) as session:
        item = _add(session, _app())
        _edit(
            session,
            item,
            SECOND_DOTTED,
            Subject="Review (moved)",
            StartTime="20260713T140000Z",
            EndTime="20260713T143000Z",
        )
        _delete(session, item, THIRD_DOTTED)

        _change(session, item, _app(location="Room 2", end="20260706T100000Z"))

        methods = [(m.method, m.calendar.events[0].one("SEQUENCE")) for m in _sent(session)]
        assert methods == [("REQUEST", "0"), ("REQUEST", "1"), ("CANCEL", "2"), ("REQUEST", "3")]
        series = _sent(session)[-1].calendar
        master, (override,) = series.master, series.overrides

        assert master.one("RRULE") == "FREQ=WEEKLY;BYDAY=MO"
        assert master.one("DTSTART") == START and master.one("DTEND") == "20260706T100000Z"
        assert master.values("EXDATE") == [THIRD]  # the deleted occurrence, in the master's form
        assert not master.has("RECURRENCE-ID")

        assert override.one("RECURRENCE-ID") == SECOND  # where the pattern put it
        assert override.one("DTSTART") == "20260713T140000Z"  # where it is now
        assert override.one("DTEND") == "20260713T143000Z"
        assert override.one("SUMMARY") == "Review (moved)"
        assert override.one("LOCATION") == "Room 2"  # the series' value where it did not override
        assert not override.has("RRULE") and not override.has("EXDATE")
        # Same meeting: UID, ORGANIZER, ATTENDEE lines and the series' SEQUENCE.
        for name in ("UID", "ORGANIZER", "ATTENDEE", "SEQUENCE", "DTSTAMP"):
            assert override.values(name) == master.values(name)
        assert master.one("SEQUENCE") == "3"


def test_the_restated_edits_round_trip_through_the_inbound_parser(tmp_path: Path) -> None:
    """What an attendee's server reads back out of the REQUEST is the organizer's exception map."""
    with session_scope(_factory(tmp_path)) as session:
        item = _add(session, _app())
        _edit(
            session,
            item,
            SECOND_DOTTED,
            Subject="Review (moved)",
            StartTime="20260713T140000Z",
            EndTime="20260713T143000Z",
        )
        _delete(session, item, THIRD_DOTTED)
        _change(session, item, _app(location="Room 2"))

        parsed = parse_vcalendar(_sent(session)[-1].ical)

    assert json.loads(parsed["exceptions"]) == {
        SECOND: {
            "StartTime": "20260713T140000Z",
            "EndTime": "20260713T143000Z",
            "Subject": "Review (moved)",
            "Location": "Room 2",
        },
        THIRD: {"Deleted": True},
    }
    assert parsed["dtstart"] == START and parsed["rrule"] == "FREQ=WEEKLY;BYDAY=MO"


def test_an_invitee_added_later_receives_the_earlier_edits(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _add(session, _app(attendees=(CAROL,)))
        _edit(
            session, item, SECOND_DOTTED, StartTime="20260713T140000Z", EndTime="20260713T143000Z"
        )
        _delete(session, item, THIRD_DOTTED)

        _change(session, item, _app(attendees=(CAROL, DAVE)))

        update = _sent(session)[-1]
        assert update.method == "REQUEST" and sorted(update.to) == [CAROL, DAVE]  # Dave gets it
        series = update.calendar
        assert series.master.values("EXDATE") == [THIRD]
        (override,) = series.overrides
        assert override.one("RECURRENCE-ID") == SECOND
        assert override.one("DTSTART") == "20260713T140000Z"
        # Dave is on the master AND on the override.
        for event in (series.master, override):
            assert [a.rsplit("mailto:", 1)[-1] for a in event.values("ATTENDEE")] == [CAROL, DAVE]


def test_a_cut_keeps_the_edits_before_it_and_drops_the_ones_past_it(tmp_path: Path) -> None:
    """ "This and all future events" from occurrence 5: the old series ends after occurrence 4."""
    with session_scope(_factory(tmp_path)) as session:
        item = _add(session, _app())
        _edit(
            session, item, SECOND_DOTTED, StartTime="20260713T140000Z", EndTime="20260713T143000Z"
        )
        _edit(session, item, SIXTH_DOTTED, Subject="Review (sixth)")
        _delete(session, item, SEVENTH_DOTTED)

        _change(session, item, _app(recurrence={**MONDAYS, "Until": "20260727T235959Z"}))

        series = _sent(session)[-1].calendar
        assert "UNTIL=20260727T235959Z" in series.master.one("RRULE")
        assert [o.one("RECURRENCE-ID") for o in series.overrides] == [SECOND]  # not the sixth
        assert not series.master.has("EXDATE")  # the seventh is past the end


def test_a_smaller_count_drops_the_overrides_past_the_last_occurrence(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _add(session, _app())
        _edit(session, item, SECOND_DOTTED, Subject="Review (second)")
        _edit(session, item, SIXTH_DOTTED, Subject="Review (sixth)")
        _delete(session, item, SEVENTH_DOTTED)

        _change(session, item, _app(recurrence={**MONDAYS, "Occurrences": "4"}))

        series = _sent(session)[-1].calendar
        assert "COUNT=4" in series.master.one("RRULE")
        assert [o.one("RECURRENCE-ID") for o in series.overrides] == [SECOND]
        assert not series.master.has("EXDATE")


def test_exceptions_left_outside_the_series_are_not_restated(tmp_path: Path) -> None:
    """Whatever the store holds beyond the series' end -- stale rows a cut left behind, an
    inbound path that never pruned -- names no occurrence and stays out of the REQUEST."""
    with session_scope(_factory(tmp_path)) as session:
        item = _add(session, _app(recurrence={**MONDAYS, "Occurrences": "4"}))
        item.properties.append(
            ItemProperty(
                prop_key="eas:Calendar:_exceptions",
                prop_type=0x1F,
                value_text=json.dumps(
                    {
                        SECOND: {"Subject": "kept"},
                        SIXTH: {"Subject": "past the end"},
                        SEVENTH: {"Deleted": True},
                        "20260629T090000Z": {"Deleted": True},  # before the series began
                        "not-an-instant": {"Subject": "garbage"},
                    }
                ),
            )
        )
        session.flush()
        meetings.bump_sequence(item)

        enqueue_invite(session, _mailbox(session, ALICE), item)

        series = _sent(session)[-1].calendar
        assert [o.one("RECURRENCE-ID") for o in series.overrides] == [SECOND]
        assert not series.master.has("EXDATE")


def test_an_edit_no_attendee_can_see_is_not_restated(tmp_path: Path) -> None:
    """An alarm edit, or the phone echoing the occurrence's own times back, is not an edit."""
    with session_scope(_factory(tmp_path)) as session:
        item = _add(session, _app())
        _edit(session, item, SECOND_DOTTED, Reminder="5")
        _edit(session, item, THIRD_DOTTED, StartTime=THIRD, EndTime="20260720T093000Z")
        _edit(session, item, SIXTH_DOTTED, Subject="Review (sixth)")
        assert set(_stored_exceptions(item)) == {SECOND, THIRD, SIXTH}  # all three are stored

        _change(session, item, _app(location="Room 2"))

        series = _sent(session)[-1].calendar
        assert [o.one("RECURRENCE-ID") for o in series.overrides] == [SIXTH]


def test_a_start_that_moves_renames_every_occurrence_so_nothing_is_restated(
    tmp_path: Path,
) -> None:
    """The organizer's own copy drops the edits when the whole series is moved (every InstanceId
    names another instant), and the REQUEST says what the organizer's copy says."""
    with session_scope(_factory(tmp_path)) as session:
        item = _add(session, _app())
        _edit(session, item, SECOND_DOTTED, Subject="Review (second)")
        _delete(session, item, THIRD_DOTTED)

        _change(session, item, _app(start="20260706T100000Z", end="20260706T103000Z"))

        series = _sent(session)[-1].calendar
        assert series.overrides == [] and not series.master.has("EXDATE")
        assert series.master.one("DTSTART") == "20260706T100000Z"


def test_a_one_off_meeting_and_a_cancel_carry_no_overrides(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _add(session, _app())
        _edit(session, item, SECOND_DOTTED, Subject="Review (second)")
        _delete(session, item, THIRD_DOTTED)

        meetings.cancel_meeting(session, _mailbox(session, ALICE), item)

        cancel = _sent(session)[-1]
        assert cancel.method == "CANCEL" and len(cancel.calendar.events) == 1
        assert not cancel.calendar.master.has("EXDATE")

        single = _add(session, _app("One-off", recurrence=None, start="20260801T090000Z"))
        assert single is not None
        (only,) = _sent(session)[-1].calendar.events
        assert not only.has("EXDATE") and not only.has("RRULE")


# --------------------------------------------------------------------------- #
# the master's own form: TZID and VALUE=DATE
# --------------------------------------------------------------------------- #


def test_a_tzid_series_restates_its_edits_in_the_masters_zone(tmp_path: Path) -> None:
    """A 09:00 London series, an occurrence moved in summer, one retitled and one deleted after
    the clocks go back on 25 October: every value is the zone's wall clock, one VTIMEZONE."""
    with session_scope(_factory(tmp_path)) as session:
        item = _add(
            session, _app(start="20260706T080000Z", end="20260706T083000Z", timezone=LONDON_BLOB)
        )
        _edit(
            session,
            item,
            "2026-07-13T08:00:00.000Z",
            StartTime="20260713T140000Z",  # 15:00 BST
            EndTime="20260713T143000Z",
        )
        _edit(session, item, "2026-11-02T09:00:00.000Z", Subject="Review (November)")
        _delete(session, item, "2026-07-20T08:00:00.000Z")  # 09:00 BST
        _delete(session, item, "2026-10-26T09:00:00.000Z")  # 09:00 GMT, the day after the change

        _change(
            session,
            item,
            _app(
                start="20260706T080000Z",
                end="20260706T083000Z",
                timezone=LONDON_BLOB,
                location="Room 2",
            ),
        )

        series = _sent(session)[-1].calendar
        assert series.timezones == ["Europe/London"]
        master = series.master
        assert master.params("DTSTART") == [{"TZID": "Europe/London"}]
        assert master.one("DTSTART") == "20260706T090000"  # local, no Z
        assert master.values("EXDATE") == ["20260720T090000", "20261026T090000"]
        assert master.params("EXDATE") == [{"TZID": "Europe/London"}] * 2
        moved, november = series.overrides
        assert moved.one("RECURRENCE-ID") == "20260713T090000"
        assert (moved.one("DTSTART"), moved.one("DTEND")) == ("20260713T150000", "20260713T153000")
        assert november.one("RECURRENCE-ID") == "20261102T090000"
        assert (november.one("DTSTART"), november.one("DTEND")) == (
            "20261102T090000",
            "20261102T093000",
        )
        assert november.one("SUMMARY") == "Review (November)"
        # Every date-time anywhere in the message is in that one zone, and the zone is defined.
        for event in series.events:
            for name in ("DTSTART", "DTEND", "RECURRENCE-ID", "EXDATE"):
                for params in event.params(name):
                    assert params == {"TZID": "Europe/London"}
                for value in event.values(name):
                    assert not value.endswith("Z")


def test_an_all_day_series_restates_its_edits_as_dates(tmp_path: Path) -> None:
    """An all-day series is dates in every VEVENT -- even when the phone sent a zone with it."""
    with session_scope(_factory(tmp_path)) as session:
        item = _add(
            session, _app(timezone=LONDON_BLOB, all_day=True, start=ALL_DAY_START, end=ALL_DAY_END)
        )
        _edit(
            session,
            item,
            "2026-07-13T00:00:00.000Z",
            StartTime="20260714T000000Z",  # a day later
            EndTime="20260715T000000Z",
        )
        _delete(session, item, "2026-07-20T00:00:00.000Z")

        _change(
            session,
            item,
            _app(
                timezone=LONDON_BLOB,
                location="Room 2",
                all_day=True,
                start=ALL_DAY_START,
                end=ALL_DAY_END,
            ),
        )

        series = _sent(session)[-1].calendar
        assert series.timezones == []  # a date has no zone
        master = series.master
        assert master.params("DTSTART") == [{"VALUE": "DATE"}]
        assert (master.one("DTSTART"), master.one("DTEND")) == ("20260706", "20260707")
        assert master.params("EXDATE") == [{"VALUE": "DATE"}]
        assert master.values("EXDATE") == ["20260720"]
        (override,) = series.overrides
        assert override.params("RECURRENCE-ID") == [{"VALUE": "DATE"}]
        assert override.one("RECURRENCE-ID") == "20260713"
        assert (override.one("DTSTART"), override.one("DTEND")) == ("20260714", "20260715")
        assert override.params("DTSTART") == override.params("DTEND") == [{"VALUE": "DATE"}]
        # ...and an attendee's server reads them back as the same all-day edits.
        parsed = parse_vcalendar(_sent(session)[-1].ical)
        assert parsed["allday"] == "1" and parsed["dtstart"] == "20260706T000000Z"
        assert json.loads(parsed["exceptions"]) == {
            "20260713T000000Z": {
                "StartTime": "20260714T000000Z",
                "EndTime": "20260715T000000Z",
                "Subject": "Review",
                "Location": "Room 2",
            },
            "20260720T000000Z": {"Deleted": True},
        }


def test_an_all_day_series_with_an_end_date_ends_on_a_date(tmp_path: Path) -> None:
    """RFC 5545 §3.3.10: an UNTIL has DTSTART's value type, so an all-day series ends on a DATE --
    and an attendee's server reads that date back as the stored end instant (midnight UTC of the
    day, whose end date is inclusive), for a local copy as for a Google-style inbound invite."""
    with session_scope(_factory(tmp_path)) as session:
        _add(
            session,
            _app(
                attendees=(BOB, CAROL),
                all_day=True,
                start=ALL_DAY_START,
                end=ALL_DAY_END,
                recurrence={**MONDAYS, "Until": "20260727T235959Z"},
            ),
        )

        master = _sent(session)[-1].calendar.master
        assert master.one("RRULE") == "FREQ=WEEKLY;BYDAY=MO;UNTIL=20260727"
        stored = Recurrence.from_json(calendar_prop(_copy(session), "_recurrence") or "")
        assert stored.until == "20260727T000000Z"

    all_day = ["DTSTART;VALUE=DATE:20260706", "DTEND;VALUE=DATE:20260707"]
    inbound = parse_vcalendar(
        _vcalendar_of([*all_day, "RRULE:FREQ=WEEKLY;BYDAY=MO;UNTIL=20260727"])
    )
    assert inbound["rrule"] == "FREQ=WEEKLY;BYDAY=MO;UNTIL=20260727T000000Z"
    timed = parse_vcalendar(
        _vcalendar_of(
            [
                "DTSTART:20260706T090000Z",
                "DTEND:20260706T093000Z",
                "RRULE:FREQ=WEEKLY;UNTIL=20260727",
            ]
        )
    )
    assert timed["rrule"] == "FREQ=WEEKLY;UNTIL=20260727"  # a timed series is not touched


def test_all_day_one_off_and_one_occurrence_messages_are_dates_too(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        _add(
            session,
            _app(
                "Holiday",
                all_day=True,
                start="20260801T000000Z",
                end="20260802T000000Z",
                recurrence=None,
            ),
        )
        (holiday,) = _sent(session)[-1].calendar.events
        assert holiday.params("DTSTART") == [{"VALUE": "DATE"}]
        assert (holiday.one("DTSTART"), holiday.one("DTEND")) == ("20260801", "20260802")

        series = _add(session, _app(all_day=True, start="20260706T000000Z", end="20260707T000000Z"))
        _edit(session, series, "2026-07-13T00:00:00.000Z", Subject="Review (second)")
        (occurrence,) = _sent(session)[-1].calendar.events
        assert occurrence.params("RECURRENCE-ID") == [{"VALUE": "DATE"}]
        assert occurrence.one("RECURRENCE-ID") == "20260713"
        assert (occurrence.one("DTSTART"), occurrence.one("DTEND")) == ("20260713", "20260714")


# --------------------------------------------------------------------------- #
# a LOCAL attendee: the REQUEST lands on their copy as exceptions, both protocols show them
# --------------------------------------------------------------------------- #


def _copy(session: Session, address: str = BOB) -> Item:
    calendar = _calendar(session, address)
    (copy,) = session.scalars(
        select(Item).where(Item.folder_id == calendar.id, Item.message_class == "IPM.Appointment")
    ).all()
    return copy


def _ews(item: Item) -> str:
    return serialize_item(item, "AllProperties")


def _eas_exceptions(item: Item) -> dict[str, list[str]]:
    """The phone's ``calendar:Exceptions`` stream: ``{InstanceId: [child tags]}``."""
    app = CALENDAR.serialize(item, [])
    holder = app.find("Exceptions")
    found: dict[str, list[str]] = {}
    for exception in holder.children if holder is not None else []:
        instance = exception.find("InstanceId")
        assert instance is not None and instance.text
        found[instance.text] = [child.tag for child in exception.children]
    return found


def _answer_the_series(session: Session, response_type: int = 3) -> None:
    """Bob answers the invitation in his Inbox (accept = 3)."""
    inbox = folder_by_role(session, _mailbox(session, BOB).id, SpecialFolder.INBOX)
    assert inbox is not None
    request = session.scalars(
        select(Item).where(
            Item.folder_id == inbox.id, Item.message_class == "IPM.Schedule.Meeting.Request"
        )
    ).first()
    assert request is not None
    materialise_appointment(session, _calendar(session, BOB), request, response_type)
    session.flush()


def test_a_cut_leaves_a_local_attendee_the_moved_and_the_deleted_occurrence(
    tmp_path: Path,
) -> None:
    """Before this fix a cut (a different RRULE) made the attendee's server drop what it held, and
    the REQUEST had nothing to put back: the moved occurrence jumped home, the deleted one came
    back. Now both survive, on the phone's stream and in the Mac's occurrence lists."""
    with session_scope(_factory(tmp_path)) as session:
        item = _add(session, _app(attendees=(BOB, CAROL)))
        _edit(
            session, item, SECOND_DOTTED, StartTime="20260713T140000Z", EndTime="20260713T143000Z"
        )
        _delete(session, item, THIRD_DOTTED)
        _edit(session, item, SIXTH_DOTTED, Subject="Review (sixth)")
        copy = _copy(session)
        assert deleted_instances(copy) == [THIRD]  # the per-occurrence mail already got there

        _change(
            session,
            item,
            _app(attendees=(BOB, CAROL), recurrence={**MONDAYS, "Until": "20260727T235959Z"}),
        )

        copy = _copy(session)
        assert set(_stored_exceptions(copy)) == {SECOND, THIRD}  # the sixth is past the cut
        assert _stored_exceptions(copy)[SECOND]["StartTime"] == "20260713T140000Z"
        assert _stored_exceptions(copy)[THIRD] == {"Deleted": True}
        eas = _eas_exceptions(copy)  # the phone
        assert set(eas) == {SECOND_DOTTED, THIRD_DOTTED}
        assert "Deleted" in eas[THIRD_DOTTED] and "StartTime" in eas[SECOND_DOTTED]
        mac = _ews(copy)  # the Mac
        assert "<t:ModifiedOccurrences>" in mac and "<t:DeletedOccurrences>" in mac
        assert "<t:OriginalStart>2026-07-13T09:00:00Z</t:OriginalStart>" in mac
        assert mac.count("<t:DeletedOccurrence>") == 1
        assert "<t:Start>2026-07-20T09:00:00Z</t:Start>" in mac


def test_an_invitee_added_later_gets_the_edits_on_their_calendar(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        item = _add(session, _app(attendees=(CAROL,)))
        _edit(
            session, item, SECOND_DOTTED, StartTime="20260713T140000Z", EndTime="20260713T143000Z"
        )
        _delete(session, item, THIRD_DOTTED)

        _change(session, item, _app(attendees=(CAROL, BOB)))  # Bob joins after the edits

        copy = _copy(session)
        assert set(_eas_exceptions(copy)) == {SECOND_DOTTED, THIRD_DOTTED}
        mac = _ews(copy)
        assert "<t:ModifiedOccurrences>" in mac and "<t:DeletedOccurrences>" in mac


def test_a_reschedule_keeps_the_edits_and_asks_the_attendee_again(tmp_path: Path) -> None:
    """A longer slot MOVES the meeting: the answer to the series is void, the edits stand."""
    with session_scope(_factory(tmp_path)) as session:
        item = _add(session, _app(attendees=(BOB, CAROL)))
        _edit(
            session, item, SECOND_DOTTED, StartTime="20260713T140000Z", EndTime="20260713T143000Z"
        )
        _delete(session, item, THIRD_DOTTED)
        _answer_the_series(session)
        assert calendar_prop(_copy(session), "ResponseType") == "3"

        _change(session, item, _app(attendees=(BOB, CAROL), end="20260706T100000Z"))

        copy = _copy(session)
        assert calendar_prop(copy, "EndTime") == "20260706T100000Z"
        assert calendar_prop(copy, "ResponseType") == "5"  # moved: asked again
        assert set(_eas_exceptions(copy)) == {SECOND_DOTTED, THIRD_DOTTED}
        assert deleted_instances(copy) == [THIRD]


def test_a_new_place_keeps_the_attendees_answers_to_the_series_and_to_an_occurrence(
    tmp_path: Path,
) -> None:
    """The attendee's own answers stay unless the meeting MOVED -- the series' and the one they
    gave to an edited occurrence, which the restated override must not overwrite."""
    with session_scope(_factory(tmp_path)) as session:
        item = _add(session, _app(attendees=(BOB, CAROL)))
        _edit(
            session, item, SECOND_DOTTED, StartTime="20260713T140000Z", EndTime="20260713T143000Z"
        )
        _answer_the_series(session)
        copy = _copy(session)
        CALENDAR.respond_to_occurrence(session, copy, SECOND_DOTTED, 2)  # tentative, occurrence 2
        assert _stored_exceptions(copy)[SECOND]["ResponseType"] == "2"

        _change(session, item, _app(attendees=(BOB, CAROL), location="Room 2"))

        copy = _copy(session)
        assert calendar_prop(copy, "ResponseType") == "3"  # the series answer stands
        kept = _stored_exceptions(copy)[SECOND]
        assert (kept["ResponseType"], kept["BusyStatus"]) == ("2", "1")  # so does the occurrence's
        assert kept["Location"] == "Room 2"  # while the restated override took the new place
        assert kept["StartTime"] == "20260713T140000Z"


def test_restating_an_override_that_moved_voids_only_that_occurrences_answer() -> None:
    held = json.dumps(
        {
            SECOND: {
                "StartTime": "20260713T140000Z",
                "EndTime": "20260713T143000Z",
                "Subject": "a",
                "ResponseType": "3",
                "BusyStatus": "2",
            },
            THIRD: {
                "StartTime": "20260720T140000Z",
                "EndTime": "20260720T143000Z",
                "ResponseType": "3",
                "BusyStatus": "2",
            },
            SIXTH: {"ResponseType": "4"},  # an answer to an occurrence nobody edited
        }
    )
    restated = json.dumps(
        {
            SECOND: {
                "StartTime": "20260713T140000Z",
                "EndTime": "20260713T143000Z",
                "Subject": "b",
            },
            THIRD: {"StartTime": "20260720T150000Z", "EndTime": "20260720T153000Z"},  # moved again
            SEVENTH: {"Deleted": True},
        }
    )

    merged = restated_exceptions(held, restated)

    assert merged[SECOND] == {
        "StartTime": "20260713T140000Z",
        "EndTime": "20260713T143000Z",
        "Subject": "b",  # what the organizer says now...
        "ResponseType": "3",
        "BusyStatus": "2",  # ...with what the attendee said, since it did not move
    }
    assert merged[THIRD] == {"StartTime": "20260720T150000Z", "EndTime": "20260720T153000Z"}
    assert merged[SIXTH] == {"ResponseType": "4"}  # not restated: untouched
    assert merged[SEVENTH] == {"Deleted": True}


# --------------------------------------------------------------------------- #
# inbound: an external organizer's multi-VEVENT REQUEST (what Outlook sends) already lands whole
# --------------------------------------------------------------------------- #

_OUTLOOK_LONDON = [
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


def _outlook_series(*, sequence: int, location: str) -> str:
    """A 10:00 London weekly series as Outlook sends it: the master with two EXDATEs and one
    RECURRENCE-ID VEVENT per edited occurrence, a Windows TZID with its VTIMEZONE."""
    tz = "TZID=GMT Standard Time"

    def event(*lines: str) -> list[str]:
        return [
            "BEGIN:VEVENT",
            "UID:outlook-series-1",
            "DTSTAMP:20260701T080000Z",
            f"SEQUENCE:{sequence}",
            "SUMMARY:Weekly sync",
            f"LOCATION:{location}",
            "ORGANIZER;CN=Carol:mailto:carol@remote.example",
            f"ATTENDEE;CN=Bob;RSVP=TRUE:mailto:{BOB}",
            *lines,
            "END:VEVENT",
        ]

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "METHOD:REQUEST",
        *_OUTLOOK_LONDON,
        *event(
            f"DTSTART;{tz}:20260713T100000",
            f"DTEND;{tz}:20260713T110000",
            "RRULE:FREQ=WEEKLY;BYDAY=MO",
            f"EXDATE;{tz}:20260727T100000",
            f"EXDATE;{tz}:20261026T100000",  # after the clocks went back
        ),
        *event(
            f"RECURRENCE-ID;{tz}:20260720T100000",
            f"DTSTART;{tz}:20260720T150000",
            f"DTEND;{tz}:20260720T160000",
        ),
        *event(
            f"RECURRENCE-ID;{tz}:20261102T100000",
            f"DTSTART;{tz}:20261102T110000",
            f"DTEND;{tz}:20261102T120000",
        ),
        "END:VCALENDAR",
        "",
    ]
    return "\r\n".join(lines)


def _deliver_outlook(session: Session, *, sequence: int, location: str = "Room 1") -> None:
    raw = build_meeting_email(
        organizer=Party(email=CAROL, name="Carol"),
        attendees=[Party(email=BOB, name="Bob")],
        subject="Weekly sync",
        vcalendar=_outlook_series(sequence=sequence, location=location),
    )
    deliver(session, _mailbox(session, BOB), raw)
    session.flush()


def test_an_outlook_style_series_request_lands_as_exceptions_on_both_protocols(
    tmp_path: Path,
) -> None:
    """Inbound needed no change: a REQUEST with RECURRENCE-ID VEVENTs and EXDATEs becomes the
    stored exception map, which the phone and the Mac both serve."""
    with session_scope(_factory(tmp_path)) as session:
        _deliver_outlook(session, sequence=0)

        copy = _copy(session)
        assert _stored_exceptions(copy) == {
            "20260720T090000Z": {
                "StartTime": "20260720T140000Z",  # 15:00 BST
                "EndTime": "20260720T150000Z",
                "Subject": "Weekly sync",
                "Location": "Room 1",
            },
            "20261102T100000Z": {
                "StartTime": "20261102T110000Z",  # after the change: GMT = UTC
                "EndTime": "20261102T120000Z",
                "Subject": "Weekly sync",
                "Location": "Room 1",
            },
            "20260727T090000Z": {"Deleted": True},
            "20261026T100000Z": {"Deleted": True},
        }
        phone = _eas_exceptions(copy)
        assert sorted(phone) == [
            "2026-07-20T09:00:00.000Z",
            "2026-07-27T09:00:00.000Z",
            "2026-10-26T10:00:00.000Z",
            "2026-11-02T10:00:00.000Z",
        ]
        assert "Deleted" in phone["2026-07-27T09:00:00.000Z"]
        mac = _ews(copy)
        assert mac.count("<t:DeletedOccurrence>") == 2
        assert "<t:OriginalStart>2026-07-20T09:00:00Z</t:OriginalStart>" in mac
        assert "<t:OriginalStart>2026-11-02T10:00:00Z</t:OriginalStart>" in mac


def test_the_next_outlook_update_keeps_the_edits_and_the_attendees_answers(
    tmp_path: Path,
) -> None:
    with session_scope(_factory(tmp_path)) as session:
        _deliver_outlook(session, sequence=0)
        _answer_the_series(session)
        CALENDAR.respond_to_occurrence(session, _copy(session), "2026-07-20T09:00:00.000Z", 3)

        _deliver_outlook(session, sequence=1, location="Room 2")  # a new place, restated edits

        copy = _copy(session)
        assert calendar_prop(copy, "ResponseType") == "3"
        assert deleted_instances(copy) == ["20260727T090000Z", "20261026T100000Z"]
        moved = _stored_exceptions(copy)["20260720T090000Z"]
        assert moved["Location"] == "Room 2" and moved["ResponseType"] == "3"
