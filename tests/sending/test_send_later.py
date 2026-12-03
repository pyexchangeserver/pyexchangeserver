"""Send later: the core (``scheduledsend``): holding, cancelling, the release and its re-checks.

The threat list is in ``docs/send-later.md``; each test names the threat it pins.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import pytest
from sqlalchemy import delete as sa_delete
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import scheduledsend as ss
from pyexchangeserver.config import Config
from pyexchangeserver.security import hash_password
from pyexchangeserver.slotsteps import run_blocking
from pyexchangeserver.store import (
    DelegateGrant,
    Item,
    Mailbox,
    MailDomain,
    OutboundMessage,
    OutboundState,
    Recipient,
    RecipientType,
    SpecialFolder,
    User,
    UserAddress,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import delete_item, folder_by_role, move_item

ALICE = "alice@example.com"
BOB = "bob@example.com"
REMOTE = "dana@remote.example"


def must[T](value: T | None) -> T:
    assert value is not None
    return value


NOW = datetime(2026, 11, 17, 12, 0, 0, tzinfo=UTC)
_PW = hash_password("pw")


@pytest.fixture(autouse=True)
def _cheap_passwords(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pyexchangeserver.store.provisioning.hash_password", lambda _p: _PW)


@pytest.fixture
def fac(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'later.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        for address in (ALICE, BOB):
            create_user(session, address, "pw", display_name=address.split("@")[0].title())
        session.add(MailDomain(name="example.com", is_primary=True))
    return factory


def _mailbox_id(session: Session, address: str) -> int:
    mailbox = session.scalar(
        select(Mailbox)
        .join(User, User.id == Mailbox.owner_user_id)
        .where(User.primary_address == address)
    )
    assert mailbox is not None
    return mailbox.id


def make_draft(
    factory: sessionmaker[Session],
    *,
    owner: str = ALICE,
    sender: str | None = None,
    to: tuple[str, ...] = (BOB, REMOTE),
    subject: str = "Later",
    body: str = "hello",
    role: SpecialFolder = SpecialFolder.DRAFTS,
) -> int:
    """A draft in ``owner``'s folder ``role``; returns its mid."""
    message = EmailMessage()
    message["From"] = sender or owner
    message["To"] = ", ".join(to)
    message["Subject"] = subject
    message["Message-ID"] = "<scheduled-test@example.com>"
    message.set_content(body)
    with session_scope(factory) as session:
        folder = folder_by_role(session, _mailbox_id(session, owner), role)
        assert folder is not None
        item = create_item(
            session,
            folder=folder,
            subject=subject,
            internet_message_id="<scheduled-test@example.com>",
            mime_blob=message.as_bytes(),
            recipients=[
                Recipient(
                    recipient_type=RecipientType.ORIG,
                    email_address=sender or owner,
                    display_name="",
                ),
                *(
                    Recipient(recipient_type=RecipientType.TO, email_address=a, display_name="")
                    for a in to
                ),
            ],
        )
        return item.mid


def hold(
    factory: sessionmaker[Session],
    mid: int,
    due: datetime,
    *,
    owner: str = ALICE,
    now: datetime = NOW,
    config: Config | None = None,
) -> int:
    with session_scope(factory) as session:
        mailbox = must(session.get(Mailbox, _mailbox_id(session, owner)))
        item = must(
            session.scalar(select(Item).where(Item.mailbox_id == mailbox.id, Item.mid == mid))
        )
        return ss.hold(session, mailbox, item, due=due, now=now, config=config).id


def release(
    factory: sessionmaker[Session], row_id: int, now: datetime, config: Config | None = None
) -> str:
    return run_blocking(ss.release_steps(factory, factory, row_id, config=config, now=now))


def row_state(factory: sessionmaker[Session], row_id: int) -> tuple[str, str | None]:
    with session_scope(factory) as session:
        row = session.get(OutboundMessage, row_id)
        assert row is not None
        return str(row.state), row.last_error


