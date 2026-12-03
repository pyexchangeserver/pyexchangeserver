"""UserConfiguration ([MS-OXWSUSRCFG] §3.1.4.1-4) — the FAI config quartet.

Get/Create/Update/DeleteUserConfiguration store a named configuration blob per
folder as a hidden (associated / FAI) item, the mechanism Outlook and OWA use to
persist per-folder settings (views, roaming XML, category lists). One FAI
``Item`` backs each ``(folder, name)``: ``message_class = "IPM.Configuration." +
Name`` (the Exchange convention), ``is_associated=True``, ``subject = Name``.
Because the item is associated it is invisible to EWS FindItem, EAS Sync, and
default-scope SyncFolderItems by construction — it surfaces only under
SyncFolderItems ``NormalAndAssociatedItems``.

Payloads are opaque ``ItemProperty`` rows (PT_UNICODE), never interpreted:

* ``ews:usrcfg:Dictionary`` — a JSON list of ``[key, value]`` pairs in document
  order; each side is ``{"Type": <object type>, "Values": [<value texts>]}``, or
  ``null`` for a ``DictionaryValue`` carrying ``xsi:nil="true"`` (re-emitted nil).
* ``ews:usrcfg:XmlData`` / ``ews:usrcfg:BinaryData`` — the base64 payload text
  stored **verbatim** (never decoded/re-encoded, so byte fidelity is free).

The values are opaque, so nothing upstream rejects ``<``/``&``/``"`` in them —
every echoed text node and the ``Name`` attribute are XML-escaped on emit.

Get answers a single config; Create/Update/Delete return the standard
``m:ResponseMessages`` batch wrapper (schema ``BaseResponseMessageType``), but
``GetUserConfigurationResponse`` is itself a ``ResponseMessageType`` (no
``ResponseMessages`` wrapper) — the response element carries ResponseClass +
ResponseCode directly, with the ``m:UserConfiguration`` payload after. A missing
config is ErrorItemNotFound; an unresolvable folder is ErrorFolderNotFound on
Create (the folder is the creation target) and ErrorItemNotFound on the others
(the config cannot exist there — no folder-existence leak).
"""

from __future__ import annotations

import json
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape, quoteattr

from sqlalchemy import select

from ...store import Folder, Item, ItemProperty, create_item, delete_item, touch_item
from ..access import Right
from ..fieldmaps import PT_UNICODE, apply_property_changes
from ..folders import encode_change_key, encode_folder_id, folder_for_reference
from ..items import encode_item_id
from ..soap import (
    first_child,
    local_name,
    operation_response,
    response_head,
    response_message,
)
from .base import EwsContext, operation

#: FAI message-class prefix for a named config ([MS-OXWSUSRCFG] convention).
_CONFIG_CLASS_PREFIX = "IPM.Configuration."

#: Opaque property-bag keys for the three payload channels.
_KEY_DICTIONARY = "ews:usrcfg:Dictionary"
_KEY_XMLDATA = "ews:usrcfg:XmlData"
_KEY_BINARYDATA = "ews:usrcfg:BinaryData"

#: ``xsi:nil`` on a DictionaryValue → a JSON ``null`` entry, re-emitted nil.
_XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"


# --------------------------------------------------------------------------- #
# Request parsing
# --------------------------------------------------------------------------- #


def _folder_ref_child(name_el: Element | None) -> Element | None:
    """The single folder reference under a t:UserConfigurationName (it extends
    TargetFolderIdType — a DistinguishedFolderId/FolderId child)."""
    if name_el is None:
        return None
    for child in name_el:
        if local_name(child.tag) in ("DistinguishedFolderId", "FolderId"):
            return child
    return None


def _resolve(ctx: EwsContext, name_el: Element | None, right: Right) -> tuple[str, Folder | None]:
    """The config Name and its resolved target folder (None when unresolvable)."""
    name = name_el.get("Name", "") if name_el is not None else ""
    reference = _folder_ref_child(name_el)
    folder = (
        folder_for_reference(ctx.session, ctx.mailbox, reference, access=ctx.access, right=right)
        if reference is not None
        else None
    )
    return name, folder


