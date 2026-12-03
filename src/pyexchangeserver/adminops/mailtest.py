"""The outbound mail test and the port-25 preflight of the Domains panel.

**The test message.** An admin types an address; :func:`queue_outbound_test` puts one fixed message
from the domain into the outbound queue, exactly as a client's mail goes, and the page follows the
queue row (:func:`delivery_status`) to delivered or failed. The address is validated here (one
plain ``local@domain``, no display name, no control character), the sender is the domain's
``postmaster@`` or the admin's own address, and no more than :data:`LIMIT_PER_HOUR` tests go per
admin an hour (counted from the audit log, so a restart does not reset it).

**The preflight.** :func:`preflight_outbound25` connects to a public mail server on port 25 and
reads its greeting: many hosting providers block outbound 25, and nothing else explains why mail
never leaves. Both network steps are parameters, so a test makes none.

Everything read back from the queue row or from a server's greeting is untrusted text; it is
cleaned and cut here and escaped again by the page.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import formatdate

import dns.asyncresolver
import dns.exception
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..content.headerguard import SMTP_POLICY
from ..smtp.sendkey import fingerprint_of
from ..smtp.submission import commit_submission, prepare_submission
from ..store.models import AdminAudit, Mailbox, OutboundMessage, OutboundState
from . import audit
from .audit import Actor

LIMIT_PER_HOUR = 5
WINDOW = timedelta(hours=1)
#: The Message-ID of a test starts like this: it is how a status page knows a row is a test.
ID_PREFIX = "pyx-test-"
ACTION = "domain-test-send"
MAX_ADDRESS = 254
MAX_DETAIL = 300

_ADDRESS = re.compile(
    r"^[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


class MailTestError(ValueError):
    """The test cannot be sent; the message is plain words for the page."""


def clean(text: object, limit: int = MAX_DETAIL) -> str:
    """Text from outside, with control characters turned into spaces and cut to ``limit``."""
    value = _CONTROL.sub(" ", str(text or "")).strip()
    return value if len(value) <= limit else value[: limit - 1] + "\N{HORIZONTAL ELLIPSIS}"


def validate_recipient(raw: str) -> str:
    typed = raw.strip()
    if not typed or len(typed) > MAX_ADDRESS or not _ADDRESS.match(typed):
        raise MailTestError(
            "That is not a plain email address. Type one address, like someone@example.com."
        )
    return typed


def sent_in_window(session: Session, actor_id: int | None, *, now: datetime | None = None) -> int:
    since = (now or datetime.now(UTC)) - WINDOW
    return int(
        session.scalar(
            select(func.count())
            .select_from(AdminAudit)
            .where(
                AdminAudit.action == ACTION,
                AdminAudit.actor_id == actor_id,
                AdminAudit.at >= since,
            )
        )
        or 0
    )


def build_message(domain: str, sender: str, recipient: str, message_id: str) -> bytes:
    msg = EmailMessage(policy=SMTP_POLICY)
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = f"Test message from {domain}"
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = message_id
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(
        f"This is a test message sent from the admin panel of the mail server for {domain}.\n\n"
        "It was sent to see that mail from this domain gets through. If you can read it, it "
        "did. Nothing needs to be done, and there is no need to reply.\n"
    )
    return msg.as_bytes()


def queue_outbound_test(
    session: Session,
    *,
    domain: str,
    sender: str,
    recipient: str,
    mailbox_id: int,
    actor: Actor,
    now: datetime | None = None,
) -> int:
    """Queue the test and record it in the audit log. Returns the queue row's id."""
    now = now or datetime.now(UTC)
    to = validate_recipient(recipient)
    if sent_in_window(session, actor.id, now=now) >= LIMIT_PER_HOUR:
        raise MailTestError(
            f"Only {LIMIT_PER_HOUR} test messages an hour can be sent. Try again a little later."
        )
    message_id = f"<{ID_PREFIX}{secrets.token_hex(8)}@{domain}>"
    raw = build_message(domain, sender, to, message_id)
    mailbox = session.get(Mailbox, mailbox_id)
    if mailbox is None:
        raise MailTestError("That mailbox does not exist.")
    # The shared send path: the message cut and hashed once, its body in the blob store, the
    # row keyed by Message-ID and digest, local recipients delivered, the rest queued.
    prepared = prepare_submission(
        raw, sender=sender, recipients=[to], read_wire_copy=False, fingerprint=fingerprint_of(raw)
    )
    row = commit_submission(session, mailbox, prepared, save_to_sent=False)
    audit.record(
        session,
        action=ACTION,
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=domain,
        detail={"to": to, "from": sender, "queue_id": row.id},
        now=now,
    )
    return row.id


