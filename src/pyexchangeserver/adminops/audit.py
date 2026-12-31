"""The admin audit log: a SHA-256 hash chain in ``admin_audit``, a copy in the journal and anchors
outside the database.

Every state change an admin makes writes one row **in the caller's transaction** (the row is rolled
back with the change it describes) and one line to the logger ``pyexchangeserver.admin.audit``, so
the journal keeps a copy the database cannot rewrite. The line carries the row's ``id`` and
``hash``, and the logger has its own level (:data:`LOG_LEVEL`): the ``LOG_LEVEL`` setting cannot
silence it. Each row's ``hash`` covers its own fields and the previous row's hash: changing,
removing or reordering a row breaks :func:`verify` from that row on.

The chain alone detects accidents, not tampering: whoever can write the database can cut the last
rows off, or rewrite old ones and recompute the hashes with the public :func:`row_hash`. So after
the transaction commits, the row's ``id`` and ``hash`` go to the root helper (``audit-anchor``),
which appends them to a file in a directory the server cannot write. :func:`verify` takes those
anchors and reports an anchored row that is missing (the log was cut back) or whose hash changed
(rewritten). It does not cover rows after the last anchor, and it does not stop a compromised
server from adding false anchors (they show up as mismatches, never as a clean log).

Never a password, code, secret or key: :func:`record` redacts a detail key that names one and caps
every value, and a test greps the table and the log.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import event, func, select
from sqlalchemy.orm import Session, SessionTransaction

from ..store.models import AdminAudit

log = logging.getLogger("pyexchangeserver.admin.audit")
#: The audit logger's own level. A logger with a level of its own ignores its parent's, so the
#: ``LOG_LEVEL`` setting (which sets ``pyexchangeserver``) cannot silence it.
LOG_LEVEL = logging.INFO
log.setLevel(LOG_LEVEL)

#: The actor of a change made from the command line (root on the box).
CLI_ACTOR = "cli"

#: A detail key that names one of these never has its value stored.
_SECRET_KEY = re.compile(r"pass|secret|token|code|key|hash|cookie|credential|otp|totp", re.I)
REDACTED = "[redacted]"
_MAX_VALUE = 500
_MAX_FIELD = 320


@dataclass(frozen=True)
class Actor:
    """Who did it: an admin account (and the address they came from), or the command line."""

    address: str = CLI_ACTOR
    id: int | None = None
    ip: str = ""


CLI = Actor()


@dataclass(frozen=True)
class Anchor:
    """One row's id and hash, kept outside the database."""

    id: int
    hash: str


#: Called with ``(id, hash)`` after the transaction that wrote the row has committed. Set by the
#: server at start (``adminops.anchor.install``); ``None`` (tests, the CLI) anchors nothing.
AnchorSink = Callable[[int, str], None]
_sink: AnchorSink | None = None
_PENDING = "audit_anchors_pending"


def set_anchor_sink(sink: AnchorSink | None) -> None:
    global _sink
    _sink = sink


def _arm(session: Session, row: AdminAudit) -> None:
    """Remember ``row`` (its id and hash) until ``session`` commits; a rollback (the whole
    transaction, or the savepoint the row was written in) takes it off again."""
    pending: list[tuple[AdminAudit, int, str]] | None = session.info.get(_PENDING)
    if pending is None:
        pending = session.info[_PENDING] = []
        event.listen(session, "after_commit", _after_commit)
        event.listen(session, "after_soft_rollback", _after_rollback)
    pending.append((row, row.id, row.hash))


def _after_rollback(session: Session, previous: SessionTransaction) -> None:
    """The whole transaction rolled back: nothing it wrote is anchored. (A rolled-back savepoint is
    handled at commit: its rows are no longer in the session.)"""
    pending = session.info.get(_PENDING)
    if pending is not None and previous.parent is None:
        pending.clear()


