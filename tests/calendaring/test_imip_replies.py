"""The organizer's side of an attendee's answer.

An answer to ONE occurrence of a series: [MS-OXOCAL] 3.1.4.8.5.2 has the organizer's copy
record it on that occurrence -- making the exception when the occurrence is not one yet -- and
discard the answer of an occurrence the organizer deleted. Before, it was recorded only on an
exception that already listed its own attendees, so the usual case (Outlook declines 27 Oct of a
series the organizer never edited) left the organizer's calendar unchanged.

Answers are ordered like every other iTIP message: an answer to an older version of the
meeting than the organizer last sent, or older than the one the attendee gave before it, is
filed in the Inbox and not recorded ([MS-OXOCAL] 3.1.5.2).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from imip_shapes import GMT_STANDARD_TIME
from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.content.recurrence import from_rrule
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.dataclasses.timezone import encode_timezone
from pyexchangeserver.meetings import (
    EXCEPTIONS_KEY,
    RECURRENCE_KEY,
    REPLY_MARKS_KEY,
    SERIES_SEQUENCE_KEY,
    apply_attendee_response,
    calendar_prop,
    enqueue_invite,
    response_times,
)
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    Recipient,
    RecipientType,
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

ORGANIZER = "olivia@example.com"
GUEST = "gina@outlook.example"
OTHER = "omar@gmail.example"
UID = "reply-series"
_PT = 0x1F
#: Mondays 11:00 London from 2026-10-12 (BST until 25 Oct): 10:00Z, then 11:00Z.
FIRST_START, FIRST_END = "20261019T100000Z", "20261019T103000Z"
BST_OCCURRENCE = "20261026T110000Z"  # 26 Oct, after the clocks went back
NEXT_OCCURRENCE = "20261102T110000Z"
_PATTERN = from_rrule("FREQ=WEEKLY;COUNT=8")
assert _PATTERN is not None
_WEEKLY_JSON = _PATTERN.to_json()


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'replies.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ORGANIZER, "pw", display_name="Olivia Organizer")
    return factory


def _mailbox(session: Session) -> Mailbox:
    user = user_by_address(session, ORGANIZER)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _series(session: Session, mailbox: Mailbox, *, exceptions: object = None, **extra: str) -> Item:
    """The organizer's weekly series (Mondays 11:00 London) with GUEST and OTHER invited."""
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    assert calendar is not None
    props = {
        "eas:Calendar:UID": UID,
        "eas:Calendar:MeetingStatus": "1",
        "eas:Calendar:StartTime": FIRST_START,
        "eas:Calendar:EndTime": FIRST_END,
        "eas:Calendar:Timezone": encode_timezone("Europe/London", year=2026),
        RECURRENCE_KEY: _WEEKLY_JSON,
        **extra,
    }
    if exceptions is not None:
        props[EXCEPTIONS_KEY] = json.dumps(exceptions)
    item = create_item(
        session,
        folder=calendar,
        message_class="IPM.Appointment",
        subject="Weekly",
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
    occurrence: str | None = None,
    sequence: int = 0,
    stamp: str = "20261014T000000Z",
    method: str = "REPLY",
    outlook_form: bool = False,
) -> bytes:
    """The answer ``attendee`` sends. ``outlook_form``: the RECURRENCE-ID in Outlook's own
    spelling (``TZID=GMT Standard Time`` wall time and its VTIMEZONE), as the REQUEST wrote it."""
    guest = Party(email=attendee, partstat=partstat)
    form: dict[str, Any] = {}
    start, end = FIRST_START, FIRST_END
    if occurrence is not None:
        start, end = occurrence, occurrence[:9] + "113000Z"
        form = {"recurrence_id": occurrence}
        if outlook_form:
            local = occurrence[:9] + "110000"
            start, end = local, occurrence[:9] + "113000"
            form = {
                "recurrence_id": local,
                "tzid": "GMT Standard Time",
                "vtimezone": list(GMT_STANDARD_TIME),
            }
    vcalendar = build_vcalendar(
        uid=UID,
        dtstamp=stamp,
        dtstart=start,
        dtend=end,
        summary="Weekly",
        organizer=Party(email=ORGANIZER),
        attendees=[guest],
        method=method,
        sequence=sequence,
        **form,
    )
    return build_meeting_email(
        organizer=guest,
        attendees=[Party(email=ORGANIZER)],
        subject=f"{partstat.title()}: Weekly",
        vcalendar=vcalendar,
        method=method,
    )


