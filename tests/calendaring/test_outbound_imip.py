"""The iMIP an organizer's server mails -- REQUEST, CANCEL, REPLY, COUNTER -- is built
the way [MS-OXCICAL] and RFC 5545 / 5546 say, not with constants.

Before: every message said CLASS:PUBLIC and PRIORITY:5 (a Private meeting went to its guests as
public), every attendee was ROLE=REQ-PARTICIPANT;RSVP=TRUE whatever the item said, a party with no
name printed ``CN=`` with nothing after it, only DESCRIPTION and COMMENT were folded (a long
SUMMARY, ORGANIZER or ATTENDEE broke the 75-octet rule), the mail carried no Content-Class and every
message -- REPLY, CANCEL, COUNTER included -- had the plain body "Meeting request: <subject>".
"""

from __future__ import annotations

import json
import re
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as default_policy
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import (
    Party,
    build_meeting_email,
    build_vcalendar,
    meeting_body_text,
    parse_vcalendar,
    when_text,
)
from pyexchangeserver.delivery import deliver
from pyexchangeserver.meetings import (
    cancel_meeting,
    enqueue_counter,
    enqueue_invite,
    enqueue_reply,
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
ALICE = "alice@example.com"
REMOTE = "gina@outlook.example"
OPTIONAL = "omar@gmail.example"
ROOM = "room1@remote.example"
CAROL = "carol@remote.example"
_PT = 0x1F
START, END = "20261020T150000Z", "20261020T160000Z"


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b12.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ORGANIZER, "pw", display_name="Olivia Organizer")
        create_user(session, ALICE, "pw", display_name="Alice Attendee")
    return factory


def _mailbox(session: Session, address: str = ORGANIZER) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _meeting(
    session: Session,
    mailbox: Mailbox,
    guests: list[Recipient],
    *,
    subject: str = "Design review",
    **props: str,
) -> Item:
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    assert calendar is not None
    values = {
        "eas:Calendar:UID": "b12-uid",
        "eas:Calendar:MeetingStatus": "1",
        "eas:Calendar:StartTime": START,
        "eas:Calendar:EndTime": END,
        **props,
    }
    item = create_item(
        session,
        folder=calendar,
        message_class="IPM.Appointment",
        subject=subject,
        recipients=guests,
        properties=[
            ItemProperty(prop_key=k, prop_type=_PT, value_text=v) for k, v in values.items()
        ],
    )
    session.flush()
    return item


def _guest(address: str, name: str = "", kind: int | None = 1) -> Recipient:
    return Recipient(
        recipient_type=RecipientType.TO,
        email_address=address,
        display_name=name,
        attendee_type=kind,
    )


def _queued(factory: sessionmaker[Session]) -> list[EmailMessage]:
    with session_scope(factory) as session:
        out: list[EmailMessage] = []
        for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)):
            parsed = message_from_bytes(row.mime_blob, policy=default_policy)
            assert isinstance(parsed, EmailMessage)
            out.append(parsed)
        return out


def _parsed(raw: bytes) -> EmailMessage:
    parsed = message_from_bytes(raw, policy=default_policy)
    assert isinstance(parsed, EmailMessage)
    return parsed


def _ical(message: EmailMessage) -> str:
    part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
    content = part.get_content()
    assert isinstance(content, str)
    return content.replace("\r\n", "\n").replace("\n", "\r\n")  # the part as it travels


def _plain(message: EmailMessage) -> str:
    part = next(p for p in message.walk() if p.get_content_type() == "text/plain")
    content = part.get_content()
    assert isinstance(content, str)
    return content


def _unfold(ical: str) -> str:
    return re.sub(r"\r\n[ \t]", "", ical)


def _line(ical: str, name: str) -> str:
    """The first unfolded content line starting with ``name`` (``ATTENDEE`` ...)."""
    return next(line for line in _unfold(ical).split("\r\n") if line.startswith(name))


def _lines(ical: str, name: str) -> list[str]:
    return [line for line in _unfold(ical).split("\r\n") if line.startswith(name)]


# --------------------------------------------------------------------------- #
# CLASS / PRIORITY from the item
# --------------------------------------------------------------------------- #