def _find_config(ctx: EwsContext, folder: Folder, name: str) -> Item | None:
    """The FAI config item for ``(folder, name)`` — exact case-sensitive match."""
    return ctx.session.scalar(
        select(Item).where(
            Item.folder_id == folder.id,
            Item.message_class == _CONFIG_CLASS_PREFIX + name,
            Item.is_associated.is_(True),
        )
    )


def _parse_dict_object(element: Element | None) -> dict[str, object] | None:
    """A DictionaryKey/DictionaryValue → ``{"Type","Values"}`` (or None if nil)."""
    if element is None or element.get(_XSI_NIL) == "true":
        return None
    type_el = first_child(element, "Type")
    type_text = (type_el.text or "") if type_el is not None else ""
    values = [child.text or "" for child in element if local_name(child.tag) == "Value"]
    return {"Type": type_text, "Values": values}


def _parse_dictionary(dict_el: Element) -> str:
    """A t:Dictionary → the stored JSON list of ``[key, value]`` pairs (in order)."""
    entries: list[list[dict[str, object] | None]] = []
    for entry in dict_el:
        if local_name(entry.tag) != "DictionaryEntry":
            continue
        key = _parse_dict_object(first_child(entry, "DictionaryKey"))
        value = _parse_dict_object(first_child(entry, "DictionaryValue"))
        entries.append([key, value])
    return json.dumps(entries)


def _payload_changes(config_el: Element | None) -> dict[str, str | None]:
    """The present payload elements as stored-key writes (absent ones untouched)."""
    changes: dict[str, str | None] = {}
    if config_el is None:
        return changes
    dictionary = first_child(config_el, "Dictionary")
    if dictionary is not None:
        changes[_KEY_DICTIONARY] = _parse_dictionary(dictionary)
    xml_data = first_child(config_el, "XmlData")
    if xml_data is not None:
        changes[_KEY_XMLDATA] = xml_data.text or ""
    binary_data = first_child(config_el, "BinaryData")
    if binary_data is not None:
        changes[_KEY_BINARYDATA] = binary_data.text or ""
    return changes


def _requested_properties(request: Element) -> set[str]:
    """The m:UserConfigurationProperties tokens (an xs:list of names)."""
    node = first_child(request, "UserConfigurationProperties")
    return set((node.text or "").split()) if node is not None else set()


# --------------------------------------------------------------------------- #
# Response construction
# --------------------------------------------------------------------------- #


def _emit_dict_object(tag: str, obj: object) -> str:
    """Emit a DictionaryKey/DictionaryValue from a decoded ``{"Type","Values"}``
    object, or an ``xsi:nil`` DictionaryValue when ``obj`` decoded to null."""
    if not isinstance(obj, dict):
        return f'<t:{tag} xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:nil="true"/>'
    type_text = escape(str(obj.get("Type", "")))
    raw_values = obj.get("Values", [])
    values_list = raw_values if isinstance(raw_values, list) else []
    values = "".join(f"<t:Value>{escape(str(v))}</t:Value>" for v in values_list)
    return f"<t:{tag}><t:Type>{type_text}</t:Type>{values}</t:{tag}>"


def _emit_dictionary(stored_json: str) -> str:
    entries = json.loads(stored_json)
    parts = [
        "<t:DictionaryEntry>"
        + _emit_dict_object("DictionaryKey", key)
        + _emit_dict_object("DictionaryValue", value)
        + "</t:DictionaryEntry>"
        for key, value in entries
    ]
    return f"<t:Dictionary>{''.join(parts)}</t:Dictionary>"


