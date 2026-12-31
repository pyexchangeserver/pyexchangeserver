"""The protocol-independent OOF auto-reply engine (:mod:`pyexchangeserver.oof`).

These drive :func:`pyexchangeserver.oof.maybe_oof_reply` directly — the delivery
seam that invokes it, the two settings write paths, and the outbound relay
round-trips are exercised where those items land. Each predicate in the
cheapest-first chain gets a case: the schedule window, the self-send guard, the
six [RFC 3834] loop guards, the internal/external audience filter, reply-once
(and its reset on a re-enable), and the composed reply's headers/body type.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.message import EmailMessage

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.oof import build_oof_reply, maybe_oof_reply, note_reenabled
from pyexchangeserver.smtp.outbound import OutboundRelay
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    OofReplyLog,
    OofSettings,
    OofState,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    UserAddress,
    create_item,
    create_user,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from raw_fields import MICROSOFT_365_ID, OUTLOOK_ID, raw_fields

OWNER = "alice@example.com"
OWNER_ALIAS = "ali@example.com"
LOCAL_PEER = "bob@example.com"
EXTERNAL = "carol@remote.example"
EXTERNAL2 = "dave@remote.example"
_PT_UNICODE = 0x1F


def _setup(session: Session) -> None:
    create_user(session, OWNER, "pw", display_name="Alice Owner")
    create_user(session, LOCAL_PEER, "pw", display_name="Bob Peer")
    owner = user_by_address(session, OWNER)
    assert owner is not None
    session.add(UserAddress(user_id=owner.id, address=OWNER_ALIAS))
    session.flush()


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _enable(
    session: Session,
    *,
    state: OofState = OofState.ENABLED,
    audience: str = "all",
    internal_reply: str = "Away (internal).",
    external_reply: str = "Away (external).",
    internal_enabled: bool = True,
    internal_body_type: str = "TEXT",
    external_body_type: str = "TEXT",
    start: datetime | None = None,
    end: datetime | None = None,
    activation_id: int = 1,
) -> OofSettings:
    owner = user_by_address(session, OWNER)
    assert owner is not None
    settings = OofSettings(
        user_id=owner.id,
        state=state,
        start_utc=start,
        end_utc=end,
        internal_reply=internal_reply,
        external_reply=external_reply,
        internal_enabled=internal_enabled,
        internal_body_type=internal_body_type,
        external_body_type=external_body_type,
        external_audience=audience,
        activation_id=activation_id,
    )
    session.add(settings)
    session.flush()
    return settings


def _mail(
    *,
    sender: str = EXTERNAL,
    to: str = OWNER,
    subject: str = "A question",
    message_id: str | None = "<orig-1@remote.example>",
    headers: dict[str, str] | None = None,
    body: str = "Hello there",
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    if message_id is not None:
        msg["Message-ID"] = message_id
    for name, value in (headers or {}).items():
        msg[name] = value
    msg.set_content(body)
    return msg.as_bytes()


def _run(session: Session, raw: bytes) -> list[tuple[int, int]]:
    return maybe_oof_reply(session, _mailbox(session, OWNER), raw, parse_message(raw))


def _outbound(session: Session) -> list[OutboundMessage]:
    return list(session.scalars(select(OutboundMessage)))


# --------------------------------------------------------------------------- #
# External audience: queue one reply, reply-once, per-sender, reset on re-enable
# --------------------------------------------------------------------------- #


def test_external_sender_queues_one_reply(session: Session) -> None:
    _setup(session)
    _enable(session)
    assert _run(session, _mail()) == []  # external path returns no wake keys
    queued = _outbound(session)
    assert len(queued) == 1
    row = queued[0]
    assert row.state == OutboundState.QUEUED
    assert row.next_attempt_at is not None
    assert json.loads(row.envelope_to) == [EXTERNAL]
    assert row.envelope_from == OWNER
    assert row.mailbox_id == _mailbox(session, OWNER).id
    assert row.client_id is None and row.device_id is None
    reply = message_from_bytes(row.mime_blob)
    assert reply["Subject"] == "Automatic reply: A question"


def test_reply_once_same_sender_no_second_row(session: Session) -> None:
    _setup(session)
    _enable(session)
    _run(session, _mail())
    _run(session, _mail(message_id="<orig-2@remote.example>"))
    assert len(_outbound(session)) == 1


def test_different_sender_gets_own_reply(session: Session) -> None:
    _setup(session)
    _enable(session)
    _run(session, _mail(sender=EXTERNAL))
    _run(session, _mail(sender=EXTERNAL2, message_id="<orig-3@remote.example>"))
    assert len(_outbound(session)) == 2


def test_reenable_resets_reply_once(session: Session) -> None:
    _setup(session)
    settings = _enable(session)
    _run(session, _mail())
    _run(session, _mail(message_id="<orig-2@remote.example>"))
    assert len(_outbound(session)) == 1
    # Toggle off then on: note_reenabled bumps activation_id and purges the ledger.
    settings.state = OofState.ENABLED
    note_reenabled(session, settings, OofState.DISABLED)
    session.flush()
    assert settings.activation_id == 2
    _run(session, _mail(message_id="<orig-3@remote.example>"))
    assert len(_outbound(session)) == 2


# --------------------------------------------------------------------------- #
# Settings state / schedule window
# --------------------------------------------------------------------------- #


def test_disabled_never_replies(session: Session) -> None:
    _setup(session)
    _enable(session, state=OofState.DISABLED)
    assert _run(session, _mail()) == []
    assert _outbound(session) == []


def test_absent_settings_never_replies(session: Session) -> None:
    _setup(session)  # no OofSettings row at all
    assert _run(session, _mail()) == []
    assert _outbound(session) == []


def test_scheduled_inside_window_replies(session: Session) -> None:
    _setup(session)
    now = datetime.now(UTC)
    _enable(
        session,
        state=OofState.SCHEDULED,
        start=now - timedelta(hours=1),
        end=now + timedelta(hours=1),
    )
    _run(session, _mail())
    assert len(_outbound(session)) == 1


def test_scheduled_outside_window_no_reply(session: Session) -> None:
    _setup(session)
    now = datetime.now(UTC)
    _enable(
        session,
        state=OofState.SCHEDULED,
        start=now + timedelta(hours=1),
        end=now + timedelta(hours=2),
    )
    assert _run(session, _mail()) == []
    assert _outbound(session) == []


def test_scheduled_missing_bound_no_reply(session: Session) -> None:
    _setup(session)
    now = datetime.now(UTC)
    _enable(session, state=OofState.SCHEDULED, start=now - timedelta(hours=1), end=None)
    assert _run(session, _mail()) == []
    assert _outbound(session) == []


# --------------------------------------------------------------------------- #
# Loop guards: self-send + the six RFC 3834 predicates
# --------------------------------------------------------------------------- #


def test_self_send_primary_no_reply(session: Session) -> None:
    _setup(session)
    _enable(session)
    assert _run(session, _mail(sender=OWNER)) == []
    assert _outbound(session) == []


def test_self_send_via_alias_no_reply(session: Session) -> None:
    _setup(session)
    _enable(session)
    # From the owner's alias — canonicalizes to the owner, so never a reply.
    assert _run(session, _mail(sender=OWNER_ALIAS)) == []
    assert _outbound(session) == []


def test_guard_auto_submitted(session: Session) -> None:
    _setup(session)
    _enable(session)
    assert _run(session, _mail(headers={"Auto-Submitted": "auto-generated"})) == []
    assert _outbound(session) == []


def test_guard_auto_submitted_no_passes(session: Session) -> None:
    # "Auto-Submitted: no" must NOT suppress — it is ordinary mail.
    _setup(session)
    _enable(session)
    _run(session, _mail(headers={"Auto-Submitted": "no"}))
    assert len(_outbound(session)) == 1


def test_guard_multipart_report(session: Session) -> None:
    _setup(session)
    _enable(session)
    raw = (
        b"From: carol@remote.example\r\n"
        b"To: alice@example.com\r\n"
        b"Subject: Delivery Status\r\n"
        b'Content-Type: multipart/report; report-type=delivery-status; boundary="b"\r\n'
        b"\r\n"
        b"--b\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"failed\r\n"
        b"--b--\r\n"
    )
    assert _run(session, raw) == []
    assert _outbound(session) == []


def test_guard_precedence_bulk(session: Session) -> None:
    _setup(session)
    _enable(session)
    assert _run(session, _mail(headers={"Precedence": "bulk"})) == []
    assert _outbound(session) == []


def test_guard_return_path_null(session: Session) -> None:
    _setup(session)
    _enable(session)
    assert _run(session, _mail(headers={"Return-Path": "<>"})) == []
    assert _outbound(session) == []


def test_guard_return_path_real_passes(session: Session) -> None:
    # A real (non-empty) Return-Path is ordinary mail — the guard must not trip.
    _setup(session)
    _enable(session)
    _run(session, _mail(headers={"Return-Path": "<carol@remote.example>"}))
    assert len(_outbound(session)) == 1


def test_guard_auto_response_suppress_oof(session: Session) -> None:
    _setup(session)
    _enable(session)
    assert _run(session, _mail(headers={"X-Auto-Response-Suppress": "DR, OOF, AutoReply"})) == []
    assert _outbound(session) == []


def test_guard_list_id(session: Session) -> None:
    _setup(session)
    _enable(session)
    assert _run(session, _mail(headers={"List-Id": "<dev.list.example.com>"})) == []
    assert _outbound(session) == []


# --------------------------------------------------------------------------- #
# Audience filter: internal / external none / known / all / blank
# --------------------------------------------------------------------------- #


def test_internal_sender_delivered_locally_with_wake_key(session: Session) -> None:
    _setup(session)
    _enable(session)
    keys = _run(session, _mail(sender=LOCAL_PEER))
    peer_mailbox = _mailbox(session, LOCAL_PEER)
    inbox = folder_by_role(session, peer_mailbox.id, SpecialFolder.INBOX)
    assert inbox is not None
    assert keys == [(peer_mailbox.id, inbox.fid)]
    # Delivered into the peer's Inbox, not queued for relay.
    assert _outbound(session) == []
    stored = session.scalars(
        select(Item).where(Item.folder_id == inbox.id, Item.message_class == "IPM.Note")
    ).all()
    assert [i.subject for i in stored] == ["Automatic reply: A question"]


def test_internal_disabled_no_reply(session: Session) -> None:
    _setup(session)
    _enable(session, internal_enabled=False)
    assert _run(session, _mail(sender=LOCAL_PEER)) == []
    assert _outbound(session) == []


def test_internal_blank_reply_no_reply(session: Session) -> None:
    _setup(session)
    _enable(session, internal_reply="   ")
    assert _run(session, _mail(sender=LOCAL_PEER)) == []
    assert _outbound(session) == []


def test_external_none_skips_external_internal_still_replies(session: Session) -> None:
    _setup(session)
    _enable(session, audience="none")
    assert _run(session, _mail(sender=EXTERNAL)) == []
    assert _outbound(session) == []
    keys = _run(session, _mail(sender=LOCAL_PEER))
    assert keys != []  # internal audience unaffected by external "none"


def test_external_blank_reply_no_reply(session: Session) -> None:
    _setup(session)
    _enable(session, external_reply="")
    assert _run(session, _mail(sender=EXTERNAL)) == []
    assert _outbound(session) == []


def test_external_known_without_contact_no_reply(session: Session) -> None:
    _setup(session)
    _enable(session, audience="known")
    assert _run(session, _mail(sender=EXTERNAL)) == []
    assert _outbound(session) == []


def test_external_known_with_contact_replies(session: Session) -> None:
    _setup(session)
    _enable(session, audience="known")
    owner_mailbox = _mailbox(session, OWNER)
    contacts = folder_by_role(session, owner_mailbox.id, SpecialFolder.CONTACTS)
    assert contacts is not None
    create_item(
        session,
        folder=contacts,
        message_class="IPM.Contact",
        subject="Carol",
        properties=[
            ItemProperty(
                prop_key="eas:Contacts:Email1Address",
                prop_type=_PT_UNICODE,
                value_text="Carol Remote <carol@remote.example>",
            )
        ],
    )
    session.flush()
    _run(session, _mail(sender=EXTERNAL))
    assert len(_outbound(session)) == 1


# --------------------------------------------------------------------------- #
# Composed reply: headers + body type
# --------------------------------------------------------------------------- #


def test_reply_headers_text_body(session: Session) -> None:
    _setup(session)
    _enable(session)
    _run(session, _mail(message_id="<thread-42@remote.example>", subject="Budget"))
    reply = message_from_bytes(_outbound(session)[0].mime_blob)
    assert reply["From"] == OWNER
    assert reply["To"] == EXTERNAL
    assert reply["Subject"] == "Automatic reply: Budget"
    assert reply["Auto-Submitted"] == "auto-replied"
    assert reply["X-Auto-Response-Suppress"] == "All"
    assert reply["In-Reply-To"] == "<thread-42@remote.example>"
    assert reply["References"] == "<thread-42@remote.example>"
    assert reply.get("Return-Path") is None  # never a null reverse-path here
    assert reply.get_content_type() == "text/plain"


@pytest.mark.parametrize(
    ("field", "ident"),
    [
        pytest.param(MICROSOFT_365_ID, MICROSOFT_365_ID, id="Microsoft 365"),
        pytest.param(OUTLOOK_ID, OUTLOOK_ID, id="desktop Outlook, two at signs"),
        pytest.param("<a@remote.example> (added)", "<a@remote.example>", id="a comment behind"),
        pytest.param("<17 shop@remote.example>", "<17 shop@remote.example>", id="a blank inside"),
    ],
)
def test_the_reply_names_the_very_id_of_the_message(
    session: Session, field: str, ident: str
) -> None:
    """Compared as it stands in the bytes, where a long id was encoded words that no other mail
    program takes for one."""
    _setup(session)
    _enable(session)
    raw = _mail(message_id="<stand-in@remote.example>")
    _run(session, raw.replace(b"<stand-in@remote.example>", field.encode()))
    reply = _outbound(session)[0].mime_blob
    assert raw_fields(reply, "In-Reply-To") == [ident]
    assert raw_fields(reply, "References") == [ident]


def test_reply_html_body_type(session: Session) -> None:
    _setup(session)
    _enable(session, external_body_type="HTML", external_reply="<p>I am away</p>")
    _run(session, _mail())
    reply = message_from_bytes(_outbound(session)[0].mime_blob)
    assert reply.get_content_type() == "text/html"


def test_build_oof_reply_without_message_id_omits_thread_headers(session: Session) -> None:
    raw = build_oof_reply(
        owner_address=OWNER,
        to_address=EXTERNAL,
        subject="Hi",
        original_message_id=None,
        reply_text="away",
        body_type="TEXT",
    )
    reply = message_from_bytes(raw)
    assert reply.get("In-Reply-To") is None
    assert reply.get("References") is None
    assert reply["Auto-Submitted"] == "auto-replied"


# --------------------------------------------------------------------------- #
# hooks=False loop safety: the whole point of the delivery seam's flag. Driven
# through the real deliver() so the engine's own secondary deliveries are what's
# under test, never the helper in isolation.
# --------------------------------------------------------------------------- #


def _enable_user(session: Session, address: str) -> None:
    """Turn OOF fully on (internal + external "all") for a provisioned user."""
    user = user_by_address(session, address)
    assert user is not None
    session.add(
        OofSettings(
            user_id=user.id,
            state=OofState.ENABLED,
            internal_reply=f"{address} is away (internal).",
            external_reply=f"{address} is away (external).",
            internal_enabled=True,
            internal_body_type="TEXT",
            external_body_type="TEXT",
            external_audience="all",
            activation_id=1,
        )
    )
    session.flush()


def _inbox_subjects(session: Session, address: str) -> list[str]:
    mailbox = _mailbox(session, address)
    inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
    assert inbox is not None
    return [
        item.subject for item in session.scalars(select(Item).where(Item.folder_id == inbox.id))
    ]


def test_mutual_oof_hooks_false_no_counter_reply(session: Session) -> None:
    """A and B both OOF; one real mail each way -> exactly one auto-reply per
    direction and NO ping-pong. The invariant under test is ``hooks=False`` on the
    engine's secondary deliveries: B's auto-reply landing in A's Inbox must never
    re-enter the delivery hook, so it draws no counter-reply, no OofReplyLog row
    for A, and no OutboundMessage ([RFC 3834] §2 loop suppression). Asserted BEFORE
    the second direction creates a symmetric reply-once row — so a regression that
    delivered internal replies with ``hooks=True`` (leaning on the Auto-Submitted
    guard) would be caught here, not masked by reply-once."""
    _setup(session)
    _enable_user(session, OWNER)
    _enable_user(session, LOCAL_PEER)
    alice = user_by_address(session, OWNER)
    bob = user_by_address(session, LOCAL_PEER)
    assert alice is not None and bob is not None
    alice_mb = _mailbox(session, OWNER)
    bob_mb = _mailbox(session, LOCAL_PEER)
    alice_inbox = folder_by_role(session, alice_mb.id, SpecialFolder.INBOX)
    assert alice_inbox is not None

    # A mails B — delivered into B's mailbox with the hook live.
    wake1: list[tuple[int, int]] = []
    deliver(
        session,
        bob_mb,
        _mail(sender=OWNER, to=LOCAL_PEER, message_id="<a-to-b@example.com>"),
        wake=wake1,
    )
    # B's OOF replied once, into A's Inbox — and that reply did NOT counter-reply.
    assert wake1 == [(alice_mb.id, alice_inbox.fid)]
    assert {(row.user_id, row.sender) for row in session.scalars(select(OofReplyLog))} == {
        (bob.id, OWNER)
    }
    assert _outbound(session) == []  # internal — nothing queued for the relay
    # B's Inbox holds only A's primary mail: no A->B auto-reply == no counter-reply.
    assert _inbox_subjects(session, LOCAL_PEER) == ["A question"]

    # B mails A — now A's OOF replies once into B's Inbox (the second direction).
    wake2: list[tuple[int, int]] = []
    deliver(
        session,
        alice_mb,
        _mail(sender=LOCAL_PEER, to=OWNER, message_id="<b-to-a@example.com>"),
        wake=wake2,
    )
    bob_inbox = folder_by_role(session, bob_mb.id, SpecialFolder.INBOX)
    assert bob_inbox is not None
    assert wake2 == [(bob_mb.id, bob_inbox.fid)]
    # Exactly one auto-reply per direction: two ledger rows, still nothing queued.
    assert {(row.user_id, row.sender) for row in session.scalars(select(OofReplyLog))} == {
        (bob.id, OWNER),
        (alice.id, LOCAL_PEER),
    }
    assert _outbound(session) == []
    # Each Inbox: exactly one "Automatic reply:" item, no runaway fan-out.
    assert sorted(_inbox_subjects(session, OWNER)) == ["A question", "Automatic reply: A question"]
    assert sorted(_inbox_subjects(session, LOCAL_PEER)) == [
        "A question",
        "Automatic reply: A question",
    ]


def test_deliver_hooks_without_wake_arg_discards_keys(session: Session) -> None:
    """`deliver()` fired with hooks on and NO `wake` argument (the meetings.py call
    shape) neither raises nor drops the reply: the wake keys are silently discarded
    (next-poll lag) while the internal auto-reply still lands. The wake=None branch."""
    _setup(session)
    _enable(session)  # OWNER OOF on
    alice_mb = _mailbox(session, OWNER)
    # No wake= kwarg at all — the keys maybe_oof_reply returns are discarded.
    deliver(session, alice_mb, _mail(sender=LOCAL_PEER, to=OWNER))
    # The hook still ran: the internal reply landed in the local sender's Inbox.
    assert _inbox_subjects(session, LOCAL_PEER) == ["Automatic reply: A question"]


# --------------------------------------------------------------------------- #
# End-to-end through the outbound relay: the two RFC 3834 non-answers a bounce
# leans on. Both drive the real OutboundRelay._generate_dsn / build_dsn path.
# --------------------------------------------------------------------------- #


async def _failing_sender(sender: str, recipients: list[str], mime: bytes) -> None:
    raise RuntimeError("smarthost down")


async def test_dsn_into_oof_inbox_draws_no_reply(
    factory: sessionmaker[Session],
) -> None:
    """A generated DSN delivered into an OOF user's Inbox draws no OOF reply: the
    bounce carries ``Auto-Submitted``, so the delivery hook's guard (1) stays
    silent — end-to-end via the relay's ``_generate_dsn`` ([RFC 3834] §2). Without
    the guard the server would auto-reply to MAILER-DAEMON."""
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw")
        _enable_user(session, OWNER)
        owner_mb = _mailbox(session, OWNER)
        # A plain (non-auto) outbound from the OOF user that the relay will fail;
        # its bounce is a real DSN (build_dsn does not suppress it).
        session.add(
            OutboundMessage(
                mailbox_id=owner_mb.id,
                envelope_from=OWNER,
                envelope_to=json.dumps([EXTERNAL]),
                mime_blob=_mail(sender=OWNER, to=EXTERNAL, subject="Doomed"),
                state=OutboundState.QUEUED,
                next_attempt_at=datetime.now(UTC),
            )
        )

    relay = OutboundRelay(factory, _failing_sender, max_attempts=1)
    assert await relay.process_once() == 0  # fails -> FAILED -> DSN into OWNER Inbox

    with session_scope(factory) as session:
        # The DSN landed, but the OOF engine did NOT reply to MAILER-DAEMON:
        # no reply-once row and no second (reply) OutboundMessage.
        assert session.scalars(select(OofReplyLog)).all() == []
        outbound = list(session.scalars(select(OutboundMessage)))
        assert len(outbound) == 1  # only the original, now FAILED — no OOF reply queued
        assert outbound[0].state == OutboundState.FAILED
        content_types = [
            message_from_bytes(mime).get_content_type()
            for mime in _inbox_subjects_mime(session, OWNER)
        ]
        assert content_types == ["multipart/report"]  # just the bounce, nothing else


async def test_failed_external_oof_reply_draws_no_ndr(
    factory: sessionmaker[Session],
) -> None:
    """The converse the RFC 3834 §3.3 envelope deviation leans on: a permanently
    failed EXTERNAL OOF reply draws NO NDR. The reply carries
    ``Auto-Submitted: auto-replied``, so ``build_dsn`` returns None and the relay's
    failure path delivers no bounce into the owner's Inbox — loop safety despite the
    non-null envelope sender."""
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw")
        _enable_user(session, OWNER)
        owner_mb = _mailbox(session, OWNER)
        # An external mail arrives -> the hook queues exactly one OOF reply.
        deliver(session, owner_mb, _mail(sender=EXTERNAL, to=OWNER))
        assert len(list(session.scalars(select(OutboundMessage)))) == 1

    relay = OutboundRelay(factory, _failing_sender, max_attempts=1)
    assert await relay.process_once() == 0  # the OOF reply FAILs

    with session_scope(factory) as session:
        reply = session.scalar(select(OutboundMessage))
        assert reply is not None and reply.state == OutboundState.FAILED
        # No NDR was generated: the owner's Inbox still holds only the original mail.
        subjects = [
            message_from_bytes(mime)["Subject"] for mime in _inbox_subjects_mime(session, OWNER)
        ]
        assert subjects == ["A question"]  # no "Undelivered Mail Returned to Sender"


def _inbox_subjects_mime(session: Session, address: str) -> list[bytes]:
    mailbox = _mailbox(session, address)
    inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
    assert inbox is not None
    return [
        item.mime_blob or b""
        for item in session.scalars(select(Item).where(Item.folder_id == inbox.id))
    ]
