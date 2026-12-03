"""ExpandDL ([MS-OXWSRSLNM] §3.1.4.2) — expand a stored distribution list.

A ``DistributionList`` item ([MS-OXWSDLIST]) has a real membership blob
(``fieldmaps.DLIST_MEMBERS_KEY``, a JSON ``[{"Name", "EmailAddress"}, ...]``
row on the ``IPM.DistList`` item's property bag), so expanding a stored DL is
now a plain property read instead of a directory operation.

``m:ExpandDL/m:Mailbox`` is an ``EmailAddressType`` (Name/EmailAddress/
RoutingType/MailboxType/ItemId, all optional). ``t:ItemId`` is the primary
path a client uses on a stored group — the id a prior GetItem/FindItem
already handed back for the ``t:DistributionList`` item. ``t:EmailAddress``
is parsed too (schema-legal), but it never independently resolves a target:
**FENCE (owner-locked)** — stored members, and the DL item itself, are
never resolved against a GAL/directory, and the store keeps no email-address
index on a DistList item, so an EmailAddress-only request has nothing to key
off. Both empty-Mailbox and EmailAddress-only requests fall into the same
"no target identified" answer as an unknown ItemId (see
:func:`_no_target_response`).

**RULED (this item):** an unresolvable target — no ItemId, an unknown/
foreign ItemId, or an ItemId naming a non-DistList item — answers
``ResponseClass="Error"``/``ErrorNameResolutionNoResults``, mirroring
:mod:`.resolvenames`'s own no-hits answer (the established "nothing found"
shape in this codebase) and real Exchange's documented ExpandDL error set.
A *resolved* DistList with zero stored members is a different case — a
real, empty group — and answers ``Success`` with an empty ``m:DLExpansion``
(``TotalItemsInView="0"``), never an error.

Each stored ``{Name, EmailAddress}`` row echoes back as one ``t:Mailbox``
(``t:Name``, ``t:EmailAddress``, ``t:RoutingType`` SMTP, ``t:MailboxType``)
directly inside ``m:DLExpansion`` — unlike :mod:`.resolvenames`, which wraps
each hit in a ``t:Resolution``, ExpandDL's ``ArrayOfDLExpansionType`` holds
bare ``t:Mailbox`` children. ``t:MailboxType`` is fixed at ``"Mailbox"`` for
every member: the FENCE bars a GAL/directory lookup to tell a Contact apart
from a real mailbox, and the stored row carries no such tag itself, so a
single fixed value is the only fence-compliant choice.
"""

from __future__ import annotations

import logging
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

from ... import contactfields
from ...store import Item
from ..access import Right
from ..fieldmaps import DLIST_MEMBERS_KEY
from ..items import item_for_item_id
from ..soap import first_child, operation_response, response_message
from .base import EwsContext, operation

logger = logging.getLogger(__name__)

#: The one message class ExpandDL will expand ([MS-OXWSDLIST] §2.2.4.1;
#: matches the exact-string check in fieldmaps.py/serializers.py/finditem.py).
_DIST_LIST_CLASS = "IPM.DistList"


def _requested_item_id(request: Element) -> str | None:
    """The ``t:ItemId``'s ``Id`` attribute inside ``m:Mailbox``, or None.

    None covers every shape that carries no usable id: no ``m:Mailbox`` at
    all, a ``Mailbox`` with no ``t:ItemId`` child (an EmailAddress-only
    request — see the module docstring FENCE), or a blank ``Id`` attribute.
    """
    mailbox = first_child(request, "Mailbox")
    if mailbox is None:
        return None
    item_id = first_child(mailbox, "ItemId")
    if item_id is None:
        return None
    return item_id.get("Id") or None


def _stored_members(item: Item) -> list[tuple[str, str]]:
    """The ``[(name, email), ...]`` rows from ``DLIST_MEMBERS_KEY``, in stored order.

    Mirrors the tolerant read :func:`serializers._distribution_list_fields`
    applies to the same blob (log-and-drop a corrupt value, never fault the
    request) — this is a READ of that storage, not a change to it; the
    storage and serializer stay untouched (FENCE).
    """
    raw = next((p.value_text for p in item.properties if p.prop_key == DLIST_MEMBERS_KEY), None)
    rows = contactfields.read_members(raw)
    if rows is None:
        logger.warning("ignoring corrupt %s on item %s", DLIST_MEMBERS_KEY, item.id)
        return []
    return rows


def _mailbox_xml(name: str, email: str) -> str:
    """One ``t:Mailbox`` (EmailAddressType) child of ``m:DLExpansion``."""
    name_xml = f"<t:Name>{escape(name)}</t:Name>" if name else ""
    return (
        "<t:Mailbox>"
        f"{name_xml}"
        f"<t:EmailAddress>{escape(email)}</t:EmailAddress>"
        "<t:RoutingType>SMTP</t:RoutingType>"
        "<t:MailboxType>Mailbox</t:MailboxType>"
        "</t:Mailbox>"
    )


def _no_target_response() -> str:
    """The RULED answer for "nothing to expand" (see module docstring)."""
    message = response_message("ExpandDL", "Error", "ErrorNameResolutionNoResults")
    return operation_response("ExpandDL", [message])


@operation("ExpandDL")
def handle_expand_dl(ctx: EwsContext) -> str:
    item_id = _requested_item_id(ctx.request)
    if item_id is None:
        return _no_target_response()
    item = item_for_item_id(ctx.session, ctx.mailbox, item_id, access=ctx.access, right=Right.READ)
    if item is None or item.message_class != _DIST_LIST_CLASS:
        return _no_target_response()
    members = _stored_members(item)
    boxes = "".join(_mailbox_xml(name, email) for name, email in members)
    inner = (
        f'<m:DLExpansion TotalItemsInView="{len(members)}" IncludesLastItemInRange="true">'
        f"{boxes}</m:DLExpansion>"
    )
    message = response_message("ExpandDL", "Success", "NoError", inner)
    return operation_response("ExpandDL", [message])
