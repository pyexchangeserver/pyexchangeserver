"""An invitation from Outlook.com, Google or Apple, placed on the attendee's calendar.

Drives :func:`pyexchangeserver.delivery.deliver` with the shapes in ``tests/support/imip_shapes.py``
and reads back what the copy holds: the copy is titled and described by the invite's SUMMARY /
DESCRIPTION, not by the Subject and body of the mail around it; the guest list with names and
roles, organizer name, reminder and privacy class; a length from DURATION and a day for a date;
a meeting this mailbox organizes is never overwritten by a message about it; only the
organizer's own REQUEST / CANCEL changes a calendar; and older versions are filed, not
applied.
"""

from __future__ import annotations

import json
import re
from email import message_from_bytes
from email.message import Message
from email.policy import default as default_policy
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from imip_shapes import (
    GOOGLE_ORGANIZER,
    OUTLOOK_ORGANIZER,
    apple_mail,
    google_calendar,
    google_mail,
    outlook_calendar,
    outlook_mail,
)
from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import calendar_copy_text, deliver
from pyexchangeserver.meetings import (
    EXCEPTIONS_KEY,
    RECURRENCE_KEY,
    calendar_prop,
    enqueue_reply,
    materialise_appointment,
)
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    Recipient,
    RecipientType,
    SpecialFolder,
    UserAddress,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

ALICE = "alice@example.com"
BOB = "bob@example.com"
BOB_ALIAS = "bob.alias@example.com"
ROOM = "room1@example.com"
_PT = 0x1F


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b5.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Attendee")
        bob = create_user(session, BOB, "pw", display_name="Bob Local")
        session.add(UserAddress(user_id=bob.id, address=BOB_ALIAS))
        create_user(session, ROOM, "pw", display_name="Room One", mailbox_type="Room")
    return factory


def _mailbox(session: Session, address: str = ALICE) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _appointments(session: Session, mailbox: Mailbox) -> list[Item]:
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    assert calendar is not None
    return list(
        session.scalars(
            select(Item).where(
                Item.folder_id == calendar.id, Item.message_class == "IPM.Appointment"
            )
        )
    )


def _inbox(session: Session, mailbox: Mailbox) -> list[Item]:
    inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
    assert inbox is not None
    return list(session.scalars(select(Item).where(Item.folder_id == inbox.id).order_by(Item.id)))


def _the_appointment(session: Session, mailbox: Mailbox) -> Item:
    (appointment,) = _appointments(session, mailbox)
    return appointment


def _guests(item: Item) -> dict[str, tuple[str, int | None, int | None]]:
    """address -> (display name, attendee type, attendee status) of the item's attendee rows."""
    return {
        r.email_address: (r.display_name, r.attendee_type, r.attendee_status)
        for r in item.recipients
        if r.recipient_type == RecipientType.TO
    }


def _add_line(ical_mail: bytes, line: str, *, before: str = "END:VEVENT") -> bytes:
    """``ical_mail`` with one more content line in its VEVENT (the part is 7-bit CRLF text)."""
    text = ical_mail.decode()
    return text.replace(before, f"{line}\r\n{before}", 1).encode()


# --------------------------------------------------------------------------- #
# The copy is titled and described by the invite
# --------------------------------------------------------------------------- #


def test_a_google_invite_is_titled_by_its_summary_not_the_notification_subject(
    tmp_path: Path,
) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        mail = deliver(session, mailbox, google_mail(ALICE, summary="Standup", uid="g-1"))
        session.flush()
        # The Inbox message is the notification, with the notification's own Subject.
        assert mail.message_class == "IPM.Schedule.Meeting.Request"
        assert mail.subject.startswith("Invitation: Standup @ Tue Oct 20, 2026 11am")
        appointment = _the_appointment(session, mailbox)
        assert appointment.subject == "Standup"
        # ...and the notes are the event's description, not Google's card with its RSVP links.
        assert appointment.body == "Weekly sync\nJoin: https://meet.google.example/abc-defg-hij"
        assert appointment.native_body_type == 1
        assert "calendar.google.example" not in (appointment.body or "")
        assert (appointment.body_preview or "").startswith("Weekly sync")


def test_the_html_rendition_of_the_notes_is_kept_when_there_is_one(tmp_path: Path) -> None:
    mail = _add_line(
        google_mail(ALICE, summary="Standup", uid="g-2"),
        "X-ALT-DESC;FMTTYPE=text/html:<p>Weekly <b>sync</b></p>",
    )
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, mail)
        appointment = _the_appointment(session, mailbox)
        assert appointment.native_body_type == 2
        assert appointment.body == "<p>Weekly <b>sync</b></p>"
        assert (appointment.body_preview or "").startswith("Weekly sync")  # the plain DESCRIPTION


