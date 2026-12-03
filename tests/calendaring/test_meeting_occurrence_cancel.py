"""An inbound CANCEL carrying RECURRENCE-ID removes only that occurrence.

RFC 5546 §3.2.5: a CANCEL naming a RECURRENCE-ID cancels those instances and leaves the rest of
the series. This server now SENDS such CANCELs, and external organizers always have; the
attendee's series records each as a deleted exception -- the same
``{InstanceId: {"Deleted": true}}`` the EAS occurrence Delete writes -- instead of being marked
cancelled whole. A CANCEL without a RECURRENCE-ID keeps cancelling the whole meeting
(test_delivery_cancel.py).
"""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.dataclasses.calendar import CALENDAR, deleted_instances
from pyexchangeserver.meetings import calendar_prop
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
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

ORGANIZER = "carol@remote.example"
ATTENDEE = "alice@example.com"
UID = "series-uid"
SERIES_START, SERIES_END = "20260713T090000Z", "20260713T093000Z"  # a Monday
SECOND, THIRD, FOURTH = "20260720T090000Z", "20260727T090000Z", "20260803T090000Z"
WEEKLY = "FREQ=WEEKLY;BYDAY=MO"
_PT = 0x1F


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'occ.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ATTENDEE, "pw", display_name="Alice Attendee")
    return factory


def _mailbox(session: Session) -> Mailbox:
    user = user_by_address(session, ATTENDEE)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _vcalendar(method: str, *, instances: tuple[str, ...] = ()) -> str:
    """A REQUEST for the weekly series (no ``instances``) or a CANCEL naming ``instances``."""
    organizer, guest = Party(email=ORGANIZER, name="Carol"), Party(email=ATTENDEE)
    if not instances:
        return build_vcalendar(
            uid=UID,
            dtstamp="20260801T090000Z",
            dtstart=SERIES_START,
            dtend=SERIES_END,
            summary="Weekly",
            organizer=organizer,
            attendees=[guest],
            rrule=WEEKLY,
            method=method,
        )
    parts = [
        build_vcalendar(
            uid=UID,
            dtstamp="20260801T090000Z",
            dtstart=instance,
            dtend=instance,
            recurrence_id=instance,
            summary="Weekly",
            organizer=organizer,
            attendees=[guest],
            method=method,
            sequence=1,
        )
        for instance in instances
    ]
    # One VCALENDAR with a VEVENT per occurrence: lift the extra VEVENTs into the first.
    first, *rest = parts
    for other in rest:
        vevent = other[other.index("BEGIN:VEVENT") : other.index("END:VEVENT") + len("END:VEVENT")]
        first = first.replace("END:VCALENDAR", vevent + "\r\nEND:VCALENDAR")
    return first


def _mail(method: str, *, instances: tuple[str, ...] = (), vcalendar: str | None = None) -> bytes:
    organizer, guest = Party(email=ORGANIZER, name="Carol"), Party(email=ATTENDEE)
    return build_meeting_email(
        organizer=organizer,
        attendees=[guest],
        subject="Weekly",
        vcalendar=vcalendar or _vcalendar(method, instances=instances),
        method=method,
    )


def _series(session: Session, mailbox: Mailbox) -> Item:
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    assert calendar is not None
    (appointment,) = session.scalars(
        select(Item).where(Item.folder_id == calendar.id, Item.message_class == "IPM.Appointment")
    ).all()
    return appointment


def _exceptions(item: Item) -> dict[str, object]:
    return json.loads(calendar_prop(item, "_exceptions") or "{}")


def test_an_occurrence_cancel_records_a_deleted_exception_and_keeps_the_series(
    tmp_path: Path,
) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _mail("REQUEST"))
        series = _series(session, mailbox)
        before = series.change_number

        cancel = deliver(session, mailbox, _mail("CANCEL", instances=(THIRD,)))
        session.flush()

        assert cancel.message_class == "IPM.Schedule.Meeting.Canceled"  # still filed as mail
        assert _exceptions(series) == {THIRD: {"Deleted": True}}
        assert calendar_prop(series, "MeetingStatus") == "3"  # NOT 7: the series is alive
        assert calendar_prop(series, "_recurrence") is not None  # and still repeats
        assert calendar_prop(series, "StartTime") == SERIES_START
        assert series.change_number > before  # both protocols re-sync it
        assert deleted_instances(series) == [THIRD]


def test_the_cancelled_occurrence_leaves_the_phones_exception_stream(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _mail("REQUEST"))
        deliver(session, mailbox, _mail("CANCEL", instances=(SECOND,)))
        series = _series(session, mailbox)

        app = CALENDAR.serialize(series, [])
        exceptions = app.find("Exceptions")
        assert exceptions is not None
        (exception,) = exceptions.children
        instance = exception.find("InstanceId")
        assert instance is not None and instance.text == "2026-07-20T09:00:00.000Z"
        assert exception.find("Deleted") is not None


def test_other_occurrences_and_earlier_exceptions_are_kept(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _mail("REQUEST"))
        series = _series(session, mailbox)
        series.properties.append(
            ItemProperty(
                prop_key="eas:Calendar:_exceptions",
                prop_type=_PT,
                value_text=json.dumps(
                    {SECOND: {"Subject": "Moved"}, FOURTH: {"Subject": "Also moved"}}
                ),
            )
        )
        session.flush()

        deliver(session, mailbox, _mail("CANCEL", instances=(SECOND,)))  # an EDITED one, cancelled

        assert _exceptions(series) == {
            SECOND: {"Deleted": True},  # the edit is superseded
            FOURTH: {"Subject": "Also moved"},  # a neighbour is untouched
        }


