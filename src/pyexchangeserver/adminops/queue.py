"""The outbound queue, for the admin panel: list, retry, remove. Never content.

What may be read is the envelope (sender, recipients), the state, the attempts, the next attempt and
the error: never the message (``mime_*``), so never a Subject or a body.

**The relay's own claim.** :class:`~pyexchangeserver.smtp.outbound.OutboundRelay` marks nothing on a
row it is sending: a send being relayed is ``queued`` like one waiting for its time, and the relay
only ever picks rows that are *due* (``next_attempt_at`` empty or past); its settle then writes the
row back (state, attempts, the next attempt in the future, and the message emptied). So the one
sign that a row is NOT the relay's is a ``next_attempt_at`` in the future (a send waiting out its
back-off). Retry and remove act on exactly those rows, in one conditional ``UPDATE`` whose
``WHERE`` repeats the test, so a row the relay took a moment ago (it is due now) fails the test
and the answer is "the relay has it", never a half change. Everything else is refused:

* ``queued`` and due: waiting its turn or being sent right now;
* ``composing``: another writer's (:mod:`pyexchangeserver.pendingsend`);
* ``scheduled``: a message its sender chose to send later (:mod:`pyexchangeserver.scheduledsend`),
  held until its time, and shown here as its own state. The row has no recipients and no message
  (the message is an item in the sender's Outbox, which an admin never reads). Its sending is
  decided at the time it is due, against the account as it is then, so an admin stops it by
  disabling or deleting the account, not by editing the queue;
* ``sent`` and ``failed``: settled, and a settled row is never deleted (it is the dedupe record
  of a retried send, and its message is gone already).

Remove does what the relay's own settle does to a row it gives up on: the row becomes ``failed``
(every pending recipient too) and its message is set to nothing through the same column, so the
blob store's triggers drop the reference and ``blob.refs`` stays right. No bounce is written: the
sender is not told (the panel says so).
"""

from __future__ import annotations

import enum
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..store.models import OutboundMessage, OutboundState
from . import audit
from .audit import CLI, Actor

if TYPE_CHECKING:
    from sqlalchemy import CursorResult

PAGE_SIZE = 50
MAX_ERROR = 300
MAX_SHOWN_RECIPIENTS = 20
REMOVED_TEXT = "Removed by an admin"
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
STATES: tuple[str, ...] = tuple(s.value for s in OutboundState)


class QueueError(ValueError):
    """A queue action that cannot be done; the message is for the admin."""


class Why(enum.Enum):
    """Why a row may not be retried or removed."""

    GONE = "That message is not in the queue any more."
    DUE = (
        "The relay has this message: it is being sent, or is next in line. Wait for the attempt "
        "to end; a message that waits for a later attempt can then be retried or removed."
    )
    COMPOSING = "This message is still being put together by a mail rule. It cannot be changed."
    SCHEDULED = (
        "This message is held until the time its sender chose. Disable or delete the account to "
        "stop it; it is checked again when it is due."
    )
    SETTLED = "This message is finished (sent or failed). A finished row is kept as a record."


@dataclass(frozen=True)
class QueueRow:
    id: int
    state: str
    sender: str
    recipients: tuple[str, ...]
    more_recipients: int
    attempts: int
    next_attempt_at: datetime | None
    last_error: str
    created_at: datetime
    #: the relay does not hold it: it may be retried or removed
    actionable: bool


@dataclass(frozen=True)
class QueuePage:
    rows: tuple[QueueRow, ...]
    total: int
    counts: dict[str, int]


def clean(value: object, limit: int = MAX_ERROR) -> str:
    """Text from a remote server, kept to one short line of printable characters."""
    return _CONTROL.sub(" ", str(value or "")).strip()[:limit]


def _recipients(raw: str) -> list[str]:
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    return [clean(r, 320) for r in value if isinstance(r, str)] if isinstance(value, list) else []


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def is_waiting(row: OutboundMessage, now: datetime) -> bool:
    """True when the row is queued and its next attempt is in the future: not the relay's."""
    due = _utc(row.next_attempt_at)
    return row.state == OutboundState.QUEUED and due is not None and due > now


