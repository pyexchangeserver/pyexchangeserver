"""The response code for an id that names nothing, as Exchange tells the cases apart.

A client library treats the codes differently: ``ErrorItemNotFound`` / ``ErrorFolderNotFound``
mean "an id I understand names something that is gone" (stop showing it, resync), while
``ErrorInvalidIdMalformed`` means "this id is garbage" (a bug, or an id of another system) and
``ErrorInvalidIdEmpty`` "no id was sent". The server used to answer not-found for all of them
([MS-OXWSCDATA] ResponseCodeType).

* an empty ``Id`` -- ``ErrorInvalidIdEmpty``;
* an ``Id`` that is not an id of this server at all -- ``ErrorInvalidIdMalformed``;
* a folder's id where an item's belongs, and the other way round --
  ``ErrorCannotUseFolderIdForItemId`` / ``ErrorCannotUseItemIdForFolderId``;
* a well-formed id of the right kind that resolves to nothing (deleted, another mailbox's, no
  access) -- the not-found code, so nothing about other accounts leaks.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element

from .oxwsitemid import ID_TYPE_FOLDER, ID_TYPE_ITEM, ID_TYPE_OCCURRENCE, wire_id_kind
from .soap import local_name

ITEM_NOT_FOUND = "ErrorItemNotFound"
FOLDER_NOT_FOUND = "ErrorFolderNotFound"


def _malformed_or_empty(value: str) -> str | None:
    if not value.strip():
        return "ErrorInvalidIdEmpty"
    return None


def item_id_error(value: str) -> str:
    """The code for an item ``Id`` (or occurrence id) that resolved to no item."""
    empty = _malformed_or_empty(value)
    if empty is not None:
        return empty
    kind = wire_id_kind(value)
    if kind is None:
        return "ErrorInvalidIdMalformed"
    if kind == ID_TYPE_FOLDER:
        return "ErrorCannotUseFolderIdForItemId"
    if kind in (ID_TYPE_ITEM, ID_TYPE_OCCURRENCE):
        return ITEM_NOT_FOUND
    return "ErrorInvalidIdMalformed"  # an attachment's or a conversation's id is not an item's


def folder_id_error(value: str) -> str:
    """The code for a folder ``Id`` that resolved to no folder."""
    empty = _malformed_or_empty(value)
    if empty is not None:
        return empty
    kind = wire_id_kind(value)
    if kind is None:
        return "ErrorInvalidIdMalformed"
    if kind == ID_TYPE_ITEM:
        return "ErrorCannotUseItemIdForFolderId"
    if kind == ID_TYPE_FOLDER:
        return FOLDER_NOT_FOUND
    return "ErrorInvalidIdMalformed"


def folder_reference_error(element: Element | None) -> str:
    """The code for a folder reference element (``t:FolderId`` / ``t:DistinguishedFolderId``) that
    resolved to no folder. A distinguished name the server resolves by role is only ever absent
    for want of access, so it stays not-found; a ``t:FolderId`` is looked at
    (:func:`folder_id_error`)."""
    if element is not None and local_name(element.tag) == "FolderId":
        return folder_id_error(element.get("Id", ""))
    return FOLDER_NOT_FOUND