def _entry(item: Item, instance: str) -> dict[str, Any]:
    return json.loads(calendar_prop(item, "_exceptions") or "{}")[instance]


def _rows(item: Item, instance: str) -> dict[str, int | None]:
    entry = _entry(item, instance)
    return {r["Email"]: r["AttendeeStatus"] for r in entry["Attendees"]}


def _statuses(item: Item) -> dict[str, int | None]:
    return {r.email_address: r.attendee_status for r in item.recipients}


# --------------------------------------------------------------------------- #
# One occurrence
# --------------------------------------------------------------------------- #


def test_declining_one_occurrence_is_seen_by_the_organizer(tmp_path: Path) -> None:
    """The live shape: Outlook declines 26 Oct of a series nobody edited, spelling the occurrence
    in its own TZID."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        before = series.change_number
        deliver(
            session,
            mailbox,
            _reply(GUEST, "DECLINED", occurrence=BST_OCCURRENCE, outlook_form=True),
        )
        # an exception was made to hold the answer; the others stand as the series shows them
        assert _rows(series, BST_OCCURRENCE) == {GUEST: 4, OTHER: 0}
        assert _statuses(series) == {GUEST: None, OTHER: None}  # the series' own answers
        assert series.change_number > before  # both protocols re-sync it
        assert json.loads(calendar_prop(series, "_exceptions") or "{}").keys() == {BST_OCCURRENCE}


def test_the_series_answers_seed_the_new_exceptions_rows(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        deliver(session, mailbox, _reply(OTHER, "ACCEPTED"))  # Omar accepted the whole series
        deliver(session, mailbox, _reply(GUEST, "TENTATIVE", occurrence=BST_OCCURRENCE))
        assert _rows(series, BST_OCCURRENCE) == {GUEST: 2, OTHER: 3}


def test_a_later_answer_to_the_same_occurrence_replaces_the_first(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        deliver(
            session,
            mailbox,
            _reply(GUEST, "DECLINED", occurrence=BST_OCCURRENCE, stamp="20261014T000001Z"),
        )
        deliver(
            session,
            mailbox,
            _reply(GUEST, "ACCEPTED", occurrence=BST_OCCURRENCE, stamp="20261014T000002Z"),
        )
        assert _rows(series, BST_OCCURRENCE)[GUEST] == 3


def test_answers_to_two_occurrences_are_kept_apart(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED", occurrence=BST_OCCURRENCE))
        deliver(session, mailbox, _reply(GUEST, "DECLINED", occurrence=NEXT_OCCURRENCE))
        assert _rows(series, BST_OCCURRENCE)[GUEST] == 3
        assert _rows(series, NEXT_OCCURRENCE)[GUEST] == 4


def test_an_edited_occurrence_keeps_its_edit_beside_the_answer(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(
            session,
            mailbox,
            exceptions={BST_OCCURRENCE: {"StartTime": "20261026T140000Z", "Subject": "Moved"}},
        )
        deliver(session, mailbox, _reply(GUEST, "DECLINED", occurrence=BST_OCCURRENCE))
        entry = _entry(series, BST_OCCURRENCE)
        assert (entry["StartTime"], entry["Subject"]) == ("20261026T140000Z", "Moved")
        assert _rows(series, BST_OCCURRENCE)[GUEST] == 4


def test_an_exception_with_its_own_guest_list_is_updated_in_place(tmp_path: Path) -> None:
    own = [
        {"Email": GUEST, "Name": "Gina", "AttendeeStatus": None, "AttendeeType": 1},
        {"Email": OTHER, "Name": "Omar", "AttendeeStatus": 5, "AttendeeType": 1},
    ]
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox, exceptions={BST_OCCURRENCE: {"Attendees": own}})
        deliver(session, mailbox, _reply(GUEST, "DECLINED", occurrence=BST_OCCURRENCE))
        assert _rows(series, BST_OCCURRENCE) == {GUEST: 4, OTHER: 5}


def test_an_answer_to_a_deleted_occurrence_is_discarded(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox, exceptions={BST_OCCURRENCE: {"Deleted": True}})
        before = series.change_number
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED", occurrence=BST_OCCURRENCE))
        assert _entry(series, BST_OCCURRENCE) == {"Deleted": True}  # not re-created to hold it
        assert series.change_number == before


def test_an_instant_the_series_has_no_occurrence_at_is_ignored(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        before = series.change_number
        deliver(
            session, mailbox, _reply(GUEST, "ACCEPTED", occurrence="20261027T110000Z")
        )  # a Tuesday
        deliver(
            session, mailbox, _reply(GUEST, "ACCEPTED", occurrence="20300105T110000Z")
        )  # after COUNT=8
        assert series.change_number == before
        assert EXCEPTIONS_KEY not in {p.prop_key for p in series.properties}


def test_a_guest_who_was_not_invited_changes_nothing(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        before = series.change_number
        deliver(
            session,
            mailbox,
            _reply("stranger@gmail.example", "ACCEPTED", occurrence=BST_OCCURRENCE),
        )
        assert series.change_number == before


def test_an_occurrence_answer_from_somebody_else_changes_nothing(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        before = series.change_number
        changed = apply_attendee_response(
            session,
            mailbox,
            uid=UID,
            attendee=GUEST,
            partstat="DECLINED",
            sender="mallory@evil.example",
            recurrence_id=BST_OCCURRENCE,
        )
        assert changed is None and series.change_number == before


def test_an_unchanged_answer_to_an_occurrence_does_not_resync(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        deliver(session, mailbox, _reply(GUEST, "DECLINED", occurrence=BST_OCCURRENCE))
        before = series.change_number
        deliver(session, mailbox, _reply(GUEST, "DECLINED", occurrence=BST_OCCURRENCE))
        assert series.change_number == before


# --------------------------------------------------------------------------- #
# The order of answers
# --------------------------------------------------------------------------- #


def test_a_late_older_answer_does_not_replace_a_newer_one(tmp_path: Path) -> None:
    """Outlook sends two answers 0.4 s apart: DECLINED (12:00:01), then the older ACCEPTED."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        deliver(session, mailbox, _reply(GUEST, "DECLINED", stamp="20261014T120001Z"))
        before = series.change_number
        message = deliver(session, mailbox, _reply(GUEST, "ACCEPTED", stamp="20261014T120000Z"))
        assert message.message_class == "IPM.Schedule.Meeting.Resp.Pos"  # filed
        assert _statuses(series)[GUEST] == 4 and series.change_number == before


