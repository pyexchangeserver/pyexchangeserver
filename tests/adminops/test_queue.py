"""The queue logic. Hostile first: a remote server's error is text, the relay's claim
is respected, a removed row leaves the blob's count right."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import queue
from pyexchangeserver.store import OutboundMessage, OutboundState, session_scope
from pyexchangeserver.store.models import AdminAudit

NOW = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)
BIG = b"Subject: Secret plans\r\n\r\n" + b"x" * 400_000


def add(
    factory: sessionmaker[Session],
    *,
    state: OutboundState = OutboundState.QUEUED,
    due: timedelta | None = timedelta(minutes=10),
    mime: bytes = b"Subject: Secret plans\r\n\r\nbody\r\n",
    error: str | None = None,
    to: tuple[str, ...] = ("bob@example.net", "carol@example.org"),
) -> int:
    with session_scope(factory) as session:
        row = OutboundMessage(
            envelope_from="alice@example.com",
            envelope_to=json.dumps(list(to)),
            state=state,
            attempts=2,
            next_attempt_at=None if due is None else NOW + due,
            last_error=error,
            mime_blob=mime,
        )
        session.add(row)
        session.flush()
        return row.id


def refs(factory: sessionmaker[Session]) -> list[int]:
    with session_scope(factory) as session:
        return [int(r) for (r,) in session.execute(text("SELECT refs FROM blob ORDER BY id"))]


def mime_of(factory: sessionmaker[Session], rid: int) -> bytes:
    with session_scope(factory) as session:
        row = session.get(OutboundMessage, rid)
        assert row is not None
        return bytes(row.mime_blob)


def row_of(factory: sessionmaker[Session], rid: int) -> OutboundMessage:
    with session_scope(factory) as session:
        row = session.get(OutboundMessage, rid)
        assert row is not None
        session.expunge(row)
        return row


def test_the_list_holds_the_envelope_and_the_error_never_the_message(
    factory: sessionmaker[Session],
) -> None:
    hostile = "550 <script>alert(1)</script>\r\nSubject: x" + "y" * 900
    add(factory, error=hostile)
    with session_scope(factory) as session:
        page = queue.list_queue(session, now=NOW)
    (row,) = page.rows
    assert "<script>" in row.last_error  # kept as text: the page escapes it
    assert "\r" not in row.last_error and "\n" not in row.last_error
    assert len(row.last_error) <= queue.MAX_ERROR
    assert row.recipients == ("bob@example.net", "carol@example.org")
    assert "Secret plans" not in repr(page)
    assert page.counts["queued"] == 1 and row.actionable


def test_states_filter_and_unknown_state_means_queued(factory: sessionmaker[Session]) -> None:
    add(factory)
    add(factory, state=OutboundState.FAILED, due=None)
    with session_scope(factory) as session:
        assert queue.list_queue(session, state="failed", now=NOW).total == 1
        assert queue.list_queue(session, state="nonsense", now=NOW).rows[0].state == "queued"
        assert queue.list_queue(session, now=NOW).counts["failed"] == 1


def test_a_due_row_is_the_relays_and_cannot_be_retried_or_removed(
    factory: sessionmaker[Session],
) -> None:
    never_tried = add(factory, due=None)
    overdue = add(factory, due=timedelta(minutes=-1))
    with session_scope(factory) as session:
        listed = {r.id: r for r in queue.list_queue(session, now=NOW).rows}
        assert not listed[never_tried].actionable and not listed[overdue].actionable
    for rid in (never_tried, overdue):
        for act in (queue.retry, queue.remove):
            with (
                pytest.raises(queue.QueueError, match="relay has this"),
                session_scope(factory) as session,
            ):
                act(session, rid, now=NOW)
        assert row_of(factory, rid).state == OutboundState.QUEUED
    assert audit_actions(factory) == []


def test_a_row_being_sent_when_the_admin_looked_is_refused_at_the_update(
    factory: sessionmaker[Session],
) -> None:
    """The page said "waiting"; by the time of the click the row is due. The conditional UPDATE
    is what decides, not the page."""
    rid = add(factory, due=timedelta(minutes=5))
    later = NOW + timedelta(minutes=6)
    with pytest.raises(queue.QueueError), session_scope(factory) as session:
        queue.remove(session, rid, now=later)
    row = row_of(factory, rid)
    assert row.state == OutboundState.QUEUED and mime_of(factory, rid) != b""


def test_settled_and_composing_rows_are_refused(factory: sessionmaker[Session]) -> None:
    for state in (OutboundState.SENT, OutboundState.FAILED, OutboundState.COMPOSING):
        rid = add(factory, state=state, due=None)
        with pytest.raises(queue.QueueError), session_scope(factory) as session:
            queue.remove(session, rid, now=NOW)
        assert row_of(factory, rid).state == state
    with (
        pytest.raises(queue.QueueError, match="not in the queue"),
        session_scope(factory) as session,
    ):
        queue.retry(session, 9999, now=NOW)


def test_retry_makes_a_waiting_row_due_and_writes_one_audit_row(
    factory: sessionmaker[Session],
) -> None:
    rid = add(factory)
    with session_scope(factory) as session:
        queue.retry(session, rid, now=NOW)
    row = row_of(factory, rid)
    assert row.state == OutboundState.QUEUED
    assert row.next_attempt_at is not None
    assert row.next_attempt_at.replace(tzinfo=UTC) == NOW
    assert audit_actions(factory) == ["queue-retry"]


def test_remove_fails_the_row_and_releases_a_large_message_leaving_the_count_right(
    factory: sessionmaker[Session],
) -> None:
    keep = add(factory, mime=BIG)  # the same bytes: one blob, two references
    gone = add(factory, mime=BIG)
    assert refs(factory) == [2]
    with session_scope(factory) as session:
        queue.remove(session, gone, now=NOW)
    row = row_of(factory, gone)
    assert row.state == OutboundState.FAILED and row.last_error == queue.REMOVED_TEXT
    assert row.next_attempt_at is None and mime_of(factory, gone) == b""
    status = json.loads(row.recipient_status or "{}")
    assert {v["state"] for v in status.values()} == {"failed"}
    assert refs(factory) == [1]  # the other reference stands
    assert mime_of(factory, keep) == BIG
    with session_scope(factory) as session:
        queue.remove(session, keep, now=NOW)
    assert refs(factory) == [0]
    assert audit_actions(factory) == ["queue-remove", "queue-remove"]


def test_remove_twice_is_refused_the_second_time(factory: sessionmaker[Session]) -> None:
    rid = add(factory, mime=BIG)
    with session_scope(factory) as session:
        queue.remove(session, rid, now=NOW)
    with pytest.raises(queue.QueueError, match="finished"), session_scope(factory) as session:
        queue.remove(session, rid, now=NOW)
    assert refs(factory) == [0]


def audit_actions(factory: sessionmaker[Session]) -> list[str]:
    with session_scope(factory) as session:
        return list(session.scalars(select(AdminAudit.action).order_by(AdminAudit.id)))