def test_a_google_event_with_no_description_has_no_notes(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(
            session, mailbox, google_mail(ALICE, summary="Standup", uid="g-3", description=None)
        )
        appointment = _the_appointment(session, mailbox)
        assert (appointment.subject, appointment.body) == ("Standup", "")


def test_an_outlook_invite_keeps_its_rich_mail_body(tmp_path: Path) -> None:
    """An Exchange / Outlook invite's MIME body IS the appointment body (Teams block as a link)."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, outlook_mail(ALICE, uid="ol-1", summary="Roadmap review"))
        appointment = _the_appointment(session, mailbox)
        assert appointment.subject == "Roadmap review"
        assert appointment.native_body_type == 2
        assert 'href="https://teams.microsoft.example/l/meetup-join' in (appointment.body or "")


def test_an_outlook_invite_with_an_empty_mail_body_falls_back_to_its_description(
    tmp_path: Path,
) -> None:
    """Nothing but the calendar part: the .ics is all the invite says."""
    raw = (
        f"From: Olivia Outlook <{OUTLOOK_ORGANIZER}>\r\nTo: {ALICE}\r\n"
        "Subject: Roadmap review\r\nMIME-Version: 1.0\r\n"
        'Content-Type: text/calendar; method=REQUEST; charset="utf-8"\r\n\r\n'
        + outlook_calendar(uid="ol-2", summary="Roadmap review", attendees=[(ALICE, ALICE)])
    ).encode()
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, raw)
        appointment = _the_appointment(session, mailbox)
        assert appointment.native_body_type == 1
        assert (appointment.body or "").startswith("Agenda: roadmap review.")
        assert "Microsoft Teams meeting" in (appointment.body or "")


def test_an_apple_invite_has_its_notes_or_none(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, apple_mail(ALICE, uid="a-1", notes="Bring laptops"))
        deliver(session, mailbox, apple_mail(ALICE, uid="a-2", summary="Coffee"))
        by_title = {a.subject: a.body for a in _appointments(session, mailbox)}
        # Apple's mail body ("Ada Apple would like to invite you to an event.") is not the notes.
        assert by_title == {"Design crit": "Bring laptops", "Coffee": ""}


def test_the_subjects_spelling_stands_when_summary_matches_it_up_to_case(tmp_path: Path) -> None:
    """[MS-ASCAL] S02_TC05 looks a meeting up by the mail Subject it sent beside its SUMMARY."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        mail = google_mail(ALICE, summary="Design Review", subject="DESIGN REVIEW", uid="case-1")
        deliver(session, mailbox, mail)
        assert _the_appointment(session, mailbox).subject == "DESIGN REVIEW"


def test_a_long_or_multiline_summary_is_one_line_of_at_most_255_characters(tmp_path: Path) -> None:
    ical = google_calendar(uid="long-1", summary="x", attendees=[(ALICE, "Alice")])
    ical = ical.replace("SUMMARY:x", "SUMMARY:Line one\\nLine two   " + "y" * 400)
    mail = build_meeting_email(
        organizer=Party(email=GOOGLE_ORGANIZER, name="Gus Google"),
        attendees=[Party(email=ALICE)],
        subject="Invitation: something else",
        vcalendar=ical,
    )
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, mail)
        title = _the_appointment(session, mailbox).subject
        assert title.startswith("Line one Line two   y") and len(title) == 255 and "\n" not in title


def test_an_invite_with_no_summary_keeps_the_mail_subject(tmp_path: Path) -> None:
    ical = google_calendar(uid="nosum-1", summary="x", attendees=[(ALICE, "Alice")]).replace(
        "SUMMARY:x\r\n", ""
    )
    mail = build_meeting_email(
        organizer=Party(email=GOOGLE_ORGANIZER, name="Gus Google"),
        attendees=[Party(email=ALICE)],
        subject="Planning sync",
        vcalendar=ical,
    )
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, mail)
        assert _the_appointment(session, mailbox).subject == "Planning sync"


def test_an_updated_invite_refreshes_the_title_and_the_notes(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, google_mail(ALICE, summary="Standup", uid="g-up"))
        deliver(
            session,
            mailbox,
            google_mail(
                ALICE,
                summary="Standup (moved to the annex)",
                uid="g-up",
                sequence=1,
                description="New room: annex",
                dtstamp="20261014T080000Z",
            ),
        )
        appointment = _the_appointment(session, mailbox)
        assert (appointment.subject, appointment.body) == (
            "Standup (moved to the annex)",
            "New room: annex",
        )


def _queued_calendar(session: Session) -> tuple[Message, str]:
    """The one message queued for the relay: its headers and its (unfolded) calendar part."""
    (queued,) = session.scalars(select(OutboundMessage)).all()
    message = message_from_bytes(bytes(queued.mime_blob), policy=default_policy)
    part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
    text = part.get_content().replace("\r\n", "\n")
    return message, re.sub(r"\n[ \t]", "", text)


def test_the_reply_is_titled_by_the_summary_and_names_the_organizer(tmp_path: Path) -> None:
    """The REPLY to a Google invite used to be "Accepted: Invitation: Standup @ Tue ..." with an
    empty ``ORGANIZER;CN=`` -- the organizer's name was never kept."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        request = deliver(session, mailbox, google_mail(ALICE, summary="Standup", uid="g-re"))
        enqueue_reply(session, mailbox, request, "ACCEPTED")
        session.flush()
        message, ical = _queued_calendar(session)
        assert message["Subject"] == "Accepted: Standup"
        assert "SUMMARY:Standup\n" in ical
        assert f"ORGANIZER;CN=Gus Google:mailto:{GOOGLE_ORGANIZER}" in ical


def test_a_counter_proposal_is_titled_by_the_summary_too(tmp_path: Path) -> None:
    from pyexchangeserver.meetings import enqueue_counter

    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        request = deliver(session, mailbox, google_mail(ALICE, summary="Standup", uid="g-ctr"))
        enqueue_counter(session, mailbox, request, "20261021T100000Z", "20261021T103000Z")
        session.flush()
        message, ical = _queued_calendar(session)
        assert message["Subject"] == "New Time Proposed: Standup"
        assert "SUMMARY:Standup\n" in ical and "Invitation:" not in ical


def test_accepting_creates_a_copy_titled_the_same_way(tmp_path: Path) -> None:
    """The accept path builds the copy from the stored request: the same title, notes and guests."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        request = deliver(
            session, mailbox, google_mail(ALICE, summary="Standup", uid="g-acc"), hooks=False
        )
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None and _appointments(session, mailbox) == []  # not auto-placed
        appointment = materialise_appointment(session, calendar, request, 3)
        assert appointment.subject == "Standup"
        assert appointment.body == "Weekly sync\nJoin: https://meet.google.example/abc-defg-hij"
        assert _guests(appointment)[ALICE][0] == "Pyx Attendee"
        assert calendar_prop(appointment, "OrganizerName") == "Gus Google"