def test_the_recorded_answer_time_is_when_the_attendee_answered(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED", stamp="20200113T120000Z"))
        assert response_times(series) == {GUEST: "20200113T120000Z"}  # the DTSTAMP, not "now"


def test_a_stamp_from_the_future_cannot_hold_off_later_answers(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED", stamp="20990101T000000Z"))
        recorded = response_times(series)[GUEST]
        assert recorded <= datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")  # never later than delivery


def test_equal_stamps_and_sequences_let_the_later_delivery_win(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED", stamp="20261014T120000Z"))
        deliver(session, mailbox, _reply(GUEST, "TENTATIVE", stamp="20261014T120000Z"))
        assert _statuses(series)[GUEST] == 2


def test_a_newer_answer_replaces_an_older_one_whatever_its_order_of_delivery(
    tmp_path: Path,
) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        deliver(session, mailbox, _reply(GUEST, "TENTATIVE", stamp="20261014T120000Z"))
        deliver(session, mailbox, _reply(GUEST, "DECLINED", stamp="20261014T130000Z"))
        assert _statuses(series)[GUEST] == 4


def test_an_answer_to_an_older_version_of_the_meeting_is_not_recorded(tmp_path: Path) -> None:
    """The organizer sent SEQUENCE 2 to everyone; a REPLY to SEQUENCE 0 answers a meeting that
    has since changed."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox, **{SERIES_SEQUENCE_KEY: "2"})
        before = series.change_number
        deliver(session, mailbox, _reply(GUEST, "TENTATIVE", sequence=0))
        assert _statuses(series)[GUEST] is None and series.change_number == before
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED", sequence=2))
        assert _statuses(series)[GUEST] == 3


def test_an_answer_that_names_no_sequence_is_not_judged_by_it(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox, **{SERIES_SEQUENCE_KEY: "2"})
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED").replace(b"SEQUENCE:0\n", b""))
        assert _statuses(series)[GUEST] == 3


def test_a_series_whose_sequence_was_never_kept_records_any_answer(tmp_path: Path) -> None:
    """A meeting organized before the sequence was kept: nothing to compare against."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox, **{"eas:Calendar:Sequence": "3"})
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED", sequence=0))
        assert _statuses(series)[GUEST] == 3


def test_an_answer_to_one_occurrence_is_not_judged_by_the_series_sequence(tmp_path: Path) -> None:
    """Editing one occurrence raises the organizer's SEQUENCE, not what the series was last sent."""
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox, **{SERIES_SEQUENCE_KEY: "2"})
        deliver(session, mailbox, _reply(GUEST, "DECLINED", occurrence=BST_OCCURRENCE, sequence=0))
        assert _rows(series, BST_OCCURRENCE)[GUEST] == 4


def test_occurrence_answers_are_ordered_per_occurrence(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        deliver(
            session,
            mailbox,
            _reply(GUEST, "DECLINED", occurrence=BST_OCCURRENCE, stamp="20261014T120001Z"),
        )
        deliver(
            session,
            mailbox,
            _reply(GUEST, "ACCEPTED", occurrence=BST_OCCURRENCE, stamp="20261014T120000Z"),
        )
        assert _rows(series, BST_OCCURRENCE)[GUEST] == 4  # the older answer is outdated
        # ...but another occurrence is answered independently, whatever the order
        deliver(
            session,
            mailbox,
            _reply(GUEST, "ACCEPTED", occurrence=NEXT_OCCURRENCE, stamp="20261014T110000Z"),
        )
        assert _rows(series, NEXT_OCCURRENCE)[GUEST] == 3


def test_the_series_and_an_occurrence_keep_their_own_marks(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED", stamp="20261014T120000Z", sequence=1))
        deliver(
            session,
            mailbox,
            _reply(GUEST, "DECLINED", occurrence=BST_OCCURRENCE, stamp="20261014T110000Z"),
        )
        marks = json.loads(calendar_prop(series, "_reply_marks") or "{}")
        assert marks[GUEST] == [1, "20261014T120000Z"]
        assert marks[f"{GUEST}|{BST_OCCURRENCE}"] == [0, "20261014T110000Z"]
        assert REPLY_MARKS_KEY.endswith("_reply_marks")


def test_a_counter_proposal_is_ordered_like_an_answer(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(session, mailbox)
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED", stamp="20261014T120001Z"))
        deliver(
            session,
            mailbox,
            _reply(GUEST, "TENTATIVE", stamp="20261014T120000Z", method="COUNTER"),
        )
        assert _statuses(series)[GUEST] == 3  # the proposal is older than the acceptance


# --------------------------------------------------------------------------- #
# the organizer records what the attendees were last sent
# --------------------------------------------------------------------------- #


def _remote_meeting(session: Session, mailbox: Mailbox) -> Item:
    return _series(session, mailbox, **{"eas:Calendar:Sequence": "2"})


def test_a_series_message_to_everyone_records_its_sequence(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _remote_meeting(session, mailbox)
        enqueue_invite(session, mailbox, series)
        assert calendar_prop(series, "_series_seq") == "2"
        assert len(session.scalars(select(OutboundMessage)).all()) == 1


def test_a_message_to_some_attendees_or_one_occurrence_does_not(tmp_path: Path) -> None:
    from pyexchangeserver.meetings import Occurrence

    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _remote_meeting(session, mailbox)
        enqueue_invite(session, mailbox, series, only_to=[Party(email=GUEST, name="Gina")])
        enqueue_invite(session, mailbox, series, occurrence=Occurrence(BST_OCCURRENCE))
        enqueue_invite(session, mailbox, series, method="CANCEL")
        assert calendar_prop(series, "_series_seq") is None


def test_corrupt_marks_on_the_organizers_copy_do_not_stop_an_answer(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        series = _series(
            session, mailbox, **{REPLY_MARKS_KEY: "{broken", SERIES_SEQUENCE_KEY: "not a number"}
        )
        deliver(session, mailbox, _reply(GUEST, "ACCEPTED"))
        deliver(session, mailbox, _reply(GUEST, "DECLINED", occurrence=BST_OCCURRENCE))
        assert _statuses(series)[GUEST] == 3
        assert _rows(series, BST_OCCURRENCE)[GUEST] == 4
