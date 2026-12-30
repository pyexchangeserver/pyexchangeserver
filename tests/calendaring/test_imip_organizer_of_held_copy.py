"""A meeting update or cancellation counts only from the organizer the calendar copy recorded.

The sender check compares the mail's From with the ORGANIZER of the same message, and the sender
writes both: on its own it let anyone who knew a meeting's UID name themself its organizer and,
from their own (fully authenticated) domain, cancel the meeting on an attendee's calendar or
rewrite its description and Join link. The attendee's copy records who organized the meeting;
only that party may change it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.meetings import calendar_prop
from pyexchangeserver.store import (
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.models import Item, Mailbox
from pyexchangeserver.store.service import folder_by_role

ORGANIZER = Party(email="carol@remote.example", name="Carol Organizer")
IMPOSTOR = Party(email="mallory@attacker.example", name="Carol Organizer")
ATTENDEE = "alice@example.com"
UID = "held-copy-uid"


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'held.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ATTENDEE, "pw", display_name="Alice Attendee")
        create_user(session, "dave@example.com", "pw", display_name="Dave Local")
    return factory


def _mailbox(session: Session, address: str = ATTENDEE) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _mail(
    organizer: Party,
    *,
    method: str,
    sequence: int = 0,
    location: str = "HQ",
    description: str = "Agenda",
) -> bytes:
    """An iMIP message whose ORGANIZER and From are both ``organizer`` (a self-consistent sender:
    what an attacker controlling their own domain can produce)."""
    guest = Party(email=ATTENDEE, name="Alice Attendee")
    vcalendar = build_vcalendar(
        uid=UID,
        dtstamp="20260801T090000Z",
        dtstart="20260801T150000Z",
        dtend="20260801T160000Z",
        summary="Sprint review",
        organizer=organizer,
        attendees=[guest],
        location=location,
        description=description,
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


def _copy(session: Session, mailbox: Mailbox) -> Item:
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    assert calendar is not None
    copies = list(
        session.scalars(
            select(Item).where(
                Item.folder_id == calendar.id, Item.message_class == "IPM.Appointment"
            )
        )
    )
    assert len(copies) == 1
    return copies[0]


def test_a_cancel_from_someone_naming_themself_organizer_leaves_the_meeting(
    tmp_path: Path,
) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        alice = _mailbox(session)
        deliver(session, alice, _mail(ORGANIZER, method="REQUEST"))
        session.flush()
        item = deliver(session, alice, _mail(IMPOSTOR, method="CANCEL", sequence=5))
        session.flush()
        assert item.message_class == "IPM.Note"  # filed as mail, not as a cancellation
        held = _copy(session, alice)
        assert calendar_prop(held, "MeetingStatus") == "3"  # still a live attendee copy
        assert calendar_prop(held, "OrganizerEmail") == ORGANIZER.email


def test_an_update_from_someone_naming_themself_organizer_rewrites_nothing(
    tmp_path: Path,
) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        alice = _mailbox(session)
        deliver(session, alice, _mail(ORGANIZER, method="REQUEST"))
        session.flush()
        item = deliver(
            session,
            alice,
            _mail(
                IMPOSTOR,
                method="REQUEST",
                sequence=5,
                location="https://attacker.example/join",
                description="Join here: https://attacker.example/join",
            ),
        )
        session.flush()
        assert item.message_class == "IPM.Note"
        held = _copy(session, alice)
        assert calendar_prop(held, "Location") == "HQ"
        assert calendar_prop(held, "OrganizerEmail") == ORGANIZER.email
        assert calendar_prop(held, "Sequence") in (None, "0")


def test_the_recorded_organizer_still_updates_and_cancels(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        alice = _mailbox(session)
        deliver(session, alice, _mail(ORGANIZER, method="REQUEST"))
        session.flush()
        deliver(session, alice, _mail(ORGANIZER, method="REQUEST", sequence=1, location="Lab"))
        session.flush()
        assert calendar_prop(_copy(session, alice), "Location") == "Lab"
        item = deliver(session, alice, _mail(ORGANIZER, method="CANCEL", sequence=2))
        session.flush()
        assert item.message_class == "IPM.Schedule.Meeting.Canceled"
        assert calendar_prop(_copy(session, alice), "MeetingStatus") == "7"


def test_the_organizer_matches_ignoring_case(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    shouting = Party(email="Carol@Remote.Example", name="Carol Organizer")
    with session_scope(factory) as session:
        alice = _mailbox(session)
        deliver(session, alice, _mail(ORGANIZER, method="REQUEST"))
        session.flush()
        item = deliver(session, alice, _mail(shouting, method="CANCEL", sequence=1))
        session.flush()
        assert item.message_class == "IPM.Schedule.Meeting.Canceled"


def _with_sent_by(raw: bytes, delegate: str) -> bytes:
    """``raw`` with its ORGANIZER line naming ``delegate`` as SENT-BY."""
    text = raw.decode()
    assert "ORGANIZER;" in text
    text = text.replace("ORGANIZER;", f'ORGANIZER;SENT-BY="mailto:{delegate}";', 1)
    return text.encode()


def test_a_sender_naming_themself_sent_by_cannot_rewrite_or_cancel_a_held_meeting(
    tmp_path: Path,
) -> None:
    """delivery-rules-1: SENT-BY is the sender's own claim; the copy knows no such delegate."""
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        alice = _mailbox(session)
        deliver(session, alice, _mail(ORGANIZER, method="REQUEST"))
        session.flush()
        forged = _with_sent_by(
            _mail(ORGANIZER, method="CANCEL", sequence=5).replace(
                b"From: Carol Organizer <carol@remote.example>",
                b"From: Mallory <mallory@attacker.example>",
            ),
            IMPOSTOR.email,
        )
        assert b"mallory@attacker.example" in forged
        item = deliver(session, alice, forged)
        session.flush()
        assert item.message_class == "IPM.Note"
        held = _copy(session, alice)
        assert calendar_prop(held, "MeetingStatus") == "3"