def count_in(factory: sessionmaker[Session], owner: str, role: SpecialFolder) -> int:
    with session_scope(factory) as session:
        folder = must(folder_by_role(session, _mailbox_id(session, owner), role))
        return len(session.scalars(select(Item.id).where(Item.folder_id == folder.id)).all())


def queued(factory: sessionmaker[Session]) -> list[OutboundMessage]:
    with session_scope(factory) as session:
        rows = session.scalars(
            select(OutboundMessage).where(OutboundMessage.state == OutboundState.QUEUED)
        ).all()
        session.expunge_all()
        return list(rows)


DUE = NOW + timedelta(hours=3)


# --------------------------------------------------------------------------- #
# The window (T8) and the time (T7)
# --------------------------------------------------------------------------- #


def test_window_refuses_the_past_beyond_the_grace_and_a_year_ahead() -> None:
    assert ss.check_due(NOW - timedelta(minutes=1), NOW) == NOW - timedelta(minutes=1)
    with pytest.raises(ss.ScheduleRefusedError) as past:
        ss.check_due(NOW - timedelta(minutes=3), NOW)
    assert past.value.code == "past"
    assert ss.check_due(NOW + timedelta(days=365), NOW)
    with pytest.raises(ss.ScheduleRefusedError) as far:
        ss.check_due(NOW + timedelta(days=365, seconds=1), NOW)
    assert far.value.code == "too_far"


def test_time_a_naive_time_is_never_taken_as_utc() -> None:
    with pytest.raises(ss.ScheduleRefusedError):
        ss.check_due(datetime(2026, 11, 18, 9, 0), NOW)  # noqa: DTZ001 - the point of the test


def test_time_is_stored_and_listed_in_utc(fac: sessionmaker[Session]) -> None:
    from zoneinfo import ZoneInfo

    local = datetime(2026, 11, 18, 9, 0, tzinfo=ZoneInfo("America/New_York"))  # 14:00 UTC
    row_id = hold(fac, make_draft(fac), local)
    with session_scope(fac) as session:
        row = must(session.get(OutboundMessage, row_id))
        assert must(row.next_attempt_at).astimezone(UTC) == datetime(
            2026, 11, 18, 14, 0, tzinfo=UTC
        )
        assert json.loads(must(row.compose_spec))["scheduled"]["due"] == "2026-11-18T14:00:00Z"


# --------------------------------------------------------------------------- #
# Holding and cancelling
# --------------------------------------------------------------------------- #


def test_hold_moves_the_draft_to_the_outbox_and_cancel_brings_it_back(
    fac: sessionmaker[Session],
) -> None:
    mid = make_draft(fac)
    row_id = hold(fac, mid, DUE)
    assert count_in(fac, ALICE, SpecialFolder.DRAFTS) == 0
    assert count_in(fac, ALICE, SpecialFolder.OUTBOX) == 1
    with session_scope(fac) as session:
        item = must(session.scalar(select(Item).where(Item.mid == mid)))
        assert ss.deferred_time_of(item) == DUE
        listed = ss.list_scheduled(session, _mailbox_id(session, ALICE))
        assert [(h.row_id, h.subject, h.due) for h in listed] == [(row_id, "Later", DUE)]
    with session_scope(fac) as session:
        ss.cancel(session, _mailbox_id(session, ALICE), row_id)
    assert count_in(fac, ALICE, SpecialFolder.DRAFTS) == 1
    assert count_in(fac, ALICE, SpecialFolder.OUTBOX) == 0
    with session_scope(fac) as session:
        assert session.get(OutboundMessage, row_id) is None
        item = must(session.scalar(select(Item).where(Item.mid == mid)))
        assert ss.deferred_time_of(item) is None


def test_hold_refuses_a_message_that_is_not_a_draft_note(fac: sessionmaker[Session]) -> None:
    mid = make_draft(fac, role=SpecialFolder.SENT)
    with pytest.raises(ss.ScheduleRefusedError) as refused:
        hold(fac, mid, DUE)
    assert refused.value.code == "not_sendable"


