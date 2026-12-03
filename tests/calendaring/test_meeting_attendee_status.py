"""An inbound iMIP REPLY (or COUNTER) updates the organizer's meeting.

The organizer's calendar item shows who accepted: ``Recipient.attendee_status`` (EAS
AttendeeStatus 3 accept / 4 decline / 2 tentative), the reply time under
``meetings.RESPONSE_TIMES_KEY``, and a moved change number so both protocols re-sync it. A REPLY
that matches no meeting this mailbox organizes, or no listed attendee, is filed as mail only.
These tests drive :func:`pyexchangeserver.delivery.deliver` with real iMIP; the protocol-level
view (the phone's Sync, the Mac's GetItem) is scenario C15.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import (
    Party,
    build_meeting_email,
    build_vcalendar,
    extract_meeting_counter,
    extract_meeting_reply,
)
from pyexchangeserver.delivery import deliver
from pyexchangeserver.meetings import (
    ATTENDEE_STATUS_BY_PARTSTAT,
    EXCEPTIONS_KEY,
    apply_attendee_response,
    calendar_prop,
    response_times,
)
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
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

ORGANIZER = "olivia@example.com"
GUEST = "gina@gmail.example"
OTHER = "omar@gmail.example"
UID = "reply-uid"
START, END = "20260801T150000Z", "20260801T160000Z"
OCCURRENCE = "20260808T150000Z"
_PT = 0x1F


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'status.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ORGANIZER, "pw", display_name="Olivia Organizer")
    return factory


def _mailbox(session: Session, address: str = ORGANIZER) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _meeting(
    session: Session, mailbox: Mailbox, *, status: str = "1", exceptions: object = None
) -> Item:
    """The organizer's meeting with GUEST and OTHER invited (nobody has answered)."""
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    assert calendar is not None
    props = {
        "eas:Calendar:UID": UID,
        "eas:Calendar:MeetingStatus": status,
        "eas:Calendar:StartTime": START,
        "eas:Calendar:EndTime": END,
    }
    if exceptions is not None:
        props[EXCEPTIONS_KEY] = json.dumps(exceptions)
    item = create_item(
        session,
        folder=calendar,
        message_class="IPM.Appointment",
        subject="Sprint review",
        recipients=[
            Recipient(recipient_type=RecipientType.TO, email_address=GUEST, display_name="Gina"),
            Recipient(recipient_type=RecipientType.TO, email_address=OTHER, display_name="Omar"),
        ],
        properties=[
            ItemProperty(prop_key=k, prop_type=_PT, value_text=v) for k, v in props.items()
        ],
    )
    session.flush()
    return item


def _reply(
    attendee: str,
    partstat: str,
    *,
    uid: str = UID,
    method: str = "REPLY",
    recurrence_id: str | None = None,
    sender: str | None = None,
) -> bytes:
    """The REPLY ``attendee`` sends; ``sender`` is the From when it is somebody else."""
    guest = Party(email=attendee, partstat=partstat)
    organizer = Party(email=ORGANIZER)
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20260801T080000Z",
        dtstart=START,
        dtend=END,
        summary="Sprint review",
        organizer=organizer,
        attendees=[guest],
        method=method,
        recurrence_id=recurrence_id,
    )
    return build_meeting_email(
        organizer=guest if sender is None else Party(email=sender),
        attendees=[organizer],
        subject="re",
        vcalendar=vcalendar,
        method=method,
    )


def _statuses(item: Item) -> dict[str, int | None]:
    return {r.email_address: r.attendee_status for r in item.recipients}


def test_status_codes_are_the_eas_attendee_status_values() -> None:
    assert ATTENDEE_STATUS_BY_PARTSTAT == {"TENTATIVE": 2, "ACCEPTED": 3, "DECLINED": 4}


