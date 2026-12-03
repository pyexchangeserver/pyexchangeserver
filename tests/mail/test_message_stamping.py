"""Every server-built message carries exactly one Date and one Message-ID.

``content.imip.build_meeting_email`` used to emit neither, and ``meetings.py``
queues (and locally delivers / files in Sent) its output without passing through
``smtp.submission._prepare_for_transmission`` — so invites, updates, cancellations
and REPLY/COUNTER responses left the box with no Message-ID (Gmail refuses those)
and no Date (RFC 5322 requires one). The headers are now stamped at BUILD time, so
the queued copy, the local deliveries and the Sent copy are the same bytes and
share one Message-ID.
"""

from __future__ import annotations

import json
from email import message_from_bytes
from email.message import Message
from email.policy import default as default_policy
from email.utils import parsedate_to_datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.meetings import (
    bump_sequence,
    cancel_meeting,
    enqueue_counter,
    enqueue_invite,
    enqueue_reply,
    make_meeting,
)
from pyexchangeserver.oof import maybe_oof_reply
from pyexchangeserver.smtp.dsn import build_dsn
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    OofSettings,
    OofState,
    OutboundMessage,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_item,
    create_user,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

_PT_UNICODE = 0x1F
ALICE = "alice@example.com"
BOB = "bob@example.com"
REMOTE = "carol@remote.example"


def _stamps(raw: bytes, *, domain: str = "example.com") -> str:
    """Assert exactly one parseable Date and one Message-ID; return the Message-ID."""
    message: Message = message_from_bytes(raw)
    dates = message.get_all("Date") or []
    ids = message.get_all("Message-ID") or []
    assert len(dates) == 1, dates
    assert len(ids) == 1, ids
    assert parsedate_to_datetime(dates[0]).tzinfo is not None  # a real, zoned RFC 5322 date
    message_id = ids[0].strip()
    assert message_id.startswith("<") and message_id.endswith(f"@{domain}>"), message_id
    return message_id


def _method(raw: bytes) -> str:
    """The iMIP METHOD on the message's text/calendar part."""
    for part in message_from_bytes(raw).walk():
        if part.get_content_type() == "text/calendar":
            return str(part.get_param("method"))
    raise AssertionError("no text/calendar part")


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _folder(session: Session, address: str, role: SpecialFolder) -> Folder:
    folder = folder_by_role(session, _mailbox(session, address).id, role)
    assert folder is not None
    return folder


def _items(session: Session, address: str, role: SpecialFolder) -> list[Item]:
    folder = _folder(session, address, role)
    return list(session.scalars(select(Item).where(Item.folder_id == folder.id).order_by(Item.id)))


def _queued(session: Session) -> list[OutboundMessage]:
    return list(session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)))


def _setup(session: Session) -> None:
    create_user(session, ALICE, "pw", display_name="Alice")
    create_user(session, BOB, "pw", display_name="Bob")


def _organizer_meeting(session: Session) -> tuple[Mailbox, Item]:
    """Alice's meeting with a LOCAL attendee (Bob) and a REMOTE one (Carol)."""
    mailbox = _mailbox(session, ALICE)
    item = create_item(
        session,
        folder=_folder(session, ALICE, SpecialFolder.CALENDAR),
        message_class="IPM.Appointment",
        subject="Sprint sync",
        properties=[
            ItemProperty(
                prop_key="eas:Calendar:StartTime",
                prop_type=_PT_UNICODE,
                value_text="20260720T160000Z",
            ),
            ItemProperty(
                prop_key="eas:Calendar:EndTime",
                prop_type=_PT_UNICODE,
                value_text="20260720T170000Z",
            ),
        ],
        recipients=[
            Recipient(recipient_type=RecipientType.TO, email_address=BOB, display_name="Bob"),
            Recipient(recipient_type=RecipientType.TO, email_address=REMOTE, display_name="Carol"),
        ],
    )
    return mailbox, item


