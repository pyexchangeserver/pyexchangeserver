"""Inbound mail probes: an address open for a while, to see a test mail arrive.

An admin opens a probe for a domain (``probe-<random>@domain``, valid :data:`PROBE_TTL`). While it
is open ``smtp/inbound.py`` accepts mail for it and, at the end of DATA, records when it came, from
which IP, whether over TLS, and the SPF, DKIM and DMARC results (:func:`record_result`); the message
itself is discarded: no mailbox item, no body, no Subject. A probe takes one mail: once its result
is in, or when it expires, mail to it is an ordinary unknown recipient. One open probe per domain.

The functions flush but never commit: the caller owns the transaction. ``now`` is a parameter so a
test needs no clock.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, delete, or_, select, update
from sqlalchemy.orm import Session

from ..store.models import MailDomain, MailProbe
from .domains import normalize_domain

PROBE_TTL = timedelta(minutes=30)
#: A finished or expired probe stays this long (for the page), then is purged.
PURGE_AFTER = timedelta(hours=1)
LOCAL_PREFIX = "probe-"


class ProbeError(ValueError):
    pass


class ProbeAlreadyOpen(ProbeError):  # noqa: N818
    """The domain has an open probe; it is ``.probe``."""

    def __init__(self, probe: MailProbe) -> None:
        super().__init__(f"{probe.address} is already open")
        self.probe = probe


@dataclass(frozen=True, slots=True)
class ProbeView:
    id: int
    domain: str
    address: str
    expires_at: datetime
    received_at: datetime | None
    #: ``open`` | ``received`` | ``expired``
    state: str
    result: dict[str, Any]


def _now(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _is_open(probe: MailProbe, now: datetime) -> bool:
    return probe.received_at is None and _aware(probe.expires_at) > now


def open_probe(
    session: Session, domain: str, created_by: str, *, now: datetime | None = None
) -> MailProbe:
    """Open a probe for ``domain``. Raises :class:`ProbeAlreadyOpen` when it has an open one and
    :class:`ProbeError` for a domain that is not ours."""
    now = _now(now)
    row = session.scalar(select(MailDomain).where(MailDomain.name == normalize_domain(domain)))
    if row is None:
        raise ProbeError(f"no such mail domain: {domain!r}")
    for probe in session.scalars(select(MailProbe).where(MailProbe.domain_id == row.id)):
        if _is_open(probe, now):
            raise ProbeAlreadyOpen(probe)
    probe = MailProbe(
        domain_id=row.id,
        address=f"{LOCAL_PREFIX}{secrets.token_hex(10)}@{row.name}",  # 80 bits: unguessable
        created_by=created_by,
        created_at=now,
        expires_at=now + PROBE_TTL,
    )
    session.add(probe)
    session.flush()
    return probe


def find_open(session: Session, address: str, *, now: datetime | None = None) -> int | None:
    """The id of the open probe at ``address`` (case-insensitive), else ``None``: unknown,
    expired and already-answered probes are all ``None``."""
    now = _now(now)
    probe = session.scalar(select(MailProbe).where(MailProbe.address == address.strip().lower()))
    return probe.id if probe is not None and _is_open(probe, now) else None


def record_result(
    session: Session, probe_id: int, result: dict[str, Any], *, now: datetime | None = None
) -> bool:
    """Record the arrival on a probe that is still open; ``False`` when it was not (it expired or
    another mail answered it first). ``result`` is only what the caller built: time and source go
    in it by the caller, and nothing of the message."""
    now = _now(now)
    done = cast(
        CursorResult[Any],
        session.execute(
            update(MailProbe)
            .where(
                MailProbe.id == probe_id,
                MailProbe.received_at.is_(None),
                MailProbe.expires_at > now,
            )
            .values(received_at=now, result_json=json.dumps(result, sort_keys=True))
            .execution_options(synchronize_session=False)
        ),
    )
    session.expire_all()  # (the UPDATE above did not touch loaded rows)
    return done.rowcount == 1


def read_probe(session: Session, probe_id: int, *, now: datetime | None = None) -> ProbeView | None:
    now = _now(now)
    probe = session.get(MailProbe, probe_id)
    if probe is None:
        return None
    domain = session.get(MailDomain, probe.domain_id)
    if probe.received_at is not None:
        state = "received"
    elif _is_open(probe, now):
        state = "open"
    else:
        state = "expired"
    try:
        result = json.loads(probe.result_json) if probe.result_json else {}
    except ValueError:
        result = {}
    return ProbeView(
        id=probe.id,
        domain=domain.name if domain is not None else "",
        address=probe.address,
        expires_at=_aware(probe.expires_at),
        received_at=_aware(probe.received_at) if probe.received_at is not None else None,
        state=state,
        result=result if isinstance(result, dict) else {},
    )


def current_probe(
    session: Session, domain: str, *, now: datetime | None = None
) -> ProbeView | None:
    """The domain's newest probe (any state), for the page."""
    row = session.scalar(select(MailDomain).where(MailDomain.name == normalize_domain(domain)))
    if row is None:
        return None
    probe = session.scalar(
        select(MailProbe).where(MailProbe.domain_id == row.id).order_by(MailProbe.id.desc())
    )
    return read_probe(session, probe.id, now=now) if probe is not None else None


def purge_expired(session: Session, *, now: datetime | None = None) -> int:
    """Delete the probes that expired, or were answered, more than :data:`PURGE_AFTER` ago."""
    cutoff = _now(now) - PURGE_AFTER
    done = cast(
        CursorResult[Any],
        session.execute(
            delete(MailProbe).where(
                or_(
                    MailProbe.expires_at < cutoff,
                    MailProbe.received_at < cutoff,
                )
            ),
        ),
    )
    return int(done.rowcount or 0)
