"""What delivery keeps of a meeting message for the surfaces that serve it.

The EWS ``t:MeetingRequest`` / ``t:MeetingResponse`` / ``t:MeetingCancellation`` and the EAS
``email:MeetingRequest`` are read from rows delivery stored on the message. They must hold the
facts the messages are served with: the busy status the organizer intends the attendee's copy to
have (X-MICROSOFT-CDO-INTENDEDSTATUS, else the organizer's own status, [MS-OXCICAL]
2.1.3.1.1.20.34), which occurrence a cancellation names and the pattern of a cancelled series, and
the version (SEQUENCE, DTSTAMP) a response answers. And the one order that tells an out-of-date
message from a current one ([MS-OXOCAL] 3.1.5.2) must be answerable from them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from imip_shapes import google_calendar, google_mail, outlook_calendar, outlook_mail
from pyexchangeserver.content.imip import (
    Party,
    build_meeting_email,
    build_vcalendar,
    intended_busy_status,
    parse_vcalendar,
)
from pyexchangeserver.content.recurrence import Recurrence
from pyexchangeserver.delivery import (
    calendar_copy_of,
    deliver,
    meeting_message_is_out_of_date,
)
from pyexchangeserver.meetings import RECURRENCE_KEY, calendar_prop, materialise_appointment
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import create_item, folder_by_role

ALICE = "alice@example.com"
BOB = "bob@example.com"
PYX = "pyx@example.com"


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b8facts.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Attendee")
        create_user(session, BOB, "pw", display_name="Bob Organizer")
        create_user(session, PYX, "pw", display_name="Pyx Attendee")
    return factory


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _deliver(session: Session, address: str, raw: bytes) -> Item:
    item = deliver(session, _mailbox(session, address), raw)
    session.flush()
    return item


def _calendar_item(session: Session, address: str) -> Item | None:
    calendar = folder_by_role(session, _mailbox(session, address).id, SpecialFolder.CALENDAR)
    assert calendar is not None
    return session.scalar(select(Item).where(Item.folder_id == calendar.id))


# --------------------------------------------------------------------------- #
# The intended busy status
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("intended", "busy", "transp", "expected"),
    [
        # X-MICROSOFT-CDO-INTENDEDSTATUS says it, whatever else does ([MS-OXCICAL] .20.34)
        ("FREE", "BUSY", "OPAQUE", "0"),
        ("TENTATIVE", None, None, "1"),
        ("OOF", "TENTATIVE", "OPAQUE", "3"),
        ("BUSY", "TENTATIVE", "TRANSPARENT", "2"),
        # absent: the organizer's own status (BUSYSTATUS, else TRANSP) is copied
        (None, "FREE", "OPAQUE", "0"),
        (None, "OOF", None, "3"),
        (None, None, "TRANSPARENT", "0"),
        (None, None, "OPAQUE", "2"),
        # ...and Busy when the invitation said nothing at all
        (None, None, None, "2"),
        ("nonsense", None, None, "2"),
        ("busy", None, None, "2"),
    ],
)
def test_the_intended_busy_status_follows_the_spec_precedence(
    intended: str | None, busy: str | None, transp: str | None, expected: str
) -> None:
    assert intended_busy_status(intended, busy, transp) == expected


def test_the_parser_reads_the_intended_status_off_each_clients_invite() -> None:
    # Exchange Online: BUSYSTATUS:TENTATIVE (the request itself) + INTENDEDSTATUS:BUSY
    outlook = parse_vcalendar(outlook_calendar(uid="o1", summary="S", attendees=[(ALICE, "A")]))
    assert outlook["intendedbusy"] == "2"
    # Google: a transparent event is free, an opaque one busy -- there is no X-MICROSOFT-* at all
    free = parse_vcalendar(
        google_calendar(uid="g1", summary="S", attendees=[(ALICE, "A")], transp="TRANSPARENT")
    )
    busy = parse_vcalendar(google_calendar(uid="g2", summary="S", attendees=[(ALICE, "A")]))
    assert (free["intendedbusy"], busy["intendedbusy"]) == ("0", "2")


def test_the_msncalendar_spelling_is_the_same_property() -> None:
    ical = outlook_calendar(uid="o2", summary="S", attendees=[(ALICE, "A")]).replace(
        "X-MICROSOFT-CDO-INTENDEDSTATUS:BUSY", "X-MICROSOFT-MSNCALENDAR-INTENDEDSTATUS:OOF"
    )
    assert parse_vcalendar(ical)["intendedbusy"] == "3"


def test_a_request_and_its_calendar_copy_keep_the_intended_status(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    mail = google_mail(ALICE, uid="g-free", transp="TRANSPARENT", attendees=[(ALICE, "Alice")])
    with session_scope(factory) as session:
        request = _deliver(session, ALICE, mail)
        copy = _calendar_item(session, ALICE)
        assert copy is not None
        assert calendar_prop(request, "IntendedBusyStatus") == "0"
        # the copy carries it too: an answer given from the copy reads it there
        assert calendar_prop(copy, "IntendedBusyStatus") == "0"
        # ...and the placed copy itself is Free, because the organizer intends Free
        # ([MS-OXOCAL] 3.1.4.7.2.2: Tentative "unless ... PidLidIntendedBusyStatus is olFree")
        assert calendar_prop(copy, "BusyStatus") == "0"


# --------------------------------------------------------------------------- #
# What a cancellation names
# --------------------------------------------------------------------------- #


def _cancel_mail(to: str, **calendar: Any) -> bytes:
    calendar.setdefault("attendees", [(to, to)])
    return outlook_mail(to, method="CANCEL", **calendar)


def test_a_cancellation_of_one_occurrence_keeps_which_occurrence(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _deliver(
            session,
            ALICE,
            outlook_mail(ALICE, uid="series-c", rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4"),
        )
        cancel = _deliver(
            session,
            ALICE,
            _cancel_mail(
                ALICE,
                uid="series-c",
                sequence=1,
                recurrence_id="20261027T110000",
                start="20261027T110000",
            ),
        )
        assert cancel.message_class == "IPM.Schedule.Meeting.Canceled"
        assert calendar_prop(cancel, "RecurrenceId") == "20261027T110000Z"
        # an occurrence's cancellation carries no pattern of its own
        assert not any(p.prop_key == RECURRENCE_KEY for p in cancel.properties)


def test_a_cancellation_of_a_series_keeps_its_pattern(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _deliver(
            session,
            ALICE,
            outlook_mail(ALICE, uid="series-d", rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4"),
        )
        cancel = _deliver(
            session,
            ALICE,
            _cancel_mail(ALICE, uid="series-d", sequence=1, rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4"),
        )
        pattern = next(p.value_text for p in cancel.properties if p.prop_key == RECURRENCE_KEY)
        recurrence = Recurrence.from_json(pattern or "")
        assert (recurrence.type, recurrence.occurrences) == (1, 4)
        assert calendar_prop(cancel, "RecurrenceId") is None


# --------------------------------------------------------------------------- #
# What a response keeps
# --------------------------------------------------------------------------- #


def test_a_reply_keeps_the_version_of_the_meeting_it_answers(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    organizer = Party(email=ALICE, name="Alice Attendee")
    guest = Party(email=BOB, name="Bob Organizer", partstat="ACCEPTED")
    vcalendar = build_vcalendar(
        uid="reply-1",
        dtstamp="20261013T090000Z",
        dtstart="20261020T160000Z",
        dtend="20261020T170000Z",
        summary="Sync",
        organizer=organizer,
        attendees=[guest],
        method="REPLY",
        sequence=3,
    )
    mail = build_meeting_email(
        organizer=guest,
        attendees=[Party(email=ALICE)],
        subject="Accepted: Sync",
        vcalendar=vcalendar,
        method="REPLY",
    )
    with session_scope(factory) as session:
        reply = _deliver(session, ALICE, mail)
        assert reply.message_class == "IPM.Schedule.Meeting.Resp.Pos"
        assert calendar_prop(reply, "Sequence") == "3"
        assert calendar_prop(reply, "_dtstamp") == "20261013T090000Z"


# --------------------------------------------------------------------------- #
# Out of date ([MS-OXOCAL] 3.1.5.2)
# --------------------------------------------------------------------------- #


def _requests(session: Session, address: str) -> list[Item]:
    inbox = folder_by_role(session, _mailbox(session, address).id, SpecialFolder.INBOX)
    assert inbox is not None
    return list(
        session.scalars(
            select(Item)
            .where(Item.folder_id == inbox.id)
            .where(Item.message_class.startswith("IPM.Schedule.Meeting"))
            .order_by(Item.mid)
        )
    )


def test_a_request_is_out_of_date_once_a_later_version_is_on_the_calendar(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        first = _deliver(session, ALICE, outlook_mail(ALICE, uid="ood-1", sequence=0))
        assert not meeting_message_is_out_of_date(first)
        second = _deliver(
            session,
            ALICE,
            outlook_mail(ALICE, uid="ood-1", sequence=1, dtstamp="20261014T080000Z"),
        )
        # the update is the version the copy stands at; the original is the old one
        assert not meeting_message_is_out_of_date(second)
        assert meeting_message_is_out_of_date(first)


def test_the_same_sequence_is_ordered_by_dtstamp(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        early = _deliver(
            session, ALICE, outlook_mail(ALICE, uid="ood-2", sequence=2, dtstamp="20261013T080000Z")
        )
        # (a change the copy has to take: an identical re-send leaves the copy as it is)
        late = _deliver(
            session,
            ALICE,
            outlook_mail(
                ALICE, uid="ood-2", sequence=2, dtstamp="20261013T090000Z", location="Elsewhere"
            ),
        )
        assert meeting_message_is_out_of_date(early)
        assert not meeting_message_is_out_of_date(late)


def test_a_redelivered_request_is_not_out_of_date(tmp_path: Path) -> None:
    """An equal version is a re-send, not an old one."""
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        one = _deliver(session, ALICE, outlook_mail(ALICE, uid="ood-3", sequence=1))
        two = _deliver(session, ALICE, outlook_mail(ALICE, uid="ood-3", sequence=1))
        assert not meeting_message_is_out_of_date(one)
        assert not meeting_message_is_out_of_date(two)


def test_no_calendar_copy_means_nothing_is_out_of_date(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        request = _deliver(session, ALICE, outlook_mail(ALICE, uid="ood-4", sequence=0))
        copy = _calendar_item(session, ALICE)
        assert copy is not None
        session.delete(copy)
        session.flush()
        assert calendar_copy_of(request) is None
        assert not meeting_message_is_out_of_date(request)


def test_a_cancelled_copy_needs_a_newer_request_to_come_back(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        request = _deliver(session, ALICE, outlook_mail(ALICE, uid="ood-5", sequence=0))
        cancel = _deliver(session, ALICE, _cancel_mail(ALICE, uid="ood-5", sequence=1))
        # the cancellation is the copy's version; the request it cancelled is older than it
        assert meeting_message_is_out_of_date(request)
        assert not meeting_message_is_out_of_date(cancel)


def test_an_occurrence_request_is_judged_by_that_occurrences_own_version(tmp_path: Path) -> None:
    factory = _factory(tmp_path)

    def occurrence(sequence: int, dtstamp: str) -> bytes:
        return outlook_mail(
            ALICE,
            uid="ood-6",
            sequence=sequence,
            dtstamp=dtstamp,
            recurrence_id="20261027T110000",
            start="20261027T120000",
            end="20261027T123000",
        )

    with session_scope(factory) as session:
        _deliver(
            session,
            ALICE,
            outlook_mail(ALICE, uid="ood-6", sequence=0, rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4"),
        )
        first = _deliver(session, ALICE, occurrence(1, "20261013T100000Z"))
        assert not meeting_message_is_out_of_date(first)
        # a later change to the SAME occurrence replaces the first message...
        second = _deliver(session, ALICE, occurrence(2, "20261013T110000Z"))
        assert meeting_message_is_out_of_date(first)
        assert not meeting_message_is_out_of_date(second)


def test_the_organizers_own_meeting_is_never_out_of_date(tmp_path: Path) -> None:
    """A message about a meeting this mailbox organizes never rewrites it (OXOCAL 3.1.4.7.4)."""
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session, ALICE)
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        props = {
            "eas:Calendar:UID": "own-ood",
            "eas:Calendar:MeetingStatus": "1",
            "eas:Calendar:OrganizerEmail": ALICE,
            "eas:Calendar:StartTime": "20261020T100000Z",
            "eas:Calendar:EndTime": "20261020T103000Z",
            "eas:Calendar:Sequence": "5",
        }
        create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="Mine",
            recipients=[Recipient(recipient_type=RecipientType.TO, email_address=BOB)],
            properties=[
                ItemProperty(prop_key=k, prop_type=0x1F, value_text=v) for k, v in props.items()
            ],
        )
        session.flush()
        # a reflected request for it, older than the meeting's own version
        looped = _deliver(
            session,
            ALICE,
            outlook_mail(
                ALICE, uid="own-ood", sequence=0, sender=ALICE, organizer=(ALICE, "Alice Attendee")
            ),
        )
        assert not meeting_message_is_out_of_date(looped)


def test_a_google_invite_that_is_an_update_outdates_the_first(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        first = _deliver(session, PYX, google_mail(PYX, uid="g-ood", sequence=0))
        second = _deliver(
            session, PYX, google_mail(PYX, uid="g-ood", sequence=1, dtstamp="20261013T130000Z")
        )
        assert meeting_message_is_out_of_date(first)
        assert not meeting_message_is_out_of_date(second)
        # the update replaced the first in the Inbox; the first is in Deleted Items
        assert {r.mid for r in _requests(session, PYX)} == {second.mid}
        assert first.folder.special_role == SpecialFolder.DELETED.value


# --------------------------------------------------------------------------- #
# Full or informational update ([MS-OXOCAL] 3.1.4.7.3.1)
# --------------------------------------------------------------------------- #


def _type_of(item: Item) -> str | None:
    return next(
        (p.value_text for p in item.properties if p.prop_key == "eas:Email2:MeetingMessageType"),
        None,
    )


def _answered_then_updated(
    factory: sessionmaker[Session], *, uid: str, response_type: int, **update: Any
) -> tuple[str | None, str | None]:
    """The MeetingMessageType of the initial request and of an update delivered after the attendee
    gave ``response_type`` (2 tentative, 3 accepted; 0: not answered at all)."""
    with session_scope(factory) as session:
        first = _deliver(session, ALICE, outlook_mail(ALICE, uid=uid, sequence=0))
        if response_type:
            calendar = folder_by_role(session, _mailbox(session, ALICE).id, SpecialFolder.CALENDAR)
            assert calendar is not None
            materialise_appointment(session, calendar, first, response_type)
        updated = _deliver(
            session,
            ALICE,
            outlook_mail(ALICE, uid=uid, sequence=1, dtstamp="20261014T080000Z", **update),
        )
        return _type_of(first), _type_of(updated)


def test_an_update_to_a_meeting_nobody_answered_is_a_full_update(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    first, updated = _answered_then_updated(factory, uid="full-1", response_type=0, location="X")
    assert (first, updated) == ("1", "2")


@pytest.mark.parametrize("answer", [3, 2])
def test_a_change_that_asks_for_no_new_answer_is_informational(tmp_path: Path, answer: int) -> None:
    """An accepted (or tentatively accepted) meeting whose location changes: [MS-OXOCAL] mtgInfo."""
    factory = _factory(tmp_path)
    _first, updated = _answered_then_updated(
        factory, uid="info-1", response_type=answer, location="Elsewhere"
    )
    assert updated == "3"


@pytest.mark.parametrize(
    "change",
    [
        {"start": "20261020T120000", "end": "20261020T123000"},  # moved
        {"end": "20261020T120000"},  # longer
        {"rrule": "FREQ=WEEKLY;BYDAY=TU;COUNT=3"},  # made recurring
    ],
)
def test_a_significant_change_is_a_full_update_even_when_answered(
    tmp_path: Path, change: dict[str, str]
) -> None:
    factory = _factory(tmp_path)
    _first, updated = _answered_then_updated(factory, uid="sig-1", response_type=3, **change)
    assert updated == "2"


def test_a_guest_added_is_a_full_update(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        first = _deliver(session, ALICE, outlook_mail(ALICE, uid="guest-1", sequence=0))
        calendar = folder_by_role(session, _mailbox(session, ALICE).id, SpecialFolder.CALENDAR)
        assert calendar is not None
        materialise_appointment(session, calendar, first, 3)
        more = outlook_mail(
            ALICE,
            uid="guest-1",
            sequence=1,
            dtstamp="20261014T080000Z",
            attendees=[(ALICE, "Alice"), (BOB, "Bob")],
        )
        assert _type_of(_deliver(session, ALICE, more)) == "2"


def test_a_cancelled_meeting_taken_up_again_is_a_full_update(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        first = _deliver(session, ALICE, outlook_mail(ALICE, uid="again-1", sequence=0))
        calendar = folder_by_role(session, _mailbox(session, ALICE).id, SpecialFolder.CALENDAR)
        assert calendar is not None
        materialise_appointment(session, calendar, first, 3)
        _deliver(session, ALICE, _cancel_mail(ALICE, uid="again-1", sequence=1))
        back = _deliver(
            session,
            ALICE,
            outlook_mail(ALICE, uid="again-1", sequence=2, dtstamp="20261015T080000Z"),
        )
        assert _type_of(back) == "2"


def test_an_occurrence_update_is_judged_against_that_occurrence(tmp_path: Path) -> None:
    factory = _factory(tmp_path)

    def occurrence(sequence: int, start: str, end: str) -> bytes:
        return outlook_mail(
            ALICE,
            uid="occ-info",
            sequence=sequence,
            dtstamp=f"2026101{sequence + 3}T100000Z",
            recurrence_id="20261027T110000",
            start=start,
            end=end,
        )

    with session_scope(factory) as session:
        series = _deliver(
            session,
            ALICE,
            outlook_mail(ALICE, uid="occ-info", rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4"),
        )
        calendar = folder_by_role(session, _mailbox(session, ALICE).id, SpecialFolder.CALENDAR)
        assert calendar is not None
        materialise_appointment(session, calendar, series, 3)
        # (the organizer's series is answered; one occurrence is moved: that asks for an answer)
        moved = _deliver(session, ALICE, occurrence(1, "20261027T140000", "20261027T143000"))
        assert _type_of(moved) == "2"
        # ...and the same time again with a new title is not
        again = _deliver(session, ALICE, occurrence(2, "20261027T140000", "20261027T143000"))
        assert _type_of(again) == "3"
