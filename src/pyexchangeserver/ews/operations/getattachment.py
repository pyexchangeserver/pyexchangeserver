"""GetAttachment ([MS-OXWSATT] §3.1.4.3) — fetch attachment content by id.

The read-path complement of the metadata-only ``t:Attachments`` block a
GetItem serves: the client picks an AttachmentId from there and fetches the
bytes here. Every stored attachment is served as a ``t:FileAttachment`` with
its base64 ``t:Content`` (the store keeps all attachments by value —
ItemAttachment arrives with embedded-message support). Batch semantics apply:
one ``m:GetAttachmentResponseMessage`` per requested id, so a bad/foreign id
in a batch fails alone (ErrorInvalidAttachmentId) while the rest succeed.
A request is answered for at most ``MAX_REQUESTED_IDS`` ids and ``MAX_ANSWER_BYTES`` of answer;
each id past either gets ErrorBatchProcessingStopped (:func:`.base.answer_ids`).
m:AttachmentShape is accepted but not honored — content is always included.

The contact-photo bridge's sentinel id (:data:`..attachments.PHOTO_ATTACH_NUMBER`)
is resolved separately, BEFORE the real-attachment lookup: it names no
Attachment row, only a Contact's EAS ``eas:Contacts:Picture`` property-bag
value, projected on the fly by :func:`..serializers._contact_photo_file_attachment`.
A well-formed photo id whose contact has no populated bag (or any other id)
falls through unchanged to the existing ``attachment_for_id`` path, so
MS-OXWSATT S01_TC13's bad-id error shape is untouched.
"""

from __future__ import annotations

import base64
from xml.sax.saxutils import escape

from sqlalchemy import select

from ...store import Attachment, Item
from ..attachments import (
    PHOTO_ATTACH_NUMBER,
    attachment_for_id,
    decode_attachment_id,
    encode_attachment_id,
)
from ..serializers import _contact_photo_file_attachment
from ..soap import operation_response, response_message
from .base import EwsContext, answer_ids, operation, requested_attachment_ids


def _file_attachment_with_content(mailbox_id: int, attachment: Attachment) -> str:
    """A ``t:FileAttachment`` carrying the stored bytes as base64 ``t:Content``.

    Children follow the AttachmentType sequence ([MS-OXWSATT] §2.2.4.6):
    AttachmentId, Name, ContentType, ContentId, ContentLocation, Size, IsInline,
    then the FileAttachment ``Content``.
    """
    encoded_id = encode_attachment_id(mailbox_id, attachment.item.mid, attachment.attach_number)
    content = base64.b64encode(attachment.content or b"").decode("ascii")
    parts = [
        f'<t:AttachmentId Id="{encoded_id}"/>',
        f"<t:Name>{escape(attachment.name)}</t:Name>",
        f"<t:ContentType>{escape(attachment.content_type)}</t:ContentType>",
    ]
    if attachment.content_id:
        parts.append(f"<t:ContentId>{escape(attachment.content_id)}</t:ContentId>")
    if attachment.content_location:
        parts.append(
            f"<t:ContentLocation>{escape(attachment.content_location)}</t:ContentLocation>"
        )
    parts.append(f"<t:Size>{attachment.size}</t:Size>")
    parts.append(f"<t:IsInline>{'true' if attachment.is_inline else 'false'}</t:IsInline>")
    parts.append(f"<t:Content>{content}</t:Content>")
    return f"<t:FileAttachment>{''.join(parts)}</t:FileAttachment>"


def _contact_photo_response(ctx: EwsContext, value: str) -> str | None:
    """The Success response inner XML for a well-formed photo-sentinel id
    whose Contact has a populated Picture bag, or None to fall through to the
    ordinary ``attachment_for_id`` resolution (bad/foreign ids, non-Contact
    items, and photo-less contacts all fall through — S01_TC13's
    ErrorInvalidAttachmentId shape stays untouched)."""
    decoded = decode_attachment_id(value)
    if decoded is None or decoded[2] != PHOTO_ATTACH_NUMBER or decoded[0] != ctx.mailbox.id:
        return None
    _, mid, _ = decoded
    item = ctx.session.scalar(
        select(Item).where(Item.mailbox_id == ctx.mailbox.id, Item.mid == mid)
    )
    if item is None:
        return None
    xml = _contact_photo_file_attachment(item, with_content=True)
    return f"<m:Attachments>{xml}</m:Attachments>" if xml is not None else None


@operation("GetAttachment")
def handle_get_attachment(ctx: EwsContext) -> str:
    def answer(value: str) -> str:
        photo_inner = _contact_photo_response(ctx, value)
        if photo_inner is not None:
            return response_message("GetAttachment", "Success", "NoError", photo_inner)
        attachment = attachment_for_id(ctx.session, ctx.mailbox, value)
        if attachment is None:
            # AttachmentInfoResponseMessageType REQUIRES <m:Attachments> even on
            # error (it has no minOccurs=0), so the empty element must be emitted
            # or the proxy's XSD validation rejects the response (#24, R1339).
            return response_message(
                "GetAttachment", "Error", "ErrorInvalidAttachmentId", "<m:Attachments/>"
            )
        xml = _file_attachment_with_content(ctx.mailbox.id, attachment)
        inner = f"<m:Attachments>{xml}</m:Attachments>"
        return response_message("GetAttachment", "Success", "NoError", inner)

    messages = answer_ids(
        "GetAttachment", requested_attachment_ids(ctx.request), answer, "<m:Attachments/>"
    )
    return operation_response("GetAttachment", messages)