def _assert_fanout_shares_one_id(session: Session, new_row: OutboundMessage) -> str:
    """The remote-queued copy, Bob's Inbox copy and Alice's Sent copy are one message."""
    queued_id = _stamps(new_row.mime_blob)
    assert json.loads(new_row.envelope_to) == [REMOTE]
    assert new_row.envelope_from == ALICE
    inbox_ids = {i.internet_message_id for i in _items(session, BOB, SpecialFolder.INBOX)}
    sent_ids = {i.internet_message_id for i in _items(session, ALICE, SpecialFolder.SENT)}
    assert queued_id in inbox_ids
    assert queued_id in sent_ids
    # And the stored local copies' own bytes carry exactly one of each too.
    for item in _items(session, BOB, SpecialFolder.INBOX) + _items(
        session, ALICE, SpecialFolder.SENT
    ):
        assert item.mime_blob is not None
        _stamps(item.mime_blob)
    return queued_id


# --- organizer side: REQUEST / update / CANCEL ------------------------------


def test_request_update_cancel_each_stamp_one_date_and_message_id(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        _setup(session)
        mailbox, item = _organizer_meeting(session)

        make_meeting(session, mailbox, item, save_copy=True)  # REQUEST
        session.flush()
        (request_row,) = _queued(session)
        request_id = _assert_fanout_shares_one_id(session, request_row)
        assert _method(request_row.mime_blob) == "REQUEST"

        bump_sequence(item)  # an organizer reschedule/update re-sends the REQUEST
        enqueue_invite(session, mailbox, item, save_copy=True)
        session.flush()
        update_row = _queued(session)[-1]
        assert update_row.id != request_row.id
        update_id = _assert_fanout_shares_one_id(session, update_row)
        assert update_id != request_id  # a fresh message, not a re-used id

        cancel_meeting(session, mailbox, item)  # CANCEL
        session.flush()
        cancel_row = _queued(session)[-1]
        assert cancel_row.id not in (request_row.id, update_row.id)
        assert _method(cancel_row.mime_blob) == "CANCEL"
        # cancel_meeting does not file a Sent copy; the queued and Bob's copies match.
        cancel_id = _stamps(cancel_row.mime_blob)
        assert cancel_id not in (request_id, update_id)
        inbox_ids = {i.internet_message_id for i in _items(session, BOB, SpecialFolder.INBOX)}
        assert cancel_id in inbox_ids


def test_message_id_domain_is_the_organizers(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        create_user(session, "owner@corp.example", "pw")
        mailbox = _mailbox(session, "owner@corp.example")
        item = create_item(
            session,
            folder=_folder(session, "owner@corp.example", SpecialFolder.CALENDAR),
            message_class="IPM.Appointment",
            subject="Offsite",
            recipients=[
                Recipient(recipient_type=RecipientType.TO, email_address=REMOTE, display_name="")
            ],
        )
        make_meeting(session, mailbox, item)
        session.flush()
        (row,) = _queued(session)
        _stamps(row.mime_blob, domain="corp.example")


# --- attendee side: REPLY / COUNTER -----------------------------------------


def _received_request(session: Session, organizer: str, to: str) -> Item:
    """A meeting REQUEST from ``organizer`` sitting in ``to``'s Inbox."""
    org = Party(email=organizer, name="Organizer")
    attendee = Party(email=to, name="")
    vcalendar = build_vcalendar(
        uid="uid-1",
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary="Design review",
        organizer=org,
        attendees=[attendee],
        method="REQUEST",
    )
    raw = build_meeting_email(
        organizer=org,
        attendees=[attendee],
        subject="Design review",
        vcalendar=vcalendar,
        method="REQUEST",
    )
    deliver(session, _mailbox(session, to), raw)
    session.flush()
    (request,) = [
        i
        for i in _items(session, to, SpecialFolder.INBOX)
        if i.message_class == "IPM.Schedule.Meeting.Request"
    ]
    return request


@pytest.mark.parametrize("kind", ["reply", "counter"])
def test_reply_and_counter_to_remote_organizer_are_stamped(
    factory: sessionmaker[Session], kind: str
) -> None:
    with session_scope(factory) as session:
        _setup(session)
        request = _received_request(session, REMOTE, BOB)
        bob = _mailbox(session, BOB)
        if kind == "reply":
            enqueue_reply(session, bob, request, "ACCEPTED")
            method = "REPLY"
        else:
            enqueue_counter(session, bob, request, "20260721T160000Z", "20260721T170000Z")
            method = "COUNTER"
        session.flush()
        (row,) = _queued(session)
        assert _method(row.mime_blob) == method
        assert json.loads(row.envelope_to) == [REMOTE]
        assert row.envelope_from == BOB
        _stamps(row.mime_blob)


@pytest.mark.parametrize("kind", ["reply", "counter"])
def test_reply_and_counter_to_local_organizer_are_stamped(
    factory: sessionmaker[Session], kind: str
) -> None:
    with session_scope(factory) as session:
        _setup(session)
        request = _received_request(session, ALICE, BOB)
        bob = _mailbox(session, BOB)
        before = len(_items(session, ALICE, SpecialFolder.INBOX))
        if kind == "reply":
            enqueue_reply(session, bob, request, "DECLINED")
        else:
            enqueue_counter(session, bob, request, "20260721T160000Z", "20260721T170000Z")
        session.flush()
        assert _queued(session) == []  # delivered straight into the organizer's Inbox
        inbox = _items(session, ALICE, SpecialFolder.INBOX)
        assert len(inbox) == before + 1
        raw = inbox[-1].mime_blob
        assert raw is not None
        message_id = _stamps(raw)
        assert inbox[-1].internet_message_id == message_id


# --- the builder itself ------------------------------------------------------


def test_build_meeting_email_without_a_domain_still_stamps() -> None:
    raw = build_meeting_email(
        organizer=Party(email="nodomain"),
        attendees=[Party(email=REMOTE)],
        subject="x",
        vcalendar="BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
    )
    _stamps(raw, domain="localhost")


def test_build_meeting_email_message_ids_are_unique() -> None:
    def build() -> bytes:
        return build_meeting_email(
            organizer=Party(email=ALICE),
            attendees=[Party(email=REMOTE)],
            subject="x",
            vcalendar="BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
        )

    assert _stamps(build()) != _stamps(build())


# --- audit regressions: paths that were already stamped ---------------------


def _enable_oof(session: Session) -> None:
    owner = user_by_address(session, ALICE)
    assert owner is not None
    session.add(
        OofSettings(
            user_id=owner.id,
            state=OofState.ENABLED,
            internal_reply="Away (internal).",
            external_reply="Away (external).",
            internal_enabled=True,
            internal_body_type="TEXT",
            external_body_type="TEXT",
            external_audience="all",
            activation_id=1,
        )
    )
    session.flush()


def _inbound(sender: str) -> bytes:
    headers = f"From: {sender}\r\nTo: {ALICE}\r\nSubject: hi\r\nMessage-ID: <orig-{sender}>"
    return f"{headers}\r\n\r\nhello\r\n".encode()


def test_oof_replies_are_stamped_external_and_internal(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        _setup(session)
        _enable_oof(session)
        alice = _mailbox(session, ALICE)

        raw = _inbound(REMOTE)
        maybe_oof_reply(session, alice, raw, parse_message(raw))
        session.flush()
        (row,) = _queued(session)
        assert json.loads(row.envelope_to) == [REMOTE]
        _stamps(row.mime_blob)

        raw = _inbound(BOB)
        maybe_oof_reply(session, alice, raw, parse_message(raw))
        session.flush()
        (reply,) = _items(session, BOB, SpecialFolder.INBOX)
        assert reply.mime_blob is not None
        assert _stamps(reply.mime_blob) == reply.internet_message_id


def test_dsn_is_stamped() -> None:
    original = b"From: alice@example.com\r\nTo: x@remote.example\r\nSubject: s\r\n\r\nbody\r\n"
    dsn = build_dsn(original, sender=ALICE, failed=[("x@remote.example", "550 no such user")])
    assert dsn is not None
    _stamps(dsn)


def test_stamped_meeting_mail_round_trips_through_the_parser() -> None:
    """Stored/relayed bytes still parse: Date feeds date_sent, Message-ID the item id."""
    raw = build_meeting_email(
        organizer=Party(email=ALICE, name="Alice"),
        attendees=[Party(email=REMOTE)],
        subject="x",
        vcalendar="BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
    )
    parsed = parse_message(raw)
    assert parsed.date_sent is not None
    assert parsed.internet_message_id == _stamps(raw)
    assert (
        message_from_bytes(raw, policy=default_policy)["Message-ID"] == parsed.internet_message_id
    )