def test_cap_on_the_number_of_scheduled_messages(
    fac: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ss, "MAX_SCHEDULED", 2)
    hold(fac, make_draft(fac), DUE)
    hold(fac, make_draft(fac), DUE)
    with pytest.raises(ss.ScheduleRefusedError) as refused:
        hold(fac, make_draft(fac), DUE)
    assert refused.value.code == "too_many"
    # another user's messages are not counted against this one
    hold(fac, make_draft(fac, owner=BOB, to=(ALICE,)), DUE, owner=BOB)


def test_cap_on_the_bytes_of_scheduled_messages(
    fac: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ss, "MAX_SCHEDULED_BYTES", 3000)
    hold(fac, make_draft(fac, body="x" * 1500), DUE)
    with pytest.raises(ss.ScheduleRefusedError) as refused:
        hold(fac, make_draft(fac, body="y" * 2000), DUE)
    assert refused.value.code == "too_big"


def test_recipient_limit_at_schedule_time(fac: sessionmaker[Session]) -> None:
    config = Config(smtp_auth_recipients_per_message=1)
    with pytest.raises(ss.ScheduleRefusedError) as refused:
        hold(fac, make_draft(fac), DUE, config=config)
    assert refused.value.code == "too_many_recipients"


def test_other_user_cannot_cancel_or_see_a_scheduled_message(fac: sessionmaker[Session]) -> None:
    row_id = hold(fac, make_draft(fac), DUE)
    with session_scope(fac) as session:
        bob = _mailbox_id(session, BOB)
        assert ss.list_scheduled(session, bob) == []
        with pytest.raises(ss.NotScheduledError):
            ss.cancel(session, bob, row_id)
    assert row_state(fac, row_id)[0] == "scheduled"


def test_a_delegate_with_send_rights_cannot_see_or_cancel_it_either(
    fac: sessionmaker[Session],
) -> None:
    with session_scope(fac) as session:
        alice = must(session.scalar(select(User).where(User.primary_address == ALICE)))
        bob = must(session.scalar(select(User).where(User.primary_address == BOB)))
        session.add(
            DelegateGrant(
                grantor_mailbox_id=_mailbox_id(session, ALICE),
                grantee_user_id=bob.id,
                can_send_on_behalf=True,
            )
        )
        assert alice.id
    row_id = hold(fac, make_draft(fac), DUE)
    with session_scope(fac) as session:
        # the web asks by the session's own mailbox: bob's is not alice's
        assert ss.list_scheduled(session, _mailbox_id(session, BOB)) == []
        with pytest.raises(ss.NotScheduledError):
            ss.cancel(session, _mailbox_id(session, BOB), row_id)


# --------------------------------------------------------------------------- #
# The release
# --------------------------------------------------------------------------- #


def test_nothing_is_released_before_its_time(fac: sessionmaker[Session]) -> None:
    row_id = hold(fac, make_draft(fac), DUE)
    assert ss.due_ids(fac, 10, NOW) == []
    assert release(fac, row_id, NOW + timedelta(hours=1)) == "skipped"
    assert row_state(fac, row_id)[0] == "scheduled"


def test_release_sends_once_and_files_the_sent_copy(fac: sessionmaker[Session]) -> None:
    mid = make_draft(fac)
    row_id = hold(fac, mid, DUE)
    later = DUE + timedelta(seconds=30)
    assert ss.due_ids(fac, 10, later) == [row_id]
    assert release(fac, row_id, later) == "sent"
    assert row_state(fac, row_id) == ("sent", None)
    assert count_in(fac, ALICE, SpecialFolder.OUTBOX) == 0
    assert count_in(fac, ALICE, SpecialFolder.SENT) == 1
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 1
    remote = [r for r in queued(fac) if REMOTE in r.envelope_to]
    assert len(remote) == 1
    # a second release of the same row (a second relay pass, a restart) sends nothing more
    assert release(fac, row_id, later + timedelta(minutes=1)) == "skipped"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 1
    assert len(queued(fac)) == 1


