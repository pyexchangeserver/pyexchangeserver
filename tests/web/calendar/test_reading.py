"""What the calendar reads: events in a window, expanded for the viewer (``model.rows_between``,
``event_detail``, ``invitations_of``, ``search_rows``)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.store import session_scope
from pyexchangeserver.web.apps.calendar.model import (
    EventRow,
    calendars_of,
    event_detail,
    invitations_of,
    rows_between,
    search_rows,
)
from pyexchangeserver.web.apps.calendar.repeat import RepeatInput
from pyexchangeserver.web.apps.calendar.writes import delete_event, update_event

from .support import (
    AUCKLAND,
    LONDON,
    Account,
    add_user,
    all_day,
    default_fid,
    invite,
    save,
    timed,
)

TOKYO = ZoneInfo("Asia/Tokyo")


def week(factory: sessionmaker[Session], who: Account, first: date, zone: ZoneInfo, days: int = 7):
    with session_scope(factory) as session:
        calendars = calendars_of(session, who.mailbox_id, who.user_id)
        return rows_between(
            session, who.mailbox_id, calendars, (first, first + timedelta(days=days)), zone
        )


def fid_of(factory: sessionmaker[Session], who: Account) -> int:
    with session_scope(factory) as session:
        return default_fid(session, who)


def test_a_plain_event_is_where_its_instants_put_it(factory, alice) -> None:
    fid = fid_of(factory, alice)
    save(factory, alice, timed("Standup", date(2026, 10, 20), time(9), time(10), fid=fid))
    (row,) = week(factory, alice, date(2026, 10, 18), LONDON)
    assert (row.title, row.all_day, row.instance, row.repeats) == ("Standup", False, "", False)
    # 9:00 BST on 20 October is 08:00Z
    assert (row.start, row.end) == (
        datetime(2026, 10, 20, 8, tzinfo=UTC),
        datetime(2026, 10, 20, 9, tzinfo=UTC),
    )
    assert (row.colour, row.calendar_name, row.role) == ("red", "Calendar", "none")


def test_a_london_event_in_a_viewer_in_auckland_is_on_the_viewers_day(factory, alice) -> None:
    fid = fid_of(factory, alice)
    # 20 Oct 09:00 London (BST) = 08:00Z = 21:00 NZDT on the 20th; 14:00 London = 02:00 on the 21st.
    save(factory, alice, timed("Morning", date(2026, 10, 20), time(9), time(10), fid=fid))
    save(factory, alice, timed("Afternoon", date(2026, 10, 20), time(14), time(15), fid=fid))
    by_title = {r.title: r for r in week(factory, alice, date(2026, 10, 18), AUCKLAND)}
    assert by_title["Morning"].start.astimezone(AUCKLAND).date() == date(2026, 10, 20)
    assert by_title["Afternoon"].start.astimezone(AUCKLAND).date() == date(2026, 10, 21)
    assert by_title["Afternoon"].start.astimezone(AUCKLAND).hour == 2
    # the day window is the viewer's: Auckland's 21 Oct holds only the afternoon event
    only_21 = week(factory, alice, date(2026, 10, 21), AUCKLAND, days=1)
    assert [r.title for r in only_21] == ["Afternoon"]


def test_an_all_day_event_is_a_floating_day_in_every_viewers_zone(factory, alice) -> None:
    fid = fid_of(factory, alice)
    save(factory, alice, all_day("Holiday", date(2026, 10, 22), date(2026, 10, 23), fid=fid))
    for zone in (LONDON, AUCKLAND, TOKYO, ZoneInfo("America/Los_Angeles")):
        (row,) = week(factory, alice, date(2026, 10, 18), zone)
        assert row.all_day
        assert (row.first_day, row.last_day) == (date(2026, 10, 22), date(2026, 10, 23)), zone
    # and it is on the 22nd and 23rd only
    assert [r.title for r in week(factory, alice, date(2026, 10, 24), TOKYO, days=1)] == []
    assert [r.title for r in week(factory, alice, date(2026, 10, 23), TOKYO, days=1)] == ["Holiday"]


def test_a_weekly_series_keeps_its_wall_clock_across_the_clock_change(factory, alice) -> None:
    fid = fid_of(factory, alice)
    save(
        factory,
        alice,
        timed(
            "Weekly",
            date(2026, 10, 19),
            time(9),
            time(10),
            fid=fid,
            repeat=RepeatInput(kind="weekly"),
        ),
    )
    rows = week(factory, alice, date(2026, 10, 18), LONDON, days=21)
    assert [r.start.astimezone(LONDON).strftime("%d %H:%M") for r in rows] == [
        "19 09:00",
        "26 09:00",
        "02 09:00",
    ]
    # UTC moves by an hour at the change (BST until 25 October), the London wall clock does not
    assert [r.start.strftime("%d %H:%M") for r in rows] == ["19 08:00", "26 09:00", "02 09:00"]
    # the same series seen from Auckland (NZDT all through): 21:00, then 22:00 after the change
    seen = week(factory, alice, date(2026, 10, 18), AUCKLAND, days=21)
    assert [r.start.astimezone(AUCKLAND).strftime("%d %H:%M") for r in seen] == [
        "19 21:00",
        "26 22:00",
        "02 22:00",
    ]


def test_the_series_across_both_clock_changes_of_the_autumn(factory, alice) -> None:
    fid = fid_of(factory, alice)
    save(
        factory,
        alice,
        timed(
            "Standup",
            date(2026, 10, 23),
            time(8, 30),
            time(9),
            fid=fid,
            repeat=RepeatInput(kind="daily"),
        ),
    )
    rows = week(factory, alice, date(2026, 10, 24), LONDON, days=10)
    assert {r.start.astimezone(LONDON).strftime("%H:%M") for r in rows} == {"08:30"}
    assert len(rows) == 10
    new_york = ZoneInfo("America/New_York")
    seen = week(factory, alice, date(2026, 10, 24), new_york, days=10)
    hours = [r.start.astimezone(new_york).strftime("%H:%M") for r in seen]
    # London's 08:30 is 07:30Z until it changes back on the 25th, then 08:30Z; New York changes back
    # a week later (1 November): 03:30 EDT, then 04:30 EDT for a week, then 03:30 EST again.
    assert hours == ["03:30"] + ["04:30"] * 7 + ["03:30"] * 2


def test_a_series_with_an_edited_and_a_deleted_occurrence(factory, alice) -> None:
    fid = fid_of(factory, alice)
    made = save(
        factory,
        alice,
        timed(
            "Weekly",
            date(2026, 10, 19),
            time(9),
            time(10),
            fid=fid,
            repeat=RepeatInput(kind="weekly"),
        ),
    )
    with session_scope(factory) as session:
        detail = event_detail(
            session, alice.mailbox_id, alice.user_id, made.mid, "20261026T090000Z", LONDON
        )
        assert detail is not None
        edit = detail.form
        edit.title, edit.scope, edit.start_time, edit.end_time = "Moved", "this", time(11), time(12)
        assert update_event(
            session, alice.mailbox_id, alice.user_id, made.mid, edit, viewer=LONDON, week_start=0
        ).ok
        gone = event_detail(
            session, alice.mailbox_id, alice.user_id, made.mid, "20261102T090000Z", LONDON
        )
        assert gone is not None
        assert delete_event(
            session,
            alice.mailbox_id,
            alice.user_id,
            made.mid,
            change_number=gone.change_number,
            scope="this",
            occurrence="20261102T090000Z",
            viewer=LONDON,
        ).ok
    rows = week(factory, alice, date(2026, 10, 18), LONDON, days=28)
    assert [(r.title, r.start.astimezone(LONDON).strftime("%d %H:%M"), r.edited) for r in rows] == [
        ("Weekly", "19 09:00", False),
        ("Moved", "26 11:00", True),
        # 2 November is gone
        ("Weekly", "09 09:00", False),
    ]


def test_event_detail_for_an_occurrence_and_for_a_missing_one(factory, alice) -> None:
    fid = fid_of(factory, alice)
    made = save(
        factory,
        alice,
        timed(
            "Weekly",
            date(2026, 10, 19),
            time(9),
            time(10),
            fid=fid,
            repeat=RepeatInput(kind="weekly"),
            location="Room 1",
            alert=15,
            notes="Agenda",
        ),
    )
    with session_scope(factory) as session:
        detail = event_detail(
            session, alice.mailbox_id, alice.user_id, made.mid, "20261102T090000Z", LONDON
        )
        assert detail is not None
        assert (detail.title, detail.location, detail.alert, detail.notes) == (
            "Weekly",
            "Room 1",
            15,
            "Agenda",
        )
        assert detail.repeats and detail.repeat_text == "Every week on Mon"
        assert detail.zone_name == "Europe/London" and detail.locked == ""
        assert detail.form.start_date == date(2026, 11, 2) and detail.form.start_time == time(9)
        # an instant the pattern never produces, and an id nobody has, find nothing
        assert (
            event_detail(
                session, alice.mailbox_id, alice.user_id, made.mid, "20261103T090000Z", LONDON
            )
            is None
        )
        assert event_detail(session, alice.mailbox_id, alice.user_id, 999999, "", LONDON) is None


def test_an_event_of_another_mailbox_is_not_found(factory, alice) -> None:
    bob = add_user(factory, "bob@example.invalid")
    made = save(
        factory,
        alice,
        timed("Private", date(2026, 10, 20), time(9), time(10), fid=fid_of(factory, alice)),
    )
    with session_scope(factory) as session:
        assert event_detail(session, bob.mailbox_id, bob.user_id, made.mid, "", LONDON) is None


def test_search_finds_titles_and_locations_of_visible_calendars(factory, alice) -> None:
    fid = fid_of(factory, alice)
    save(
        factory,
        alice,
        timed("Dentist", date(2026, 10, 20), time(9), time(10), fid=fid, location="High Street"),
    )
    save(
        factory,
        alice,
        timed("Lunch", date(2026, 10, 21), time(12), time(13), fid=fid, location="Dentist's café"),
    )
    save(factory, alice, timed("Gym", date(2026, 10, 22), time(7), time(8), fid=fid))
    with session_scope(factory) as session:
        calendars = calendars_of(session, alice.mailbox_id, alice.user_id)
        found = search_rows(session, alice.mailbox_id, calendars, "dentist")
        assert [r.title for r in found] == ["Dentist", "Lunch"]
        assert search_rows(session, alice.mailbox_id, calendars, "100%") == []
        assert search_rows(session, alice.mailbox_id, calendars, "") == []


def test_a_meeting_the_user_organizes_and_the_one_they_are_invited_to(factory, alice) -> None:
    bob = add_user(factory, "bob@example.invalid", "Bob")
    made = save(
        factory,
        alice,
        timed("Planning", date(2026, 10, 20), time(14), time(15), fid=fid_of(factory, alice)),
    )
    invite(factory, alice, made.mid, bob)
    (mine,) = week(factory, alice, date(2026, 10, 18), LONDON)
    assert mine.role == "organizer"
    with session_scope(factory) as session:
        detail = event_detail(session, alice.mailbox_id, alice.user_id, made.mid, "", LONDON)
        assert detail is not None
        assert [(i.name, i.answer) for i in detail.invitees] == [("Bob", "No reply")]
        assert detail.role == "organizer" and detail.locked == "" and detail.guests == 1
    (theirs,) = week(factory, bob, date(2026, 10, 18), LONDON)
    assert theirs.role == "attendee" and theirs.response == 5  # not answered yet
    with session_scope(factory) as session:
        copy = event_detail(session, bob.mailbox_id, bob.user_id, theirs.mid, "", LONDON)
        assert copy is not None and copy.locked == "Only the organizer can change this meeting."
        assert copy.organizer == "Alice"
    # Bob's Inbox holds the unanswered invitation; Alice's holds none
    with session_scope(factory) as session:
        (invitation,) = invitations_of(session, bob.mailbox_id)
        assert invitation.title == "Planning" and invitation.organizer == "Alice"
        assert invitation.start == datetime(2026, 10, 20, 13, tzinfo=UTC)
        assert invitations_of(session, alice.mailbox_id) == []


def test_rows_are_in_the_calendar_colour_and_hidden_calendars_are_left_out(factory, alice) -> None:
    from pyexchangeserver.web.apps.calendar.calendars import create_calendar, set_visible

    fid = fid_of(factory, alice)
    with session_scope(factory) as session:
        made = create_calendar(session, alice.mailbox_id, alice.user_id, "Work", "blue")
        assert made.fid is not None
        work = made.fid
    save(factory, alice, timed("Home thing", date(2026, 10, 20), time(9), time(10), fid=fid))
    save(factory, alice, timed("Work thing", date(2026, 10, 20), time(11), time(12), fid=work))
    rows: list[EventRow] = week(factory, alice, date(2026, 10, 18), LONDON)
    assert {(r.title, r.colour, r.calendar_name) for r in rows} == {
        ("Home thing", "red", "Calendar"),
        ("Work thing", "blue", "Work"),
    }
    with session_scope(factory) as session:
        assert set_visible(session, alice.mailbox_id, alice.user_id, work, False).ok
    assert [r.title for r in week(factory, alice, date(2026, 10, 18), LONDON)] == ["Home thing"]


def test_a_series_whose_first_occurrence_is_deleted_still_opens_at_its_first_live_one(
    factory, alice
) -> None:
    fid = fid_of(factory, alice)
    made = save(
        factory,
        alice,
        timed(
            "Weekly",
            date(2026, 10, 19),
            time(9),
            time(10),
            fid=fid,
            repeat=RepeatInput(kind="weekly"),
        ),
    )
    with session_scope(factory) as session:
        first = event_detail(session, alice.mailbox_id, alice.user_id, made.mid, "", LONDON)
        assert first is not None and first.form.start_date == date(2026, 10, 19)
        assert delete_event(
            session,
            alice.mailbox_id,
            alice.user_id,
            made.mid,
            change_number=first.change_number,
            scope="this",
            occurrence="20261019T080000Z",
            viewer=LONDON,
        ).ok
        opened = event_detail(session, alice.mailbox_id, alice.user_id, made.mid, "", LONDON)
        assert opened is not None and opened.form.start_date == date(2026, 10, 26)
