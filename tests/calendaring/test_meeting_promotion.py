"""Which appointments may BECOME the owner's meeting when they gain attendees.

The iPhone's "Add Invitees" is an ordinary Change. The scenario (C13) shows it end to end; these pin
the policy edges: only a PLAIN appointment (no MeetingStatus, no organizer) that had nobody to
invite and now has somebody -- never an attendee's copy, a cancelled meeting, somebody else's
organized one, or an event whose only guest is the owner's own address.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.meetings import (
    calendar_prop,
    is_plain_appointment,
    meeting_snapshot,
    promote_to_meeting,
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

ALICE = "alice@example.com"
GUEST = "guest@remote.example"
_PT = 0x1F


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'promote.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    return factory


def _mailbox(session: Session) -> Mailbox:
    user = user_by_address(session, ALICE)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _appointment(session: Session, mailbox: Mailbox, **props: str) -> Item:
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    assert calendar is not None
    base = {"StartTime": "20260801T090000Z", "EndTime": "20260801T100000Z", **props}
    item = create_item(
        session,
        folder=calendar,
        message_class="IPM.Appointment",
        subject="Offsite",
        properties=[
            ItemProperty(prop_key=f"eas:Calendar:{k}", prop_type=_PT, value_text=v)
            for k, v in base.items()
        ],
    )
    session.flush()
    return item


def _invite(item: Item, *addresses: str) -> None:
    item.recipients.extend(
        Recipient(recipient_type=RecipientType.TO, email_address=a) for a in addresses
    )


def _promote(session: Session, mailbox: Mailbox, item: Item, *, invite: tuple[str, ...]) -> bool:
    """What CalendarClass.update does: snapshot, apply the Change (here: the guests), promote."""
    before = meeting_snapshot(item)
    _invite(item, *invite)
    session.flush()
    return promote_to_meeting(session, mailbox, item, before)


def _queued(session: Session) -> int:
    return len(session.scalars(select(OutboundMessage)).all())


def test_a_plain_appointment_that_gains_a_guest_becomes_the_owners_meeting(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        item = _appointment(session, mailbox)
        assert is_plain_appointment(item)

        assert _promote(session, mailbox, item, invite=(GUEST,))

        assert calendar_prop(item, "MeetingStatus") == "1"
        assert calendar_prop(item, "OrganizerEmail") == ALICE
        assert calendar_prop(item, "ResponseType") == "1"
        assert calendar_prop(item, "UID")  # minted
        assert _queued(session) == 1  # the REQUEST
        assert not is_plain_appointment(item)


def test_an_existing_uid_is_kept(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        item = _appointment(session, mailbox, UID="from-the-phone")
        assert _promote(session, mailbox, item, invite=(GUEST,))
        assert calendar_prop(item, "UID") == "from-the-phone"


def test_an_event_that_already_had_guests_is_not_mailed_by_an_unrelated_change(
    tmp_path: Path,
) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        item = _appointment(session, mailbox)
        _invite(item, GUEST)  # guests from before, but no meeting identity
        session.flush()
        before = meeting_snapshot(item)
        assert not promote_to_meeting(session, mailbox, item, before)
        assert calendar_prop(item, "MeetingStatus") is None and _queued(session) == 0


def test_only_the_owners_own_addresses_is_nobody_to_invite(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        item = _appointment(session, mailbox)
        assert not _promote(session, mailbox, item, invite=(ALICE.upper(),))
        assert is_plain_appointment(item) and _queued(session) == 0


def test_nothing_with_a_meeting_identity_is_plain(tmp_path: Path) -> None:
    with session_scope(_factory(tmp_path)) as session:
        mailbox = _mailbox(session)
        cases = {
            "an attendee's copy": {"MeetingStatus": "3", "OrganizerEmail": "carol@remote.example"},
            "a cancelled copy": {"MeetingStatus": "7"},
            "the owner's own meeting": {"MeetingStatus": "1", "OrganizerEmail": ALICE},
            "a cancelled own meeting": {"MeetingStatus": "5", "OrganizerEmail": ALICE},
            "somebody else's, no status": {"OrganizerEmail": "carol@remote.example"},
        }
        for name, props in cases.items():
            item = _appointment(session, mailbox, **props)
            assert not is_plain_appointment(item), name
            before = meeting_snapshot(item)
            _invite(item, GUEST)
            session.flush()
            assert not promote_to_meeting(session, mailbox, item, before), name
        assert _queued(session) == 0
