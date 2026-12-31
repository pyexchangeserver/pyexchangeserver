"""The message response objects of CreateItem: ReplyToItem, ReplyAllToItem, ForwardItem.

[MS-OXWSCORE] 2.2.4.44 SmartResponseBaseType / 2.2.4.45 SmartResponseType: the client names the
message it answers (t:ReferenceItemId) and what it wants to add (t:Subject, t:Body or
t:NewBodyContent, recipients); the SERVER builds the message -- the Re: / FW: subject, the quoted
original under the new text, the threading headers, the recipients a reply implies, the original's
attachments on a forward -- and saves or sends it per MessageDisposition. Outlook for Mac, the
EWS Managed API (``Reply()`` / ``Forward()``) and exchangelib (``reply()`` / ``forward()``) all
work this way; Apple Mail composes MIME instead and never uses them.

:func:`compose_response` only COMPOSES (MIME bytes + the SMTP envelope); filing and sending go
through CreateItem's ordinary disposition path.

A response is composed before the write transaction opens, from plain
data and with no session: :func:`build_response` is :func:`compose_response` over the three things
it asks of the request (who the caller may send as, the caller's own addresses, and the message
answered), and :class:`ResponseSource` is the message answered as the read of a short session finds
it, which :func:`response_original` makes into the transient item the composer reads. The message
answered is weighed from its columns (:func:`response_size`) before it is read, so that a send takes
its large-message slot first.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime
from html import escape
from xml.etree.ElementTree import Element

from sqlalchemy.orm import Session

from ..compose import (
    AttachedFiles,
    format_address,
    header_safe,
    message_references,
    write_receipt_header,
)
from ..content.conversation import message_id_tokens, thread_topic
from ..content.headerguard import DEFAULT_POLICY
from ..content.mime import fit_addresses, readable_address
from ..content.textconv import html_to_text, text_to_html
from ..meetings import own_addresses
from ..outgoing import DraftSizes, DraftSnapshot, draft_from_snapshot, read_draft_snapshot
from ..store import Attachment, Item, Recipient, RecipientType
from .messagefields import InvalidRecipientsError, mailbox_rows, single_mailbox_row
from .operations.base import EwsContext
from .serializers import is_message_class
from .soap import first_child

#: Element -> (subject prefix, whether it answers to the sender, whether it carries the
#: original's attachments).
_KINDS: dict[str, tuple[str, str]] = {
    "ReplyToItem": ("RE: ", "reply"),
    "ReplyAllToItem": ("RE: ", "replyall"),
    "ForwardItem": ("FW: ", "forward"),
}
RESPONSE_ELEMENTS = frozenset(_KINDS)


class ResponseRefusedError(Exception):
    """The response cannot be built; ``code`` is the response code to answer with."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(slots=True)
class ComposedResponse:
    """A built response: the message and the addresses it is to be delivered to."""

    raw: bytes
    envelope: list[str]


def _addresses(rows: list[Recipient]) -> list[tuple[str, str]]:
    return [(row.display_name or "", row.email_address) for row in rows if row.email_address]


def _rows(item: Item, kind: RecipientType) -> list[Recipient]:
    return [r for r in item.recipients if r.recipient_type == kind]


def _without(pairs: list[tuple[str, str]], excluded: frozenset[str]) -> list[tuple[str, str]]:
    """``pairs`` without the excluded addresses and without duplicates, in order."""
    seen: set[str] = set(excluded)
    kept: list[tuple[str, str]] = []
    for name, address in pairs:
        key = address.strip().lower()
        if key not in seen:
            seen.add(key)
            kept.append((name, address))
    return kept


def _given(element: Element, tag: str, kind: RecipientType) -> list[tuple[str, str]] | None:
    """The recipients the client listed under ``tag`` (None when it listed none)."""
    node = first_child(element, tag)
    if node is None:
        return None
    try:
        return _addresses(mailbox_rows(node, kind, strict=True))
    except InvalidRecipientsError as exc:
        raise ResponseRefusedError("ErrorInvalidRecipients") from exc


