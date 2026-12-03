"""EWS item identity: [MS-OXWSITEMID]-shaped ItemIds.

EWS addresses items by ``t:ItemId`` (``Id`` + ``ChangeKey``, both
server-chosen strings, [MS-OXWSCORE] §2.2.4). Real clients treat both as
opaque, but the Interop MS-OXWSCORE suite base64-decodes every ``Id`` and
asserts the [MS-OXWSITEMID] byte layout, so ids are minted in that shape via
:mod:`pyexchangeserver.ews.oxwsitemid` (which documents the exact bytes). Per
the store's identity rules ([store/models.py] point 3), ids still derive
deterministically from the stable ``mid``/``change_number`` columns and are
never re-minted.

Faithful to [MS-OXWSITEMID] (what the suite's ParseItemId checks):

* Compression byte 0 — RLE is optional per §2.1.3.1 and our ids sit far below
  the 512-char cap, so we never compress.
* Id storage type 3, ``MailboxItemMailboxGuidBased`` — the value MS-OXWSCORE
  asserts for ordinary mailbox items (MS-OXWSITEMID_R63).
* Moniker: little-endian Int16 length + UTF-8 canonical GUID string, parseable
  by .NET ``new Guid(string)`` (R37).
* Id processing instruction 0, ``Normal`` (R66).
* Store id: little-endian Int16 length + opaque bytes (R39); attachment ids
  append the §2.1.3.3 trailer.
* Standard-alphabet padded base64, as ``Convert.FromBase64String`` expects.

Approximated (structurally valid, but not real Exchange innards):

* The moniker GUID is not a provisioned Exchange mailbox GUID — we have none.
  Its 16 raw bytes are ``b"PyExMbx\\x00"`` + 8-byte big-endian ``mailbox_id``,
  a deterministic, reversible embedding that keeps the cross-mailbox guard.
* The store id bytes are not a MAPI ``PR_ENTRY_ID``/StoreObjectId; they are a
  9-byte packing of one id-type byte ("I" item / "F" folder / "A" attachment —
  the old ``i1``/``f1``/``a1`` separation reborn) + 8-byte big-endian
  ``mid``/``fid``. The parser treats store-id bytes as opaque, so any bytes
  are structurally valid.
* FolderIds reuse storage type 3 (the spec reads "item or folder in a
  mailbox") with type byte "F"; Exchange would embed a folder EntryId.
* ``ChangeKey`` stays ``"CK<n>"``: [MS-OXWSITEMID] describes only the ``Id``
  part, and the suites carry ChangeKeys around as opaque schema-validated
  strings (see :func:`pyexchangeserver.ews.folders.encode_change_key`).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..store import Item, Mailbox
from ..store.service import has_scheduled_hold
from .access import AccessContext, Right
from .oxwsitemid import ID_TYPE_ITEM, decode_wire_id, encode_wire_id


def encode_item_id(mailbox_id: int, mid: int) -> str:
    """The opaque ``t:ItemId/@Id`` string for an item."""
    return encode_wire_id(ID_TYPE_ITEM, mailbox_id, mid)


def decode_item_id(value: str) -> tuple[int, int] | None:
    """Decode an ItemId ``Id`` into ``(mailbox_id, mid)``, or None if invalid."""
    return decode_wire_id(ID_TYPE_ITEM, value)


def mid_for_item_id(mailbox_id: int, value: str) -> int | None:
    """Decode an ItemId within one mailbox, or None.

    An Id minted for a different mailbox resolves to None (indistinguishable
    from not-found) rather than acting on another account's item.
    """
    decoded = decode_item_id(value)
    if decoded is None or decoded[0] != mailbox_id:
        return None
    return decoded[1]


_SENSITIVITY_KEY = "eas:Calendar:Sensitivity"


def is_private(item: Item) -> bool:
    """Whether the item's Sensitivity is Private or Confidential (>= 2)."""
    for prop in item.properties:
        if prop.prop_key == _SENSITIVITY_KEY and prop.value_text and prop.value_text.isdigit():
            return int(prop.value_text) >= 2
    return False


def item_for_item_id(
    session: Session,
    mailbox: Mailbox,
    value: str,
    *,
    access: AccessContext | None = None,
    right: Right = Right.READ,
) -> Item | None:
    """Resolve an opaque ItemId ``Id`` to its item, or None.

    An ItemId embeds the owning mailbox. When it names the acting mailbox the
    item resolves directly. When it embeds *another* mailbox (the cross-mailbox
    delegate case — a caller addressing an item in a folder shared with them) it
    resolves only when ``access`` authorizes ``right`` against the item's
    containing folder ACL (:meth:`AccessContext.resolve`). Bad, unknown, and
    unauthorized/foreign-mailbox ids all resolve to None — callers map that to
    ErrorItemNotFound (no existence leak).
    """
    decoded = decode_item_id(value)
    if decoded is None:
        return None
    mailbox_id, mid = decoded
    item = session.scalar(select(Item).where(Item.mailbox_id == mailbox_id, Item.mid == mid))
    if item is None:
        return None
    if mailbox_id == mailbox.id:
        return item
    if access is None or access.resolve(mailbox_id, right, item.folder) is None:
        return None
    if right is not Right.READ and has_scheduled_hold(session, item):
        # A message held for its time goes out as the owner at that time: only the owner (or whoever
        # acts as them) changes or deletes it, never a grantee of the folder.
        return None
    if right is not Right.READ and is_private(item) and not access.can_view_private(mailbox_id):
        # A grantee who is shown a private item only as a stub may not change or delete it
        # either: rewriting its Sensitivity would unmask it.
        return None
    return item