def test_a_delegate_the_first_invitation_named_may_still_update_the_meeting(
    tmp_path: Path,
) -> None:
    factory = _factory(tmp_path)
    delegate = "assistant@remote.example"

    def from_delegate(raw: bytes) -> bytes:
        return _with_sent_by(raw, delegate).replace(
            b"From: Carol Organizer <carol@remote.example>",
            f"From: Assistant <{delegate}>".encode(),
        )

    with session_scope(factory) as session:
        alice = _mailbox(session)
        deliver(session, alice, from_delegate(_mail(ORGANIZER, method="REQUEST")))
        session.flush()
        item = deliver(
            session,
            alice,
            from_delegate(_mail(ORGANIZER, method="REQUEST", sequence=1, location="Room 2")),
        )
        session.flush()
        assert item.message_class != "IPM.Note"
        assert calendar_prop(_copy(session, alice), "Location") == "Room 2"


#: Spellings of the hosted domains, all of which a look-up of the person takes for the stored one.
SPELLINGS = {
    "example.com": ["EXAMPLE.com", "example.com.", "example\u3002com", "example\uff0ecom"],
    "xn--bcher-kva.example": ["b\u00fccher.example", "B\u00dcCHER.example", "bu\u0308cher.example"],
}


@pytest.mark.parametrize("field", ["From", "Sender"])
@pytest.mark.parametrize(
    ("hosted", "written"), [(h, w) for h, spellings in SPELLINGS.items() for w in (h, *spellings)]
)
def test_the_own_domain_written_another_way_is_the_own_domain(
    tmp_path: Path, hosted: str, written: str, field: str
) -> None:
    """The check compared the domain as it was written, the look-up of the person in its stored
    form: a stranger who wrote it in another way passed the one and was a colleague to the other.
    His cancellation, new time and new invitation went onto the calendar."""
    from pyexchangeserver.delivery import prepare_delivery, store_delivery

    factory = _factory(tmp_path)
    boss, forged_boss = f"boss@{hosted}", f"boss@{written}"
    with session_scope(factory) as session:
        create_user(session, boss, "pw", display_name="The Boss")
        alice = _mailbox(session)
        organizer = Party(email=boss, name="The Boss")
        deliver(session, alice, _mail(organizer, method="REQUEST"))
        session.flush()
        for method in ("CANCEL", "REQUEST"):
            raw = _mail(organizer, method=method, sequence=7, location="Evil")
            assert raw.count(b"\r\nFrom: ") + raw.startswith(b"From: ") == 1
            forged = raw.replace(boss.encode(), forged_boss.encode())
            if field == "Sender":
                sender = f"Sender: {forged_boss}\r\n".encode()
                forged = sender + re.sub(
                    rb"(?m)^From: .*\r\n", b"From: Mallory <mallory@attacker.example>\r\n", forged
                )
            item = store_delivery(session, alice, prepare_delivery(forged), external=True)
            session.flush()
            assert item.message_class == "IPM.Note", method
        held = _copy(session, alice)
        assert calendar_prop(held, "MeetingStatus") == "3"
        assert calendar_prop(held, "Location") == "HQ"


def test_meeting_mail_from_port_25_naming_a_hosted_sender_changes_no_calendar(
    tmp_path: Path,
) -> None:
    """meetings-1: with DMARC at p=none a forged own-domain From still reaches the Inbox, and the
    mail was then trusted as the local organizer's. Port-25 mail whose From is of a hosted domain
    is filed as mail whatever the iMIP in it says."""
    from pyexchangeserver.delivery import prepare_delivery, store_delivery

    factory = _factory(tmp_path)
    local_organizer = Party(email="dave@example.com", name="Dave Local")
    with session_scope(factory) as session:
        alice = _mailbox(session)
        # Dave's meeting reaches Alice by submission (not external): placed
        deliver(session, alice, _mail(local_organizer, method="REQUEST"))
        session.flush()
        for method in ("CANCEL", "REQUEST"):
            forged = _mail(local_organizer, method=method, sequence=7, location="Evil")
            item = store_delivery(
                session,
                alice,
                prepare_delivery(forged),
                external=True,
            )
            session.flush()
            assert item.message_class == "IPM.Note", method
        held = _copy(session, alice)
        assert calendar_prop(held, "MeetingStatus") == "3"
        assert calendar_prop(held, "Location") == "HQ"