def test_copy_text_of_a_request_stored_before_the_invite_text_was_kept(tmp_path: Path) -> None:
    """A request filed by an older build has no title / notes rows: it reads as the mail does."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        request = deliver(session, mailbox, google_mail(ALICE, summary="Standup", uid="g-old"))
        request.properties[:] = [
            p
            for p in request.properties
            if p.prop_key not in ("eas:Calendar:_summary", "eas:Calendar:_notes")
        ]
        text = calendar_copy_text(request)
        assert text.subject == request.subject and text.body == request.body


# --------------------------------------------------------------------------- #
# Guests, organizer name, reminder, privacy class
# --------------------------------------------------------------------------- #


def test_the_copy_lists_the_guests_with_names_and_roles(tmp_path: Path) -> None:
    mail = google_mail(
        ALICE,
        uid="g-guests",
        optional=[("opal@x.example", "Opal Optional")],
        accepted=[("abe@x.example", "Abe Accepted")],
        rooms=[("room4@resource.example", "HQ Room 4")],
    )
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, mail)
        guests = _guests(_the_appointment(session, mailbox))
        assert guests == {
            GOOGLE_ORGANIZER: ("Gus Google", 1, 3),  # Google lists the organizer, already accepted
            ALICE: ("Pyx Attendee", 1, None),  # the owner's own row carries no status
            "opal@x.example": ("Opal Optional", 2, None),
            "abe@x.example": ("Abe Accepted", 1, 3),
            "room4@resource.example": ("HQ Room 4", 3, 3),
        }


def test_the_copy_names_the_organizer_and_carries_the_reminder_and_class(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(
            session, mailbox, google_mail(ALICE, uid="g-meta", privacy="PRIVATE", alarm="-PT30M")
        )
        appointment = _the_appointment(session, mailbox)
        assert calendar_prop(appointment, "OrganizerName") == "Gus Google"
        assert calendar_prop(appointment, "OrganizerEmail") == GOOGLE_ORGANIZER
        assert calendar_prop(appointment, "Reminder") == "30"
        assert calendar_prop(appointment, "Sensitivity") == "2"
        assert calendar_prop(appointment, "MeetingStatus") == "3"  # still the attendee's copy


def test_an_outlook_invite_has_its_alarm_and_a_normal_class(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, outlook_mail(ALICE, uid="ol-meta"))
        appointment = _the_appointment(session, mailbox)
        assert calendar_prop(appointment, "Reminder") == "15"
        assert calendar_prop(appointment, "Sensitivity") == "0"
        assert calendar_prop(appointment, "OrganizerName") == "Olivia Outlook"
        assert _guests(appointment) == {ALICE: (ALICE, 1, None)}


def test_an_invite_without_an_alarm_sets_no_reminder(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, outlook_mail(ALICE, uid="ol-noalarm", alarm=None))
        assert calendar_prop(_the_appointment(session, mailbox), "Reminder") is None


def test_an_update_replaces_the_guest_list_and_keeps_the_users_own_reminder(
    tmp_path: Path,
) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, google_mail(ALICE, uid="g-upd", alarm="-PT30M"))
        appointment = _the_appointment(session, mailbox)
        # The user turns the alert to an hour on their own copy.
        reminder = next(p for p in appointment.properties if p.prop_key == "eas:Calendar:Reminder")
        reminder.value_text = "60"
        deliver(
            session,
            mailbox,
            google_mail(
                ALICE,
                uid="g-upd",
                sequence=1,
                dtstamp="20261014T090000Z",
                alarm="-PT15M",
                optional=[("new@x.example", "Nia New")],
            ),
        )
        appointment = _the_appointment(session, mailbox)
        assert "new@x.example" in _guests(appointment)  # the new guest list
        assert calendar_prop(appointment, "Reminder") == "60"  # their alert, not the invite's


def test_an_update_seeds_a_reminder_the_copy_does_not_have(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, google_mail(ALICE, uid="g-seed", alarm=None))
        assert calendar_prop(_the_appointment(session, mailbox), "Reminder") is None
        deliver(
            session,
            mailbox,
            google_mail(
                ALICE, uid="g-seed", sequence=1, dtstamp="20261014T090000Z", alarm="-PT15M"
            ),
        )
        assert calendar_prop(_the_appointment(session, mailbox), "Reminder") == "15"


def test_a_resend_changes_nothing_and_a_new_guest_does(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        mail = google_mail(ALICE, uid="g-resend")
        deliver(session, mailbox, mail)
        appointment = _the_appointment(session, mailbox)
        before = appointment.change_number
        deliver(session, mailbox, mail)  # the very same message again
        session.refresh(appointment)
        assert appointment.change_number == before  # nothing the copy did not already hold
        deliver(
            session,
            mailbox,
            google_mail(ALICE, uid="g-resend", optional=[("more@x.example", "Mo Re")]),
        )
        session.refresh(appointment)
        assert appointment.change_number > before
        assert "more@x.example" in _guests(appointment)


def test_the_guest_rows_do_not_make_the_copy_an_organizers_meeting(tmp_path: Path) -> None:
    from pyexchangeserver.meetings import is_organizer_meeting

    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, google_mail(ALICE, uid="g-own"))
        appointment = _the_appointment(session, mailbox)
        assert appointment.recipients and not is_organizer_meeting(appointment)


# --------------------------------------------------------------------------- #
# DURATION, and a date with no end
# --------------------------------------------------------------------------- #


def test_an_invite_with_a_duration_is_placed_with_its_end(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, apple_mail(ALICE, uid="a-dur", end=None, duration="PT90M"))
        appointment = _the_appointment(session, mailbox)
        assert calendar_prop(appointment, "StartTime") == "20261020T100000Z"
        assert calendar_prop(appointment, "EndTime") == "20261020T113000Z"


def test_a_date_only_invite_is_placed_as_a_one_day_all_day_event(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, apple_mail(ALICE, uid="a-day", end=None, all_day=True))
        appointment = _the_appointment(session, mailbox)
        assert calendar_prop(appointment, "AllDayEvent") == "1"
        assert calendar_prop(appointment, "StartTime") == "20261020T000000Z"
        assert calendar_prop(appointment, "EndTime") == "20261021T000000Z"


def test_a_timed_invite_with_no_end_at_all_is_placed_with_no_length(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, apple_mail(ALICE, uid="a-zero", end=None))
        appointment = _the_appointment(session, mailbox)
        assert calendar_prop(appointment, "StartTime") == calendar_prop(appointment, "EndTime")


# --------------------------------------------------------------------------- #
# A meeting this mailbox organizes
# --------------------------------------------------------------------------- #


def _organized_meeting(session: Session, mailbox: Mailbox, uid: str, **extra: str) -> Item:
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    assert calendar is not None
    props = {
        "eas:Calendar:UID": uid,
        "eas:Calendar:MeetingStatus": "1",
        "eas:Calendar:ResponseType": "1",
        "eas:Calendar:OrganizerEmail": mailbox.owner.primary_address,
        "eas:Calendar:StartTime": "20261020T100000Z",
        "eas:Calendar:EndTime": "20261020T103000Z",
        "eas:Calendar:Sequence": "2",
        **extra,
    }
    item = create_item(
        session,
        folder=calendar,
        message_class="IPM.Appointment",
        subject="Our own meeting",
        body="our notes",
        native_body_type=1,
        recipients=[
            Recipient(
                recipient_type=RecipientType.TO, email_address="x@x.example", display_name="X"
            )
        ],
        properties=[
            ItemProperty(prop_key=k, prop_type=_PT, value_text=v) for k, v in props.items()
        ],
    )
    session.flush()
    return item


def _reflected(uid: str, *, summary: str = "Somebody else's title", **calendar: Any) -> bytes:
    """The organizer's own invitation coming back to them: a list that includes them reflects it,
    or a looped copy. It is FROM the organizer (so the sender policy lets it through)."""
    return outlook_mail(
        ALICE,
        uid=uid,
        summary=summary,
        sender=ALICE,
        sender_name="Alice Attendee",
        organizer=(ALICE, "Alice Attendee"),
        **calendar,
    )


def test_a_reflected_invite_never_overwrites_the_organizers_meeting(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        own = _organized_meeting(session, mailbox, "own-1")
        before = own.change_number
        message = deliver(
            session, mailbox, _reflected("own-1", sequence=9, dtstamp="20261015T000000Z")
        )
        session.flush()
        assert message.message_class == "IPM.Schedule.Meeting.Request"  # the mail still files
        (appointment,) = _appointments(session, mailbox)
        assert appointment is own and own.change_number == before
        assert (own.subject, own.body) == ("Our own meeting", "our notes")
        assert calendar_prop(own, "MeetingStatus") == "1"  # still the organizer's
        assert calendar_prop(own, "ResponseType") == "1"
        assert calendar_prop(own, "Sequence") == "2"
        assert [r.email_address for r in own.recipients] == ["x@x.example"]


def test_a_reflected_one_occurrence_request_does_not_touch_the_organizers_series(
    tmp_path: Path,
) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        own = _organized_meeting(session, mailbox, "own-2", **{RECURRENCE_KEY: '{"Type": 1}'})
        before = own.change_number
        deliver(
            session,
            mailbox,
            _reflected(
                "own-2",
                recurrence_id="20261027T110000",
                start="20261027T140000",
                end="20261027T143000",
                sequence=3,
            ),
        )
        assert own.change_number == before
        assert EXCEPTIONS_KEY not in {p.prop_key for p in own.properties}


def test_a_reflected_invite_does_not_book_over_a_rooms_own_meeting(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        room = _mailbox(session, ROOM)
        own = _organized_meeting(session, room, "own-room")
        before = own.change_number
        deliver(
            session,
            room,
            outlook_mail(
                ROOM,
                uid="own-room",
                sender=ROOM,
                sender_name="Room One",
                organizer=(ROOM, "Room One"),
                sequence=4,
            ),
        )
        assert own.change_number == before and calendar_prop(own, "MeetingStatus") == "1"
        assert session.scalars(select(OutboundMessage)).all() == []  # and no reply went out


def test_accepting_a_looped_copy_does_not_rewrite_the_organizers_meeting(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        own = _organized_meeting(session, mailbox, "own-3")
        request = deliver(session, mailbox, _reflected("own-3"), hooks=False)
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        before = own.change_number
        answered = materialise_appointment(session, calendar, request, 3)
        assert answered is own and own.change_number == before
        assert (own.subject, calendar_prop(own, "MeetingStatus")) == ("Our own meeting", "1")


def test_declining_a_looped_copy_does_not_delete_the_organizers_meeting(tmp_path: Path) -> None:
    from pyexchangeserver.meetings import decline_appointment

    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        own = _organized_meeting(session, mailbox, "own-5")
        request = deliver(session, mailbox, _reflected("own-5"), hooks=False)
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        decline_appointment(session, calendar, request)
        session.flush()
        assert _appointments(session, mailbox) == [own]


def test_a_cancel_still_never_touches_the_organizers_meeting(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        own = _organized_meeting(session, mailbox, "own-4")
        deliver(session, mailbox, _reflected("own-4", method="CANCEL", sequence=5))
        assert calendar_prop(own, "MeetingStatus") == "1"


# --------------------------------------------------------------------------- #
# Who may change a calendar
# --------------------------------------------------------------------------- #


def _placed(session: Session, mailbox: Mailbox, uid: str = "pol-1") -> Item:
    deliver(session, mailbox, outlook_mail(ALICE, uid=uid, summary="Original title"))
    return _the_appointment(session, mailbox)


def test_an_attendees_forward_files_as_mail_and_places_nothing(tmp_path: Path) -> None:
    forwarded = outlook_mail(
        ALICE, uid="fwd-1", sender="bob.friend@gmail.example", sender_name="Bob"
    )
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        message = deliver(session, mailbox, forwarded)
        assert message.message_class == "IPM.Note"  # ordinary mail, calendar part intact
        assert b"text/calendar" in bytes(message.mime_blob or b"")
        assert _appointments(session, mailbox) == []


def test_a_stranger_cannot_cancel_a_meeting_by_mailing_its_uid(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        copy = _placed(session, mailbox)
        before = copy.change_number
        message = deliver(
            session,
            mailbox,
            outlook_mail(
                ALICE,
                uid="pol-1",
                method="CANCEL",
                sequence=9,
                sender="mallory@evil.example",
                sender_name="Mallory",
            ),
        )
        assert message.message_class == "IPM.Note"
        assert copy.change_number == before and calendar_prop(copy, "MeetingStatus") == "3"
        assert copy.subject == "Original title"


def test_a_stranger_cannot_rewrite_a_meeting_with_a_higher_sequence(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        copy = _placed(session, mailbox)
        before = copy.change_number
        message = deliver(
            session,
            mailbox,
            outlook_mail(
                ALICE,
                uid="pol-1",
                summary="Pwned",
                sequence=9,
                dtstamp="20261015T000000Z",
                start="20261020T030000",
                end="20261020T033000",
                sender="mallory@evil.example",
                sender_name="Mallory",
            ),
        )
        assert message.message_class == "IPM.Note"
        assert (copy.subject, copy.change_number) == ("Original title", before)
        assert calendar_prop(copy, "StartTime") == "20261020T100000Z"


def test_the_organizers_own_update_is_applied(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        copy = _placed(session, mailbox)
        deliver(
            session,
            mailbox,
            outlook_mail(
                ALICE,
                uid="pol-1",
                summary="Renamed by the organizer",
                sequence=1,
                dtstamp="20261014T100000Z",
            ),
        )
        assert copy.subject == "Renamed by the organizer"


def test_a_delegate_named_by_sent_by_may_send_for_the_organizer(tmp_path: Path) -> None:
    assistant = "assistant@icloud.example"
    mail = apple_mail(
        ALICE, uid="sb-1", sent_by=assistant, sender=assistant, sender_name="Ada's Assistant"
    )
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        message = deliver(session, mailbox, mail)
        assert message.message_class == "IPM.Schedule.Meeting.Request"
        assert _the_appointment(session, mailbox).subject == "Design crit"


def test_a_sent_by_that_is_not_the_sender_does_not_help(tmp_path: Path) -> None:
    mail = apple_mail(
        ALICE,
        uid="sb-2",
        sent_by="assistant@icloud.example",
        sender="someone.else@icloud.example",
        sender_name="Someone Else",
    )
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        assert deliver(session, mailbox, mail).message_class == "IPM.Note"
        assert _appointments(session, mailbox) == []


def test_the_distinct_sender_header_may_be_the_organizer(tmp_path: Path) -> None:
    """From is a list / relay, Sender: the organizer's own address."""
    base = outlook_mail(ALICE, uid="sh-1", sender="relay@lists.example", sender_name="A List")
    mail = base.replace(b"\nTo:", f"\nSender: {OUTLOOK_ORGANIZER}\nTo:".encode(), 1)
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        assert deliver(session, mailbox, mail).message_class == "IPM.Schedule.Meeting.Request"


