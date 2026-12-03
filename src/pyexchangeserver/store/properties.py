"""The one writer of stored property-bag keys onto an item.

EWS UpdateItem, the web calendar / contacts / reminders writers and the
``repair-all-day`` admin job each carried an identical copy of "set or remove
these keys; ``None`` removes". This is that body, once, store-side (it imports
nothing from ``eas/``, ``ews/`` or ``web/``).

It does NOT bump the change number: the caller does, through
:func:`~pyexchangeserver.store.service.update_item` / ``touch_item``. That keeps
``store/service.py``'s contract ("every mutation allocates a change number")
whole: this function only edits the in-memory relationship, and the caller's
bump is what makes the write a mutation.
"""

from __future__ import annotations

from collections.abc import Mapping

from .constants import PT_UNICODE
from .models import Item, ItemProperty


def apply_property_changes(item: Item, changes: Mapping[str, str | None]) -> None:
    """Set (a string) or remove (``None``) stored keys on an item's property bag.

    An existing row is updated in place (keeping UNIQUE(item_id, prop_key)
    intact), a new key is appended as ``PT_UNICODE`` (0x1F, [MS-OXCDATA]
    2.11.1), and a removal relies on the relationship's delete-orphan cascade.
    The caller must bump the change number afterwards.
    """
    existing = {p.prop_key: p for p in item.properties}
    for key, value in changes.items():
        row = existing.get(key)
        if value is None:
            if row is not None:
                item.properties.remove(row)
        elif row is not None:
            row.value_text = value
        else:
            item.properties.append(
                ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)
            )
