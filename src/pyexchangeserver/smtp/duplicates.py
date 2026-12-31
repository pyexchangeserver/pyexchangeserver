"""Recognising a re-delivery of a message the mailbox already holds.

An SMTP sender that timed out waiting for our reply to DATA, or lost the connection after we had
filed the message, sends it again; we answer 250 the second time and, without this, file it a
second time. Exchange suppresses such a re-delivery. The rule here is deliberately narrow, so that
no message that is genuinely new can ever be taken for one:

* the SAME mailbox -- an alias or a list expansion that delivers to one mailbox twice in one
  transaction is already folded into one delivery by the handler; two mailboxes each keep their own
  copy;
* the SAME Message-ID, within a bounded window (:data:`DUPLICATE_WINDOW`);
* the SAME content -- a digest of the whole message apart from the trace headers each hop adds
  (:func:`content_digest`) -- so two different messages that happen to reuse a Message-ID (a
  calendar update re-sent under the one id, a mailer that does not mint unique ids) are both
  delivered;
* the earlier copy is mail that was RECEIVED (Inbox, Junk, Deleted Items or a folder of the user's
  own), never a Sent or Draft copy: mail one sends to oneself arrives with the Message-ID of the
  Sent copy and is a delivery in its own right.

Nothing here needs a column of its own: the stored message carries everything compared.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..content.conversation import message_id
from ..content.headerguard import message_id_cut_short, parse_headers
from ..content.headers import (
    group_header_lines,
    header_block_bounds,
    header_group_name,
    split_header_lines,
)
from ..content.mime import defang_headers, header_section
from ..store import Folder, Item, Mailbox, SpecialFolder

logger = logging.getLogger(__name__)

#: How long after a delivery the same message is still taken for its retry. A sender's first retry
#: comes minutes after a lost acknowledgement (Postfix's minimal backoff is 5 minutes, Exim's first
#: retry 15), later ones at growing intervals; the identical Message-ID and content make the longer
#: window safe.
DUPLICATE_WINDOW = timedelta(hours=1)

#: Header fields that differ between two deliveries of one message: the trace each hop writes and
#: the verdicts each receiver stamps. They are left out of the digest, so a retry that comes back
#: through another relay, or this server's own stamps on the stored copy, still compare equal.
_VOLATILE_HEADERS = frozenset(
    {
        b"received",
        b"return-path",
        b"authentication-results",
        b"x-received",
        b"delivered-to",
        b"x-original-to",
        b"x-envelope-to",
    }
)
_VOLATILE_PREFIXES = (b"x-spam", b"arc-")

#: Folders whose items arrived by delivery (Sent, Drafts and the PIM folders are not).
_RECEIVED_ROLES = (SpecialFolder.INBOX.value, SpecialFolder.JUNK.value, SpecialFolder.DELETED.value)


def message_id_of(content: bytes) -> str | None:
    """The Message-ID header exactly as the store keeps it (``<id@host>``), or None."""
    return next(iter(message_ids_of(content)), None)


def message_ids_of(content: bytes) -> tuple[str, ...]:
    """The ids ``content`` may be stored under: its Message-ID as the store keeps it
    (:func:`~pyexchangeserver.content.conversation.message_id`, of the headers as
    :func:`~pyexchangeserver.content.mime.parse_message` reads them), then what a version up to
    0.1.7 stored for the same field, where that is something else
    (:func:`~pyexchangeserver.content.headerguard.message_id_cut_short`): a retry may follow a
    first copy that such a version filed. Empty for a message with no id."""
    try:
        head = parse_headers(defang_headers(header_section(content)))
        found = message_id(str(head["message-id"] or ""))
        if found is None:
            return ()
        before = message_id_cut_short(head)
    except Exception:  # noqa: BLE001 - a header that cannot be read is a message with no id
        return ()
    return tuple(dict.fromkeys(text for text in (found, before, before.strip()) if text))


def content_digest(content: bytes) -> str:
    """A digest of ``content`` that ignores the trace headers (see :data:`_VOLATILE_HEADERS`).

    Every other header and the whole body count, byte for byte: only a message that is in fact
    the same message compares equal. The body is hashed where it lies, not copied out of
    ``content`` first (that was one more copy of the message for every delivery with a Message-ID
    the mailbox had seen, made under the delivery lock).
    """
    return _digest(content, b"")


def _digest(first: bytes, rest: bytes | memoryview) -> str:
    """:func:`content_digest` of the message ``first + rest``, where the header block ends inside
    ``first`` (or ``first`` has none, and ``rest`` is empty): the pieces of a message that is held
    as its header block and a view of its body (``smtp.inbound.SplitMessage``)."""
    block_end, sep_end = header_block_bounds(first)
    digest = hashlib.sha256()
    for group in group_header_lines(split_header_lines(first[:block_end])):
        name = header_group_name(group).lower()
        if name in _VOLATILE_HEADERS or name.startswith(_VOLATILE_PREFIXES):
            continue
        digest.update(b"".join(group))
    digest.update(first[block_end:sep_end])
    digest.update(memoryview(first)[sep_end:])
    digest.update(rest)
    return digest.hexdigest()


class Fingerprint:
    """One inbound message's Message-ID and (computed on first use) content digest.

    Made of a message's bytes, or of its two pieces (:meth:`of_parts`): the header block with its
    separator, which holds the Message-ID, and the body, which is hashed where it lies, on first
    use or when :meth:`settle` is called, and held only by reference until then."""

    def __init__(self, content: bytes) -> None:
        self._first = content
        self._rest: bytes | memoryview = b""
        #: what a copy of the message is looked up by (:func:`message_ids_of`)
        self.message_ids = message_ids_of(content)
        self.message_id = next(iter(self.message_ids), None)
        self._digest: str | None = None

    @classmethod
    def of_parts(cls, head: bytes, body: bytes | memoryview) -> Fingerprint:
        """The fingerprint of the message ``head + body`` where the header block ends inside
        ``head``: the same as ``Fingerprint(head + body)``, with nothing copied."""
        made = cls(head)
        made._rest = body
        return made

    @property
    def digest(self) -> str:
        if self._digest is None:
            self._digest = _digest(self._first, self._rest)
            self._first, self._rest = b"", b""  # (the message is not needed again)
        return self._digest

    def settle(self) -> None:
        """Take the digest now and let go of the message: this holds no part of it afterwards.

        The digest was taken on first use, under the delivery lock, and only when the mailbox held
        a message with the same Message-ID. A delivery that is about to let go of the message it
        received (and keep the one it stores) takes it first, outside the lock: a fingerprint
        that is read later would otherwise hold a view of the original, and keep it alive."""
        _ = self.digest


def already_delivered(
    session: Session,
    mailbox: Mailbox,
    fingerprint: Fingerprint,
    *,
    now: datetime | None = None,
) -> bool:
    """Whether ``mailbox`` received this very message within :data:`DUPLICATE_WINDOW`."""
    if not fingerprint.message_ids:
        return False  # nothing to recognise it by
    cutoff = (now or datetime.now(UTC)) - DUPLICATE_WINDOW
    held = session.scalars(
        select(Item.id)
        .join(Folder, Item.folder_id == Folder.id)
        .where(
            Item.mailbox_id == mailbox.id,
            Item.internet_message_id.in_(fingerprint.message_ids),
            Item.created_at >= cutoff,
            or_(Folder.special_role.is_(None), Folder.special_role.in_(_RECEIVED_ROLES)),
        )
    ).all()
    return any(_stored_digest(session, item_id) == fingerprint.digest for item_id in held)


def _stored_digest(session: Session, item_id: int) -> str | None:
    """:func:`content_digest` of the message stored in the item with this ``id`` (``None``: it has
    none), read from the store as its two parts and put on no instance.

    The stored header block is a prefix of the message and is the message's own block only when it
    ends at a boundary :func:`header_block_bounds` finds first (a block that dkimpy cuts earlier, or
    a message with an oversize block, has an empty or shorter head): then the two parts are hashed
    as they lie, without the copy that joining them makes. Otherwise the message is joined."""
    parts = Item.mime_blob.read_parts(session, item_id)
    if parts is None:
        return None
    head, body = parts
    if body and head.endswith((b"\r\n\r\n", b"\n\n")):
        return _digest(head, body)
    return content_digest(head + body if body else head)
