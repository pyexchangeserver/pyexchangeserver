"""Delivery-time delegate meeting-message fan-out (:mod:`pyexchangeserver.delivery`).

The [MS-OXODLGT]/[MS-OXWSDLGM] delegate rule at delivery time: an inbound meeting
message (``IPM.Schedule.Meeting.*``) delivered to a mailbox is copied to each
delegate flagged ``receive_copies_of_meeting_messages``, honoring the mailbox's
``deliver_meeting_requests`` policy (``DelegatesOnly`` tombstones the owner's own
inbox copy once a delegate copy is stored; ``NoForward`` forwards nothing). These
drive :func:`pyexchangeserver.delivery.deliver` directly with iMIP mail, the same
low-level style as ``test_meetings_room``. Loop safety: every delegate copy is a
secondary delivery (``hooks=False``) so it never re-fans, places a tentative
appointment on the delegate's calendar, or auto-accepts.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import (
    Item,
    ItemTombstone,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    set_delegate,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

_OWNER = "boss@example.com"
_D1 = "asst@example.com"
_D2 = "carol@example.com"
_ORG = "organizer@remote.example"


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'delegate.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, _OWNER, "pw", display_name="Boss Owner")
        create_user(session, _D1, "pw", display_name="Asst Delegate")
        create_user(session, _D2, "pw", display_name="Carol Delegate")
        create_user(session, "room1@example.com", "pw", display_name="Room", mailbox_type="Room")
    return factory


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _grant(session: Session, owner_addr: str, delegate_addr: str, *, receive: bool) -> None:
    owner = user_by_address(session, owner_addr)
    delegate = user_by_address(session, delegate_addr)
    assert owner is not None and owner.mailbox is not None and delegate is not None
    set_delegate(session, owner.mailbox, delegate, receive_copies_of_meeting_messages=receive)


def _set_scope(session: Session, owner_addr: str, scope: str) -> None:
    _mailbox(session, owner_addr).deliver_meeting_requests = scope
    session.flush()


def _invite(
    *,
    to: list[str],
    uid: str = "uid-1",
    subject: str = "Sprint review",
    sender: str = _ORG,
    method: str = "REQUEST",
    partstat: str = "NEEDS-ACTION",
) -> bytes:
    organizer = Party(email=sender, name="Organizer")
    attendees = [Party(email=addr, partstat=partstat) for addr in to]
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20260801T090000Z",
        dtstart="20260801T150000Z",
        dtend="20260801T160000Z",
        summary=subject,
        organizer=organizer,
        attendees=attendees,
        method=method,
    )
    return build_meeting_email(
        organizer=organizer,
        attendees=attendees,
        subject=subject,
        vcalendar=vcalendar,
        method=method,
    )


def _inbox_items(session: Session, address: str) -> list[Item]:
    mailbox = _mailbox(session, address)
    inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
    assert inbox is not None
    return list(session.scalars(select(Item).where(Item.folder_id == inbox.id)))


def _tombstones(session: Session, address: str) -> list[ItemTombstone]:
    mailbox = _mailbox(session, address)
    return list(
        session.scalars(select(ItemTombstone).where(ItemTombstone.mailbox_id == mailbox.id))
    )


def _calendar_items(session: Session, address: str) -> list[Item]:
    mailbox = _mailbox(session, address)
    calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
    assert calendar is not None
    return list(
        session.scalars(
            select(Item).where(
                Item.folder_id == calendar.id, Item.message_class == "IPM.Appointment"
            )
        )
    )


def _deliver(session: Session, owner_addr: str, raw: bytes) -> list[tuple[int, int]]:
    keys: list[tuple[int, int]] = []
    deliver(session, _mailbox(session, owner_addr), raw, wake=keys)
    session.flush()
    return keys


# --------------------------------------------------------------------------- #
# (a) receive_copies gate
# --------------------------------------------------------------------------- #


def test_receive_copies_fans_out_to_owner_and_delegate(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _grant(session, _OWNER, _D1, receive=True)
        _set_scope(session, _OWNER, "DelegatesAndMe")  # keep the owner copy
        keys = _deliver(session, _OWNER, _invite(to=[_OWNER]))

        assert len(_inbox_items(session, _OWNER)) == 1
        assert len(_inbox_items(session, _D1)) == 1
        d1 = _mailbox(session, _D1)
        d1_inbox = folder_by_role(session, d1.id, SpecialFolder.INBOX)
        assert d1_inbox is not None
        assert (d1.id, d1_inbox.fid) in keys


def test_receive_copies_false_owner_only(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _grant(session, _OWNER, _D1, receive=False)
        keys = _deliver(session, _OWNER, _invite(to=[_OWNER]))
        assert len(_inbox_items(session, _OWNER)) == 1
        assert _inbox_items(session, _D1) == []
        assert keys == []


# --------------------------------------------------------------------------- #
# (b) deliver_meeting_requests scope matrix
# --------------------------------------------------------------------------- #


def test_delegates_and_me_keeps_owner_copy(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _grant(session, _OWNER, _D1, receive=True)
        _set_scope(session, _OWNER, "DelegatesAndMe")
        _deliver(session, _OWNER, _invite(to=[_OWNER]))
        assert len(_inbox_items(session, _OWNER)) == 1
        assert len(_inbox_items(session, _D1)) == 1
        assert _tombstones(session, _OWNER) == []


def test_delegates_and_send_info_keeps_owner_copy(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _grant(session, _OWNER, _D1, receive=True)
        _set_scope(session, _OWNER, "DelegatesAndSendInformationToMe")
        _deliver(session, _OWNER, _invite(to=[_OWNER]))
        assert len(_inbox_items(session, _OWNER)) == 1
        assert len(_inbox_items(session, _D1)) == 1
        assert _tombstones(session, _OWNER) == []


def test_delegates_only_suppresses_owner_copy_calendar_survives(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _grant(session, _OWNER, _D1, receive=True)
        _set_scope(session, _OWNER, "DelegatesOnly")
        _deliver(session, _OWNER, _invite(to=[_OWNER]))

        # The owner's inbox copy is tombstoned; the delegate keeps its copy.
        assert _inbox_items(session, _OWNER) == []
        assert len(_tombstones(session, _OWNER)) == 1
        assert len(_inbox_items(session, _D1)) == 1
        # The tentative appointment placed earlier stays on the owner's calendar.
        assert len(_calendar_items(session, _OWNER)) == 1


def test_delegates_only_zero_delegates_keeps_owner_copy(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _set_scope(session, _OWNER, "DelegatesOnly")  # no delegates at all
        _deliver(session, _OWNER, _invite(to=[_OWNER]))
        assert len(_inbox_items(session, _OWNER)) == 1
        assert _tombstones(session, _OWNER) == []


def test_no_forward_fans_out_to_nobody(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _grant(session, _OWNER, _D1, receive=True)
        _set_scope(session, _OWNER, "NoForward")
        keys = _deliver(session, _OWNER, _invite(to=[_OWNER]))
        assert len(_inbox_items(session, _OWNER)) == 1
        assert _inbox_items(session, _D1) == []
        assert keys == []


# --------------------------------------------------------------------------- #
# (c) delegate == sender loop guard
# --------------------------------------------------------------------------- #


def test_delegate_equal_sender_skipped(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _grant(session, _OWNER, _D1, receive=True)
        _set_scope(session, _OWNER, "DelegatesOnly")
        # The delegate D1 is the organizer/sender: no copy back to them, and with
        # no other delegate the owner copy stays (zero copies actually delivered).
        keys = _deliver(session, _OWNER, _invite(to=[_OWNER], sender=_D1))
        assert _inbox_items(session, _D1) == []
        assert len(_inbox_items(session, _OWNER)) == 1
        assert _tombstones(session, _OWNER) == []
        assert keys == []


# --------------------------------------------------------------------------- #
# (d) delegate copy is informational — no calendar placement; mutual delegates
# --------------------------------------------------------------------------- #


def test_delegate_copy_places_no_tentative_appointment(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _grant(session, _OWNER, _D1, receive=True)
        _set_scope(session, _OWNER, "DelegatesAndMe")
        _deliver(session, _OWNER, _invite(to=[_OWNER]))
        # The owner (a normal attendee) got a tentative appointment; the delegate's
        # informational copy (hooks=False) placed nothing on their own calendar.
        assert len(_calendar_items(session, _OWNER)) == 1
        assert _calendar_items(session, _D1) == []


def test_mutual_delegates_terminate(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        # A <-> B are each other's receive-copies delegates.
        _grant(session, _OWNER, _D1, receive=True)
        _grant(session, _D1, _OWNER, receive=True)
        _set_scope(session, _OWNER, "DelegatesAndMe")
        _set_scope(session, _D1, "DelegatesAndMe")
        _deliver(session, _OWNER, _invite(to=[_OWNER]))
        # Exactly one copy each — the fan-out copy carries hooks=False so it never
        # re-fans from D1 back to the owner.
        assert len(_inbox_items(session, _OWNER)) == 1
        assert len(_inbox_items(session, _D1)) == 1


# --------------------------------------------------------------------------- #
# (e) non-meeting mail / resource mailboxes never fan out
# --------------------------------------------------------------------------- #


def test_plain_note_fans_out_to_nobody(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _grant(session, _OWNER, _D1, receive=True)
        _set_scope(session, _OWNER, "DelegatesOnly")
        from email.message import EmailMessage

        msg = EmailMessage()
        msg["From"] = _ORG
        msg["To"] = _OWNER
        msg["Subject"] = "Just a note"
        msg.set_content("hello")
        keys = _deliver(session, _OWNER, msg.as_bytes())
        assert len(_inbox_items(session, _OWNER)) == 1  # never suppressed
        assert _inbox_items(session, _D1) == []
        assert keys == []


def test_room_mailbox_fans_out_to_nobody(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        room = "room1@example.com"
        _grant(session, room, _D1, receive=True)
        _set_scope(session, room, "DelegatesOnly")
        _deliver(session, room, _invite(to=[room]))
        # A Room auto-processes; it never routes to delegates.
        assert _inbox_items(session, _D1) == []


# --------------------------------------------------------------------------- #
# (f) .Resp.* copied but never suppressed (the owner is the organizer)
# --------------------------------------------------------------------------- #


def test_response_copied_but_never_suppressed(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _grant(session, _OWNER, _D1, receive=True)
        _set_scope(session, _OWNER, "DelegatesOnly")
        # An attendee ACCEPTS a meeting the owner organized.
        reply = _invite(to=[_ORG], sender=_ORG, method="REPLY", partstat="ACCEPTED")
        _deliver(session, _OWNER, reply)
        item = _inbox_items(session, _OWNER)
        assert len(item) == 1
        assert item[0].message_class.startswith("IPM.Schedule.Meeting.Resp")
        # Copied to the delegate, but the owner's own copy is NEVER tombstoned.
        assert len(_inbox_items(session, _D1)) == 1
        assert _tombstones(session, _OWNER) == []


# --------------------------------------------------------------------------- #
# (g) double-copy guard: a delegate named on the invite is not re-copied
# --------------------------------------------------------------------------- #


def test_delegate_on_to_line_gets_only_the_direct_copy(tmp_path: Path) -> None:
    factory = _factory(tmp_path)
    with session_scope(factory) as session:
        _grant(session, _OWNER, _D1, receive=True)
        _set_scope(session, _OWNER, "DelegatesOnly")
        # The organizer invited the owner AND the delegate directly. Mirror the
        # real envelope fan-out: deliver the direct copy to the delegate, then to
        # the owner. The owner-side fan-out must NOT hand D1 a second item.
        invite = _invite(to=[_OWNER, _D1])
        _deliver(session, _D1, invite)  # D1's own direct delivery
        keys = _deliver(session, _OWNER, invite)

        assert len(_inbox_items(session, _D1)) == 1  # exactly one (the direct copy)
        assert keys == []  # the fan-out added nothing for D1
        # Zero copies "actually delivered" by the fan-out -> the owner copy stays.
        assert len(_inbox_items(session, _OWNER)) == 1
        assert _tombstones(session, _OWNER) == []