def test_any_address_of_a_local_organizers_mailbox_is_the_organizer(tmp_path: Path) -> None:
    """Bob invites from his alias (the ORGANIZER line); his mail client sends From his primary."""
    mail = outlook_mail(
        ALICE,
        uid="local-1",
        sender=BOB,
        sender_name="Bob Local",
        organizer=(BOB_ALIAS, "Bob Local"),
    )
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        assert deliver(session, mailbox, mail).message_class == "IPM.Schedule.Meeting.Request"
        assert _the_appointment(session, mailbox).subject == "Roadmap review"


def test_an_invite_that_names_no_organizer_is_not_judged_by_its_sender(tmp_path: Path) -> None:
    base = outlook_mail(ALICE, uid="noorg-1", sender="whoever@x.example", sender_name="Whoever")
    lines = [line for line in base.decode().splitlines() if not line.startswith("ORGANIZER")]
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        mail = "\r\n".join(lines).encode()
        assert deliver(session, mailbox, mail).message_class == "IPM.Schedule.Meeting.Request"


def test_a_request_with_no_from_cannot_be_checked_and_files_as_mail(tmp_path: Path) -> None:
    mail = outlook_mail(ALICE, uid="nofrom-1")
    headerless = b"\n".join(line for line in mail.split(b"\n") if not line.startswith(b"From:"))
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        assert deliver(session, mailbox, headerless).message_class == "IPM.Note"
        assert _appointments(session, mailbox) == []