def _reply_target(original: Item) -> list[tuple[str, str]]:
    """Who an answer to ``original`` goes to: its Reply-To, else its sender."""
    return _addresses(_rows(original, RecipientType.REPLY_TO)) or _addresses(
        _rows(original, RecipientType.ORIG)
    )


def _header_block(original: Item) -> list[tuple[str, str]]:
    """The From / Sent / To / Cc / Subject lines that introduce the quoted original."""

    def joined(kind: RecipientType) -> str:
        return "; ".join(
            readable_address(header_safe(name), address)
            for name, address in _addresses(_rows(original, kind))
        )

    sent = original.date_sent or original.date_received
    lines = [("From", joined(RecipientType.ORIG))]
    if sent is not None:
        lines.append(("Sent", format_datetime(sent)))
    lines.append(("To", joined(RecipientType.TO)))
    if _rows(original, RecipientType.CC):
        lines.append(("Cc", joined(RecipientType.CC)))
    lines.append(("Subject", original.subject or ""))
    return [(label, value) for label, value in lines if value or label in ("From", "Subject")]


_BODY_ELEMENT = re.compile(r"<body\b[^>]*>(.*)</body\s*>", re.IGNORECASE | re.DOTALL)


def _html_inner(markup: str) -> str:
    """The content of a document's <body> (the markup itself when it has none)."""
    found = _BODY_ELEMENT.search(markup)
    return found.group(1) if found is not None else markup


def _body_content(element: Element, tag: str) -> tuple[str, bool] | None:
    """``(text, is_html)`` of a t:BodyType child, or None when the client sent none."""
    node = first_child(element, tag)
    if node is None:
        return None
    return node.text or "", node.get("BodyType") == "HTML"


def _compose_body(element: Element, original: Item) -> tuple[str, bool]:
    """The response's body: ``(text, is_html)``.

    A t:Body is the whole body as the client wrote it. Otherwise the new text (t:NewBodyContent,
    possibly none) comes first and the original follows under its header block -- as HTML when
    either the new text or the original is HTML, plain text otherwise.
    """
    whole = _body_content(element, "Body")
    if whole is not None:
        return whole
    fresh = _body_content(element, "NewBodyContent") or ("", False)
    original_html = original.native_body_type == 2
    block = _header_block(original)
    if fresh[1] or original_html:
        new_html = fresh[0] if fresh[1] else text_to_html(fresh[0])
        quoted = (
            _html_inner(original.body or "") if original_html else text_to_html(original.body or "")
        )
        header = "<br>".join(f"<b>{escape(label)}:</b> {escape(value)}" for label, value in block)
        markup = f"<html><body>{new_html}<hr><div>{header}</div><br>{quoted}</body></html>"
        return markup, True
    original_text = html_to_text(original.body or "") if original_html else (original.body or "")
    header_text = "\n".join(f"{label}: {value}" for label, value in block)
    parts = [fresh[0].rstrip(), "-----Original Message-----", header_text, "", original_text]
    return "\n".join(part for part in parts if part is not None).lstrip("\n"), False


def _forwarded_attachments(original: Item) -> list[Attachment]:
    """The original's attachment rows by ordinal (a forward carries its files).

    The rows themselves, not copies. Nothing reads them but the composer, and it reads each file's
    bytes when it comes to encode it (with SQLite's blob I/O when the row does not hold them, one
    row at a time) and leaves the row as it found it. The copies this used to make were given every
    row's bytes (``row.content`` loaded them all onto the original's rows, which kept them until
    the session ended).
    """
    return sorted(original.attachments, key=lambda a: a.attach_number)