def list_queue(
    session: Session,
    *,
    state: str = "queued",
    limit: int = PAGE_SIZE,
    offset: int = 0,
    now: datetime | None = None,
) -> QueuePage:
    """One page of the queue in ``state`` (an unknown state is ``queued``), newest first, and the
    count of rows in every state. Columns of the envelope only: ``mime_*`` are not selected."""
    moment = now or datetime.now(UTC)
    chosen = state if state in STATES else "queued"
    counts = dict.fromkeys(STATES, 0)
    for name, n in session.execute(
        select(OutboundMessage.state, func.count()).group_by(OutboundMessage.state)
    ):
        counts[str(name)] = n
    columns = (
        OutboundMessage.id,
        OutboundMessage.state,
        OutboundMessage.envelope_from,
        OutboundMessage.envelope_to,
        OutboundMessage.attempts,
        OutboundMessage.next_attempt_at,
        OutboundMessage.last_error,
        OutboundMessage.created_at,
    )
    found = session.execute(
        select(*columns)
        .where(OutboundMessage.state == chosen)
        .order_by(OutboundMessage.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    rows = []
    for rid, st, sender, to, attempts, due, error, created in found:
        everyone = _recipients(to)
        later = _utc(due)
        rows.append(
            QueueRow(
                id=rid,
                state=str(st),
                sender=clean(sender, 320),
                recipients=tuple(everyone[:MAX_SHOWN_RECIPIENTS]),
                more_recipients=max(0, len(everyone) - MAX_SHOWN_RECIPIENTS),
                attempts=attempts,
                next_attempt_at=later,
                last_error=clean(error),
                created_at=_utc(created) or moment,
                actionable=st == OutboundState.QUEUED and later is not None and later > moment,
            )
        )
    return QueuePage(tuple(rows), counts[chosen], counts)


def _why_not(session: Session, message_id: int) -> Why:
    state = session.scalar(select(OutboundMessage.state).where(OutboundMessage.id == message_id))
    if state is None:
        return Why.GONE
    if state == OutboundState.QUEUED:
        return Why.DUE
    if state == OutboundState.COMPOSING:
        return Why.COMPOSING
    if state == OutboundState.SCHEDULED:
        return Why.SCHEDULED
    return Why.SETTLED


def _claim(session: Session, message_id: int, now: datetime, **values: object) -> bool:
    """The conditional UPDATE: applies ``values`` only to a row that is queued with its next
    attempt in the future (so one the relay has not taken), in one statement."""
    result = session.execute(
        update(OutboundMessage)
        .where(
            OutboundMessage.id == message_id,
            OutboundMessage.state == OutboundState.QUEUED,
            OutboundMessage.next_attempt_at.is_not(None),
            OutboundMessage.next_attempt_at > now,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return cast("CursorResult[Any]", result).rowcount == 1


def retry(
    session: Session, message_id: int, *, actor: Actor = CLI, now: datetime | None = None
) -> None:
    """Make a waiting message due now. Raises :class:`QueueError` when the relay holds it."""
    moment = now or datetime.now(UTC)
    attempts = session.scalar(
        select(OutboundMessage.attempts).where(OutboundMessage.id == message_id)
    )
    if not _claim(session, message_id, moment, next_attempt_at=moment):
        raise QueueError(_why_not(session, message_id).value)
    audit.record(
        session,
        action="queue-retry",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=str(message_id),
        detail={"attempts": attempts},
    )


def remove(
    session: Session, message_id: int, *, actor: Actor = CLI, now: datetime | None = None
) -> None:
    """Give up a waiting message: failed, its pending recipients failed, its bytes released.

    Raises :class:`QueueError` when the relay holds the row (see the module). The claim is made
    first and in one statement, so after it nothing else sends the row; the message is then set
    to nothing exactly as the relay's settle does, which is what keeps the blob's count right.
    """
    moment = now or datetime.now(UTC)
    if not _claim(
        session,
        message_id,
        moment,
        state=OutboundState.FAILED,
        next_attempt_at=None,
        last_error=REMOVED_TEXT,
    ):
        raise QueueError(_why_not(session, message_id).value)
    row = session.get(OutboundMessage, message_id, populate_existing=True)
    assert row is not None
    recipients = _recipients(row.envelope_to)
    try:
        stored = json.loads(row.recipient_status) if row.recipient_status else {}
    except ValueError:
        stored = {}
    status: dict[str, object] = {}
    for r in recipients:
        entry = stored.get(r) if isinstance(stored, dict) else None
        if isinstance(entry, dict) and entry.get("state") in ("sent", "failed"):
            status[r] = entry
        else:
            status[r] = {"state": "failed", "code": None, "diag": REMOVED_TEXT}
    row.recipient_status = json.dumps(status)
    row.mime_blob = b""
    audit.record(
        session,
        action="queue-remove",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=str(message_id),
        detail={"attempts": row.attempts, "recipients": len(recipients)},
    )