def test_the_sender_policy_also_covers_the_organizers_sent_copy(tmp_path: Path) -> None:
    """A user's own forward of an invite (Sent Items) is mail, not a meeting request they sent."""
    forwarded = outlook_mail("friend@x.example", uid="sent-1", sender=ALICE, sender_name="Alice")
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        item = deliver(session, mailbox, forwarded, folder_role=SpecialFolder.SENT)
        assert item.message_class == "IPM.Note"


def test_a_reply_is_still_judged_by_who_the_attendee_is_not_the_organizer(tmp_path: Path) -> None:
    """REPLY already requires From == the answering ATTENDEE; the policy leaves it alone."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        vcal = build_vcalendar(
            uid="rep-1",
            dtstamp="20261014T100000Z",
            dtstart="20261020T100000Z",
            dtend="20261020T110000Z",
            summary="re",
            organizer=Party(email=ALICE),
            attendees=[Party(email="gina@gmail.example", partstat="ACCEPTED")],
            method="REPLY",
        )
        mail = build_meeting_email(
            organizer=Party(email="gina@gmail.example"),
            attendees=[Party(email=ALICE)],
            subject="Accepted: re",
            vcalendar=vcal,
            method="REPLY",
        )
        assert deliver(session, mailbox, mail).message_class == "IPM.Schedule.Meeting.Resp.Pos"


# --------------------------------------------------------------------------- #
# Older versions are filed, not applied
# --------------------------------------------------------------------------- #


def _version(uid: str, summary: str, *, sequence: int, stamp: str, **calendar: Any) -> bytes:
    return outlook_mail(
        ALICE, uid=uid, summary=summary, sequence=sequence, dtstamp=stamp, **calendar
    )


def test_an_older_stamp_at_the_same_sequence_does_not_replace_a_newer_one(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(
            session, mailbox, _version("ord-1", "Third edit", sequence=3, stamp="20261014T100000Z")
        )
        appointment = _the_appointment(session, mailbox)
        before = appointment.change_number
        # the organizer's second edit, delivered later: same SEQUENCE, earlier DTSTAMP
        message = deliver(
            session, mailbox, _version("ord-1", "Second edit", sequence=3, stamp="20261014T090000Z")
        )
        assert message.message_class == "IPM.Schedule.Meeting.Request"  # filed
        assert (appointment.subject, appointment.change_number) == ("Third edit", before)


def test_a_later_stamp_at_the_same_sequence_is_applied(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _version("ord-2", "First", sequence=3, stamp="20261014T090000Z"))
        deliver(session, mailbox, _version("ord-2", "Second", sequence=3, stamp="20261014T100000Z"))
        assert _the_appointment(session, mailbox).subject == "Second"


def test_a_lower_sequence_is_outdated_whatever_its_stamp(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(
            session, mailbox, _version("ord-3", "Seq four", sequence=4, stamp="20261014T090000Z")
        )
        deliver(
            session, mailbox, _version("ord-3", "Seq two", sequence=2, stamp="20261015T090000Z")
        )
        assert _the_appointment(session, mailbox).subject == "Seq four"


def test_the_stored_stamp_is_the_organizers_not_the_clock(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(session, mailbox, _version("ord-4", "T", sequence=1, stamp="20261014T090000Z"))
        assert calendar_prop(_the_appointment(session, mailbox), "_dtstamp") == "20261014T090000Z"


def test_an_outdated_cancel_is_filed_and_not_applied(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(
            session, mailbox, _version("can-1", "Meeting", sequence=5, stamp="20261014T090000Z")
        )
        copy = _the_appointment(session, mailbox)
        before = copy.change_number
        message = deliver(
            session,
            mailbox,
            _version("can-1", "Meeting", sequence=2, stamp="20261014T095000Z", method="CANCEL"),
        )
        assert message.message_class == "IPM.Schedule.Meeting.Canceled"  # still a cancellation mail
        assert calendar_prop(copy, "MeetingStatus") == "3" and copy.change_number == before


def test_a_cancel_with_the_same_sequence_but_an_earlier_stamp_is_outdated(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(
            session, mailbox, _version("can-2", "Meeting", sequence=5, stamp="20261014T100000Z")
        )
        copy = _the_appointment(session, mailbox)
        deliver(
            session,
            mailbox,
            _version("can-2", "Meeting", sequence=5, stamp="20261014T090000Z", method="CANCEL"),
        )
        assert calendar_prop(copy, "MeetingStatus") == "3"


@pytest.mark.parametrize(
    ("sequence", "stamp"),
    [(5, "20261014T100000Z"), (5, "20261014T110000Z"), (6, "20261014T080000Z"), (5, "")],
)
def test_a_cancel_of_the_held_version_or_a_later_one_is_applied(
    tmp_path: Path, sequence: int, stamp: str
) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(
            session, mailbox, _version("can-3", "Meeting", sequence=5, stamp="20261014T100000Z")
        )
        copy = _the_appointment(session, mailbox)
        cancel = _version(
            "can-3",
            "Meeting",
            sequence=sequence,
            stamp=stamp or "20261014T100000Z",
            method="CANCEL",
        )
        if not stamp:
            cancel = cancel.replace(b"DTSTAMP:20261014T100000Z\r\n", b"")
        deliver(session, mailbox, cancel)
        assert calendar_prop(copy, "MeetingStatus") == "7"
        assert copy.subject.startswith("Canceled:")


def test_a_request_of_the_cancelled_version_does_not_bring_the_meeting_back(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(
            session, mailbox, _version("res-1", "Meeting", sequence=5, stamp="20261014T100000Z")
        )
        copy = _the_appointment(session, mailbox)
        deliver(
            session,
            mailbox,
            _version("res-1", "Meeting", sequence=5, stamp="20261014T110000Z", method="CANCEL"),
        )
        assert calendar_prop(copy, "MeetingStatus") == "7"
        # the REQUEST that was cancelled, delivered late: the cancellation's own version
        deliver(
            session, mailbox, _version("res-1", "Meeting", sequence=5, stamp="20261014T100000Z")
        )
        assert calendar_prop(copy, "MeetingStatus") == "7"


def test_a_request_stamped_after_the_cancellation_brings_the_meeting_back(tmp_path: Path) -> None:
    """[MS-OXOCAL] 3.1.5.3: the same SEQUENCE with a later critical change is a newer version."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        deliver(
            session, mailbox, _version("res-2", "Meeting", sequence=5, stamp="20261014T100000Z")
        )
        copy = _the_appointment(session, mailbox)
        deliver(
            session,
            mailbox,
            _version("res-2", "Meeting", sequence=5, stamp="20261014T110000Z", method="CANCEL"),
        )
        deliver(
            session, mailbox, _version("res-2", "Meeting", sequence=5, stamp="20261014T120000Z")
        )
        assert calendar_prop(copy, "MeetingStatus") == "3"


