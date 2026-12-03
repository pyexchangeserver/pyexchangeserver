"""Per-data-class serialization dispatch.

Contacts / Calendar / Tasks / Notes ride the same Sync machinery as email; the
only difference is how a folder's items project to/from ``ApplicationData``. A
:class:`DataClass` provides that projection, and the registry maps a folder's
container class (IPF.Note / IPF.Contact / …) to one.
"""

from __future__ import annotations

from typing import Protocol

# The mail classes an EAS e-mail collection serves ([MS-ASEMAIL] 2.2.2.49) are defined in
# ``itemactions`` (which also turns them into the SQL predicate the web uses); re-exported here.
from ...itemactions import MAIL_CLASS_ROOTS as MAIL_CLASS_ROOTS
from ...store import ClassFence, Folder, Item
from ..wbxml import Element


class DataClass(Protocol):
    def serialize(self, item: Item, prefs: list) -> Element:  # noqa: ANN001
        """Project a stored item into an ``AirSync:ApplicationData`` element."""
        ...

    def create(self, session, folder: Folder, app_data: Element) -> Item | None:  # noqa: ANN001
        """Create an item from a client Add's ApplicationData (None = unsupported)."""
        ...

    def update(self, session, item: Item, app_data: Element, supported=None) -> None:  # noqa: ANN001
        """Apply a client Change's ApplicationData to an item. ``supported``
        carries the airsync:Supported tag list from the priming Sync (None =
        no Supported element was sent) for classes with ghosting rules."""
        ...


REGISTRY: dict[str, DataClass] = {}


def register(folder_class: str, data_class: DataClass) -> None:
    REGISTRY[folder_class] = data_class


def for_folder(folder_class: str) -> DataClass | None:
    return REGISTRY.get(folder_class)


#: Message classes a PIM folder holds that EAS has no data class for, by folder container class.
#: A macOS Contacts group is an ``IPM.DistList`` in the Contacts folder; [MS-ASCNTC] has no
#: element for one, so serving it gives iOS a blank contact. Exchange keeps contact groups out
#: of EAS Contacts, and so do Sync, GetItemEstimate and Ping here (EWS still serves them).
UNSERVED_CLASSES: dict[str, tuple[str, ...]] = {"IPF.Contact": ("IPM.DistList",)}

#: What every IPF.Note folder serves over EAS. A deleted event, contact, task or note is moved to
#: Deleted Items (DeletesAsMoves, like Exchange) and stays there, recoverable -- but an EAS e-mail
#: collection lists mail only, so the iPhone's Trash never shows it (it used to: as a titled ghost
#: mail with no sender).
MAIL_FENCE = ClassFence(only=MAIL_CLASS_ROOTS)


def class_fence(folder_class: str) -> ClassFence:
    """The classes EAS serves from a folder of this container class.

    A folder served by the Email data class (``IPF.Note``, and any class with no data class of its
    own -- the Email fallback) lists mail classes only; the PIM folders list everything but what
    EAS has no element for (:data:`UNSERVED_CLASSES`)."""
    if folder_class == "IPF.Note" or folder_class not in REGISTRY:
        return MAIL_FENCE
    return ClassFence(never=UNSERVED_CLASSES.get(folder_class, ()))


def is_served(message_class: str, folder_class: str) -> bool:
    """Whether EAS serves an item of ``message_class`` held in a ``folder_class`` folder."""
    return class_fence(folder_class).serves(message_class)