def _build(**extra: Any) -> str:
    args: dict[str, Any] = {
        "uid": "u1",
        "dtstamp": "20261001T000000Z",
        "dtstart": START,
        "dtend": END,
        "summary": "Sync",
        "organizer": Party(email=ORGANIZER, name="Olivia"),
        "attendees": [Party(email=REMOTE, name="Gina")],
    }
    args.update(extra)
    return build_vcalendar(**args)


@pytest.mark.parametrize(
    ("sensitivity", "expected"),
    [(0, "PUBLIC"), (1, "PRIVATE"), (2, "PRIVATE"), (3, "CONFIDENTIAL")],
)
def test_class_follows_the_items_sensitivity(sensitivity: int, expected: str) -> None:
    """[MS-OXCICAL] 2.1.3.1.1.20.4. Personal goes out PRIVATE (never PUBLIC), like Outlook 2003."""
    assert f"CLASS:{expected}\r\n" in _build(sensitivity=sensitivity)


@pytest.mark.parametrize(("importance", "priority"), [(2, 1), (1, 5), (0, 9)])
def test_priority_follows_the_items_importance(importance: int, priority: int) -> None:
    """[MS-OXCICAL] 2.1.3.1.1.20.17: high is 1, normal 5, low 9."""
    assert f"PRIORITY:{priority}\r\n" in _build(importance=importance)


def test_defaults_are_a_public_normal_meeting() -> None:
    ical = _build()
    assert "CLASS:PUBLIC\r\n" in ical and "PRIORITY:5\r\n" in ical


def test_a_private_meeting_is_mailed_to_its_guests_as_private(tmp_path: Path) -> None:
    """The stored Sensitivity (EAS 2 / EWS Private) reaches the REQUEST the guests are sent."""
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        item = _meeting(
            session, mailbox, [_guest(REMOTE, "Gina")], **{"eas:Calendar:Sensitivity": "2"}
        )
        enqueue_invite(session, mailbox, item)
    (message,) = _queued(factory)
    assert "CLASS:PRIVATE" in _ical(message) and "CLASS:PUBLIC" not in _ical(message)