# --- per occurrence ------------------------------------------------------------------------ #


def _series(session: Session, mailbox: Mailbox, uid: str) -> Item:
    deliver(
        session,
        mailbox,
        outlook_mail(
            ALICE,
            uid=uid,
            summary="Weekly",
            rrule="FREQ=WEEKLY;COUNT=8",
            sequence=5,
            dtstamp="20261013T231000Z",
        ),
    )
    return _the_appointment(session, mailbox)


def _occurrence_update(
    uid: str, instance: str, moved_to: str, *, sequence: int, stamp: str
) -> bytes:
    return outlook_mail(
        ALICE,
        uid=uid,
        summary="Weekly (moved)",
        recurrence_id=instance,
        start=moved_to,
        end=moved_to[:9] + str(int(moved_to[9:11]) + 1) + moved_to[11:],
        sequence=sequence,
        dtstamp=stamp,
    )


def _exceptions(item: Item) -> dict[str, dict[str, str]]:
    return json.loads(calendar_prop(item, "_exceptions") or "{}")


def test_two_updates_to_one_occurrence_that_cross_in_the_mail_keep_the_newer(
    tmp_path: Path,
) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox, "occ-1")
        deliver(
            session,
            mailbox,
            _occurrence_update(
                "occ-1", "20261020T110000", "20261020T140000", sequence=7, stamp="20261014T000741Z"
            ),
        )
        deliver(
            session,
            mailbox,
            _occurrence_update(
                "occ-1", "20261020T110000", "20261020T160000", sequence=6, stamp="20261014T000740Z"
            ),
        )
        # 14:00 BST = 13:00Z: the seq-7 version stands, the seq-6 one that arrived after is outdated
        assert _exceptions(series)["20261020T100000Z"]["StartTime"] == "20261020T130000Z"


