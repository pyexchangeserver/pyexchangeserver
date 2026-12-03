"""The in-process health checks of the admin Health page and Dashboard.

Each check looks at something this process can see by itself - the queue, the database file, the
disk, the certificate it serves - and returns a :class:`Check` with a status and one plain sentence.
They read, never write, and never raise: a thing that cannot be looked at is a ``warn`` that says
so. The monitor's own results come from the helper (``status``); this is the part that works with
the helper absent. Nothing here reads a message: the queue check counts rows.
"""

from __future__ import annotations

import shutil
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from .. import clientaddr
from ..config import Config
from ..store.models import OutboundMessage, OutboundState

OK, WARN, BAD, INFO = "ok", "warn", "bad", "info"
_RANK = {INFO: 0, OK: 0, WARN: 1, BAD: 2}

QUEUE_WARN_AGE = 3600.0
QUEUE_BAD_AGE = 6 * 3600.0
DISK_WARN_FREE = 0.15
DISK_BAD_FREE = 0.05
CERT_WARN_DAYS = 21
CERT_BAD_DAYS = 7


@dataclass(frozen=True)
class Check:
    key: str
    title: str
    status: str
    summary: str


def worst(checks: list[Check]) -> str:
    """``ok``, ``warn`` or ``bad``: the worst status among ``checks`` (info counts as ok)."""
    rank = max((_RANK[c.status] for c in checks), default=0)
    return {0: OK, 1: WARN, 2: BAD}[rank]


def size_words(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def age_words(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "less than a minute"
    if minutes < 120:
        return f"{minutes} min"
    hours = minutes // 60
    return f"{hours} h" if hours < 48 else f"{hours // 24} days"


def queue_check(session: Session, *, now: datetime | None = None) -> Check:
    moment = now or datetime.now(UTC)
    counts = Counter(
        {
            str(state): n
            for state, n in session.execute(
                select(OutboundMessage.state, func.count()).group_by(OutboundMessage.state)
            )
        }
    )
    waiting = counts[OutboundState.QUEUED]
    failed = counts[OutboundState.FAILED]
    oldest = session.scalar(
        select(func.min(OutboundMessage.created_at)).where(
            OutboundMessage.state == OutboundState.QUEUED
        )
    )
    if oldest is not None and oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=UTC)
    age = (moment - oldest).total_seconds() if oldest is not None else 0.0
    if not waiting:
        return Check("queue", "Outgoing mail", OK, f"Nothing is waiting. {failed:,} failed so far.")
    status = BAD if age > QUEUE_BAD_AGE else WARN if age > QUEUE_WARN_AGE else OK
    return Check(
        "queue",
        "Outgoing mail",
        status,
        f"{waiting:,} waiting to be delivered; the oldest has waited {age_words(age)}.",
    )


def database_path(config: Config) -> Path | None:
    url = make_url(config.database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return None
    return Path(url.database)


def database_check(config: Config) -> Check:
    path = database_path(config)
    if path is None:
        return Check("database", "Database", INFO, "The database is not a file on this machine.")
    try:
        total = sum(p.stat().st_size for p in (path, Path(f"{path}-wal")) if p.exists())
    except OSError:
        return Check("database", "Database", WARN, "The database file could not be measured.")
    return Check("database", "Database", INFO, f"The database file is {size_words(total)}.")


def disk_check(config: Config) -> Check:
    path = database_path(config)
    where = path.parent if path is not None else Path("/")
    try:
        usage = shutil.disk_usage(where)
    except OSError:
        return Check("disk", "Disk space", WARN, "The free disk space could not be read.")
    free = usage.free / usage.total if usage.total else 0.0
    status = BAD if free < DISK_BAD_FREE else WARN if free < DISK_WARN_FREE else OK
    return Check(
        "disk",
        "Disk space",
        status,
        f"{size_words(usage.free)} free of {size_words(usage.total)} ({free * 100:.0f}%).",
    )


def certificate_check(config: Config, *, now: datetime | None = None) -> Check:
    path = config.tls_cert
    if path is None:
        return Check(
            "certificate",
            "Certificate",
            INFO,
            "This server does not hold the certificate itself; the front door does.",
        )
    try:
        from cryptography import x509

        cert = x509.load_pem_x509_certificate(path.read_bytes())
        left = cert.not_valid_after_utc - (now or datetime.now(UTC))
    except (OSError, ValueError):
        return Check("certificate", "Certificate", WARN, "The certificate could not be read.")
    days = left.days
    if left.total_seconds() < 0:
        return Check("certificate", "Certificate", BAD, "The certificate has expired.")
    status = BAD if days < CERT_BAD_DAYS else WARN if days < CERT_WARN_DAYS else OK
    return Check("certificate", "Certificate", status, f"The certificate is good for {days} days.")


def rspamd_check(config: Config, answered: bool | None) -> Check:
    """``answered`` is whether the controller answered a statistics request (``None``: not asked
    because rspamd is off)."""
    if not config.rspamd_url:
        return Check("rspamd", "Spam filter", INFO, "Spam filtering is off.")
    if answered:
        return Check("rspamd", "Spam filter", OK, "rspamd answers.")
    return Check(
        "rspamd",
        "Spam filter",
        WARN,
        "rspamd does not answer. Mail is delivered unfiltered until it does.",
    )


def client_address_check(config: Config) -> Check | None:
    """In a container: warn when every recent SMTP and web client came from one internal address.

    Rootless Docker's default port driver replaces each client address with the container
    network's gateway, which breaks SPF, DMARC, greylisting and the login limiter. ``None`` outside
    a container (a proxy in front shows its own address by design)."""
    if not config.in_docker:
        return None
    title = "Client addresses"
    found = clientaddr.looks_rewritten()
    if found is None:
        if clientaddr.enough_to_tell():
            return Check("clientaddr", title, OK, "Clients arrive from different addresses.")
        return Check("clientaddr", title, INFO, "Not enough connections yet to tell.")
    address, count = found
    return Check(
        "clientaddr",
        title,
        WARN,
        f"All of the last {count} SMTP and web connections came from the same internal address "
        f"({address}). If real clients are connecting, the container host is replacing their "
        "addresses (rootless Docker's default port driver), which breaks SPF and DMARC checks, "
        "greylisting and the sign-in limiter. Switch dockerd-rootless to the slirp4netns port "
        "driver or to pasta (docs/install-docker.md, section 3), then restart Docker.",
    )


def local_checks(session: Session, config: Config) -> list[Check]:
    """Everything that needs the database or the disk (run in a worker thread)."""
    checks = [
        queue_check(session),
        database_check(config),
        disk_check(config),
        certificate_check(config),
    ]
    clients = client_address_check(config)
    if clients is not None:
        checks.append(clients)
    return checks