def _after_commit(session: Session) -> None:
    if session.in_nested_transaction():  # (a savepoint was released: the rest is still open)
        return
    pending: list[tuple[AdminAudit, int, str]] | None = session.info.get(_PENDING)
    if not pending:
        return
    rows = list(pending)
    pending.clear()
    sink = _sink
    if sink is None:
        return
    for row, row_id, row_hash in rows:
        if row not in session:  # written in a savepoint that was rolled back
            continue
        try:
            sink(row_id, row_hash)
        except Exception:  # noqa: BLE001 - best effort: an anchor never fails a commit
            log.warning("an audit anchor could not be handed on", exc_info=True)


def _cap(text: object, limit: int) -> str:
    s = str(text)
    return s if len(s) <= limit else s[: limit - 1] + "\N{HORIZONTAL ELLIPSIS}"


def _scrub(value: Any, depth: int = 0) -> Any:
    if isinstance(value, dict):
        if depth > 3:
            return REDACTED
        return {
            _cap(k, 64): (REDACTED if _SECRET_KEY.search(str(k)) else _scrub(v, depth + 1))
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [_scrub(v, depth + 1) for v in list(value)[:50]]
    if value is None or isinstance(value, bool | int | float):
        return value
    return _cap(value, _MAX_VALUE)


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")


def row_hash(
    prev_hash: str,
    *,
    at: datetime,
    actor_id: int | None,
    actor: str,
    ip: str,
    action: str,
    target: str,
    detail: str,
) -> str:
    """The hash of one row: the previous hash and the row's own fields, in a fixed encoding."""
    body = json.dumps(
        [prev_hash, _stamp(at), actor_id, actor, ip, action, target, detail],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode("ascii")).hexdigest()


def record(
    session: Session,
    *,
    action: str,
    actor: str = CLI_ACTOR,
    actor_id: int | None = None,
    ip: str = "",
    target: str = "",
    detail: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> AdminAudit:
    """Add one audit row to ``session`` (flushed, not committed) and log it."""
    at = now or datetime.now(UTC)
    prev = session.scalar(select(AdminAudit.hash).order_by(AdminAudit.id.desc()).limit(1)) or ""
    clean_detail = json.dumps(_scrub(detail or {}), sort_keys=True, ensure_ascii=True)
    actor = _cap(actor, _MAX_FIELD)
    ip = _cap(ip, 64)
    action = _cap(action, 64)
    target = _cap(target, _MAX_FIELD)
    row = AdminAudit(
        at=at,
        actor_id=actor_id,
        actor=actor,
        ip=ip,
        action=action,
        target=target,
        detail=clean_detail,
        prev_hash=prev,
        hash=row_hash(
            prev,
            at=at,
            actor_id=actor_id,
            actor=actor,
            ip=ip,
            action=action,
            target=target,
            detail=clean_detail,
        ),
    )
    session.add(row)
    session.flush()
    if log.level != LOG_LEVEL:  # something set it back (a logging config): the pin is ours
        log.setLevel(LOG_LEVEL)
    if _sink is not None:
        _arm(session, row)
    log.info(
        "admin-audit id=%s hash=%s actor=%s ip=%s action=%s target=%s detail=%s",
        row.id,
        row.hash,
        actor,
        ip,
        action,
        target,
        clean_detail,
    )
    return row


@dataclass(frozen=True)
class Verification:
    """The outcome of :func:`verify`: ``bad_id`` is the first row whose chain does not hold, or the
    id of the anchored row that is missing or changed.

    ``anchors_checked`` is how many anchors were compared (0 without any: only the chain was
    checked, which detects accidents, not tampering) and ``last_anchored_id`` the newest anchored
    row; rows after it are covered by the chain only."""

    ok: bool
    checked: int
    bad_id: int | None = None
    reason: str = ""
    anchors_checked: int = 0
    last_anchored_id: int | None = None


def verify(session: Session, anchors: Sequence[Anchor] = ()) -> Verification:
    """Walk the chain from the first row and report the first row that does not hold; then compare
    ``anchors`` (kept outside the database) with the rows: an anchored row that is gone means the
    log was cut back, one with another hash means it was rewritten."""
    prev = ""
    checked = 0
    for row in session.scalars(select(AdminAudit).order_by(AdminAudit.id)):
        if row.prev_hash != prev:
            return Verification(False, checked, row.id, "prev_hash does not match the row before")
        expected = row_hash(
            prev,
            at=row.at,
            actor_id=row.actor_id,
            actor=row.actor,
            ip=row.ip,
            action=row.action,
            target=row.target,
            detail=row.detail,
        )
        if row.hash != expected:
            return Verification(False, checked, row.id, "hash does not match the row")
        prev = row.hash
        checked += 1
    return _compare_anchors(session, checked, anchors)


def _compare_anchors(session: Session, checked: int, anchors: Sequence[Anchor]) -> Verification:
    wanted = sorted({(a.id, a.hash) for a in anchors})
    if not wanted:
        return Verification(True, checked)
    have: dict[int, str] = {}
    ids = [i for i, _h in wanted]
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        for row_id, row_hash in session.execute(
            select(AdminAudit.id, AdminAudit.hash).where(AdminAudit.id.in_(chunk))
        ):
            have[row_id] = row_hash
    for anchor_id, anchor_hash in wanted:
        stored = have.get(anchor_id)
        if stored is None:
            return Verification(
                False,
                checked,
                anchor_id,
                "an anchored row is missing: the log was cut back or rows were removed",
                anchors_checked=0,
            )
        if stored != anchor_hash:
            return Verification(
                False,
                checked,
                anchor_id,
                "an anchored row has another hash than the one kept outside the database: "
                "it was rewritten",
                anchors_checked=0,
            )
    return Verification(True, checked, anchors_checked=len(wanted), last_anchored_id=wanted[-1][0])


# ---------------------------------------------------------------------------------------------
# Reading the log: the panel's filter and the CSV export
# ---------------------------------------------------------------------------------------------

PAGE_SIZE = 50
#: A CSV export holds at most this many rows (the newest), so one click cannot read the whole table.
EXPORT_LIMIT = 50_000
CSV_COLUMNS = ("id", "time (UTC)", "actor", "ip", "action", "target", "detail")
#: A cell starting with one of these is read as a formula by a spreadsheet.
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


@dataclass(frozen=True)
class Filter:
    """What the panel narrows the log to; ``actor`` and ``action`` match as text (case-folded)."""

    action: str = ""
    actor: str = ""
    since: datetime | None = None
    until: datetime | None = None


def _filtered(f: Filter):  # noqa: ANN202 - a select
    query = select(AdminAudit)
    if f.action:
        query = query.where(AdminAudit.action == f.action)
    if f.actor:
        query = query.where(AdminAudit.actor.icontains(f.actor, autoescape=True))
    if f.since is not None:
        query = query.where(AdminAudit.at >= f.since)
    if f.until is not None:
        query = query.where(AdminAudit.at < f.until)
    return query


def search(
    session: Session, f: Filter, *, limit: int = PAGE_SIZE, offset: int = 0
) -> tuple[list[AdminAudit], int]:
    """The rows that match, newest first (a page of them), and how many match in all."""
    base = _filtered(f)
    total = session.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = list(session.scalars(base.order_by(AdminAudit.id.desc()).limit(limit).offset(offset)))
    return rows, total


def actions_seen(session: Session) -> list[str]:
    """The distinct action names in the log, for the filter's list."""
    return list(session.scalars(select(AdminAudit.action).distinct().order_by(AdminAudit.action)))


def neutralise(cell: object) -> str:
    """A CSV cell as text that no spreadsheet runs as a formula: one that starts with ``=``, ``+``,
    ``-``, ``@``, a tab or a carriage return gets a leading apostrophe."""
    text = "" if cell is None else str(cell)
    return "'" + text if text.startswith(_FORMULA_START) else text


def to_csv(rows: list[AdminAudit]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        writer.writerow(
            [
                neutralise(cell)
                for cell in (
                    row.id,
                    _stamp(row.at),
                    row.actor,
                    row.ip,
                    row.action,
                    row.target,
                    row.detail,
                )
            ]
        )
    return out.getvalue()


def export(session: Session, f: Filter) -> str:
    """The CSV of the matching rows (newest ``EXPORT_LIMIT`` of them), oldest first."""
    rows, _total = search(session, f, limit=EXPORT_LIMIT)
    return to_csv(list(reversed(rows)))