@dataclass(frozen=True)
class TestDelivery:
    __test__ = False  # (not a pytest class)

    id: int
    #: ``waiting`` | ``delivered`` | ``failed``
    state: str
    recipient: str
    attempts: int
    #: What the receiving side or the relay said, cleaned and cut; empty when nothing was said.
    detail: str


def delivery_status(session: Session, outbound_id: int, domain: str) -> TestDelivery | None:
    """Where this queue row's test stands; ``None`` for a row that is not a test of ``domain``."""
    row = session.get(OutboundMessage, outbound_id)
    if row is None or row.internet_message_id is None:
        return None
    wanted = f"<{ID_PREFIX}"
    if not (
        row.internet_message_id.startswith(wanted)
        and row.internet_message_id.endswith(f"@{domain}>")
    ):
        return None
    try:
        recipients = json.loads(row.envelope_to)
    except ValueError:
        recipients = []
    recipient = (
        clean(recipients[0], MAX_ADDRESS) if recipients and isinstance(recipients[0], str) else ""
    )
    detail = ""
    if row.recipient_status:
        try:
            status = json.loads(row.recipient_status)
        except ValueError:
            status = {}
        entry = status.get(recipients[0]) if isinstance(status, dict) and recipients else None
        if isinstance(entry, dict):
            code = entry.get("code")
            diag = entry.get("diag")
            detail = clean(f"{code} {diag}" if code and diag else (diag or code or ""))
    if not detail and row.last_error:
        detail = clean(row.last_error)
    state = {OutboundState.SENT: "delivered", OutboundState.FAILED: "failed"}.get(
        OutboundState(row.state), "waiting"
    )
    return TestDelivery(row.id, state, recipient, row.attempts, detail)


# -- the preflight of outbound port 25 --------------------------------------------------------

#: Big public providers whose mail servers are asked for a connection.
MX_PROBE_DOMAINS = ("gmail.com", "outlook.com")
CONNECT_TIMEOUT = 6.0


@dataclass(frozen=True)
class Preflight:
    reached: bool
    host: str = ""
    #: The first line the server said (``220 ...``), cleaned and cut.
    banner: str = ""
    reason: str = ""


MxLookup = Callable[[str], Awaitable[str | None]]
Connect = Callable[[str], Awaitable[str]]


async def _lookup_mx(domain: str) -> str | None:
    resolver = dns.asyncresolver.Resolver(configure=False)
    resolver.nameservers = ["1.1.1.1", "8.8.8.8"]
    resolver.lifetime = 4
    try:
        answer = await resolver.resolve(domain, "MX")
    except dns.exception.DNSException:
        return None
    return str(min(answer, key=lambda r: r.preference).exchange).rstrip(".")


async def _read_greeting(host: str) -> str:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, 25), CONNECT_TIMEOUT)
    try:
        line = await asyncio.wait_for(reader.readline(), CONNECT_TIMEOUT)
    finally:
        writer.close()
    return line.decode("ascii", "replace")


async def preflight_outbound25(
    *, lookup: MxLookup = _lookup_mx, connect: Connect = _read_greeting
) -> Preflight:
    """Connect to a public mail server on port 25 and read its greeting."""
    reason = "No mail server could be looked up."
    for domain in MX_PROBE_DOMAINS:
        host = await lookup(domain)
        if not host:
            continue
        try:
            greeting = await connect(host)
        except (OSError, TimeoutError) as exc:
            reason = f"{clean(host, 80)}: {type(exc).__name__}"
            continue
        return Preflight(True, clean(host, 253), clean(greeting, 120))
    return Preflight(False, reason=reason)
