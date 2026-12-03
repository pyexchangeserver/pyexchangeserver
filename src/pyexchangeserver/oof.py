"""The protocol-independent Out-of-Office (OOF) engine.

Both protocol front-ends write the same shared :class:`~pyexchangeserver.store.OofSettings`
row (EWS SetUserOofSettings, EAS Settings/Oof), so the delivery-time auto-reply
logic and the settings-time bookkeeping live here — a sibling of :mod:`.meetings`
— rather than in either protocol package. Like :mod:`.meetings` this module
imports only :mod:`.content`, :mod:`.store`, and :mod:`.delivery`, never the EAS
or EWS packages, which both import it.

Two surfaces:

* :func:`note_reenabled` — the settings-write bookkeeping the two set paths share
  (bumps the reply-once :attr:`~pyexchangeserver.store.OofSettings.activation_id`).
* :func:`maybe_oof_reply` — the delivery-time engine. It runs a cheapest-first
  predicate chain (settings active? sender present? not a self-send? not
  automatic/bulk mail? in audience? not already replied to?) and, when every
  gate passes, composes and sends exactly one auto-reply per sender per enable
  cycle. Every secondary delivery it makes passes ``hooks=False`` so a reply can
  never re-trigger the hook that invokes it — an OOF-replies-to-OOF loop is a
  release blocker ([RFC 3834] loop suppression).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid, parseaddr
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from .content.headerguard import COMPAT32_POLICY, DEFAULT_POLICY, SMTP_POLICY, parse_headers
from .content.imip import scheduling_method
from .content.mime import ParsedMessage, fit_addresses, header_section
from .delivery import PreparedDelivery, prepare_delivery, store_delivery
from .store import (
    Item,
    ItemProperty,
    Mailbox,
    OofReplyLog,
    OofSettings,
    OofState,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    User,
    session_scope,
    user_by_address,
)
from .store.blobstore import Mime, as_stored
from .store.service import folder_by_role

if TYPE_CHECKING:
    # (imported where it is used: pendingsend loads the submission code, and with it the EAS
    # package, which this module's docstring promises never to load)
    from .pendingsend import ComposeSpec, PendingSend, Turn

logger = logging.getLogger(__name__)

#: The three EAS contact e-mail slots ([MS-ASCNTC]; key format
#: :class:`pyexchangeserver.eas.dataclasses.flat.Field`) an "external known"
#: audience match scans. Kept private here — a general contact/GAL resolver is a
#: separate recorded backlog item, not something this engine should grow into.
_CONTACT_EMAIL_KEYS = (
    "eas:Contacts:Email1Address",
    "eas:Contacts:Email2Address",
    "eas:Contacts:Email3Address",
)


def note_reenabled(
    session: Session, settings: OofSettings, previous_state: OofState | None
) -> None:
    """Bump :attr:`OofSettings.activation_id` when OOF is (re)enabled.

    Called by BOTH set paths after the new state has been applied to
    ``settings`` — EWS ``SetUserOofSettings`` and EAS ``Settings/Oof`` — with
    ``previous_state`` captured before the write. The ``activation_id`` scopes
    the reply-once :class:`~pyexchangeserver.store.OofReplyLog`, so toggling OOF
    off then on resets the ledger and a sender gets a fresh reply per enable
    cycle [MS-OXWOOF].

    Only a DISABLED -> (ENABLED|SCHEDULED) transition bumps: editing the reply
    text or schedule while already enabled, and ENABLED<->SCHEDULED, do NOT
    (reply-once holds for the whole enable cycle). A just-constructed
    ``OofSettings`` still has ``state=None`` in Python (the ``default`` applies
    at INSERT, and the EWS path never flushes before applying), so a ``None``
    previous state counts as DISABLED. On a bump, the now-stale
    ``activation_id <`` ledger rows are purged to keep the table bounded.
    """
    was_disabled = previous_state in (OofState.DISABLED, None)
    if not (was_disabled and settings.state != OofState.DISABLED):
        return
    # `default=0` has not fired yet for a just-created, unflushed row.
    settings.activation_id = (settings.activation_id or 0) + 1
    session.execute(
        delete(OofReplyLog).where(
            OofReplyLog.user_id == settings.user_id,
            OofReplyLog.activation_id < settings.activation_id,
        )
    )


def oof_active(settings: OofSettings, now: datetime | None = None) -> bool:
    """Whether OOF is replying at ``now`` (default: the clock) for ``settings``.

    ENABLED always replies; SCHEDULED replies only inside its window and only
    when both bounds are set (a half-open schedule is treated as inactive rather
    than as open-ended). DISABLED never replies. The clock is read here, as
    ``datetime.now(UTC)``, so a test can patch ``oof.datetime``.
    """
    if settings.state == OofState.ENABLED:
        return True
    if settings.state == OofState.SCHEDULED:
        if settings.start_utc is None or settings.end_utc is None:
            return False
        if now is None:
            now = datetime.now(UTC)
        return settings.start_utc <= now < settings.end_utc
    return False


_oof_active = oof_active


def parse_xs_datetime(text: str) -> datetime | None:
    """xs:dateTime (optional Z or offset, naive = UTC) -> aware UTC, or None when unparsable.

    The one parser EWS ``Duration`` bounds and EAS ``StartTime``/``EndTime`` share
    ([MS-OXWOOF] §2.2.4.5, [MS-ASCMD] 2.2.3.124); surrounding whitespace is ignored.
    """
    try:
        parsed = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


#: "Not given": :func:`save_oof_settings` leaves that column as it is (``None`` is a real value).
UNSET: Any = object()


def save_oof_settings(
    session: Session,
    user_id: int,
    *,
    state: OofState = UNSET,
    start_utc: datetime | None = UNSET,
    end_utc: datetime | None = UNSET,
    internal_reply: str = UNSET,
    internal_body_type: str = UNSET,
    external_reply: str = UNSET,
    external_body_type: str = UNSET,
    external_audience: str = UNSET,
    internal_enabled: bool = UNSET,
) -> OofSettings:
    """Write the user's :class:`OofSettings` row: the tail EWS, EAS and the web Set share.

    Gets or creates the row (flushed on create, so the column defaults are filled), remembers
    its state, assigns only the fields given (``None`` for a bound clears it), then calls
    :func:`note_reenabled`. What each front-end decides to give, and the checks before it,
    stay with that front-end.
    """
    settings = session.get(OofSettings, user_id)
    if settings is None:
        settings = OofSettings(user_id=user_id)
        session.add(settings)
        session.flush()
    previous_state = settings.state
    given = {
        "state": state,
        "start_utc": start_utc,
        "end_utc": end_utc,
        "internal_reply": internal_reply,
        "internal_body_type": internal_body_type,
        "external_reply": external_reply,
        "external_body_type": external_body_type,
        "external_audience": external_audience,
        "internal_enabled": internal_enabled,
    }
    for name, value in given.items():
        if value is not UNSET:
            setattr(settings, name, value)
    note_reenabled(session, settings, previous_state)
    return settings


def _suppresses_auto_reply(raw_mime: bytes, method: str | None = None) -> bool:
    """The seven loop guards ([RFC 3834] §2 and meeting traffic): True means *do not auto-reply*.

    An auto-responder must stay silent toward mail that is itself automatic,
    bulk, or list traffic, a bounce, or that explicitly opts out — otherwise two
    responders (or a responder and a mailing list) ping-pong forever. Only the
    first two of these exist elsewhere in the tree (``smtp/dsn.py`` suppresses a
    bounce-of-a-bounce and Auto-Submitted mail); the remaining four were new
    when this predicate was written and live only here.

    Reused (imported directly, not duplicated) by
    :func:`pyexchangeserver.rules.engine._reply_with_template_item` — the
    ``ServerReplyWithMessage`` inbox-rule action is itself an autoresponder, so
    it needs this module's FULL six-guard chain rather than the rules engine's
    own narrower two-guard :func:`pyexchangeserver.rules.engine._is_auto_generated`
    (forward is a resend of a delivered message, not a manufactured reply, so
    bulk/list mail is still eligible to forward). No cycle results: this
    module's own import of :mod:`pyexchangeserver.delivery` is top-level, but
    ``delivery``'s imports of both this module and
    :mod:`pyexchangeserver.rules.engine` are function-local/lazy, so neither
    module's top-level import chain ever loops back to the other.

    Guards (1)-(6) read the header block alone (a parse of the whole message decodes every
    attachment for six headers). Guard (7) is the message's scheduling method,
    which ``method`` gives when the caller has read it already -- delivery has, from its one walk of
    the calendar parts (:func:`~pyexchangeserver.content.imip.read_calendar`) -- and which is
    read from the message only when no header has answered.
    """
    message = parse_headers(header_section(raw_mime), COMPAT32_POLICY)
    # (1) [RFC 3834] §5: anything already marked auto-generated/auto-replied.
    auto_submitted = message.get("Auto-Submitted")
    if auto_submitted is not None and auto_submitted.strip().lower() != "no":
        return True
    # (2) a delivery/disposition report is itself automatic mail ([RFC 3834] §2).
    if message.get_content_type() == "multipart/report":
        return True
    # (3) the de-facto bulk/list/junk Precedence convention ([RFC 3834] §2).
    precedence = message.get("Precedence")
    if precedence is not None and precedence.strip().lower() in {"bulk", "list", "junk"}:
        return True
    # (4) a null reverse-path (`<>`) marks a bounce/automated envelope
    # ([RFC 3834] §2). The SMTP server writes the envelope sender into the message at final
    # delivery ([RFC 5321] §4.4, smtp.inbound.stamp_return_path), so a simple MTA's bounce, which
    # carries neither Auto-Submitted nor multipart/report, is caught here. A copy no SMTP server
    # received (a copy filed over EWS, a local submission) has no Return-Path, and its ABSENCE
    # must pass — only a literal `<>` triggers.
    return_path = message.get("Return-Path")
    if return_path is not None and return_path.strip() == "<>":
        return True
    # (5) an explicit opt-out naming ALL or OOF ([MS-OXCMAIL] §2.1.3.2.20),
    # comma-tolerant and case-insensitive.
    suppress = message.get("X-Auto-Response-Suppress")
    if suppress is not None:
        tokens = {token.strip().lower() for token in suppress.split(",")}
        if "all" in tokens or "oof" in tokens:
            return True
    # (6) any List-Id marks mailing-list traffic ([RFC 3834] §2 / [RFC 2919]).
    if message.get("List-Id") is not None:
        return True
    # (7) meeting traffic -- an iMIP REQUEST, REPLY, CANCEL, COUNTER ... -- is answered by the
    # calendar, never by an auto-reply: Exchange sends an OOF for
    # IPM.Note mail only, and otherwise each RSVP an attendee sends the organizer would draw an
    # "Automatic reply" back to that attendee. Read off the calendar part itself, so a scheduling
    # message that filed as plain mail (an attendee's forward) is held back too.
    return bool(scheduling_method(raw_mime) if method is None else method)


#: Local parts that name the system, not a person, and the list-manager forms
#: ([RFC 3834] §2 / §4.1: an auto-responder stays silent toward them; a reply to a bounce address
#: only ever makes another bounce).
_SYSTEM_LOCAL_PARTS = frozenset({"mailer-daemon", "postmaster"})


def _is_system_sender(address: str) -> bool:
    """Whether ``address`` is a MAILER-DAEMON / postmaster / list-owner address, not a person."""
    local = address.rsplit("@", 1)[0].strip().lower()
    return (
        local in _SYSTEM_LOCAL_PARTS
        or local.startswith(("owner-", "bounce-", "bounces-"))
        or local.endswith(("-request", "-owner", "-bounces"))
    )


def _sender_in_contacts(session: Session, mailbox: Mailbox, sender_address: str) -> bool:
    """Whether ``sender_address`` appears in the owner's Contacts.

    Backs the external "known" audience: scans the owner mailbox's
    ``IPM.Contact`` items for any stored Email1/2/3Address whose parsed address
    matches, case-folded. Deliberately narrow — a GAL/contact-resolution utility
    is out of scope for this engine (separate backlog item).
    """
    target = sender_address.lower()
    values = session.scalars(
        select(ItemProperty.value_text)
        .join(Item, Item.id == ItemProperty.item_id)
        .where(
            Item.mailbox_id == mailbox.id,
            Item.message_class == "IPM.Contact",
            ItemProperty.prop_key.in_(_CONTACT_EMAIL_KEYS),
        )
    )
    for value in values:
        if not value:
            continue
        _, address = parseaddr(value)
        if address and address.lower() == target:
            return True
    return False


def build_oof_reply(
    *,
    owner_address: str,
    to_address: str,
    subject: str,
    original_message_id: str | None,
    reply_text: str,
    body_type: str,
) -> bytes:
    """Compose the auto-reply MIME.

    From is the owner's primary address, To the original sender; the subject is
    prefixed ``Automatic reply:``; ``In-Reply-To`` AND ``References`` thread it
    under the original ([RFC 5322]); ``Auto-Submitted: auto-replied`` +
    ``X-Auto-Response-Suppress: All`` mark it non-answerable ([RFC 3834] §5 /
    [MS-OXCMAIL]). The body carries the selected reply in its stored format
    (TEXT -> ``text/plain``, HTML -> ``text/html``, utf-8).

    Stamp precedent is ``smtp/dsn.py``, with two deviations: ``References`` is
    added alongside ``In-Reply-To`` (a full thread reference, not just the
    parent), and — unlike a DSN — NO ``Return-Path: <>`` is stamped. A null
    reverse-path would trip external MTAs' bounce handling and our own guard (4)
    on the external round-trip; loop safety here rides ``Auto-Submitted`` alone.
    Serialized with the SMTP policy (CRLF) so the external relay ships it verbatim.
    """
    domain = owner_address.split("@", 1)[1] if "@" in owner_address else "localhost"
    message = EmailMessage(policy=DEFAULT_POLICY)
    message["From"] = owner_address
    message["To"] = to_address
    fit_addresses(message)
    message["Subject"] = f"Automatic reply: {subject}"
    message["Date"] = format_datetime(datetime.now(UTC))
    message["Message-ID"] = make_msgid(domain=domain)
    if original_message_id:
        message["In-Reply-To"] = original_message_id
        message["References"] = original_message_id
    message["Auto-Submitted"] = "auto-replied"
    message["X-Auto-Response-Suppress"] = "All"
    subtype = "html" if body_type.upper() == "HTML" else "plain"
    message.set_content(reply_text, subtype=subtype, charset="utf-8")
    written_under: Any = SMTP_POLICY
    if getattr(message.policy, "utf8", False):
        written_under = SMTP_POLICY.clone(utf8=True)  # (an internationalised address, RFC 6531)
    return message.as_bytes(policy=written_under)


def maybe_oof_reply(
    session: Session,
    mailbox: Mailbox,
    raw_mime: bytes,
    parsed: ParsedMessage,
    suppressed: bool | None = None,
    record: list[PendingSend] | None = None,
    item_id: int = 0,
) -> list[tuple[int, int]]:
    """Send at most one OOF auto-reply for a message just delivered to ``mailbox``.

    Returns the wake keys (``(mailbox_id, folder_fid)`` — the
    :data:`pyexchangeserver.eas.notify.Key` shape, typed as plain tuples so the
    delivery layer keeps its no-EAS-imports stance) for any local delivery this
    made, so a waiting Ping/IDLE on the recipient fires; empty when nothing was
    sent. A cheapest-first predicate chain drops out early:

    #. OOF settings absent or not active (DISABLED, or SCHEDULED outside window);
    #. no From to reply to;
    #. self-send (the From canonicalizes to the owner) — never answer yourself;
    #. automatic/bulk/list/bounce mail and meeting traffic ([RFC 3834] §2,
       :func:`_suppresses_auto_reply`), or a MAILER-DAEMON / list-owner sender;
    #. sender not in the active audience (internal off/blank, external none/
       unknown/blank);
    #. already replied to this sender in this activation cycle (reply-once).

    When every gate passes it composes the reply and either delivers it into a
    LOCAL sender's Inbox (``hooks=False`` so the reply itself never re-triggers
    this engine — loop safety, [RFC 3834]) or queues an
    :class:`~pyexchangeserver.store.OutboundMessage` for the relay to ship to an
    external sender. The reply-once row is inserted in the same transaction; the
    caller's SAVEPOINT makes the whole thing all-or-nothing (a duplicate under
    the ``uq_oof_reply_log`` UNIQUE rolls that savepoint back rather than failing
    the delivery).

    ``suppressed`` is the answer :func:`_suppresses_auto_reply` gives for ``raw_mime``, when the
    caller has it already: delivery works it out once with the rest of its reading of the message
    (:func:`pyexchangeserver.delivery.prepare_delivery`) and passes it, so this engine reads nothing
    of the message again. ``None`` asks the guards now, as every other caller does.

    **Decided here, composed after the commit**. Everything above is
    decided in the delivery's transaction, against its state: whether a reply is due, the loop
    guards, and the once-per-sender record, which is written here, so that a second delivery from
    the same sender -- the next one in the queue for the write lock, or a retry -- finds it and
    sends no second reply. The reply itself holds the owner's OOF text, which Settings Set stores
    at any size (the lock was held for about 0.1 s a MiB), so a delivery whose caller composes
    after its commit passes ``record``: the list the reply's :class:`PendingSend` is appended to
    (:func:`~pyexchangeserver.pendingsend.record_send`, a ``composing`` outbound row naming who it
    is to and which of the two texts it carries), and nothing is composed, delivered or queued
    here. ``item_id`` is the delivered message's id, kept in the row to say where the reply came
    from. Without ``record`` the reply is composed and stored here, as it always was.
    """
    settings = session.get(OofSettings, mailbox.owner_user_id)
    if settings is None or not oof_active(settings):
        return []

    if parsed.sender is None or not parsed.sender.address:
        return []
    sender_address = parsed.sender.address

    # Self-send guard: canonicalize via user_by_address (primary OR alias,
    # case-folded), never raw string equality — an alias of the owner is still
    # the owner and must not draw a reply.
    sender_user = user_by_address(session, sender_address)
    if sender_user is not None and sender_user.id == mailbox.owner_user_id:
        return []

    if _is_system_sender(sender_address) or (
        _suppresses_auto_reply(raw_mime) if suppressed is None else suppressed
    ):
        return []

    # Audience filter. A resolvable local sender takes the internal path; anyone
    # else is external and gated by external_audience.
    if sender_user is not None:
        if not (settings.internal_enabled and settings.internal_reply.strip()):
            return []
        reply_text = settings.internal_reply
        body_type = settings.internal_body_type
        internal = True
    else:
        if settings.external_audience == "none":
            return []
        if settings.external_audience == "known" and not _sender_in_contacts(
            session, mailbox, sender_address
        ):
            return []
        if not settings.external_reply.strip():
            return []
        reply_text = settings.external_reply
        body_type = settings.external_body_type
        internal = False

    # Reply-once, keyed per-address (header-From reality — a local sender rotating
    # between primary and alias draws one reply per address; the self-send guard
    # above still canonicalizes identity). Autoflush makes a second delivery in the
    # same transaction see this insert. The UNIQUE constraint is belt-and-braces
    # for concurrent writers; the caller's SAVEPOINT catches the IntegrityError.
    sender_key = sender_address.lower()
    already_replied = session.scalar(
        select(OofReplyLog.id).where(
            OofReplyLog.user_id == mailbox.owner_user_id,
            OofReplyLog.activation_id == settings.activation_id,
            OofReplyLog.sender == sender_key,
        )
    )
    if already_replied is not None:
        return []
    session.add(
        OofReplyLog(
            user_id=mailbox.owner_user_id,
            activation_id=settings.activation_id,
            sender=sender_key,
        )
    )

    owner_address = mailbox.owner.primary_address
    if record is not None:
        # The decision is made, and the once-per-sender record is written: composing the reply,
        # with a text of any size, waits for the commit. The row holds
        # who it is to and which of the two texts it carries; the text is read when it is composed.
        from .pendingsend import PendingAction, record_send  # lazy: see the import guard above

        record.append(
            record_send(
                session,
                mailbox,
                action=PendingAction.OOF_REPLY,
                recipients=[sender_address],
                item_id=item_id,
                envelope_from=owner_address,
                detail={
                    "internal": internal,
                    "subject": parsed.subject,
                    "message_id": parsed.internet_message_id,
                },
                weight=len(reply_text),
            )
        )
        logger.debug("OOF auto-reply for %s -> %s recorded", owner_address, sender_address)
        return []
    reply = build_oof_reply(
        owner_address=owner_address,
        to_address=sender_address,
        subject=parsed.subject,
        original_message_id=parsed.internet_message_id,
        reply_text=reply_text,
        body_type=body_type,
    )
    logger.debug("OOF auto-reply for %s -> %s", owner_address, sender_address)
    keys, _went = file_oof_reply(session, mailbox, sender_user, sender_address, reply, None)
    return keys


def file_oof_reply(
    session: Session,
    mailbox: Mailbox,
    sender_user: User | None,
    sender_address: str,
    reply: bytes,
    reading: PreparedDelivery | None,
    *,
    row: OutboundMessage | None = None,
    mime: Mime | None = None,
) -> tuple[list[tuple[int, int]], str]:
    """Store or queue the composed OOF ``reply`` to ``sender_address``: the wake keys of the local
    delivery it made (none for an external sender), and where it went, in words.

    A local sender (``sender_user``) is delivered straight into his Inbox -- no smarthost
    round-trip -- with ``hooks=False``: a secondary, server-generated delivery, so the delivery-time
    hook never re-enters this engine on the reply (loop safety). Anyone else is queued for the
    relay exactly like a client submission. ``reading`` is the reply's reading when the caller made
    it (the copy is stored from it). ``row`` is the ``composing`` row a transaction recorded
    (:func:`maybe_oof_reply`): it is the queued message, or is deleted when the reply was delivered
    here (a local sender leaves nothing in the queue, as he never did). ``mime`` is the reply cut
    and its body hashed when it was composed: the copy and the queued
    row are given it, and nothing is hashed in the transaction.
    """
    if sender_user is not None:
        sender_mailbox = sender_user.mailbox
        if sender_mailbox is None:  # pragma: no cover - a provisioned user has a mailbox
            return [], "dropped"
        inbox = folder_by_role(session, sender_mailbox.id, SpecialFolder.INBOX)
        if inbox is None:  # pragma: no cover - default folders always exist
            return [], "dropped"
        store_delivery(
            session,
            sender_mailbox,
            reading if reading is not None else prepare_delivery(reply, mime=mime),
            hooks=False,
        )
        if row is not None:
            session.delete(row)
        return [(sender_mailbox.id, inbox.fid)], "delivered locally"
    # External: queue for the relay exactly like a client submission. Conscious
    # deviation from [RFC 3834] §3.3's null-envelope-sender SHOULD — SES refuses
    # MAIL FROM:<>, so the envelope sender is the owner's real address and loop
    # safety rides Auto-Submitted instead (our own engine skips it via guard (1),
    # and a bounced reply never NDRs because build_dsn suppresses on it).
    owner_address = mailbox.owner.primary_address
    if mime is None and reading is not None:
        mime = reading.carried.mime
    queued = as_stored(reply, mime)
    if row is None:
        session.add(
            OutboundMessage(
                mailbox_id=mailbox.id,
                client_id=None,
                device_id=None,
                envelope_from=owner_address,
                envelope_to=json.dumps([sender_address]),
                mime_blob=queued,
                state=OutboundState.QUEUED,
                next_attempt_at=datetime.now(UTC),
            )
        )
    else:
        row.envelope_from = owner_address
        row.envelope_to = json.dumps([sender_address])
        row.mime_blob = queued
        row.state = OutboundState.QUEUED
        row.next_attempt_at = datetime.now(UTC)
        row.attempts = 0
        row.last_error = None  # (what an earlier claim met is not the relay's)
    return [], "queued for relay"


# --------------------------------------------------------------------------- #
# A reply recorded in a delivery and composed after it
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ComposedReply:
    """A recorded OOF reply, composed: the message and, for a local sender, its reading. ``mime`` is
    the message cut and its body hashed when it was composed."""

    reply: bytes
    reading: PreparedDelivery | None
    mime: Mime | None = None


def weigh_recorded_reply(
    reader: sessionmaker[Session], spec: ComposeSpec, mailbox_id: int | None
) -> int | None:
    """The length of the OOF text a recorded reply carries, in characters, or None when there is
    none: what the large-message slot is sized by before the text is read."""
    internal = bool((spec.detail or {}).get("internal"))
    column = OofSettings.internal_reply if internal else OofSettings.external_reply
    with session_scope(reader) as db:
        mailbox = db.get(Mailbox, mailbox_id) if mailbox_id is not None else None
        if mailbox is None:
            return None
        length = db.scalar(
            select(func.length(column)).where(OofSettings.user_id == mailbox.owner_user_id)
        )
    return None if length is None else int(length)


def compose_recorded_reply(
    reader: sessionmaker[Session], spec: ComposeSpec, mailbox_id: int | None
) -> ComposedReply:
    """The reply a delivery recorded, composed after its commit, from the OOF text as it is now.

    Whether a reply was due was decided in the delivery's transaction (the settings were active,
    the sender in the audience, the loop guards passed, the once-per-sender record written) and is
    not decided again: a text that is changed meanwhile is the text that goes, and a text that is
    blank or gone (the user removed the settings) sends nothing, as a blank text never sent
    anything. Raises :class:`~pyexchangeserver.pendingsend.GoneError` for those."""
    detail = spec.detail or {}
    internal = bool(detail.get("internal"))
    sender_address = spec.recipients[0]
    with session_scope(reader) as db:
        mailbox = db.get(Mailbox, mailbox_id) if mailbox_id is not None else None
        if mailbox is None:
            raise _gone("the mailbox is gone")
        settings = db.get(OofSettings, mailbox.owner_user_id)
        if settings is None:
            raise _gone("the OOF settings are gone")
        if internal:
            reply_text, body_type = settings.internal_reply, settings.internal_body_type
        else:
            reply_text, body_type = settings.external_reply, settings.external_body_type
        if not reply_text.strip():
            raise _gone("the OOF text is empty")
        owner_address = mailbox.owner.primary_address
        local = user_by_address(db, sender_address) is not None
    reply = build_oof_reply(
        owner_address=owner_address,
        to_address=sender_address,
        subject=detail.get("subject") or "",
        original_message_id=detail.get("message_id"),
        reply_text=reply_text,
        body_type=body_type,
    )
    mime = Mime(reply)
    return ComposedReply(reply, prepare_delivery(reply, mime=mime) if local else None, mime)


def fill_recorded_reply(turn: Turn, spec: ComposeSpec, composed: ComposedReply) -> str:
    """The write transaction at the end of a recorded reply: delivered to a local sender (the row
    is deleted) or the queued message for an external one (:func:`file_oof_reply`). Who is local
    is worked out again here."""
    with turn() as (db, row):
        mailbox = db.get(Mailbox, row.mailbox_id) if row.mailbox_id is not None else None
        if mailbox is None:
            raise _gone("the mailbox is gone")
        sender_address = spec.recipients[0]
        sender_user = user_by_address(db, sender_address)
        if sender_user is not None and composed.reading is None:
            logger.info(
                "An OOF reply is read again inside its transaction: "
                "its recipient became local since it was composed"
            )
        _keys, went = file_oof_reply(
            db,
            mailbox,
            sender_user,
            sender_address,
            composed.reply,
            composed.reading,
            row=row,
            mime=composed.mime,
        )
        if went == "queued for relay":
            from .pendingsend import ComposeSpec  # lazy: see the import guard above

            row.compose_spec = ComposeSpec(
                spec.action, spec.recipients, spec.item_id, spec.token
            ).dumps()
        elif went == "dropped":  # (nothing is stored, so nothing is left to compose)
            db.delete(row)
        return went


def _gone(reason: str) -> Exception:
    """What the source of a recorded reply being gone is, to the claimer that composes it (the row
    ends ``failed`` with ``reason``): :class:`~pyexchangeserver.pendingsend.GoneError`."""
    from .pendingsend import GoneError  # lazy: see the import guard above

    return GoneError(reason)