def _serialize_config(config: Item, folder: Folder, name: str, props: set[str]) -> str:
    """The ``m:UserConfiguration`` payload for a resolved config, honoring the
    UserConfigurationProperties selector (element order per types.xsd)."""
    want_all = "All" in props
    parts = [
        f"<t:UserConfigurationName Name={quoteattr(name)}>"
        f'<t:FolderId Id="{encode_folder_id(folder.mailbox_id, folder.fid)}" '
        f'ChangeKey="{encode_change_key(folder.change_number)}"/>'
        "</t:UserConfigurationName>"
    ]
    if want_all or "Id" in props:
        parts.append(
            f'<t:ItemId Id="{encode_item_id(config.mailbox_id, config.mid)}" '
            f'ChangeKey="{encode_change_key(config.change_number)}"/>'
        )
    bag = {p.prop_key: p.value_text for p in config.properties}
    if (want_all or "Dictionary" in props) and _KEY_DICTIONARY in bag:
        parts.append(_emit_dictionary(bag[_KEY_DICTIONARY] or "[]"))
    if (want_all or "XmlData" in props) and _KEY_XMLDATA in bag:
        parts.append(f"<t:XmlData>{escape(bag[_KEY_XMLDATA] or '')}</t:XmlData>")
    if (want_all or "BinaryData" in props) and _KEY_BINARYDATA in bag:
        parts.append(f"<t:BinaryData>{escape(bag[_KEY_BINARYDATA] or '')}</t:BinaryData>")
    return f"<m:UserConfiguration>{''.join(parts)}</m:UserConfiguration>"


def _get_response(response_class: str, response_code: str, inner: str = "") -> str:
    """GetUserConfigurationResponse is a ResponseMessageType directly (no wrapper)."""
    return (
        f'<m:GetUserConfigurationResponse ResponseClass="{response_class}">'
        f"{response_head(response_class, response_code)}{inner}"
        "</m:GetUserConfigurationResponse>"
    )


def _ack(name: str, response_class: str, response_code: str) -> str:
    """A single-message m:ResponseMessages ack for Create/Update/Delete."""
    return operation_response(name, [response_message(name, response_class, response_code)])


# --------------------------------------------------------------------------- #
# Handlers
# --------------------------------------------------------------------------- #


@operation("GetUserConfiguration")
def handle_get_user_configuration(ctx: EwsContext) -> str:
    name_el = first_child(ctx.request, "UserConfigurationName")
    name, folder = _resolve(ctx, name_el, Right.READ)
    config = _find_config(ctx, folder, name) if folder is not None else None
    if folder is None or config is None:
        return _get_response("Error", "ErrorItemNotFound")
    inner = _serialize_config(config, folder, name, _requested_properties(ctx.request))
    return _get_response("Success", "NoError", inner)


@operation("CreateUserConfiguration")
def handle_create_user_configuration(ctx: EwsContext) -> str:
    config_el = first_child(ctx.request, "UserConfiguration")
    name_el = first_child(config_el, "UserConfigurationName") if config_el is not None else None
    name, folder = _resolve(ctx, name_el, Right.WRITE)
    if folder is None:
        return _ack("CreateUserConfiguration", "Error", "ErrorFolderNotFound")
    if _find_config(ctx, folder, name) is not None:
        return _ack("CreateUserConfiguration", "Error", "ErrorItemSave")
    properties = [
        ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)
        for key, value in _payload_changes(config_el).items()
    ]
    create_item(
        ctx.session,
        folder=folder,
        message_class=_CONFIG_CLASS_PREFIX + name,
        subject=name,
        is_associated=True,
        properties=properties,
    )
    return _ack("CreateUserConfiguration", "Success", "NoError")


@operation("UpdateUserConfiguration")
def handle_update_user_configuration(ctx: EwsContext) -> str:
    config_el = first_child(ctx.request, "UserConfiguration")
    name_el = first_child(config_el, "UserConfigurationName") if config_el is not None else None
    name, folder = _resolve(ctx, name_el, Right.WRITE)
    config = _find_config(ctx, folder, name) if folder is not None else None
    if config is None:
        return _ack("UpdateUserConfiguration", "Error", "ErrorItemNotFound")
    apply_property_changes(config, _payload_changes(config_el))
    touch_item(ctx.session, config)
    return _ack("UpdateUserConfiguration", "Success", "NoError")


@operation("DeleteUserConfiguration")
def handle_delete_user_configuration(ctx: EwsContext) -> str:
    name_el = first_child(ctx.request, "UserConfigurationName")
    name, folder = _resolve(ctx, name_el, Right.WRITE)
    config = _find_config(ctx, folder, name) if folder is not None else None
    if config is None:
        return _ack("DeleteUserConfiguration", "Error", "ErrorItemNotFound")
    delete_item(ctx.session, config)
    return _ack("DeleteUserConfiguration", "Success", "NoError")
