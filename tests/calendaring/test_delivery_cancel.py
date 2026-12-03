"""Inbound iMIP CANCEL handling at the delivery layer.

A ``method=CANCEL`` meeting message for a correlatable meeting files as
``IPM.Schedule.Meeting.Canceled`` and marks the attendee's (or a room's) calendar
copy cancelled (MeetingStatus ``|= 4``) — never deleting it, and never touching a
meeting this mailbox organizes. A UID-less CANCEL cannot correlate (a fabricated
UID would mis-mark another meeting) and files as plain ``IPM.Note``. These tests
drive :func:`pyexchangeserver.delivery.deliver` directly with iMIP REQUEST/CANCEL
mail; the EWS/EAS read paths for a stored cancellation are covered elsewhere.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.dataclasses.email import _meeting_message_type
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

_ORGANIZER = "carol@remote.example"  # an external organizer (not a local mailbox)
_ATTENDEE = "alice@example.com"
_ROOM = "room1@example.com"
_PT_UNICODE = 0x1F


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'cancel.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, _ATTENDEE, "pw", display_name="Alice Attendee")
        create_user(session, _ROOM, "pw", display_name="Room One", mailbox_type="Room")
    return factory


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _meeting_mail(
    *,
    uid: str,
    method: str,
    start: str = "20260801T150000Z",
    end: str = "20260801T160000Z",
    attendee: str = _ATTENDEE,
    sequence: int = 0,
) -> bytes:
    """An iMIP REQUEST/CANCEL from the external organizer. ``uid=""`` omits the UID."""
    organizer = Party(email=_ORGANIZER, name="Carol Organizer")
    guest = Party(email=attendee, name="Guest")
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20260801T090000Z",
        dtstart=start,
        dtend=end,
        summary="Sprint review",
        organizer=organizer,
        attendees=[guest],
        location="HQ",
        method=method,
        sequence=sequence,
    )
    return build_meeting_email(
        organizer=organizer,
        attendees=[guest],
        subject="Sprint review",
        vcalendar=vcalendar,
        method=method,
    )


def _calendar_appointments(session: Session, mailbox: Mailbox) -> list[Item]:
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    assert calendar is not None
    return list(
        session.scalars(
            select(Item).where(
                Item.folder_id == calendar.id, Item.message_class == "IPM.Appointment"
            )
        )
    )


def test_inbound_cancel_files_and_marks_appointment(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        # A REQUEST first places the tentative attendee copy (MeetingStatus 3).
        deliver(session, attendee, _meeting_mail(uid="cancel-uid", method="REQUEST"))
        session.flush()
        appts = _calendar_appointments(session, attendee)
        assert len(appts) == 1
        assert calendar_prop(appts[0], "MeetingStatus") == "3"  # meeting, attendee copy
        cn_before = appts[0].change_number

        # The CANCEL (same UID) files as a cancellation and marks the copy 7.
        item = deliver(
            session, attendee, _meeting_mail(uid="cancel-uid", method="CANCEL", sequence=1)
        )
        session.flush()
        assert item.message_class == "IPM.Schedule.Meeting.Canceled"
        appts = _calendar_appointments(session, attendee)
        assert len(appts) == 1  # marked in place — not duplicated, not deleted
        assert calendar_prop(appts[0], "MeetingStatus") == "7"  # meeting|received|cancelled
        assert appts[0].change_number > cn_before  # the mark bumped the change number


def test_cancel_stamped_method_request_still_cancels(tmp_path: Path) -> None:
    """A client that stamps every calendar part ``method=REQUEST`` (the MS-ASCAL suite's helper)
    but whose VCALENDAR says ``METHOD:CANCEL`` sends a cancellation (RFC 6047 section 2.4): the
    attendee's copy is marked cancelled, not refreshed by a second "invitation" that would put
    its tentative status (3) back and file another meeting request."""
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        deliver(session, attendee, _meeting_mail(uid="stamped-uid", method="REQUEST"))
        organizer = Party(email=_ORGANIZER, name="Carol Organizer")
        guest = Party(email=_ATTENDEE, name="Guest")
        cancel = build_vcalendar(
            uid="stamped-uid",
            dtstamp="20260801T090000Z",
            dtstart="20260801T150000Z",
            dtend="20260801T160000Z",
            summary="Sprint review",
            organizer=organizer,
            attendees=[guest],
            method="CANCEL",
            sequence=1,
        )
        mime = build_meeting_email(
            organizer=organizer,
            attendees=[guest],
            subject="CANCELLED:Sprint review",
            vcalendar=cancel,
            method="REQUEST",  # the stamp
        )
        item = deliver(session, attendee, mime)
        session.flush()
        assert item.message_class == "IPM.Schedule.Meeting.Canceled"
        (appointment,) = _calendar_appointments(session, attendee)
        assert calendar_prop(appointment, "MeetingStatus") == "7"


def test_uidless_cancel_files_as_plain_note(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        item = deliver(session, attendee, _meeting_mail(uid="", method="CANCEL"))
        session.flush()
        # Uncorrelatable (no UID): filed as plain mail, calendar untouched.
        assert item.message_class == "IPM.Note"
        assert _calendar_appointments(session, attendee) == []


def test_cancelled_meeting_message_type_falls_back_to_zero(tmp_path: Path) -> None:
    """A stored cancellation resolves MeetingMessageType 0 (the fallback).

    [MS-ASEMAIL] 2.2.2.47 defines no cancellation value; the delivery layer stores
    none on a Canceled item, so the serializer helper must resolve "0" — never the
    request path's "1", which would misrepresent a cancellation. (The EAS serializer
    guard that emits this on the wire is tested separately.)
    """
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        item = deliver(session, attendee, _meeting_mail(uid="mmt-uid", method="CANCEL"))
        session.flush()
        assert item.message_class == "IPM.Schedule.Meeting.Canceled"
        assert not any(p.prop_key == "eas:Email2:MeetingMessageType" for p in item.properties)
        assert _meeting_message_type(item) == "0"


def test_unknown_uid_cancel_files_quietly(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        # A CANCEL for a UID with no appointment on this calendar: still filed as a
        # cancellation, nothing to mark, no error.
        item = deliver(session, attendee, _meeting_mail(uid="never-seen", method="CANCEL"))
        session.flush()
        assert item.message_class == "IPM.Schedule.Meeting.Canceled"
        assert _calendar_appointments(session, attendee) == []


def test_cancel_never_touches_an_organized_meeting(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        calendar = folder_by_role(session, attendee.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        # An appointment THIS mailbox organizes (MeetingStatus 1 — no received bit).
        organized = create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="My own meeting",
            properties=[
                ItemProperty(
                    prop_key="eas:Calendar:UID", prop_type=_PT_UNICODE, value_text="org-uid"
                ),
                ItemProperty(
                    prop_key="eas:Calendar:MeetingStatus", prop_type=_PT_UNICODE, value_text="1"
                ),
            ],
        )
        session.flush()
        cn_before = organized.change_number

        # A self-addressed/spoofed CANCEL for that UID must never cancel a meeting
        # this mailbox organizes (it would kill a live meeting with no fan-out).
        deliver(session, attendee, _meeting_mail(uid="org-uid", method="CANCEL"))
        session.flush()
        assert calendar_prop(organized, "MeetingStatus") == "1"  # untouched
        assert organized.change_number == cn_before  # not even a change-number bump


def test_secondary_delivery_places_no_tentative_appointment(tmp_path: Path) -> None:
    """``hooks=False`` skips the tentative-placement block.

    A secondary, server-generated delivery — a delegate's informational copy of an
    ``IPM.Schedule.Meeting.Request`` — must land in the Inbox WITHOUT auto-placing
    the meeting on that recipient's own calendar; only the genuine primary delivery
    (``hooks=True``) does. Without this gate the delegate copy would double-book the
    delegate, and an OOF/delegate reply could re-enter the delivery hooks (loop).
    """
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        item = deliver(
            session,
            attendee,
            _meeting_mail(uid="secondary-uid", method="REQUEST"),
            hooks=False,
        )
        session.flush()
        # Filed as the meeting request in the Inbox, but the calendar stays empty.
        assert item.message_class == "IPM.Schedule.Meeting.Request"
        assert _calendar_appointments(session, attendee) == []


def test_secondary_delivery_never_auto_accepts_a_room(tmp_path: Path) -> None:
    """``hooks=False`` skips Room auto-accept too.

    A copy delivered into a Room mailbox with hooks off must not book the room or
    emit an auto-accept response — placement/auto-accept are primary-delivery only.
    """
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        room = _mailbox(session, _ROOM)
        deliver(
            session,
            room,
            _meeting_mail(uid="room-secondary", method="REQUEST", attendee=_ROOM),
            hooks=False,
        )
        session.flush()
        assert _calendar_appointments(session, room) == []


def test_cancel_frees_room_slot_for_rebooking(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        room = _mailbox(session, _ROOM)
        # The room books room-a for 15:00-16:00.
        deliver(session, room, _meeting_mail(uid="room-a", method="REQUEST", attendee=_ROOM))
        session.flush()
        # A CANCEL marks the booking cancelled (7) rather than deleting it.
        deliver(
            session,
            room,
            _meeting_mail(uid="room-a", method="CANCEL", attendee=_ROOM, sequence=1),
        )
        session.flush()
        booked = _calendar_appointments(session, room)
        assert len(booked) == 1
        assert calendar_prop(booked[0], "MeetingStatus") == "7"  # cancelled, frees the slot

        # room-b overlaps room-a's original window; without the cancel it would be
        # declined. The freed slot lets it book (_room_has_conflict skips cancelled).
        deliver(
            session,
            room,
            _meeting_mail(
                uid="room-b",
                method="REQUEST",
                attendee=_ROOM,
                start="20260801T153000Z",
                end="20260801T163000Z",
            ),
        )
        session.flush()
        uids = {calendar_prop(a, "UID") for a in _calendar_appointments(session, room)}
        assert uids == {"room-a", "room-b"}  # room-b booked into the freed window


# --------------------------------------------------------------------------- #
# The cancelled meeting is retitled "Canceled: ..." on the attendee's calendar
# --------------------------------------------------------------------------- #


def _cancel_mail(
    *,
    uid: str,
    summary: str,
    subject: str,
    attendee: str = _ATTENDEE,
    sequence: int = 1,
    recurrence_id: str | None = None,
    stamp: str = "CANCEL",
) -> bytes:
    """An iMIP CANCEL from the external organizer with the SUMMARY and mail Subject chosen.

    ``stamp`` is the Content-Type ``method`` of the calendar part ("REQUEST" is the MS-ASCAL
    suite's helper, which stamps every calendar part so; the VCALENDAR still says CANCEL)."""
    organizer = Party(email=_ORGANIZER, name="Carol Organizer")
    guest = Party(email=attendee, name="Guest")
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20260801T090000Z",
        dtstart="20260801T150000Z",
        dtend="20260801T160000Z",
        summary=summary,
        organizer=organizer,
        attendees=[guest],
        method="CANCEL",
        sequence=sequence,
        recurrence_id=recurrence_id,
    )
    return build_meeting_email(
        organizer=organizer,
        attendees=[guest],
        subject=subject,
        vcalendar=vcalendar,
        method=stamp,
    )


