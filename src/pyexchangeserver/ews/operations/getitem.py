"""GetItem ([MS-OXWSCORE] §3.1.4.4) — fetch items by id in a requested shape.

This is the item read path: after SyncFolderItems hands a client ItemIds, GetItem returns the
items — the body in the requested BodyType, recipients, and (when IncludeMimeContent is true) the
raw RFC 5322 bytes. Batch semantics apply: one ``m:GetItemResponseMessage`` per requested id, so a
bad id in a batch fails alone (ErrorItemNotFound) while the rest succeed, and so does an item that
cannot be read (ErrorItemCorrupt, :mod:`~pyexchangeserver.unreadable`). A request is answered for
at most ``MAX_REQUESTED_IDS`` ids and ``MAX_ANSWER_BYTES`` of answer; each id past either gets
ErrorBatchProcessingStopped (:func:`.base.answer_ids`).

The ItemShape is honored as the spec defines it: the BaseShape's properties PLUS every property
named in AdditionalProperties that the item has (:class:`~pyexchangeserver.ews.itemshape.ItemShape`,
applied by :func:`~pyexchangeserver.ews.serializers.serialize_item`). ``IdOnly`` is the ItemId and
exactly the requested properties — what macOS ExchangeSync (events, reminders, notes) and Apple
Mail send; ``Default`` / ``AllProperties`` are the server's Default set and any requested extra.
``t:FieldURI``, ``t:IndexedFieldURI`` (one entry of a contact dictionary, one internet message
header) and ``t:ExtendedFieldURI`` are all honored; a property of another item type, one the item
has no value for, or a string the schema does not define is left out without an error. The
children come out in the schema sequence of the item's concrete type. FindItem and
SyncFolderItems answer their ItemShape the same way.
"""

from __future__ import annotations

import logging
from xml.etree.ElementTree import Element

from ...content.htmlbody import HtmlRewrite
from ...unreadable import UNREADABLE
from ..access import Right
from ..itemshape import ItemShape
from ..occurrences import references, resolve
from ..serializers import is_private, serialize_item
from ..soap import first_child, operation_response, response_message
from .base import (
    EwsContext,
    answer_ids,
    item_response_shape,
    operation,
    requested_extended_field_uris,
)

logger = logging.getLogger(__name__)


def _include_mime_content(request: Element) -> bool:
    """ItemShape/IncludeMimeContent, default false."""
    shape = first_child(request, "ItemShape")
    if shape is None:
        return False
    node = first_child(shape, "IncludeMimeContent")
    return node is not None and (node.text or "").strip() == "true"


def _body_type(request: Element) -> str | None:
    """ItemShape/BodyType (Best/HTML/Text), or None (the serializer's Best)."""
    shape = first_child(request, "ItemShape")
    if shape is None:
        return None
    node = first_child(shape, "BodyType")
    if node is None or node.text is None:
        return None
    return node.text.strip()


def _shape_flag(request: Element, name: str) -> bool | None:
    """An ItemShape xs:boolean child (``true``/``1`` and ``false``/``0``), None when not sent."""
    shape = first_child(request, "ItemShape")
    node = first_child(shape, name) if shape is not None else None
    if node is None:
        return None
    return (node.text or "").strip().lower() in ("true", "1")


def html_rewrite(request: Element, shape: ItemShape) -> HtmlRewrite | None:
    """What the ItemShape asks of an HTML body, or None when it asks for nothing.

    [MS-OXWSCDATA] 2.2.4.38: ``ConvertHtmlCodePageToUTF8`` true -- or left out ("MUST be set to
    true or the element MUST NOT be specified", R21498) -- converts the HTML to UTF-8;
    ``AddBlankTargetToLinks`` true sets every link's target to blank. An ``IdOnly`` request that
    does not name the element is left alone: that is the shape the Apple clients send (they pick
    their properties and have never asked for a conversion), and what they read stays exactly as
    stored. A request for a Default / AllProperties shape gets the conversion unless it says false.
    """
    convert = _shape_flag(request, "ConvertHtmlCodePageToUTF8")
    if convert is None:
        convert = not shape.id_only
    blank = _shape_flag(request, "AddBlankTargetToLinks") is True
    if not (convert or blank):
        return None
    return HtmlRewrite(convert_to_utf8=convert, blank_targets=blank)


@operation("GetItem")
def handle_get_item(ctx: EwsContext) -> str:
    shape = item_response_shape(ctx.request)
    include_mime = _include_mime_content(ctx.request)
    body_type = _body_type(ctx.request)
    rewrite = html_rewrite(ctx.request, shape)
    extended = requested_extended_field_uris(ctx.request)

    def answer(node: Element) -> str:
        ref = resolve(ctx.session, ctx.mailbox, ctx.access, node, Right.READ)
        item = ref.item
        if item is None:
            return response_message("GetItem", "Error", ref.error, "<m:Items/>")
        may_view_private = ctx.access.can_view_private(item.mailbox_id)
        try:
            xml = serialize_item(
                item,
                shape,
                include_mime=include_mime,
                body_type=body_type,
                mask_private=is_private(item) and not may_view_private,
                may_view_private=may_view_private,
                extended_field_uris=extended,
                server_version=ctx.header.request_server_version,
                occurrence=ref.occurrence,
                html_rewrite=rewrite,
            )
        except UNREADABLE:
            logger.exception("GetItem: item %s cannot be read", item.id)
            return response_message("GetItem", "Error", "ErrorItemCorrupt", "<m:Items/>")
        return response_message("GetItem", "Success", "NoError", f"<m:Items>{xml}</m:Items>")

    nodes = references(first_child(ctx.request, "ItemIds"))
    return operation_response("GetItem", answer_ids("GetItem", nodes, answer, "<m:Items/>"))