def test_date_is_the_send_time(fac: sessionmaker[Session]) -> None:
    mid = make_draft(fac)
    with session_scope(fac) as session:
        item = must(session.scalar(select(Item).where(Item.mid == mid)))
        item.mime_blob = b"Date: Mon, 01 Jan 2024 00:00:00 +0000\r\n" + must(item.mime_blob)
    row_id = hold(fac, mid, DUE)
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "sent"
    with session_scope(fac) as session:
        inbox = must(folder_by_role(session, _mailbox_id(session, BOB), SpecialFolder.INBOX))
        received = must(session.scalar(select(Item).where(Item.folder_id == inbox.id)))
        assert b"Date: Tue, 17 Nov 2026 15:00:05 +0000" in must(received.mime_blob)


def test_disabled_account_never_sends(fac: sessionmaker[Session]) -> None:
    row_id = hold(fac, make_draft(fac), DUE)
    with session_scope(fac) as session:
        session.execute(update(User).where(User.primary_address == ALICE).values(is_active=False))
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "failed"
    state, error = row_state(fac, row_id)
    assert state == "failed" and "disabled" in (error or "")
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0
    assert queued(fac) == []
    # and enabling it again later does not revive the message
    with session_scope(fac) as session:
        session.execute(update(User).where(User.primary_address == ALICE).values(is_active=True))
    assert release(fac, row_id, DUE + timedelta(days=1)) == "skipped"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0


def test_deleted_account_never_sends(fac: sessionmaker[Session]) -> None:
    row_id = hold(fac, make_draft(fac), DUE)
    with session_scope(fac) as session:
        # what the admin delete does to the rows of a mailbox
        session.execute(sa_delete(OutboundMessage).where(OutboundMessage.id == row_id))
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "skipped"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0


def test_identity_removed_alias_is_refused_at_send_time(fac: sessionmaker[Session]) -> None:
    with session_scope(fac) as session:
        user = must(session.scalar(select(User).where(User.primary_address == ALICE)))
        session.add(UserAddress(user_id=user.id, address="a.alias@example.com"))
    mid = make_draft(fac, sender="a.alias@example.com")
    row_id = hold(fac, mid, DUE)
    with session_scope(fac) as session:
        session.execute(sa_delete(UserAddress))
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "failed"
    state, error = row_state(fac, row_id)
    assert state == "failed" and "no longer one this account may send from" in (error or "")
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0
    # the message is back in Drafts, so nothing the user wrote is lost
    assert count_in(fac, ALICE, SpecialFolder.DRAFTS) == 1
    assert count_in(fac, ALICE, SpecialFolder.OUTBOX) == 0


def test_identity_someone_elses_address_is_refused_not_rewritten(
    fac: sessionmaker[Session],
) -> None:
    mid = make_draft(fac, sender=BOB)  # alice has no right to send as bob
    row_id = hold(fac, mid, DUE)
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "failed"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0
    assert queued(fac) == []


def test_domain_no_longer_hosted_is_refused(fac: sessionmaker[Session]) -> None:
    row_id = hold(fac, make_draft(fac), DUE)
    with session_scope(fac) as session:
        session.execute(sa_delete(MailDomain))
        session.add(MailDomain(name="other.example", is_primary=True))
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "failed"
    assert "no longer hosted" in (row_state(fac, row_id)[1] or "")
    assert queued(fac) == []


def test_recipient_limit_is_checked_again_at_send_time(fac: sessionmaker[Session]) -> None:
    row_id = hold(fac, make_draft(fac), DUE)
    config = Config(smtp_auth_recipients_per_message=1)
    assert release(fac, row_id, DUE + timedelta(seconds=5), config) == "failed"
    assert queued(fac) == []


