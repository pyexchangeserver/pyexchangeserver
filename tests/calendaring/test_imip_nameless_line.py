"""An iCalendar content line with no name must not fail the delivery of the mail that carries it.

``imip._content_line`` splits a content line into (NAME, params, value) and took the name from the
first segment before the colon. A line that starts with ":" has no segment, so it raised
``IndexError``, and every delivery of a message whose text/calendar part held such a line failed
with it: inbound SMTP answered ``500 5.3.0 Internal server error`` (a permanent refusal: the sender
gets a bounce) and so did an EAS / EWS send to a local recipient. A line with no name now has an
empty name, which none of the readers matches (BEGIN, END, METHOD, ATTENDEE, ...), so it is skipped
the way a reader skips any line it does not understand.

The three readers of ``_content_line`` are ``parse_vcalendar`` (every depth of the component stack,
the VTIMEZONE sub-components included), ``_top_level`` (METHOD / PRODID) and
``_responding_attendee`` (the ATTENDEE of a REPLY / COUNTER); each is checked below, then what the
mail around such a calendar does: the extractors, ``deliver()`` and an inbound SMTP transaction.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import aiosmtplib
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import imip_shapes
from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.content.imip import (
    Party,
    _content_line,
    build_meeting_email,
    extract_meeting_cancellation,
    extract_meeting_counter,
    extract_meeting_reply,
    extract_meeting_request,
    parse_vcalendar,
    read_calendar,
    scheduling_method,
)
from pyexchangeserver.delivery import deliver
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    Item,
    Mailbox,
    SpecialFolder,
    create_user,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

ALICE = "alice@example.com"
BOB = "bob@example.com"
ORGANIZER = "organizer@remote.example"
REQUEST_CLASS = "IPM.Schedule.Meeting.Request"

#: The calendar of the message that inbound SMTP refused with a 500: one line with nothing before
#: its colon, between METHOD and the event. ``PLAIN`` is the same calendar without it.
NAMELESS = ":oops"
PLAIN = (
    "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nUID:x\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
)
WITH_NAMELESS = (
    "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\n:oops\r\nBEGIN:VEVENT\r\nUID:x\r\nEND:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


def _mail(calendar: str, *, message_id: str, method: str = "REQUEST") -> bytes:
    """A message whose only part is ``calendar``, as ``text/calendar; method=<method>``."""
    return (
        f"From: Olivia Organizer <{ORGANIZER}>\r\nTo: {ALICE}\r\nSubject: Planning\r\n"
        f"Message-ID: <{message_id}@remote.example>\r\nDate: Mon, 26 Oct 2026 10:00:00 +0000\r\n"
        f'MIME-Version: 1.0\r\nContent-Type: text/calendar; method={method}; charset="utf-8"\r\n'
        "Content-Transfer-Encoding: 7bit\r\n\r\n" + calendar
    ).encode()


def _after(calendar: str, anchor: str | None, line: str) -> str:
    """``calendar`` with ``line`` added as a line of its own after the line ``anchor`` (before the
    first line when ``anchor`` is None)."""
    lines = calendar.split("\r\n")
    at = 0 if anchor is None else lines.index(anchor) + 1
    return "\r\n".join([*lines[:at], line, *lines[at:]])


# --------------------------------------------------------------------------- #
# _content_line
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("line", "parsed"),
    [
        (":oops", ("", {}, "oops")),
        (":", ("", {}, "")),
        ("  :spaced out ", ("", {}, "spaced out")),
        (":a:b", ("", {}, "a:b")),
        # No name but parameters: this one never raised, and keeps answering as it did.
        (";X=1:v", ("", {"X": "1"}, "v")),
        (";:v", ("", {}, "v")),
        ("", ("", {}, "")),
    ],
)
def test_a_line_with_no_name_answers_with_an_empty_name(
    line: str, parsed: tuple[str, dict[str, str], str]
) -> None:
    assert _content_line(line) == parsed


@pytest.mark.parametrize(
    ("line", "parsed"),
    [
        ("BEGIN:VEVENT", ("BEGIN", {}, "VEVENT")),
        ("end:vcalendar", ("END", {}, "vcalendar")),
        ("SUMMARY:Standup: weekly", ("SUMMARY", {}, "Standup: weekly")),
        (
            "DTSTART;TZID=Europe/London:20261020T110000",
            ("DTSTART", {"TZID": "Europe/London"}, "20261020T110000"),
        ),
        (
            'ATTENDEE;CN="Carol: Boss";partstat=accepted:mailto:carol@example.com',
            ("ATTENDEE", {"CN": "Carol: Boss", "PARTSTAT": "accepted"}, "mailto:carol@example.com"),
        ),
        ("ATTENDEE;RSVP;ROLE=CHAIR:mailto:x@y", ("ATTENDEE", {"ROLE": "CHAIR"}, "mailto:x@y")),
        ("X-EMPTY:", ("X-EMPTY", {}, "")),
        ("X-NO-COLON", ("X-NO-COLON", {}, "")),
    ],
)
def test_a_line_with_a_name_is_read_as_it_was(
    line: str, parsed: tuple[str, dict[str, str], str]
) -> None:
    assert _content_line(line) == parsed


# --------------------------------------------------------------------------- #
# The readers of _content_line skip it
# --------------------------------------------------------------------------- #

#: Where a nameless line can sit in a full Exchange invite: outside the calendar, in it, in the
#: VTIMEZONE and in each of its sub-components (the one place a line's name is a dict key), in the
#: event and in its alarm.
POSITIONS = {
    "before-the-calendar": None,
    "in-the-calendar": "METHOD:REQUEST",
    "in-the-vtimezone": "BEGIN:VTIMEZONE",
    "in-the-standard-rule": "BEGIN:STANDARD",
    "in-the-daylight-rule": "BEGIN:DAYLIGHT",
    "in-the-event": "BEGIN:VEVENT",
    "in-the-alarm": "BEGIN:VALARM",
    "after-the-calendar": "END:VCALENDAR",
}


def _invite() -> str:
    return imip_shapes.outlook_calendar(
        uid="nameless-1", summary="Roadmap review", attendees=[(ALICE, "Alice")]
    )


@pytest.mark.parametrize("line", [NAMELESS, ";X-PARAM=1:oops"], ids=["bare", "with-params"])
@pytest.mark.parametrize("anchor", POSITIONS.values(), ids=POSITIONS.keys())
def test_parse_vcalendar_reads_a_calendar_as_if_the_nameless_line_were_not_there(
    anchor: str | None, line: str
) -> None:
    plain = parse_vcalendar(_invite())
    # (the baseline reads the zone from the invite's own VTIMEZONE, the alarm and the METHOD, so the
    # positions above all have something to disturb)
    assert {"uid", "method", "prodid", "dtstart", "dtend", "timezone", "reminder"} <= plain.keys()
    assert parse_vcalendar(_after(_invite(), anchor, line)) == plain


# --------------------------------------------------------------------------- #
# The extractors and the scheduling method
# --------------------------------------------------------------------------- #

#: Each method and the extractor that answers for it (the others answer None).
EXTRACTORS = {
    "REQUEST": extract_meeting_request,
    "REPLY": extract_meeting_reply,
    "COUNTER": extract_meeting_counter,
    "CANCEL": extract_meeting_cancellation,
}


def _meeting(method: str, *, nameless: bool) -> str:
    """A meeting message of ``method`` with the ATTENDEE that answers it, and (when ``nameless``)
    two lines with no name: one in the calendar, one after the ATTENDEE inside the event, with a
    PARTSTAT and an address of its own that must not be taken for a second ATTENDEE."""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Test//Nameless//EN",
        f"METHOD:{method}",
        *([NAMELESS] if nameless else []),
        "BEGIN:VEVENT",
        "UID:nameless-methods-1",
        "DTSTAMP:20261026T090000Z",
        "DTSTART:20261101T150000Z",
        "DTEND:20261101T160000Z",
        "SUMMARY:Planning",
        f"ORGANIZER:mailto:{ORGANIZER}",
        f"ATTENDEE;PARTSTAT=ACCEPTED:mailto:{ALICE}",
        *([";PARTSTAT=DECLINED:mailto:mallory@remote.example"] if nameless else []),
        "STATUS:CANCELLED" if method == "CANCEL" else "STATUS:CONFIRMED",
        "END:VEVENT",
        "END:VCALENDAR",
        "",
    ]
    return "\r\n".join(lines)


@pytest.mark.parametrize("method", EXTRACTORS)
def test_the_extractors_answer_as_they_do_without_the_line(method: str) -> None:
    plain = _mail(_meeting(method, nameless=False), message_id="plain", method=method)
    nameless = _mail(_meeting(method, nameless=True), message_id="nameless", method=method)

    for answers_for, extract in EXTRACTORS.items():
        got = extract(nameless)
        assert got == extract(plain), answers_for
        assert (got is not None) == (answers_for == method), answers_for  # not all None
    # ...and so does the one walk of the message deliver() makes for all four.
    assert read_calendar(nameless) == read_calendar(plain)


@pytest.mark.parametrize("method", EXTRACTORS)
def test_the_scheduling_method_answers_as_it_does_without_the_line(method: str) -> None:
    """It never raises (a question about a message must not fail its delivery), so before the fix
    it answered "" for such a calendar: not a method, so not a scheduling message at all."""
    plain = _mail(_meeting(method, nameless=False), message_id="plain", method=method)
    nameless = _mail(_meeting(method, nameless=True), message_id="nameless", method=method)

    assert scheduling_method(plain) == method
    assert scheduling_method(nameless) == method


def test_a_reply_names_the_attendee_that_answers_not_a_nameless_line() -> None:
    reply = extract_meeting_reply(
        _mail(_meeting("REPLY", nameless=True), message_id="reply", method="REPLY")
    )
    assert reply is not None
    assert (reply.partstat, reply.attendee) == ("ACCEPTED", ALICE)


def test_the_message_of_the_report_is_a_request_to_every_reader() -> None:
    raw = _mail(WITH_NAMELESS, message_id="report")
    request = extract_meeting_request(raw)
    assert request == extract_meeting_request(_mail(PLAIN, message_id="plain"))
    assert request is not None and request["uid"] == "x" and request["method"] == "REQUEST"
    assert extract_meeting_cancellation(raw) is None
    assert extract_meeting_counter(raw) is None
    assert extract_meeting_reply(raw) is None
    assert scheduling_method(raw) == "REQUEST"


# --------------------------------------------------------------------------- #
# deliver()
# --------------------------------------------------------------------------- #


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _items(session: Session, mailbox: Mailbox, role: SpecialFolder) -> list[Item]:
    folder = folder_by_role(session, mailbox.id, role)
    assert folder is not None
    return list(session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id)))


#: Properties stamped from the clock when the item is filed: an appointment's DtStamp is the moment
#: of its delivery, to the second, so two deliveries that straddle a second differ there. Their
#: presence and type are compared, their value is not.
_CLOCK_PROPERTIES = frozenset({"eas:Calendar:DtStamp"})


def _summary(item: Item) -> dict[str, Any]:
    """What a delivery filed for ``item``, apart from what belongs to the bytes of the one message
    (its Message-ID, its size and MIME, the clock) or to the mailbox (ids)."""
    return {
        "message_class": item.message_class,
        "subject": item.subject,
        "body": item.body,
        "native_body_type": item.native_body_type,
        "recipients": [
            (int(r.recipient_type), r.email_address, r.display_name, r.attendee_status)
            for r in item.recipients
        ],
        "properties": {
            p.prop_key: (
                p.prop_type,
                "(the clock)" if p.prop_key in _CLOCK_PROPERTIES else p.value_text,
                p.value_blob,
            )
            for p in item.properties
        },
    }


def _filed(session: Session, address: str) -> dict[str, list[dict[str, Any]]]:
    """The Inbox and the Calendar of ``address``, as :func:`_summary` reads their items."""
    mailbox = _mailbox(session, address)
    return {
        "inbox": [_summary(i) for i in _items(session, mailbox, SpecialFolder.INBOX)],
        "calendar": [_summary(i) for i in _items(session, mailbox, SpecialFolder.CALENDAR)],
    }


def _report_message(*, nameless: bool) -> bytes:
    """The message of the report, or the same without its nameless line."""
    return _mail(WITH_NAMELESS if nameless else PLAIN, message_id="report")


def _exchange_invite(*, nameless: bool) -> bytes:
    """A complete Exchange REQUEST from its organizer (VTIMEZONE, alarm, X-MICROSOFT riders), as
    ``build_meeting_email`` wraps it, with a nameless line after METHOD when ``nameless``."""
    ical = _after(_invite(), "METHOD:REQUEST", NAMELESS) if nameless else _invite()
    return build_meeting_email(
        organizer=Party(email=imip_shapes.OUTLOOK_ORGANIZER, name="Olivia Outlook"),
        attendees=[Party(email=ALICE, name="Alice")],
        subject="Roadmap review",
        vcalendar=ical,
        method="REQUEST",
    )


@pytest.mark.parametrize(
    ("build", "uid", "appointments"),
    [
        pytest.param(_report_message, "x", 0, id="report"),
        pytest.param(_exchange_invite, "nameless-1", 1, id="exchange-invite"),
    ],
)
def test_deliver_files_the_message_as_it_files_the_same_message_without_the_line(
    factory: sessionmaker[Session],
    build: Callable[..., bytes],
    uid: str,
    appointments: int,
) -> None:
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice")
        create_user(session, BOB, "pw", display_name="Bob")
        deliver(session, _mailbox(session, ALICE), build(nameless=True))
        deliver(session, _mailbox(session, BOB), build(nameless=False))
        session.flush()
        nameless, plain = _filed(session, ALICE), _filed(session, BOB)

    assert nameless == plain
    (copy,) = nameless["inbox"]
    assert copy["message_class"] == REQUEST_CLASS
    assert copy["properties"]["eas:Calendar:UID"][1] == uid
    assert len(nameless["calendar"]) == appointments


# --------------------------------------------------------------------------- #
# Inbound SMTP
# --------------------------------------------------------------------------- #


async def test_inbound_smtp_accepts_a_message_with_a_nameless_calendar_line(
    factory: sessionmaker[Session],
) -> None:
    """Through the real port-25 listener: the message of the report is a 250, and filed, like the
    same message without the line (it used to be a ``500 5.3.0``, a permanent refusal)."""
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice")
    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(InboundHandler(factory), None), host="127.0.0.1", port=0
    )
    port = server.sockets[0].getsockname()[1]
    try:
        async with aiosmtplib.SMTP(hostname="127.0.0.1", port=port, start_tls=False) as client:
            replies = []
            for message_id, calendar in (("plain", PLAIN), ("nameless", WITH_NAMELESS)):
                await client.mail(ORGANIZER)
                await client.rcpt(ALICE)
                replies.append(await client.data(_mail(calendar, message_id=message_id)))
    finally:
        server.close()
        await server.wait_closed()

    assert [reply.code for reply in replies] == [250, 250]
    with session_scope(factory) as session:
        inbox = _items(session, _mailbox(session, ALICE), SpecialFolder.INBOX)
        assert [item.message_class for item in inbox] == [REQUEST_CLASS, REQUEST_CLASS]