def _recipients(
    element: Element, mode: str, original: Item, own: frozenset[str]
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]]]:
    """``(to, cc, bcc)`` of a response: what the client listed, and for a reply what it implies.

    Raises :class:`ResponseRefusedError` (ErrorInvalidRecipients) for a mailbox without an
    address. ``own`` is the caller's own addresses (lower-cased), left out of what a reply
    implies."""
    to = _given(element, "ToRecipients", RecipientType.TO)
    cc = _given(element, "CcRecipients", RecipientType.CC)
    bcc = _given(element, "BccRecipients", RecipientType.BCC) or []
    if mode != "forward":
        answer_to = _reply_target(original)
        if all(address.strip().lower() in own for _, address in answer_to):
            # Answering a message one sent oneself goes to whoever it was sent to.
            answer_to = _addresses(_rows(original, RecipientType.TO))
        if to is None:
            # What a reply implies, without the caller; what the client lists is taken as listed.
            wanted = answer_to
            if mode == "replyall":
                wanted = wanted + _addresses(_rows(original, RecipientType.TO))
            to = _without(wanted, own)
        else:
            to = _without(to, frozenset())
        if cc is None:
            implied = _addresses(_rows(original, RecipientType.CC)) if mode == "replyall" else []
            cc = _without(implied, own | {address.strip().lower() for _, address in to})
        else:
            cc = _without(cc, frozenset())
    else:
        to, cc = _without(to or [], frozenset()), _without(cc or [], frozenset())
    return to, cc, bcc


def response_envelope(
    element: Element, name: str, original: Item, own: frozenset[str]
) -> list[str]:
    """The addresses :func:`build_response` would deliver the response to, worked out without
    composing it: what a send asks before it knows whether a copy of the message will be stored
    (a recipient with a mailbox here). Raises what :func:`build_response` raises for them."""
    to, cc, bcc = _recipients(element, _KINDS[name][1], original, own)
    return [address for _, address in _without(to + cc + bcc, frozenset())]


def build_response(
    send_identity: Callable[[str | None], tuple[str, str | None]],
    own: frozenset[str],
    element: Element,
    name: str,
    original: Item,
) -> ComposedResponse:
    """Build the message a ReplyToItem / ReplyAllToItem / ForwardItem asks for.

    ``original`` is the message t:ReferenceItemId names: an item of the store, or the transient
    one :func:`response_original` makes of a read of it. ``send_identity`` answers who the message
    may be from (:meth:`~pyexchangeserver.ews.access.AccessContext.send_identity`, or the same
    decision over facts read in advance, :class:`~pyexchangeserver.ews.access.EwsSendIdentity`),
    and ``own`` are the caller's own addresses (:func:`~pyexchangeserver.meetings.own_addresses`).
    Raises :class:`ResponseRefusedError` (ErrorInvalidReferenceItem for something that is not a
    message, ErrorInvalidRecipients for a mailbox without an address) and
    :class:`~pyexchangeserver.ews.access.SendIdentityError` for a From the caller may not assert.
    """
    prefix, mode = _KINDS[name]
    if not is_message_class(original.message_class):
        raise ResponseRefusedError("ErrorInvalidReferenceItem")
    requested_from = None
    from_el = first_child(element, "From")
    if from_el is not None:
        rows = single_mailbox_row(from_el, RecipientType.ORIG)
        if rows:
            requested_from = format_address(rows[0].display_name or "", rows[0].email_address)
    from_address, sender_address = send_identity(requested_from)

    to, cc, bcc = _recipients(element, mode, original, own)

    composed = EmailMessage(policy=DEFAULT_POLICY)
    composed["From"] = from_address
    if sender_address is not None:
        composed["Sender"] = sender_address
    if to:
        composed["To"] = ", ".join(format_address(header_safe(n), a) for n, a in to)
    if cc:
        composed["Cc"] = ", ".join(format_address(header_safe(n), a) for n, a in cc)
    subject_el = first_child(element, "Subject")
    subject = (subject_el.text or "").strip() if subject_el is not None else ""
    composed["Subject"] = header_safe(subject or prefix + thread_topic(original.subject or ""))
    if mode != "forward":
        # RFC 5322 3.6.4: a reply names the message it answers and extends its thread.
        replied = message_id_tokens(original.internet_message_id)
        thread = message_id_tokens(message_references(original), original.internet_message_id)
        if replied:
            composed["In-Reply-To"] = replied[-1]
        if thread:
            composed["References"] = " ".join(thread)
    receipt = first_child(element, "IsReadReceiptRequested")
    if receipt is not None and (receipt.text or "").strip().lower() in ("true", "1"):
        write_receipt_header(composed)
    fit_addresses(composed)
    text, is_html = _compose_body(element, original)
    composed.set_content(text, subtype="html" if is_html else "plain")
    files = AttachedFiles(composed)
    if mode == "forward":
        files.append(_forwarded_attachments(original), 0)
    recipients = _without(to + cc + bcc, frozenset())
    return ComposedResponse(files.as_bytes(), [address for _, address in recipients])