def test_accepted_declined_and_tentative_replies_set_the_attendee_status(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        before = meeting.change_number

        deliver(session, mailbox, _reply(GUEST, "ACCEPTED"))
        assert _statuses(meeting) == {GUEST: 3, OTHER: None}
        assert meeting.change_number > before  # both protocols re-sync it

        deliver(session, mailbox, _reply(OTHER, "DECLINED"))
        assert _statuses(meeting) == {GUEST: 3, OTHER: 4}

        deliver(session, mailbox, _reply(GUEST, "TENTATIVE"))  # a later answer wins
        assert _statuses(meeting) == {GUEST: 2, OTHER: 4}


def test_the_reply_time_is_recorded_per_attendee(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED"))
        times = response_times(meeting)
        assert set(times) == {GUEST}
        assert len(times[GUEST]) == len("20260801T080000Z") and times[GUEST].endswith("Z")
        assert json.loads(calendar_prop(meeting, "_responses") or "{}") == times


def test_the_attendee_address_is_matched_case_insensitively(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        deliver(session, mailbox, _reply(GUEST.upper(), "ACCEPTED"))
        assert _statuses(meeting)[GUEST] == 3


def test_the_response_item_carries_the_uid_and_the_class(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        _meeting(session, mailbox)
        item = deliver(session, mailbox, _reply(GUEST, "DECLINED"))
        session.flush()
        assert item.message_class == "IPM.Schedule.Meeting.Resp.Neg"
        assert calendar_prop(item, "UID") == UID


def test_an_occurrence_reply_has_its_recurrence_id_on_the_response_item(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        item = deliver(session, mailbox, _reply(GUEST, "ACCEPTED", recurrence_id=OCCURRENCE))
        session.flush()
        assert calendar_prop(item, "RecurrenceId") == OCCURRENCE
        assert _statuses(meeting) == {GUEST: None, OTHER: None}  # the series is left alone


def test_an_unknown_uid_or_attendee_changes_nothing_but_is_filed(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        before = meeting.change_number
        unknown_uid = deliver(session, mailbox, _reply(GUEST, "ACCEPTED", uid="nope"))
        stranger = deliver(session, mailbox, _reply("stranger@gmail.example", "ACCEPTED"))
        assert (
            unknown_uid.message_class == stranger.message_class == "IPM.Schedule.Meeting.Resp.Pos"
        )
        assert _statuses(meeting) == {GUEST: None, OTHER: None}
        assert meeting.change_number == before
        assert response_times(meeting) == {}


def test_a_reply_never_touches_an_attendee_copy(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        attendee_copy = _meeting(session, mailbox, status="3")  # received -- not ours to track
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED"))
        assert _statuses(attendee_copy) == {GUEST: None, OTHER: None}


def test_a_reply_never_touches_a_cancelled_meeting(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        cancelled = _meeting(session, mailbox, status="5")
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED"))
        assert _statuses(cancelled) == {GUEST: None, OTHER: None}


def test_a_secondary_copy_does_not_touch_the_calendar(tmp_path: Path) -> None:
    """``hooks=False`` is a delegate's informational copy: it files the mail and nothing else."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED"), hooks=False)
        assert _statuses(meeting) == {GUEST: None, OTHER: None}


def test_other_partstats_change_nothing(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        deliver(session, mailbox, _reply(GUEST, "NEEDS-ACTION"))
        deliver(session, mailbox, _reply(GUEST, "DELEGATED"))
        assert _statuses(meeting) == {GUEST: None, OTHER: None}


def test_a_counter_proposal_reads_as_tentative(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        item = deliver(session, mailbox, _reply(GUEST, "TENTATIVE", method="COUNTER"))
        session.flush()
        assert item.message_class == "IPM.Schedule.Meeting.Resp.Tent"
        assert _statuses(meeting) == {GUEST: 2, OTHER: None}


def test_an_occurrence_reply_updates_the_exception_that_lists_attendees(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        exceptions = {
            OCCURRENCE: {
                "StartTime": "20260808T170000Z",
                "Attendees": [
                    {"Email": GUEST, "Name": "Gina", "AttendeeStatus": None, "AttendeeType": 1},
                    {"Email": OTHER, "Name": "Omar", "AttendeeStatus": 5, "AttendeeType": 1},
                ],
            }
        }
        meeting = _meeting(session, mailbox, exceptions=exceptions)
        before = meeting.change_number

        deliver(session, mailbox, _reply(GUEST, "DECLINED", recurrence_id=OCCURRENCE))

        stored = json.loads(calendar_prop(meeting, "_exceptions") or "{}")
        rows = {r["Email"]: r["AttendeeStatus"] for r in stored[OCCURRENCE]["Attendees"]}
        assert rows == {GUEST: 4, OTHER: 5}
        assert _statuses(meeting) == {GUEST: None, OTHER: None}  # the series' own answers
        assert meeting.change_number > before


def test_an_occurrence_reply_for_an_unlisted_occurrence_changes_nothing(tmp_path: Path) -> None:
    """An instant that is no occurrence of the meeting (here: a meeting that does not repeat, and
    an instant it holds no exception for) has no answer to record."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox, exceptions={OCCURRENCE: {"Subject": "Moved"}})
        deliver(session, mailbox, _reply(GUEST, "DECLINED", recurrence_id=OCCURRENCE))
        before = meeting.change_number
        deliver(session, mailbox, _reply(GUEST, "DECLINED", recurrence_id="20260815T150000Z"))
        assert meeting.change_number == before
        assert "20260815T150000Z" not in json.loads(calendar_prop(meeting, "_exceptions") or "{}")


def test_an_occurrence_reply_makes_the_exception_that_records_it(tmp_path: Path) -> None:
    """[MS-OXOCAL] 3.1.4.8.5.2: an answer to one occurrence that is
    an exception without a guest list of its own is recorded on it -- seeded from the series."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox, exceptions={OCCURRENCE: {"Subject": "Moved"}})
        before = meeting.change_number
        deliver(session, mailbox, _reply(GUEST, "DECLINED", recurrence_id=OCCURRENCE))
        entry = json.loads(calendar_prop(meeting, "_exceptions") or "{}")[OCCURRENCE]
        assert entry["Subject"] == "Moved"  # the edit is kept
        rows = {r["Email"]: r["AttendeeStatus"] for r in entry["Attendees"]}
        assert rows == {GUEST: 4, OTHER: 0}  # the others as the series shows them: unknown
        assert _statuses(meeting) == {GUEST: None, OTHER: None}  # the series is left alone
        assert meeting.change_number > before


def test_reply_parsing_carries_the_attendee_uid_and_occurrence() -> None:
    reply = extract_meeting_reply(_reply(GUEST, "ACCEPTED", recurrence_id=OCCURRENCE))
    assert reply is not None
    assert (reply.partstat, reply.attendee, reply.uid, reply.recurrence_id) == (
        "ACCEPTED",
        GUEST,
        UID,
        OCCURRENCE,
    )
    whole = extract_meeting_reply(_reply(GUEST, "DECLINED"))
    assert whole is not None and whole.recurrence_id == ""
    counter = extract_meeting_counter(_reply(GUEST, "TENTATIVE", method="COUNTER"))
    assert counter is not None and counter["attendee"] == GUEST
    assert extract_meeting_reply(_reply(GUEST, "ACCEPTED", method="COUNTER")) is None


# --------------------------------------------------------------------------- #
# Only the attendee who SENT the response is tracked
# --------------------------------------------------------------------------- #

INTRUDER = "ivan@gmail.example"


def test_a_response_sent_by_someone_else_changes_no_tracking(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Exchange tracks by the response's sender: one person cannot answer for another."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        before = meeting.change_number

        with caplog.at_level(logging.INFO, logger="pyexchangeserver.meetings"):
            item = deliver(session, mailbox, _reply(GUEST, "ACCEPTED", sender=INTRUDER))
        session.flush()

        assert item.message_class == "IPM.Schedule.Meeting.Resp.Pos"  # still filed as mail
        assert calendar_prop(item, "UID") == UID
        assert _statuses(meeting) == {GUEST: None, OTHER: None}
        assert response_times(meeting) == {}
        assert meeting.change_number == before
        (record,) = [r for r in caplog.records if r.name == "pyexchangeserver.meetings"]
        assert record.levelno == logging.INFO
        assert INTRUDER in record.getMessage() and GUEST in record.getMessage()
        assert "Sprint review" not in record.getMessage()  # the two addresses, nothing else


def test_a_mismatched_counter_or_occurrence_reply_changes_nothing_either(tmp_path: Path) -> None:
    exceptions = {
        OCCURRENCE: {"Attendees": [{"Email": GUEST, "AttendeeStatus": None, "AttendeeType": 1}]}
    }
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox, exceptions=exceptions)
        before = meeting.change_number

        deliver(session, mailbox, _reply(GUEST, "TENTATIVE", method="COUNTER", sender=INTRUDER))
        deliver(
            session, mailbox, _reply(GUEST, "ACCEPTED", recurrence_id=OCCURRENCE, sender=INTRUDER)
        )

        assert _statuses(meeting) == {GUEST: None, OTHER: None}
        stored = json.loads(calendar_prop(meeting, "_exceptions") or "{}")
        assert stored[OCCURRENCE]["Attendees"][0]["AttendeeStatus"] is None
        assert meeting.change_number == before


def test_the_sender_is_compared_case_insensitively(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED", sender=GUEST.upper()))
        assert _statuses(meeting)[GUEST] == 3


def test_a_response_with_no_sender_is_no_ones(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        changed = apply_attendee_response(
            session, mailbox, uid=UID, attendee=GUEST, partstat="ACCEPTED", sender=""
        )
        assert changed is None and _statuses(meeting) == {GUEST: None, OTHER: None}


def _local_guest(session: Session, meeting: Item, invited: str) -> None:
    """Gina is a local user (gina@example.com, alias g@example.net) invited at ``invited``."""
    gina = create_user(session, "gina@example.com", "pw", display_name="Gina")
    session.add(UserAddress(user_id=gina.id, address="g@example.net"))
    meeting.recipients[0].email_address = invited
    session.flush()


def test_a_local_sender_may_answer_from_any_address_of_her_mailbox(tmp_path: Path) -> None:
    alias = "g@example.net"
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        _local_guest(session, meeting, invited=alias)  # invited at her alias...

        # ...she answers from her primary address (the mail client's From).
        deliver(session, mailbox, _reply(alias, "ACCEPTED", sender="gina@example.com"))

        assert _statuses(meeting) == {alias: 3, OTHER: None}


def test_a_local_sender_answering_from_the_alias_for_her_primary_is_tracked(
    tmp_path: Path,
) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        _local_guest(session, meeting, invited="gina@example.com")  # at her primary

        deliver(session, mailbox, _reply("gina@example.com", "DECLINED", sender="g@example.net"))

        assert _statuses(meeting) == {"gina@example.com": 4, OTHER: None}


def test_a_local_sender_cannot_answer_for_an_address_that_is_not_hers(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        meeting = _meeting(session, mailbox)
        _local_guest(session, meeting, invited="g@example.net")

        deliver(session, mailbox, _reply(OTHER, "ACCEPTED", sender="gina@example.com"))
        deliver(session, mailbox, _reply(OTHER, "ACCEPTED", sender="g@example.net"))

        assert _statuses(meeting) == {"g@example.net": None, OTHER: None}