def test_a_duplicate_occurrence_cancel_is_not_a_change(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _mail("REQUEST"))
        deliver(session, mailbox, _mail("CANCEL", instances=(THIRD,)))
        series = _series(session, mailbox)
        change_number = series.change_number

        deliver(session, mailbox, _mail("CANCEL", instances=(THIRD,)))

        assert series.change_number == change_number


def test_one_cancel_naming_several_occurrences_removes_them_all(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _mail("REQUEST"))
        deliver(session, mailbox, _mail("CANCEL", instances=(SECOND, THIRD)))
        assert deleted_instances(_series(session, mailbox)) == [SECOND, THIRD]


def test_an_organizer_cancel_in_the_series_zone_lands_on_the_utc_instance(tmp_path: Path) -> None:
    """This server (and Outlook) cancel in LOCAL time + TZID; the exception key is UTC."""
    london = [
        "BEGIN:VTIMEZONE",
        "TZID:Europe/London",
        "BEGIN:STANDARD",
        "DTSTART:19701025T020000",
        "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU",
        "TZOFFSETFROM:+0100",
        "TZOFFSETTO:+0000",
        "END:STANDARD",
        "BEGIN:DAYLIGHT",
        "DTSTART:19700329T010000",
        "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU",
        "TZOFFSETFROM:+0000",
        "TZOFFSETTO:+0100",
        "END:DAYLIGHT",
        "END:VTIMEZONE",
    ]
    cancel = build_vcalendar(
        uid=UID,
        dtstamp="20260801T090000Z",
        dtstart="20261026T100000",
        dtend="20261026T103000",
        recurrence_id="20261026T100000",  # 10:00 GMT, the Monday after the clocks went back
        summary="Weekly",
        organizer=Party(email=ORGANIZER),
        attendees=[Party(email=ATTENDEE)],
        method="CANCEL",
        sequence=1,
        tzid="Europe/London",
        vtimezone=london,
    )
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _mail("REQUEST"))
        deliver(session, mailbox, _mail("CANCEL", vcalendar=cancel))
        assert deleted_instances(_series(session, mailbox)) == ["20261026T100000Z"]


def test_an_unknown_meeting_or_an_organizers_own_meeting_is_left_alone(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        # Nothing on the calendar for this UID: filed, nothing to remove.
        cancel = deliver(session, mailbox, _mail("CANCEL", instances=(THIRD,)))
        assert cancel.message_class == "IPM.Schedule.Meeting.Canceled"

        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        organized = create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="Mine",
            properties=[
                ItemProperty(prop_key=f"eas:Calendar:{k}", prop_type=_PT, value_text=v)
                for k, v in {
                    "UID": UID,
                    "MeetingStatus": "1",
                    "StartTime": SERIES_START,
                    "EndTime": SERIES_END,
                }.items()
            ]
            + [
                ItemProperty(
                    prop_key="eas:Calendar:_recurrence",
                    prop_type=_PT,
                    value_text='{"type": 1, "interval": 1, "day_of_week": 2}',
                )
            ],
        )
        session.flush()
        before = organized.change_number

        deliver(session, mailbox, _mail("CANCEL", instances=(THIRD,)))  # spoofed / self-addressed

        assert organized.change_number == before
        assert deleted_instances(organized) == []


def test_a_cancel_of_the_whole_series_still_cancels_it_whole(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _mail("REQUEST"))
        whole = build_vcalendar(
            uid=UID,
            dtstamp="20260801T090000Z",
            dtstart=SERIES_START,
            dtend=SERIES_END,
            summary="Weekly",
            organizer=Party(email=ORGANIZER),
            attendees=[Party(email=ATTENDEE)],
            method="CANCEL",
            sequence=1,
        )
        deliver(session, mailbox, _mail("CANCEL", vcalendar=whole))
        series = _series(session, mailbox)
        assert calendar_prop(series, "MeetingStatus") == "7"
        assert deleted_instances(series) == []


def test_a_single_instance_invitation_is_cancelled_whole_when_it_is_the_named_one(
    tmp_path: Path,
) -> None:
    """An override-only REQUEST (invited to ONE occurrence) has no series to carry an exception."""
    request = build_vcalendar(
        uid="orphan-uid",
        dtstamp="20260801T090000Z",
        dtstart="20260803T100000Z",
        dtend="20260803T110000Z",
        recurrence_id=FOURTH,
        summary="One occurrence",
        organizer=Party(email=ORGANIZER),
        attendees=[Party(email=ATTENDEE)],
    )
    cancel = build_vcalendar(
        uid="orphan-uid",
        dtstamp="20260801T090000Z",
        dtstart="20260803T100000Z",
        dtend="20260803T110000Z",
        recurrence_id="20260803T100000Z",
        summary="One occurrence",
        organizer=Party(email=ORGANIZER),
        attendees=[Party(email=ATTENDEE)],
        method="CANCEL",
        sequence=1,
    )
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _mail("REQUEST", vcalendar=request))
        instance = _series(session, mailbox)
        assert calendar_prop(instance, "StartTime") == "20260803T100000Z"
        deliver(session, mailbox, _mail("CANCEL", vcalendar=cancel))
        assert calendar_prop(instance, "MeetingStatus") == "7"
