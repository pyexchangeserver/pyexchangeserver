"""The MessageType fields a client writes beside the plain scalars: recipients and attachments.

CreateItem (a structured t:Message) and UpdateItem (SetItemField / AppendToItemField on
``message:ToRecipients`` ...) read the same XML shapes -- a ``t:ArrayOfRecipientsType`` of
``t:Mailbox`` children, a ``t:SingleRecipientType`` for From, a ``t:NonEmptyArrayOfAttachmentsType``
of ``t:FileAttachment`` -- and turn them into the rows the store keeps
(:class:`~pyexchangeserver.store.Recipient`, :class:`~pyexchangeserver.store.Attachment`).
"""

from __future__ import annotations

import base64
from xml.etree.ElementTree import Element

from ..compose import header_safe
from ..content.mime import HEADER_BREAKS
from ..store import Attachment, Item, Recipient, RecipientType
from ..store.blobstore import Blob
from .soap import first_child, local_name


class InvalidRecipientsError(ValueError):
    """A t:Mailbox that names no usable address (none at all, or one holding a line break):
    [MS-OXWSCDATA] ErrorInvalidRecipients -- the recipient collection is invalid."""


class InvalidAttachmentError(ValueError):
    """A t:Attachments child the server cannot store: an undecodable t:Content, or a kind of
    attachment it has no store for (a t:ItemAttachment)."""


def _mailbox_row(mailbox: Element, kind: RecipientType, *, strict: bool) -> Recipient | None:
    email_el = first_child(mailbox, "EmailAddress")
    address = (email_el.text or "").strip() if email_el is not None else ""
    if not address or HEADER_BREAKS.search(address):
        if strict:
            raise InvalidRecipientsError(kind.name)
        return None
    name_el = first_child(mailbox, "Name")
    name = header_safe(name_el.text or "") if name_el is not None else ""
    return Recipient(recipient_type=kind, email_address=address, display_name=name)


def mailbox_rows(
    container: Element | None, kind: RecipientType, *, strict: bool = False
) -> list[Recipient]:
    """The recipient rows of a ``t:ArrayOfRecipientsType`` element (its t:Mailbox children).

    ``strict`` raises :class:`InvalidRecipientsError` for a mailbox without a usable address
    instead of leaving it out.
    """
    rows: list[Recipient] = []
    for child in container if container is not None else ():
        if local_name(child.tag) != "Mailbox":
            continue
        row = _mailbox_row(child, kind, strict=strict)
        if row is not None:
            rows.append(row)
    return rows


def single_mailbox_row(container: Element | None, kind: RecipientType) -> list[Recipient]:
    """The one row of a ``t:SingleRecipientType`` element (t:From): a list of 0 or 1."""
    mailbox = first_child(container, "Mailbox") if container is not None else None
    if mailbox is None:
        return []
    row = _mailbox_row(mailbox, kind, strict=True)
    return [row] if row is not None else []


def set_recipients(item: Item, kind: RecipientType, rows: list[Recipient], *, append: bool) -> None:
    """Replace the item's ``kind`` rows with ``rows`` (or add to them: ``append``, an address
    already there is not added twice)."""
    existing = [r for r in item.recipients if r.recipient_type == kind]
    if append:
        known = {(r.email_address or "").casefold() for r in existing}
        rows = [r for r in rows if (r.email_address or "").casefold() not in known]
    else:
        for row in existing:
            item.recipients.remove(row)
    item.recipients.extend(rows)


def file_attachments(container: Element | None) -> list[Attachment]:
    """The ``t:FileAttachment`` children of a ``t:Attachments`` element as attachment rows, in
    order.

    Each row's ordinal is its position in the list. Raises :class:`InvalidAttachmentError` for a
    child that cannot be stored -- an undecodable
    ``t:Content``, or a ``t:ItemAttachment`` / ``t:ReferenceAttachment`` (the store keeps files by
    value only) -- so an attachment is refused, never dropped.
    """
    rows: list[Attachment] = []
    for child in container if container is not None else ():
        if local_name(child.tag) != "FileAttachment":
            raise InvalidAttachmentError(local_name(child.tag))
        content_node = first_child(child, "Content")
        try:
            data = base64.b64decode(content_node.text or "") if content_node is not None else b""
        except ValueError as exc:
            raise InvalidAttachmentError("Content") from exc

        def text(tag: str, node: Element = child) -> str:
            found = first_child(node, tag)
            return (found.text or "").strip() if found is not None else ""

        rows.append(
            Attachment(
                attach_number=len(rows),  # the ordinal: the order sent
                name=text("Name"),
                content_type=text("ContentType") or "application/octet-stream",
                content_id=text("ContentId") or None,
                content_location=text("ContentLocation") or None,
                is_inline=text("IsInline") == "true",
                size=len(data),
                # (hashed as it is decoded, which is before the transaction for a request that is
                # prepared; the flush that stores the row hashes
                # nothing)
                content=Blob(data),
            )
        )
    return rows