def compose_response(
    ctx: EwsContext, element: Element, name: str, original: Item
) -> ComposedResponse:
    """:func:`build_response` for the request ``ctx`` is: the caller's send identity and own
    addresses are asked of its access context and mailbox, and ``original`` is a message of the
    caller's session. The server composes through :func:`build_response`, over facts read before
    the transaction; this is the same composition for a caller that has the request's context (the
    tests that hold the lean composer to the one before it)."""
    return build_response(
        ctx.access.send_identity, own_addresses(ctx.mailbox), element, name, original
    )


# --------------------------------------------------------------------------- #
# The message answered, read in advance
# --------------------------------------------------------------------------- #


def is_forward(name: str) -> bool:
    """Whether the response object ``name`` carries the answered message's files."""
    return _KINDS[name][1] == "forward"


def response_size(element: Element, name: str, sizes: DraftSizes) -> int:
    """About how large the response to a message of ``sizes`` will be: the text the request brings
    (a t:Body or t:NewBodyContent), the message's body it quotes, and for a forward its files as
    base64. From the columns' lengths and the request's own text alone: what a send's
    large-message slot is sized by before the message is read."""
    text = 0
    for tag in ("Body", "NewBodyContent"):
        node = first_child(element, tag)
        if node is not None:
            text += len(node.text or "")
    files = sizes.files * 4 // 3 if is_forward(name) else 0
    return text + sizes.body + files


@dataclass(frozen=True, slots=True)
class ResponseSource:
    """The message a response answers, as plain data: everything :func:`build_response` reads of it.

    ``draft`` is the :class:`~pyexchangeserver.outgoing.DraftSnapshot` of the item (its rows and
    its text, the header block of its stored MIME, and for a forward its files), and the rest are
    the columns the snapshot does not carry. Nothing in it is lazy, so it outlives the session it
    was read with, and ``change_number`` is what a commit checks it by: every change to a message
    stamps a new one.
    """

    draft: DraftSnapshot
    internet_message_id: str | None
    date_sent: datetime | None
    date_received: datetime | None
    size: int

    @property
    def item_id(self) -> int:
        return self.draft.item_id

    @property
    def change_number(self) -> int:
        return self.draft.change_number


def read_response_source(session: Session, item: Item, *, files: bool) -> ResponseSource:
    """The :class:`ResponseSource` of ``item``, read through ``session`` (a read-only one is
    enough). ``files`` reads the content of its attachments (a forward carries them); a reply
    carries none and reads none. The stored MIME is read as its header block alone: all the
    composer takes of it is the References of a message that has none stored."""
    return ResponseSource(
        draft=read_draft_snapshot(session, item, files=files, head_only=True),
        internet_message_id=item.internet_message_id,
        date_sent=item.date_sent,
        date_received=item.date_received,
        size=item.size or 0,
    )


def response_original(source: ResponseSource) -> Item:
    """The TRANSIENT item :func:`build_response` reads in place of the stored one: it belongs to
    no session (see :func:`~pyexchangeserver.outgoing.draft_from_snapshot`), and none may ever be
    added to one. Its files are the snapshot's own bytes, not copies."""
    item = draft_from_snapshot(source.draft)
    item.internet_message_id = source.internet_message_id
    item.date_sent = source.date_sent
    item.date_received = source.date_received
    item.size = source.size
    return item