def test_updates_to_different_occurrences_both_apply_in_any_order(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox, "occ-2")
        # the live 2026-10-14 shape: 27 Oct (seq 7) reached the server before 20 Oct (seq 6)
        deliver(
            session,
            mailbox,
            _occurrence_update(
                "occ-2", "20261027T110000", "20261027T120000", sequence=7, stamp="20261014T000741Z"
            ),
        )
        deliver(
            session,
            mailbox,
            _occurrence_update(
                "occ-2", "20261020T110000", "20261020T120000", sequence=6, stamp="20261014T000740Z"
            ),
        )
        # (wall-clock series: 11:00 London is 10:00Z in BST, 11:00Z after the clocks change)
        assert set(_exceptions(series)) == {"20261020T100000Z", "20261027T110000Z"}


def test_a_duplicate_occurrence_update_changes_nothing(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox, "occ-3")
        mail = _occurrence_update(
            "occ-3", "20261020T110000", "20261020T140000", sequence=6, stamp="20261014T000740Z"
        )
        deliver(session, mailbox, mail)
        before = series.change_number
        deliver(session, mailbox, mail)
        assert series.change_number == before


def test_an_equal_sequence_with_a_later_stamp_replaces_an_occurrence_version(
    tmp_path: Path,
) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox, "occ-4")
        deliver(
            session,
            mailbox,
            _occurrence_update(
                "occ-4", "20261020T110000", "20261020T140000", sequence=6, stamp="20261014T000740Z"
            ),
        )
        deliver(
            session,
            mailbox,
            _occurrence_update(
                "occ-4", "20261020T110000", "20261020T150000", sequence=6, stamp="20261014T000750Z"
            ),
        )
        assert _exceptions(series)["20261020T100000Z"]["StartTime"] == "20261020T140000Z"