def _held(session: Session, mailbox: Mailbox) -> Item:
    (appointment,) = _calendar_appointments(session, mailbox)
    return appointment


def test_an_attendee_copy_is_retitled_and_the_change_syncs(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        deliver(session, attendee, _meeting_mail(uid="retitle-uid", method="REQUEST"))
        session.flush()
        before = _held(session, attendee).change_number
        assert _held(session, attendee).subject == "Sprint review"

        # Google/Apple: SUMMARY stays "Sprint review"; the mail Subject is the provider's own.
        cancel = deliver(
            session,
            attendee,
            _cancel_mail(
                uid="retitle-uid",
                summary="Sprint review",
                subject="Canceled event: Sprint review @ Sat Aug 1, 2026 3pm (alice@example.com)",
            ),
        )
        session.flush()

        copy = _held(session, attendee)
        assert copy.subject == "Canceled: Sprint review"
        assert calendar_prop(copy, "MeetingStatus") == "7"
        assert copy.change_number > before
        # The CANCEL email keeps its own subject in the Inbox.
        assert cancel.subject.strip().startswith("Canceled event: Sprint review @")


def test_an_outlook_cancel_is_not_doubled(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        deliver(session, attendee, _meeting_mail(uid="outlook-uid", method="REQUEST"))
        deliver(
            session,
            attendee,
            _cancel_mail(
                uid="outlook-uid",
                summary="Canceled: Sprint review",
                subject="Canceled: Sprint review",
            ),
        )
        session.flush()
        assert _held(session, attendee).subject == "Canceled: Sprint review"


def test_the_ms_ascal_cancel_is_found_by_the_cancel_mails_subject(tmp_path: Path) -> None:
    """[MS-ASCAL] S02_TC05: SUMMARY "Cancelled:" + subject, mail Subject "CANCELLED:" + subject;
    the attendee's calendar item is then looked up by the mail Subject."""
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        deliver(session, attendee, _meeting_mail(uid="ascal-uid", method="REQUEST"))
        deliver(
            session,
            attendee,
            _cancel_mail(
                uid="ascal-uid",
                summary="Cancelled:Sprint review",
                subject="CANCELLED:Sprint review",
                stamp="REQUEST",
            ),
        )
        session.flush()
        copy = _held(session, attendee)
        assert copy.subject == "CANCELLED:Sprint review"
        assert calendar_prop(copy, "MeetingStatus") == "7"


def test_a_meeting_renamed_before_it_was_cancelled_takes_the_new_name(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        deliver(session, attendee, _meeting_mail(uid="renamed-uid", method="REQUEST"))
        deliver(
            session,
            attendee,
            _cancel_mail(uid="renamed-uid", summary="Sprint retro", subject="Sprint retro"),
        )
        session.flush()
        assert _held(session, attendee).subject == "Canceled: Sprint retro"


def test_a_duplicate_cancel_changes_nothing(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        deliver(session, attendee, _meeting_mail(uid="dup-uid", method="REQUEST"))
        cancel = _cancel_mail(uid="dup-uid", summary="Sprint review", subject="Sprint review")
        deliver(session, attendee, cancel)
        session.flush()
        copy = _held(session, attendee)
        cn_after_first = copy.change_number
        assert copy.subject == "Canceled: Sprint review"

        deliver(session, attendee, cancel)  # the same CANCEL again (a redelivery)
        session.flush()
        copy = _held(session, attendee)
        assert copy.subject == "Canceled: Sprint review"  # not "Canceled: Canceled: ..."
        assert copy.change_number == cn_after_first  # no second change for the devices
        assert calendar_prop(copy, "MeetingStatus") == "7"


def test_a_localized_cancel_survives_a_redelivery(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        deliver(session, attendee, _meeting_mail(uid="de-uid", method="REQUEST"))
        cancel = _cancel_mail(
            uid="de-uid", summary="Abgesagt: Sprint review", subject="Abgesagt: Sprint review"
        )
        deliver(session, attendee, cancel)
        session.flush()
        copy = _held(session, attendee)
        assert copy.subject == "Abgesagt: Sprint review"
        cn_after_first = copy.change_number

        deliver(session, attendee, cancel)
        session.flush()
        assert _held(session, attendee).subject == "Abgesagt: Sprint review"
        assert _held(session, attendee).change_number == cn_after_first


def test_a_later_cancel_with_a_higher_sequence_still_raises_the_sequence(tmp_path: Path) -> None:
    """The title is idempotent but the SEQUENCE guard against a crossed REQUEST still moves."""
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        deliver(session, attendee, _meeting_mail(uid="seq-uid", method="REQUEST"))
        deliver(
            session,
            attendee,
            _cancel_mail(uid="seq-uid", summary="Sprint review", subject="Sprint review"),
        )
        copy = _held(session, attendee)
        cn_after_first = copy.change_number
        deliver(
            session,
            attendee,
            _cancel_mail(
                uid="seq-uid", summary="Sprint review", subject="Sprint review", sequence=3
            ),
        )
        session.flush()
        copy = _held(session, attendee)
        assert calendar_prop(copy, "Sequence") == "3"
        assert copy.subject == "Canceled: Sprint review"
        assert copy.change_number > cn_after_first


def test_an_organizers_own_meeting_is_not_retitled(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        calendar = folder_by_role(session, attendee.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        organized = create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="Sprint review",
            properties=[
                ItemProperty(
                    prop_key="eas:Calendar:UID", prop_type=_PT_UNICODE, value_text="mine-uid"
                ),
                ItemProperty(
                    prop_key="eas:Calendar:MeetingStatus", prop_type=_PT_UNICODE, value_text="1"
                ),
            ],
        )
        session.flush()
        cn_before = organized.change_number

        deliver(
            session,
            attendee,
            _cancel_mail(uid="mine-uid", summary="Sprint review", subject="Sprint review"),
        )
        session.flush()
        assert organized.subject == "Sprint review"
        assert calendar_prop(organized, "MeetingStatus") == "1"
        assert organized.change_number == cn_before


def test_a_room_booking_is_retitled_too(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        room = _mailbox(session, _ROOM)
        deliver(session, room, _meeting_mail(uid="room-uid", method="REQUEST", attendee=_ROOM))
        deliver(
            session,
            room,
            _cancel_mail(
                uid="room-uid", summary="Sprint review", subject="Sprint review", attendee=_ROOM
            ),
        )
        session.flush()
        assert _held(session, room).subject == "Canceled: Sprint review"


def test_an_empty_subject_copy_becomes_canceled_with_no_trailing_space(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        calendar = folder_by_role(session, attendee.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="",
            properties=[
                ItemProperty(
                    prop_key="eas:Calendar:UID", prop_type=_PT_UNICODE, value_text="blank-uid"
                ),
                ItemProperty(
                    prop_key="eas:Calendar:MeetingStatus", prop_type=_PT_UNICODE, value_text="3"
                ),
            ],
        )
        deliver(session, attendee, _cancel_mail(uid="blank-uid", summary="", subject="Canceled"))
        session.flush()
        assert _held(session, attendee).subject == "Canceled:"


def test_a_cancelled_series_is_retitled_and_an_occurrence_cancel_is_not(tmp_path: Path) -> None:
    """Cancelling the whole repeating meeting retitles it; one occurrence is a Deleted exception
    on the series, which keeps its title."""
    factory = _factory(tmp_path)
    organizer, guest = Party(email=_ORGANIZER, name="Carol Organizer"), Party(email=_ATTENDEE)
    weekly = build_vcalendar(
        uid="series-uid",
        dtstamp="20260801T090000Z",
        dtstart="20260803T150000Z",
        dtend="20260803T160000Z",
        summary="Weekly",
        organizer=organizer,
        attendees=[guest],
        rrule="FREQ=WEEKLY;BYDAY=MO",
    )
    request = build_meeting_email(
        organizer=organizer, attendees=[guest], subject="Weekly", vcalendar=weekly, method="REQUEST"
    )
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        deliver(session, attendee, request)
        deliver(
            session,
            attendee,
            _cancel_mail(
                uid="series-uid",
                summary="Weekly",
                subject="Weekly",
                recurrence_id="20260810T150000Z",
            ),
        )
        session.flush()
        series = _held(session, attendee)
        assert series.subject == "Weekly"  # one occurrence gone, the series stands
        assert calendar_prop(series, "MeetingStatus") == "3"

        deliver(
            session,
            attendee,
            _cancel_mail(uid="series-uid", summary="Weekly", subject="Weekly", sequence=2),
        )
        session.flush()
        assert _held(session, attendee).subject == "Canceled: Weekly"
        assert calendar_prop(_held(session, attendee), "MeetingStatus") == "7"


def test_a_single_occurrence_invitation_cancelled_whole_is_retitled(tmp_path: Path) -> None:
    """An invitation to ONE occurrence (no series) that the organizer cancels is cancelled whole,
    so it takes the cancelled title like any cancelled meeting."""
    factory = _factory(tmp_path)
    organizer, guest = Party(email=_ORGANIZER, name="Carol Organizer"), Party(email=_ATTENDEE)
    one = build_vcalendar(
        uid="orphan-uid",
        dtstamp="20260801T090000Z",
        dtstart="20260803T100000Z",
        dtend="20260803T110000Z",
        recurrence_id="20260803T100000Z",
        summary="One occurrence",
        organizer=organizer,
        attendees=[guest],
    )
    request = build_meeting_email(
        organizer=organizer,
        attendees=[guest],
        subject="One occurrence",
        vcalendar=one,
        method="REQUEST",
    )
    with session_scope(factory) as session:
        attendee = _mailbox(session, _ATTENDEE)
        deliver(session, attendee, request)
        cancel = build_vcalendar(
            uid="orphan-uid",
            dtstamp="20260801T090000Z",
            dtstart="20260803T100000Z",
            dtend="20260803T110000Z",
            recurrence_id="20260803T100000Z",
            summary="One occurrence",
            organizer=organizer,
            attendees=[guest],
            method="CANCEL",
            sequence=1,
        )
        mail = build_meeting_email(
            organizer=organizer,
            attendees=[guest],
            subject="Canceled: One occurrence",
            vcalendar=cancel,
            method="CANCEL",
        )
        deliver(session, attendee, mail)
        session.flush()
        copy = _held(session, attendee)
        assert copy.subject == "Canceled: One occurrence"
        assert calendar_prop(copy, "MeetingStatus") == "7"
        cn = copy.change_number

        deliver(session, attendee, mail)  # a duplicate: already cancelled, nothing to do
        session.flush()
        assert _held(session, attendee).change_number == cn