def test_a_confidential_meeting_and_a_high_importance_one(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        item = _meeting(
            session,
            mailbox,
            [_guest(REMOTE, "Gina")],
            **{"eas:Calendar:Sensitivity": "3", "tag:0x0017": "2"},
        )
        enqueue_invite(session, mailbox, item)
    (message,) = _queued(factory)
    assert "CLASS:CONFIDENTIAL" in _ical(message)
    assert "PRIORITY:1\r\n" in _ical(message)


def test_a_cancellation_keeps_the_meetings_class(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        item = _meeting(
            session, mailbox, [_guest(REMOTE, "Gina")], **{"eas:Calendar:Sensitivity": "2"}
        )
        enqueue_invite(session, mailbox, item)
        cancel_meeting(session, mailbox, item)
    cancel = _ical(_queued(factory)[-1])
    assert "METHOD:CANCEL" in cancel and "CLASS:PRIVATE" in cancel


# --------------------------------------------------------------------------- #
# CN, ROLE / CUTYPE / RSVP
# --------------------------------------------------------------------------- #


def test_a_party_with_no_name_has_no_cn() -> None:
    ical = _build(
        organizer=Party(email=ORGANIZER),
        attendees=[Party(email=REMOTE, name="   "), Party(email=OPTIONAL, name="Omar")],
    )
    assert "CN=;" not in ical and "CN=:" not in ical
    assert _line(ical, "ORGANIZER") == f"ORGANIZER:mailto:{ORGANIZER}"
    assert _lines(ical, "ATTENDEE")[0].startswith("ATTENDEE;ROLE=REQ-PARTICIPANT")
    assert ";CN=Omar;" in _lines(ical, "ATTENDEE")[1]


def test_a_name_that_needs_quoting_is_quoted() -> None:
    """RFC 5545 section 3.2: a parameter value with ``:`` ``;`` or ``,`` is a quoted-string."""
    ical = _build(
        organizer=Party(email=ORGANIZER, name="Doe, Olivia"),
        attendees=[Party(email=REMOTE, name="Gina; Boss: Acme")],
    )
    assert _line(ical, "ORGANIZER") == f'ORGANIZER;CN="Doe, Olivia":mailto:{ORGANIZER}'
    assert ';CN="Gina; Boss: Acme";' in _line(ical, "ATTENDEE")
    # and our own reader gets the value back whole
    parsed = parse_vcalendar(ical)
    assert parsed["organizername"] == "Doe, Olivia"


def test_roles_come_from_the_stored_attendee_type(tmp_path: Path) -> None:
    """Required, optional and resource attendees are written as such ([MS-OXCICAL] ...20.2)."""
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        item = _meeting(
            session,
            mailbox,
            [
                _guest(REMOTE, "Gina", 1),
                _guest(OPTIONAL, "Omar", 2),
                _guest(ROOM, "Room One", 3),
                _guest("nokind@remote.example", "No Kind", None),
            ],
        )
        enqueue_invite(session, mailbox, item)
    (message,) = _queued(factory)
    by_address = {line.rsplit("mailto:", 1)[1]: line for line in _lines(_ical(message), "ATTENDEE")}
    assert ";ROLE=REQ-PARTICIPANT;" in by_address[REMOTE] and "CUTYPE" not in by_address[REMOTE]
    assert ";ROLE=OPT-PARTICIPANT;" in by_address[OPTIONAL]
    assert ";CUTYPE=RESOURCE;ROLE=NON-PARTICIPANT;" in by_address[ROOM]
    assert ";ROLE=REQ-PARTICIPANT;" in by_address["nokind@remote.example"]


def test_a_cancellation_names_the_removed_attendee_in_their_role(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        item = _meeting(session, mailbox, [_guest(OPTIONAL, "Omar", 2)])
        enqueue_invite(
            session,
            mailbox,
            item,
            method="CANCEL",
            recipients=[Party(email=OPTIONAL, name="Omar", attendee_type=2)],
        )
    (message,) = _queued(factory)
    assert ";ROLE=OPT-PARTICIPANT;" in _line(_ical(message), "ATTENDEE")


def test_rsvp_follows_the_items_response_requested(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        asked = _meeting(session, mailbox, [_guest(REMOTE, "Gina")])
        not_asked = _meeting(
            session,
            mailbox,
            [_guest(OPTIONAL, "Omar")],
            **{"eas:Calendar:UID": "b12-uid-2", "eas:Calendar:ResponseRequested": "0"},
        )
        enqueue_invite(session, mailbox, asked)
        enqueue_invite(session, mailbox, not_asked)
    first, second = _queued(factory)
    assert ";RSVP=TRUE;" in _line(_ical(first), "ATTENDEE")
    assert ";RSVP=FALSE;" in _line(_ical(second), "ATTENDEE")


# --------------------------------------------------------------------------- #
# Folding
# --------------------------------------------------------------------------- #


def test_every_long_line_is_folded_to_75_octets() -> None:
    long_name = "Ünïcödé Örganizer-" + "Name " * 14
    ical = _build(
        summary="A very long meeting title" * 6,
        location="Conference Centre, Hall" * 8,
        description="Agenda item one; item two, item three.\nSecond paragraph " * 5,
        organizer=Party(email=ORGANIZER, name=long_name),
        attendees=[Party(email=REMOTE, name=long_name + "attendee")],
        comment="a long comment " * 12,
    )
    for physical in ical.split("\r\n"):
        assert len(physical.encode("utf-8")) <= 75, physical
    # folded lines are continuations (CRLF + one space), never a bare newline
    assert "\n" not in ical.replace("\r\n", "")
    # and nothing is lost: the unfolded text reads back whole
    parsed = parse_vcalendar(ical)
    assert parsed["summary"] == "A very long meeting title" * 6
    assert parsed["location"] == "Conference Centre, Hall" * 8
    assert parsed["description"].startswith("Agenda item one; item two, item three.\nSecond")
    assert parsed["organizername"] == long_name.strip()
    # the unfolded bytes are valid UTF-8 (no multi-byte character was split across a fold)
    assert _unfold(ical).encode("utf-8").decode("utf-8") == _unfold(ical)


def test_a_multibyte_name_is_never_split_inside_a_character() -> None:
    ical = _build(summary="日本語のとても長い会議の題名" * 6)
    for physical in ical.split("\r\n"):
        physical.encode("utf-8").decode("utf-8")  # decodes cleanly
        assert len(physical.encode("utf-8")) <= 75
    assert parse_vcalendar(ical)["summary"] == "日本語のとても長い会議の題名" * 6


def test_a_vtimezone_handed_in_folded_is_not_folded_twice() -> None:
    zone = ["BEGIN:VTIMEZONE", "TZID:" + "Z" * 90, "END:VTIMEZONE"]
    once = _build(tzid="Z" * 90, vtimezone=zone, dtstart="20261020T150000", dtend="20261020T160000")
    for physical in once.split("\r\n"):
        assert len(physical.encode("utf-8")) <= 75
    assert "TZID:" + "Z" * 90 in _unfold(once)


# --------------------------------------------------------------------------- #
# Content-Class and the plain body
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("method", ["REQUEST", "CANCEL", "REPLY", "COUNTER"])
def test_every_meeting_message_carries_the_calendar_content_class(method: str) -> None:
    organizer = Party(email=ORGANIZER, name="Olivia")
    raw = build_meeting_email(
        organizer=organizer,
        attendees=[Party(email=REMOTE)],
        subject="Sync",
        vcalendar=_build(method=method),
        method=method,
    )
    message = _parsed(raw)
    assert message["Content-Class"] == "urn:content-classes:calendarmessage"
    calendar = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
    assert calendar.get_param("method") == method


def test_the_fallback_body_is_worded_for_the_method() -> None:
    def plain(method: str) -> str:
        raw = build_meeting_email(
            organizer=Party(email=ORGANIZER),
            attendees=[Party(email=REMOTE)],
            subject="Sync",
            vcalendar=_build(method=method),
            method=method,
        )
        return _plain(_parsed(raw))

    assert plain("REQUEST").strip() == "Meeting request: Sync"
    for method in ("CANCEL", "REPLY", "COUNTER"):
        assert "Meeting request" not in plain(method)


def test_a_request_body_says_who_invited_and_carries_when_where_and_notes(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        item = _meeting(
            session,
            mailbox,
            [_guest(REMOTE, "Gina")],
            **{"eas:Calendar:Location": "Room 4"},
        )
        item.body, item.native_body_type = "Bring the slides.", 1
        enqueue_invite(session, mailbox, item)
    body = _plain(_queued(factory)[0])
    assert body.startswith("Olivia Organizer has invited you to a meeting.")
    assert "Subject: Design review" in body
    assert "When: Tuesday, 20 October 2026, 15:00 - 16:00 (UTC)" in body
    assert "Where: Room 4" in body
    assert "Bring the slides." in body
    assert "Meeting request:" not in body


def test_an_update_and_a_cancellation_are_worded_as_such(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        item = _meeting(session, mailbox, [_guest(REMOTE, "Gina")], **{"eas:Calendar:_seq": "1"})
        item.body, item.native_body_type = "Moved to the big room.", 1
        enqueue_invite(session, mailbox, item)  # sequence 0: first send
        from pyexchangeserver.meetings import bump_sequence

        bump_sequence(item)
        enqueue_invite(session, mailbox, item)  # sequence 1: an update
        bump_sequence(item)
        enqueue_invite(session, mailbox, item, method="CANCEL")
    first, update, cancel = (_plain(m) for m in _queued(factory))
    assert "has invited you" in first
    assert "has updated a meeting." in update and "has invited you" not in update
    assert "has canceled this meeting." in cancel
    assert "When: Tuesday, 20 October 2026" in cancel
    assert "Meeting request" not in cancel


def test_a_cancelled_occurrence_says_so(tmp_path: Path) -> None:
    from pyexchangeserver.content.recurrence import from_rrule
    from pyexchangeserver.meetings import RECURRENCE_KEY, Occurrence

    pattern = from_rrule("FREQ=WEEKLY;COUNT=4")
    assert pattern is not None
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        item = _meeting(
            session, mailbox, [_guest(REMOTE, "Gina")], **{RECURRENCE_KEY: pattern.to_json()}
        )
        enqueue_invite(
            session, mailbox, item, method="CANCEL", occurrence=Occurrence("20261027T150000Z")
        )
    cancel = _queued(factory)[0]
    assert "has canceled one occurrence of this meeting." in _plain(cancel)
    assert "RECURRENCE-ID:20261027T150000Z" in _ical(cancel)


def test_a_recurring_request_says_it_repeats(tmp_path: Path) -> None:
    from pyexchangeserver.content.recurrence import from_rrule
    from pyexchangeserver.meetings import RECURRENCE_KEY

    pattern = from_rrule("FREQ=WEEKLY;COUNT=4")
    assert pattern is not None
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        item = _meeting(
            session, mailbox, [_guest(REMOTE, "Gina")], **{RECURRENCE_KEY: pattern.to_json()}
        )
        enqueue_invite(session, mailbox, item)
    assert "This is a recurring meeting." in _plain(_queued(factory)[0])


def test_all_day_and_multi_day_times_are_spelled_as_dates() -> None:
    assert when_text("20261020", "20261021", all_day=True) == "Tuesday, 20 October 2026 (all day)"
    assert when_text("20261020", "20261023", all_day=True) == (
        "Tuesday, 20 October 2026 to Thursday, 22 October 2026 (all day)"
    )


def test_a_local_time_names_its_zone_and_a_long_event_both_days() -> None:
    assert when_text("20261020T110000", "20261020T120000", tzid="GMT Standard Time") == (
        "Tuesday, 20 October 2026, 11:00 - 12:00 (GMT Standard Time)"
    )
    assert when_text("20261020T230000Z", "20261021T010000Z") == (
        "Tuesday, 20 October 2026, 23:00 to Wednesday, 21 October 2026, 01:00 (UTC)"
    )
    assert when_text("garbage", "20261020T120000Z") == "garbage - 20261020T120000Z"


def test_the_body_is_worded_for_each_response() -> None:
    organizer = Party(email=CAROL, name="Carol")

    def body(partstat: str, method: str = "REPLY", **extra: Any) -> str:
        responder = Party(email=ALICE, name="Alice", partstat=partstat)
        return meeting_body_text(
            method=method,
            summary="Design review",
            organizer=organizer,
            responder=responder,
            dtstart=START,
            dtend=END,
            **extra,
        )

    assert body("ACCEPTED").startswith("Alice has accepted this meeting.")
    assert body("DECLINED").startswith("Alice has declined this meeting.")
    assert body("TENTATIVE").startswith("Alice has tentatively accepted this meeting.")
    assert body("TENTATIVE", "COUNTER").startswith(
        "Alice has proposed a new time for this meeting."
    )
    assert body("ACCEPTED", occurrence=True).startswith(
        "Alice has accepted one occurrence of this meeting."
    )
    assert body("ACCEPTED", comment="See you there.").rstrip().endswith("See you there.")
    # the organizer's notes belong to the invitation, not to an answer
    assert "Agenda" not in body("ACCEPTED", description="Agenda")


# --------------------------------------------------------------------------- #
# REPLY / COUNTER against RFC 5546 (the attendee's side)
# --------------------------------------------------------------------------- #


def _request(
    session: Session,
    mailbox: Mailbox,
    *,
    organizer_name: str = "",
    sequence: int = 2,
    extra: str = "",
    summary: str = "Design review",
) -> Item:
    organizer = Party(email=CAROL, name=organizer_name)
    alice = Party(email=ALICE)
    vcalendar = build_vcalendar(
        uid="inv-uid",
        dtstamp="20261001T000000Z",
        dtstart=START,
        dtend=END,
        summary=summary,
        organizer=organizer,
        attendees=[alice],
        location="Room 4",
        sequence=sequence,
        sensitivity=3,
    )
    if extra:
        vcalendar = vcalendar.replace("END:VEVENT", f"{extra}\r\nEND:VEVENT")
    raw = build_meeting_email(
        organizer=organizer,
        attendees=[alice],
        subject=f"Invitation: {summary}",
        vcalendar=vcalendar,
        method="REQUEST",
        body="Invitation card",
    )
    return deliver(session, mailbox, raw)


def test_a_reply_is_the_one_attendee_with_partstat_and_cn(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session, ALICE)
        request = _request(session, mailbox)
        enqueue_reply(session, mailbox, request, "ACCEPTED", comment="See you there.")
    (message,) = _queued(factory)
    ical = _ical(message)
    assert "METHOD:REPLY" in ical
    attendees = _lines(ical, "ATTENDEE")
    assert attendees == [f"ATTENDEE;CN=Alice Attendee;PARTSTAT=ACCEPTED:mailto:{ALICE}"]
    # the organizer of the invitation, and no empty CN when we do not know their name
    assert _line(ical, "ORGANIZER") == f"ORGANIZER:mailto:{CAROL}"
    assert "CN=;" not in ical and "CN=:" not in ical
    assert _line(ical, "UID") == "UID:inv-uid"
    assert _line(ical, "SEQUENCE") == "SEQUENCE:2"  # the request's, echoed
    assert re.fullmatch(r"DTSTAMP:\d{8}T\d{6}Z", _line(ical, "DTSTAMP"))
    assert _line(ical, "SUMMARY") == "SUMMARY:Design review"  # the invite's, not the mail Subject
    assert _line(ical, "COMMENT") == "COMMENT:See you there."
    assert _line(ical, "CLASS") == "CLASS:CONFIDENTIAL"  # the meeting's own class
    assert message["Subject"] == "Accepted: Design review"
    assert message["Content-Class"] == "urn:content-classes:calendarmessage"


def test_a_reply_names_the_organizer_when_the_invite_did(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session, ALICE)
        request = _request(session, mailbox, organizer_name="Carol Example")
        enqueue_reply(session, mailbox, request, "DECLINED")
    (message,) = _queued(factory)
    assert _line(_ical(message), "ORGANIZER") == f"ORGANIZER;CN=Carol Example:mailto:{CAROL}"


def test_a_reply_body_is_not_the_meeting_request_line(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session, ALICE)
        request = _request(session, mailbox)
        enqueue_reply(session, mailbox, request, "TENTATIVE", comment="Maybe.")
    body = _plain(_queued(factory)[0])
    assert body.startswith("Alice Attendee has tentatively accepted this meeting.")
    assert "Subject: Design review" in body
    assert "When: Tuesday, 20 October 2026, 15:00 - 16:00 (UTC)" in body
    assert "Where: Room 4" in body
    assert body.rstrip().endswith("Maybe.")
    assert "Meeting request:" not in body


def test_a_counter_proposes_the_new_time_in_the_one_attendee(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session, ALICE)
        request = _request(session, mailbox, organizer_name="Carol Example")
        enqueue_counter(session, mailbox, request, "20261021T150000Z", "20261021T160000Z")
    (message,) = _queued(factory)
    ical = _ical(message)
    assert "METHOD:COUNTER" in ical
    assert _lines(ical, "ATTENDEE") == [
        f"ATTENDEE;CN=Alice Attendee;PARTSTAT=TENTATIVE:mailto:{ALICE}"
    ]
    assert _line(ical, "DTSTART") == "DTSTART:20261021T150000Z"  # the PROPOSED time
    assert _line(ical, "SEQUENCE") == "SEQUENCE:2"
    assert _line(ical, "LOCATION") == "LOCATION:Room 4"
    assert _line(ical, "UID") == "UID:inv-uid"
    body = _plain(message)
    assert body.startswith("Alice Attendee has proposed a new time for this meeting.")
    assert "When: Wednesday, 21 October 2026, 15:00 - 16:00 (UTC)" in body
    assert message["Subject"] == "New Time Proposed: Design review"


def test_a_counter_reads_the_structured_location_too(tmp_path: Path) -> None:
    """The COUNTER used the scalar Location only; a 16.x client keeps the structured one."""
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session, ALICE)
        request = _request(session, mailbox)
        request.properties = [
            p for p in request.properties if p.prop_key != "eas:Calendar:Location"
        ]
        request.properties.append(
            ItemProperty(
                prop_key="eas:Calendar:_location",
                prop_type=_PT,
                value_text=json.dumps({"DisplayName": "Boardroom"}),
            )
        )
        enqueue_counter(session, mailbox, request, "20261021T150000Z", "20261021T160000Z")
    assert _line(_ical(_queued(factory)[0]), "LOCATION") == "LOCATION:Boardroom"


def test_a_reply_to_one_occurrence_names_it_in_the_organizers_form(tmp_path: Path) -> None:
    """RFC 5546 section 3.2.3: the RECURRENCE-ID is the occurrence's ORIGINAL start, spelled the
    way the organizer's REQUEST spelled its instants."""
    from pyexchangeserver.meetings import Occurrence

    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        mailbox = _mailbox(session, ALICE)
        request = _request(session, mailbox, sequence=3)
        enqueue_reply(
            session, mailbox, request, "DECLINED", occurrence=Occurrence("20261027T150000Z")
        )
    ical = _ical(_queued(factory)[0])
    assert _line(ical, "RECURRENCE-ID") == "RECURRENCE-ID:20261027T150000Z"
    assert _line(ical, "SEQUENCE") == "SEQUENCE:3"
    assert _line(ical, "ATTENDEE").endswith(f"PARTSTAT=DECLINED:mailto:{ALICE}")
    assert "has declined one occurrence of this meeting." in _plain(_queued(factory)[0])