def test_an_older_occurrence_cancel_does_not_remove_a_newer_version(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox, "occ-5")
        deliver(
            session,
            mailbox,
            _occurrence_update(
                "occ-5", "20261020T110000", "20261020T140000", sequence=8, stamp="20261014T000800Z"
            ),
        )
        deliver(
            session,
            mailbox,
            outlook_mail(
                ALICE,
                uid="occ-5",
                method="CANCEL",
                recurrence_id="20261020T110000",
                sequence=7,
                dtstamp="20261014T000700Z",
            ),
        )
        entry = _exceptions(series)["20261020T100000Z"]
        assert "Deleted" not in entry and entry["StartTime"] == "20261020T130000Z"


def test_an_occurrence_cancel_stands_against_an_older_edit_arriving_later(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox, "occ-6")
        deliver(
            session,
            mailbox,
            outlook_mail(
                ALICE,
                uid="occ-6",
                method="CANCEL",
                recurrence_id="20261020T110000",
                sequence=8,
                dtstamp="20261014T000800Z",
            ),
        )
        assert _exceptions(series)["20261020T100000Z"] == {"Deleted": True}
        deliver(
            session,
            mailbox,
            _occurrence_update(
                "occ-6", "20261020T110000", "20261020T140000", sequence=7, stamp="20261014T000700Z"
            ),
        )
        assert _exceptions(series)["20261020T100000Z"] == {"Deleted": True}


# --------------------------------------------------------------------------- #
# stored bag data is never trusted to be well formed
# --------------------------------------------------------------------------- #


def _break(item: Item, key: str, value: str) -> None:
    for prop in item.properties:
        if prop.prop_key == key:
            prop.value_text = value
            return
    item.properties.append(ItemProperty(prop_key=key, prop_type=_PT, value_text=value))


@pytest.mark.parametrize("garbage", ["{not json", "[1, 2, 3]", '"text"', "null", "42"])
def test_garbage_in_the_stored_guest_list_or_notes_reads_as_none(
    tmp_path: Path, garbage: str
) -> None:
    from pyexchangeserver.delivery import guest_recipients

    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        request = deliver(
            session, mailbox, google_mail(ALICE, summary="Standup", uid="g-bad"), hooks=False
        )
        _break(request, "eas:Calendar:_guests", garbage)
        _break(request, "eas:Calendar:_notes", garbage)
        assert guest_recipients(request, mailbox) == []
        text = calendar_copy_text(request)  # falls back to the mail, never raises
        assert text.subject == "Standup" and text.body == request.body


def test_guest_rows_with_missing_or_odd_fields_are_tolerated(tmp_path: Path) -> None:
    from pyexchangeserver.delivery import guest_recipients

    rows = [
        {"Email": "ok@x.example", "Name": "Okay", "Type": 2, "Status": 3},
        {"Email": "", "Name": "No address"},
        {"Email": "odd@x.example", "Name": None, "Type": "required", "Status": "yes"},
        "not a row",
    ]
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        request = deliver(session, mailbox, google_mail(ALICE, uid="g-odd"), hooks=False)
        _break(request, "eas:Calendar:_guests", json.dumps(rows))
        guests = {
            r.email_address: (r.display_name, r.attendee_type, r.attendee_status)
            for r in guest_recipients(request, mailbox)
        }
        assert guests == {"ok@x.example": ("Okay", 2, 3), "odd@x.example": ("", 1, None)}


def test_corrupt_marks_on_a_copy_do_not_stop_a_later_message(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox, "bad-marks")
        _break(series, "eas:Calendar:_instance_seq", "{broken")
        _break(series, "eas:Calendar:_instance_stamp", "[]")
        deliver(
            session,
            mailbox,
            _occurrence_update(
                "bad-marks",
                "20261020T110000",
                "20261020T140000",
                sequence=6,
                stamp="20261014T000740Z",
            ),
        )
        assert _exceptions(series)["20261020T100000Z"]["StartTime"] == "20261020T130000Z"