def test_hourly_limit_at_release(fac: sessionmaker[Session]) -> None:
    """Scheduling is no way round the hourly limit: it is counted when the message goes."""
    config = Config(smtp_auth_messages_per_hour=2)
    due = DUE
    ids = [hold(fac, make_draft(fac, to=(REMOTE,)), due) for _ in range(4)]
    results = [release(fac, i, due + timedelta(seconds=5), config) for i in ids]
    assert results == ["sent", "sent", "retry", "retry"]
    assert [row_state(fac, i)[0] for i in ids] == ["sent", "sent", "scheduled", "scheduled"]
    with session_scope(fac) as session:  # (the test's clock is not the database's: date the sends)
        session.execute(
            update(OutboundMessage)
            .where(OutboundMessage.compose_spec.is_(None))
            .values(created_at=due + timedelta(seconds=5))
        )
    # an hour later the budget has come back
    later = due + timedelta(hours=1, minutes=10)
    assert release(fac, ids[2], later, config) == "sent"
    # a message the limit holds back for a whole day is given up
    giving_up = due + timedelta(days=2)
    with session_scope(fac) as session:  # (the budget is used up again at that time)
        session.execute(
            update(OutboundMessage)
            .where(OutboundMessage.compose_spec.is_(None))
            .values(created_at=giving_up)
        )
        session.execute(
            update(OutboundMessage)
            .where(OutboundMessage.id == ids[3])
            .values(next_attempt_at=due + timedelta(minutes=5))
        )
    assert release(fac, ids[3], giving_up, config) == "failed"
    assert "whole day" in (row_state(fac, ids[3])[1] or "")


def test_cancel_after_the_release_is_too_late(fac: sessionmaker[Session]) -> None:
    row_id = hold(fac, make_draft(fac), DUE)
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "sent"
    with session_scope(fac) as session:
        with pytest.raises(ss.NotScheduledError) as late:
            ss.cancel(session, _mailbox_id(session, ALICE), row_id)
        assert late.value.sent


def test_release_after_the_cancel_sends_nothing(fac: sessionmaker[Session]) -> None:
    row_id = hold(fac, make_draft(fac), DUE)
    with session_scope(fac) as session:
        ss.cancel(session, _mailbox_id(session, ALICE), row_id)
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "skipped"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0


