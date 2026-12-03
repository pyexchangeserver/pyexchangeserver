"""Hostile and odd iMIP invitations for the Calendar tests: anyone on the internet can mail a
REQUEST to a user here, delivery files it in the Inbox and auto-places a tentative calendar copy."""

from __future__ import annotations

from sqlalchemy import select

from pyexchangeserver.content.imip import Party, build_meeting_email
from pyexchangeserver.delivery import deliver
from pyexchangeserver.meetings import calendar_prop
from pyexchangeserver.store import (
    Item,
    Mailbox,
    SpecialFolder,
    delete_item,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

from .support import Account, CalendarWeb

#: One weekly series on all seven days that never ends in practice (a billion occurrences) and
#: starts long ago: the engine walks every week from 1600 up to the window.
LONG_SERIES = [
    "DTSTART;TZID=Europe/London:16000103T090000",
    "DTEND;TZID=Europe/London:16000103T100000",
    "RRULE:FREQ=WEEKLY;BYDAY=SU,MO,TU,WE,TH,FR,SA;COUNT=1000000000",
]


#: Pages at either end of the calendar (the date in the address).
EDGE_DAYS = ("0001-01-03", "0001-01-01", "9999-12-20", "9999-12-31")


def request_mail(address: str, uid: str, lines: list[str], subject: str = "Crafted") -> bytes:
    """An iMIP REQUEST for ``address`` whose VEVENT carries ``lines`` (DTSTART ... RRULE)."""
    text = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"SUMMARY:{subject}",
            "ORGANIZER;CN=Mallory:mailto:mallory@remote.example",
            f"ATTENDEE;CN=Victim;RSVP=TRUE:mailto:{address}",
            "DTSTAMP:20261001T000000Z",
            *lines,
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )
    return build_meeting_email(
        organizer=Party(email="mallory@remote.example", name="Mallory"),
        attendees=[Party(email=address, name="Victim")],
        subject=subject,
        vcalendar=text,
    )


def deliver_request(
    cal: CalendarWeb, uid: str, lines: list[str], who: Account | None = None
) -> None:
    """Deliver the crafted REQUEST to ``who`` (default: the signed-in user)."""
    target = who or cal.account
    with session_scope(cal.harness.factory) as session:
        mailbox = session.get(Mailbox, target.mailbox_id)
        assert mailbox is not None
        deliver(session, mailbox, request_mail(target.address, uid, lines))


def drop_request_mails(cal: CalendarWeb) -> None:
    """Delete the REQUEST mails from the Inbox (as Mail would), leaving the tentative copies."""
    with session_scope(cal.harness.factory) as session:
        inbox = folder_by_role(session, cal.account.mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        for request in session.scalars(select(Item).where(Item.folder_id == inbox.id)):
            delete_item(session, request)


def copy_mid(cal: CalendarWeb, uid: str) -> int:
    """The ``mid`` of the calendar copy delivery placed for ``uid``."""
    with session_scope(cal.harness.factory) as session:
        calendar = folder_by_role(session, cal.account.mailbox_id, SpecialFolder.CALENDAR)
        assert calendar is not None
        for item in session.scalars(select(Item).where(Item.folder_id == calendar.id)):
            if calendar_prop(item, "UID") == uid:
                return item.mid
    raise AssertionError(f"no calendar copy of {uid}")
