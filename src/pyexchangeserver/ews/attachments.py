"""EWS attachment identity: opaque AttachmentIds mirroring the item scheme.

EWS addresses attachments by ``t:AttachmentId`` (opaque ``Id``, server-chosen
string, [MS-OXWSATT] §2.2.4.1). Per the store's identity rules
([store/models.py] point 3), protocol IDs derive deterministically from the
stable columns and are never re-minted:

* ``Id`` = the [MS-OXWSITEMID] blob of ``(mailbox_id, mid)`` with store-id
  type byte ``"A"`` plus the §2.1.3.3 attachment trailer carrying
  ``attach_number`` (:mod:`pyexchangeserver.ews.oxwsitemid`; see
  [ews/items.py] for what is faithful vs approximated). The item's stable
  ``mid`` plus the attachment's never-reused ordinal means the Id survives
  parent-item moves and sibling deletions; the embedded mailbox makes an Id
  leaked across accounts undecodable into another mailbox's attachment, and
  the type byte keeps the scheme distinct from ItemIds (``"I"``) and
  FolderIds (``"F"``).

AttachmentIds carry no ChangeKey: attachments are immutable once created
(create/delete only), so the parent item's ChangeKey is the version stamp.
"""

from __future__ import annotations

from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..store import Attachment, Item, Mailbox
from .oxwsitemid import ID_TYPE_ATTACHMENT, decode_wire_attachment_id, encode_wire_id

#: Reserved high sentinel ``attach_number`` for the synthetic contact-photo
#: FileAttachment (the EAS ``eas:Contacts:Picture`` bag projected over EWS —
#: see :mod:`pyexchangeserver.ews.serializers`). Real ordinals allocate from 0
#: upward (``store/service.py`` ``add_attachment``, ``max+1``), so this 4-byte
#: max value can never collide with a real row; the photo is never a real
#: Attachment row, only a synthesized id + on-the-fly serialization.
PHOTO_ATTACH_NUMBER: Final = 0xFFFFFFFF


def encode_attachment_id(mailbox_id: int, mid: int, attach_number: int) -> str:
    """The opaque ``t:AttachmentId/@Id`` string for an attachment."""
    return encode_wire_id(ID_TYPE_ATTACHMENT, mailbox_id, mid, attach_number)


def decode_attachment_id(value: str) -> tuple[int, int, int] | None:
    """Decode an AttachmentId ``Id`` into ``(mailbox_id, mid, attach_number)``, or None."""
    return decode_wire_attachment_id(value)


def attachment_for_id(session: Session, mailbox: Mailbox, value: str) -> Attachment | None:
    """Resolve an opaque AttachmentId ``Id`` to the mailbox's attachment, or None.

    Bad, foreign-mailbox, and unknown ids all resolve to None — callers map
    that to ErrorInvalidAttachmentId.
    """
    decoded = decode_attachment_id(value)
    if decoded is None or decoded[0] != mailbox.id:
        return None
    _, mid, attach_number = decoded
    return session.scalar(
        select(Attachment)
        .join(Item, Attachment.item_id == Item.id)
        .where(
            Item.mailbox_id == mailbox.id,
            Item.mid == mid,
            Attachment.attach_number == attach_number,
        )
    )