def test_cancel_vs_release_a_cancel_between_claim_and_commit_wins(
    fac: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The release has claimed the row and prepared the message; the user cancels; the release's
    commit finds no row and sends nothing (it is either sent or edited, never both)."""
    row_id = hold(fac, make_draft(fac), DUE)
    real = ss._prepare

    def prepared_then_cancelled(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        result = real(*args, **kwargs)
        with session_scope(fac) as session:
            ss.cancel(session, _mailbox_id(session, ALICE), row_id)
        return result

    monkeypatch.setattr(ss, "_prepare", prepared_then_cancelled)
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "skipped"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0
    assert count_in(fac, ALICE, SpecialFolder.SENT) == 0
    assert count_in(fac, ALICE, SpecialFolder.DRAFTS) == 1


def test_a_change_that_does_not_touch_the_message_is_sent_on_the_next_pass(
    fac: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    mid = make_draft(fac)
    row_id = hold(fac, mid, DUE)
    real = ss._prepare
    edited = []

    def prepared_then_touched(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        result = real(*args, **kwargs)
        if not edited:
            edited.append(True)
            with session_scope(fac) as session:
                item = must(session.scalar(select(Item).where(Item.mid == mid)))
                item.change_number += 100  # (a read flag, a sync: the content is the same)
        return result

    monkeypatch.setattr(ss, "_prepare", prepared_then_touched)
    first = DUE + timedelta(seconds=5)
    assert release(fac, row_id, first) == "retry"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0
    assert release(fac, row_id, first + timedelta(minutes=1)) == "sent"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 1


def test_crash_a_claim_that_died_is_taken_over_when_the_lease_ends(
    fac: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    row_id = hold(fac, make_draft(fac), DUE)
    later = DUE + timedelta(seconds=5)

    def dies(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        raise KeyboardInterrupt  # (the process goes away mid-release)

    with monkeypatch.context() as patch:
        patch.setattr(ss, "_prepare", dies)
        with pytest.raises(KeyboardInterrupt):
            release(fac, row_id, later)
    # the lease holds: a pass a minute later does not take it, so two workers never send together
    assert ss.due_ids(fac, 10, later + timedelta(minutes=1)) == []
    assert release(fac, row_id, later + timedelta(minutes=1)) == "skipped"
    # after the lease the row is released, once
    after = later + ss.LEASE + timedelta(seconds=1)
    assert release(fac, row_id, after) == "sent"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 1
    assert release(fac, row_id, after + timedelta(minutes=1)) == "skipped"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 1


def test_crash_a_row_that_keeps_crashing_is_failed(
    fac: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    row_id = hold(fac, make_draft(fac), DUE)
    moment = DUE + timedelta(seconds=5)
    with monkeypatch.context() as patch:
        patch.setattr(ss, "_prepare", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        for _ in range(ss.MAX_ATTEMPTS):
            with pytest.raises(KeyboardInterrupt):
                release(fac, row_id, moment)
            moment += ss.LEASE + timedelta(seconds=1)
    assert release(fac, row_id, moment) == "failed"
    assert "Gave up" in (row_state(fac, row_id)[1] or "")


def test_double_release_two_claims_one_send(fac: sessionmaker[Session]) -> None:
    row_id = hold(fac, make_draft(fac), DUE)
    moment = DUE + timedelta(seconds=5)
    first = ss._claim(fac, row_id, moment)
    assert first is not None
    assert ss._claim(fac, row_id, moment) is None  # (the second worker gets nothing)


def test_the_message_that_left_the_outbox_is_not_sent(fac: sessionmaker[Session]) -> None:
    """Somebody moved the held message out of the Outbox (a client): it is not sent."""
    mid = make_draft(fac)
    row_id = hold(fac, mid, DUE)
    with session_scope(fac) as session:
        item = must(session.scalar(select(Item).where(Item.mid == mid)))
        drafts = must(folder_by_role(session, item.mailbox_id, SpecialFolder.DRAFTS))
        item.folder = drafts
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "failed"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0


def test_identity_a_from_in_the_obsolete_syntax_is_read_as_the_recipients_read_it(
    fac: sessionmaker[Session],
) -> None:
    """``From : bob@...`` is Bob's From to the people who get it, and to the gate."""
    mid = make_draft(fac)
    with session_scope(fac) as session:
        item = must(session.scalar(select(Item).where(Item.mid == mid)))
        body = must(item.mime_blob).replace(b"From: alice@example.com", b"From : bob@example.com")
        assert b"From : bob@example.com" in body
        item.mime_blob = body
        for recipient in list(item.recipients):
            session.delete(recipient)
        item.recipients = [
            Recipient(recipient_type=RecipientType.ORIG, email_address=BOB, display_name=""),
            Recipient(recipient_type=RecipientType.TO, email_address=REMOTE, display_name=""),
        ]
    row_id = hold(fac, mid, DUE)
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "failed"
    assert queued(fac) == []
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0


def test_the_deleted_message_removes_its_row_quietly(fac: sessionmaker[Session]) -> None:
    mid = make_draft(fac)
    row_id = hold(fac, mid, DUE)
    with session_scope(fac) as session:
        item = must(session.scalar(select(Item).where(Item.mid == mid)))
        session.delete(item)
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "failed"
    with session_scope(fac) as session:
        assert session.get(OutboundMessage, row_id) is None
    assert queued(fac) == []


async def test_the_relays_pass_releases_a_due_message_and_relays_it_in_the_same_pass(
    fac: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``OutboundRelay.process_once`` is what runs a release: the due row is sent, the queued row it
    makes is relayed in that very pass, and a row that is not due is left alone."""
    from pyexchangeserver.smtp.outbound import Disposition, OutboundRelay, RecipientOutcome

    relayed: list[tuple[str, list[str], bytes]] = []

    async def record(
        envelope_from: str, recipients: list[str], mime: bytes
    ) -> dict[str, RecipientOutcome]:
        relayed.append((envelope_from, recipients, mime))
        return {r: RecipientOutcome(Disposition.ACCEPTED, 250) for r in recipients}

    real_now = datetime.now(UTC)
    due_row = hold(fac, make_draft(fac, to=(REMOTE,), subject="Due"), real_now, now=real_now)
    later_row = hold(
        fac,
        make_draft(fac, to=(REMOTE,), subject="Not yet"),
        real_now + timedelta(hours=2),
        now=real_now,
    )
    relay = OutboundRelay(fac, record, read_factory=fac)
    await relay.process_once()
    assert row_state(fac, due_row)[0] == "sent"
    assert row_state(fac, later_row)[0] == "scheduled"
    assert [r[1] for r in relayed] == [[REMOTE]]
    assert b"Subject: Due" in relayed[0][2] and b"Not yet" not in relayed[0][2]
    assert count_in(fac, ALICE, SpecialFolder.SENT) == 1
    # a second pass finds nothing more to do
    await relay.process_once()
    assert len(relayed) == 1


# --------------------------------------------------------------------------- #
# The security review of the held message (H1, M1, M2, L1, L2, L3, L5)
# --------------------------------------------------------------------------- #


def _edit_held(fac: sessionmaker[Session], mid: int, **changes: str) -> None:
    """A change to the held item by somebody who is not through the owner's own new hold."""
    with session_scope(fac) as session:
        item = must(session.scalar(select(Item).where(Item.mid == mid)))
        for name, value in changes.items():
            setattr(item, name, value)
        item.change_number += 1


def test_h1_a_message_changed_after_it_was_held_is_not_sent(fac: sessionmaker[Session]) -> None:
    mid = make_draft(fac)
    row_id = hold(fac, mid, DUE)
    _edit_held(fac, mid, subject="Wire the money")
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "failed"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0
    state, error = row_state(fac, row_id)
    assert state == "failed" and error is not None and "changed" in error
    assert count_in(fac, ALICE, SpecialFolder.DRAFTS) == 1
    assert count_in(fac, ALICE, SpecialFolder.OUTBOX) == 0


def test_h1_a_change_to_the_recipients_is_not_sent_either(fac: sessionmaker[Session]) -> None:
    mid = make_draft(fac, to=(BOB,))
    row_id = hold(fac, mid, DUE)
    with session_scope(fac) as session:
        item = must(session.scalar(select(Item).where(Item.mid == mid)))
        item.recipients.append(
            Recipient(recipient_type=RecipientType.TO, email_address=REMOTE, display_name="")
        )
        item.change_number += 1
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "failed"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0


def test_h1_the_owners_own_new_hold_takes_the_new_content(fac: sessionmaker[Session]) -> None:
    mid = make_draft(fac)
    row_id = hold(fac, mid, DUE)
    _edit_held(fac, mid, subject="Edited by the owner")
    assert hold(fac, mid, DUE) == row_id  # (the same row, held again, as the owner's change)
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "sent"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 1


def test_m1_dismissing_an_old_failure_leaves_the_message_scheduled_again(
    fac: sessionmaker[Session],
) -> None:
    mid = make_draft(fac, to=(BOB,))
    first = hold(fac, mid, DUE)
    assert (
        release(fac, first, DUE + timedelta(seconds=5), Config(smtp_auth_recipients_per_message=0))
        == "failed"
    )
    second = hold(fac, mid, DUE + timedelta(hours=1), now=DUE + timedelta(minutes=1))
    with session_scope(fac) as session:
        ss.cancel(session, _mailbox_id(session, ALICE), first)
    assert count_in(fac, ALICE, SpecialFolder.OUTBOX) == 1
    assert row_state(fac, second)[0] == "scheduled"
    assert release(fac, second, DUE + timedelta(hours=1, seconds=5)) == "sent"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 1


def _scheduled_count(fac: sessionmaker[Session]) -> int:
    with session_scope(fac) as session:
        return len(ss.list_scheduled(session, _mailbox_id(session, ALICE)))


def test_m2_a_held_message_that_is_deleted_is_no_longer_held(fac: sessionmaker[Session]) -> None:
    mid = make_draft(fac)
    row_id = hold(fac, mid, DUE)
    with session_scope(fac) as session:
        delete_item(session, must(session.scalar(select(Item).where(Item.mid == mid))))
    assert _scheduled_count(fac) == 0
    with session_scope(fac) as session:
        assert session.get(OutboundMessage, row_id) is None


def test_m2_a_held_message_moved_to_drafts_is_cancelled(fac: sessionmaker[Session]) -> None:
    mid = make_draft(fac)
    row_id = hold(fac, mid, DUE)
    with session_scope(fac) as session:
        item = must(session.scalar(select(Item).where(Item.mid == mid)))
        drafts = must(folder_by_role(session, _mailbox_id(session, ALICE), SpecialFolder.DRAFTS))
        move_item(session, item, drafts)
    assert _scheduled_count(fac) == 0
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "skipped"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0


def test_m2_a_stale_row_is_neither_counted_nor_listed(fac: sessionmaker[Session]) -> None:
    mid = make_draft(fac)
    hold(fac, mid, DUE)
    with session_scope(fac) as session:  # (a row whose message went away some other way)
        item = must(session.scalar(select(Item).where(Item.mid == mid)))
        session.delete(item)
    assert _scheduled_count(fac) == 0


def test_l1_a_reused_item_id_is_not_the_held_message(fac: sessionmaker[Session]) -> None:
    mid = make_draft(fac, to=(BOB,), subject="Scheduled one")
    row_id = hold(fac, mid, DUE)
    with session_scope(fac) as session:
        item = must(session.scalar(select(Item).where(Item.subject == "Scheduled one")))
        old_id = item.id
        # (what a deletion that left the row would leave: the row names an id that is free)
        session.execute(
            update(OutboundMessage).where(OutboundMessage.id == row_id).values(state="scheduled")
        )
        session.delete(item)
    with session_scope(fac) as session:
        outbox = must(folder_by_role(session, _mailbox_id(session, ALICE), SpecialFolder.OUTBOX))
        new = create_item(
            session,
            folder=outbox,
            subject="Never meant to be sent",
            mime_blob=b"From: alice@example.com\r\nTo: bob@example.com\r\nSubject: x\r\n\r\ns\r\n",
            recipients=[
                Recipient(recipient_type=RecipientType.TO, email_address=BOB, display_name="")
            ],
        )
        session.flush()
        session.execute(update(Item).where(Item.id == new.id).values(id=old_id))
    out = release(fac, row_id, DUE + timedelta(seconds=5))
    assert out != "sent"
    assert count_in(fac, BOB, SpecialFolder.INBOX) == 0
    assert count_in(fac, ALICE, SpecialFolder.OUTBOX) == 1  # (the other message is left alone)


def test_l2_a_time_that_does_not_fit_is_no_time() -> None:
    assert ss.parse_deferred("0001-01-01T00:00:00+14:00") is None
    far = datetime(9999, 12, 31, 23, 59, tzinfo=UTC)
    with pytest.raises(ss.ScheduleRefusedError):
        ss.check_due(far, NOW)


def test_l2_a_stored_bad_time_is_no_time(fac: sessionmaker[Session]) -> None:
    mid = make_draft(fac)
    hold(fac, mid, DUE)
    with session_scope(fac) as session:
        item = must(session.scalar(select(Item).where(Item.mid == mid)))
        for prop in item.properties:
            if prop.prop_key == ss.DEFERRED_KEY:
                prop.value_text = "0001-01-01T00:00:00+14:00"
        assert ss.deferred_time_of(item) is None


def test_l3_a_saved_folder_of_another_mailbox_is_refused(fac: sessionmaker[Session]) -> None:
    mid = make_draft(fac)
    with session_scope(fac) as session:
        alice = must(session.get(Mailbox, _mailbox_id(session, ALICE)))
        item = must(session.scalar(select(Item).where(Item.mid == mid)))
        bobs = must(folder_by_role(session, _mailbox_id(session, BOB), SpecialFolder.SENT))
        with pytest.raises(ss.ScheduleRefusedError):
            ss.hold(session, alice, item, due=DUE, now=NOW, copy_folder=bobs)


def test_l5_the_error_shown_to_admins_is_generic(
    fac: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    row_id = hold(fac, make_draft(fac), DUE)

    def broken(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("UPDATE outbound SET x = 'secret-parameter'")

    monkeypatch.setattr(ss, "_prepare", broken)
    assert release(fac, row_id, DUE + timedelta(seconds=5)) == "retry"
    _state, error = row_state(fac, row_id)
    assert error is not None and "secret" not in error and "UPDATE" not in error
