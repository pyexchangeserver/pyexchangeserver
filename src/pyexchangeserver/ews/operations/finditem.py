"""FindItem ([MS-OXWSSRCH] §3.1.4.2) — search/enumerate the items of a folder.

Returns a parent folder's normal items (FAI items are invisible, as in
SyncFolderItems' default scope) serialized in the requested ItemShape. Without a
QueryString or an m:SortOrder the view is the whole folder NEWEST FIRST -- the order Exchange lists
a folder in (the item's DateTimeReceived, descending, which has one-second granularity; items
of the same second newest-created first, by row id) -- and a paging view pages it
(:mod:`..paging`, the arithmetic FindFolder uses too): m:IndexedPageItemView from the Beginning or
End base point with IndexedPagingOffset (the next offset) echoed, or m:FractionalPageItemView by a
numerator over a denominator with NumeratorOffset / AbsoluteDenominator; absent, one page carries
the folder. No page is longer than :data:`FIND_COUNT_LIMIT` items: with no view, or a view that
names no MaxEntriesReturned or a bigger one, the first that many come back and
IncludesLastItemInRange is false when the list goes on, for the client to page on. A number no
view can use (outside xs:int) is the view's own error, never a 500. An m:QueryString applies the
AQS/KQL server-side filter (:mod:`..aqs`) over the
parent's promoted fields; the matched view is ordered newest-first
(search-result semantics, EAS parity) and paged the same way, with
TotalItemsInView the matched count. m:SortOrder reorders either view;
m:ContactsView returns the folder's contact/distribution-list items name-windowed
by FileAs. Only Shallow traversal exists for items
(SoftDeleted needs a dumpster the store does not keep; Associated enumeration is
not done). m:Restriction is evaluated (:mod:`..item_restriction`, the FindFolder evaluator over
the item properties :mod:`..itemkeys` reads): only the matching items come back, and
TotalItemsInView / IncludesLastItemInRange count them, because the restriction narrows the
folder BEFORE it is sorted and paged. With a QueryString both must hold; with a CalendarView it
filters the rows of the view (a Start / End test sees the occurrence's own). A property path no
restriction can be about is ErrorUnsupportedPathForQuery, never a restriction that holds for
everything. m:SeekToConditionPageItemView carries a restriction (its Condition) and a
seek position the server does not model: it is answered ErrorUnsupportedQueryFilter instead of
a page from the wrong place.
Batch semantics apply per parent in m:ParentFolderIds: one response message each, in order.
A request is answered for at most ``MAX_PARENT_FOLDERS`` parents and ``MAX_ANSWER_BYTES`` of
answer; each parent past either gets ErrorBatchProcessingStopped (:func:`.base.answer_ids`).

m:CalendarView ([MS-OXWSMTGS] 2.2.4.9) is the calendar's own view: the Calendar folder's
appointments laid out as they appear in a calendar between StartDate and EndDate. A recurring
series is expanded into its occurrences and exceptions (each with its own occurrence ItemId, the
very one a GetItem of it takes; :func:`..occurrences.calendar_view`), the RecurringMaster itself
is never returned, and the rows come back by start time. See :func:`_parse_calendar_view` for
the rules and the errors ([MS-OXWSCDATA] ResponseCodeType) the window is held to.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from xml.etree.ElementTree import Element, tostring
from xml.sax.saxutils import escape

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session, selectinload

from ...store import Folder, Item, Mailbox
from ...store.search import search_items
from .. import fieldmaps
from ..access import AccessContext
from ..aqs import MatchAll, Node, compile_predicate, parse_query_string, unknown_field_terms
from ..extended_property import ExtendedFieldURI
from ..fieldmaps import _CONTACTS, _parse_ews_datetime
from ..folder_restriction import Predicate
from ..folders import folder_for_reference
from ..item_restriction import (
    RestrictionError,
    Row,
    compile_item_restriction,
    narrowing_conditions,
)
from ..itemkeys import (
    SCHEMA_VALIDATION,
    Getter,
    PathError,
    Value,
    comparable,
    getter_for,
    group_identity,
    group_index,
    path_child,
)
from ..itemshape import ItemShape
from ..occurrences import CalendarViewEntry, OccurrenceView, calendar_view
from ..paging import (
    PAGING_MAX_ROWS,
    FractionalView,
    IndexedView,
    Page,
    PagingError,
    paginate,
    parse_page_view,
)
from ..serializers import is_private, serialize_listed_item
from ..soap import (
    DEFAULT_REQUEST_VERSION,
    first_child,
    local_name,
    operation_response,
    response_message,
)
from ..timezones import context_zone, localize_naive
from .base import (
    EwsContext,
    answer_ids,
    item_response_shape,
    operation,
    requested_extended_field_uris,
    requested_parent_folder_elements,
)

logger = logging.getLogger(__name__)

#: Cap on the logged m:Restriction payload — a bound no real client request
#: approaches, so the WARNING is the complete tree in practice.
_RESTRICTION_LOG_CAP = 64 * 1024

#: Line separators stripped from attacker-influenced log payloads so a crafted
#: request cannot forge a second log line (the m:Restriction WARNING must stay a
#: single, well-formed-tree line for the session-2 decision rule).
_NEWLINE_STRIP = str.maketrans("", "", "\r\n\x85\u2028\u2029")

#: FindItem view elements (the paging/name-window choice), for the INFO trace.
_VIEW_ELEMENTS = (
    "IndexedPageItemView",
    "FractionalPageItemView",
    "SeekToConditionPageItemView",
    "CalendarView",
    "ContactsView",
)

#: The stored contact display-key property (fieldmaps ``_CONTACTS`` prefix).
_FILE_AS_KEY = f"{_CONTACTS}:FileAs"


#: The ResponseCodeType ([MS-OXWSCDATA] 2.2.5.24) of a MaxEntriesReturned that is not a positive
#: integer, for the views this module parses itself (ContactsView, CalendarView).
_PAGING_MAX_ROWS = PAGING_MAX_ROWS

#: The most items one FindItem page carries, whatever its view asks: Exchange's FindCountLimit.
FIND_COUNT_LIMIT = 1000

#: Most parent folders one FindItem is answered for, repeats counted (one page each).
MAX_PARENT_FOLDERS = 100

#: A restriction the server is asked to apply but does not evaluate ([MS-OXWSCDATA]
#: ErrorUnsupportedQueryFilter: "the restriction might be valid, but is not supported").
_UNSUPPORTED_QUERY_FILTER = "ErrorUnsupportedQueryFilter"


def _newest_first() -> tuple[ColumnElement[str], ColumnElement[int]]:
    """The ORDER BY of a folder listed newest first: DateTimeReceived to the second, descending,
    then row id descending (the later-created first).

    DateTimeReceived is served to the second, so two items of one second are the same age and fall
    back to creation order. The store keeps the instant as text, ``YYYY-MM-DD HH:MM:SS.ffffff``
    (fixed width, microseconds always written), so its first 19 characters ARE the whole second and
    compare chronologically; an item with no DateTimeReceived has none, and SQLite sorts NULL
    lowest, so descending puts it last -- the oldest. The database sorts, and an offset / limit
    cuts the window, so a page costs the page, not the folder."""
    return func.substr(Item.date_received, 1, 19).desc(), Item.id.desc()


def _page(
    session: Session, folder: Folder, view: IndexedView | FractionalView | None
) -> tuple[list[Item], Page]:
    """One page of the folder's normal items, newest first, and what the response says about it --
    the SQL fast path: a count, then the ids of the window :func:`..paging.paginate` selects (an
    ORDER BY with OFFSET / LIMIT over the narrow id column, at most :data:`FIND_COUNT_LIMIT`
    items), then those items."""
    in_view = (Item.folder_id == folder.id, Item.is_associated.is_(False))
    total = session.scalar(select(func.count()).select_from(Item).where(*in_view)) or 0
    page = paginate(total, view, max_rows=FIND_COUNT_LIMIT)
    if page.stop <= page.start:
        return [], page
    window = list(
        session.scalars(
            select(Item.id)
            .where(*in_view)
            .order_by(*_newest_first())
            .offset(page.start)
            .limit(page.stop - page.start)
        )
    )
    by_id = {item.id: item for item in session.scalars(select(Item).where(Item.id.in_(window)))}
    return [by_id[row_id] for row_id in window], page


def _render_root(
    items: Sequence[Item],
    attributes: str,
    *,
    shape: ItemShape,
    extended: Sequence[ExtendedFieldURI],
    access: AccessContext,
    server_version: str = DEFAULT_REQUEST_VERSION,
    occurrences: Sequence[OccurrenceView | None] | None = None,
    groups: Sequence[tuple[str, Sequence[Item]]] | None = None,
) -> str:
    """The ``m:RootFolder`` for one parent: serialize the paged view and wrap it.

    The single serialize tail for FindItem -- the fast path, the QueryString/SortOrder
    pipeline and the CalendarView all render through here, so per-item masking
    (a delegate without ViewPrivateItems) and AdditionalProperties ExtendedFieldURI
    reads stay identical across them. ``attributes`` is the FindResponsePagingAttributes text
    (:attr:`..paging.Page.attributes`, or :func:`_plain_attributes` for a view without paging).

    ``occurrences`` (CalendarView) runs parallel to ``items``: the occurrence of its series each
    row stands for (its own ItemId, times and edits), None for a plain item. With ``groups``
    (``(GroupIndex, items)``, from a GroupBy) the items come out under ``t:Groups`` instead of
    ``t:Items`` ([MS-OXWSSRCH] 2.2.4.12).
    """

    def render(rows: Sequence[Item], offset: int = 0) -> str:
        return "".join(
            serialize_listed_item(
                item,
                shape,
                mask_private=is_private(item) and not access.can_view_private(item.mailbox_id),
                may_view_private=access.can_view_private(item.mailbox_id),
                extended_field_uris=extended,
                server_version=server_version,
                occurrence=occurrences[offset + index] if occurrences is not None else None,
            )
            for index, item in enumerate(rows)
        )

    if groups is not None:
        grouped = "".join(
            f"<t:GroupedItems><t:GroupIndex>{escape(name)}</t:GroupIndex>"
            f"<t:Items>{render(rows)}</t:Items></t:GroupedItems>"
            for name, rows in groups
        )
        return f"<m:RootFolder {attributes}><t:Groups>{grouped}</t:Groups></m:RootFolder>"
    return f"<m:RootFolder {attributes}><t:Items>{render(items)}</t:Items></m:RootFolder>"


def _plain_attributes(total: int, includes_last: bool) -> str:
    """The paging attributes of a view that has no offset to echo (ContactsView, CalendarView)."""
    last = "true" if includes_last else "false"
    return f'TotalItemsInView="{total}" IncludesLastItemInRange="{last}"'


def _query_string_text(request: Element) -> str | None:
    """The m:QueryString text (a direct FindItem child), or None when absent."""
    node = first_child(request, "QueryString")
    return node.text if node is not None else None


def _sort_order_uris(request: Element) -> list[str]:
    """FieldURI/ExtendedFieldURI names inside m:SortOrder, for the INFO trace."""
    sort_order = first_child(request, "SortOrder")
    if sort_order is None:
        return []
    uris: list[str] = []
    for field_order in sort_order:
        for child in field_order:
            tag = local_name(child.tag)
            if tag == "FieldURI":
                uris.append(child.get("FieldURI", ""))
            elif tag == "ExtendedFieldURI":
                uris.append("ExtendedFieldURI")
    return uris


def _view_element(request: Element) -> str | None:
    """The local-name of the request's paging/name-window element, or None."""
    return next((name for name in _VIEW_ELEMENTS if first_child(request, name) is not None), None)


def _safe_attr(value: str | None) -> str | None:
    """An attribute value stripped of CR/LF/NEL (the Restriction forge guard,
    reused for m:CalendarView's StartDate/EndDate/MaxEntriesReturned — attacker-
    influenced attribute values that must not forge a second log line)."""
    return value.translate(_NEWLINE_STRIP) if value is not None else None


def _log_find_item(request: Element, raw_query: str | None, unknown_tokens: list[str]) -> None:
    """The item-4e wire trace: INFO for the query shape and an m:CalendarView's window,
    INFO for the m:Restriction (its complete tree), WARNING for unhandled AQS field terms
    and for a query/sort/group element that came with a CalendarView (which has no use for it).

    Every attacker-influenced string is rendered newline-safe — QueryString and
    the unknown tokens via ``%r``, the Restriction tree via a CR/LF/NEL strip,
    the CalendarView attributes via the same strip (:func:`_safe_attr`) — so a
    crafted request cannot forge a log line.
    """
    # What a person typed in a search is theirs, and the admin Logs panel prints the journal: the
    # text is logged at DEBUG only; INFO and WARNING carry its size.
    restriction = first_child(request, "Restriction")
    payload = (
        tostring(restriction, encoding="unicode").translate(_NEWLINE_STRIP)
        if restriction is not None
        else ""
    )
    logger.info(
        "FindItem query of %d characters, sort_order=%r view=%s",
        len(raw_query or ""),
        _sort_order_uris(request),
        _view_element(request),
    )
    logger.debug("FindItem query=%r", raw_query)
    if restriction is not None:
        logger.info("FindItem m:Restriction: %d characters", len(payload))
        logger.debug("FindItem m:Restriction text: %s", payload[:_RESTRICTION_LOG_CAP])
    if unknown_tokens:
        logger.warning("FindItem QueryString has %d unhandled field terms", len(unknown_tokens))
        logger.debug("FindItem QueryString unhandled field terms: %r", unknown_tokens)
    calendar_element = first_child(request, "CalendarView")
    if calendar_element is not None:
        logger.info(
            "FindItem m:CalendarView StartDate=%s EndDate=%s MaxEntriesReturned=%s",
            _safe_attr(calendar_element.get("StartDate")),
            _safe_attr(calendar_element.get("EndDate")),
            _safe_attr(calendar_element.get("MaxEntriesReturned")),
        )
        # The spec defines no combination of a CalendarView with these: the view is a window of
        # the calendar laid out by start, and that is what comes back.
        extras = [
            name
            for name in ("QueryString", "SortOrder", "GroupBy", "DistinguishedGroupBy")
            if first_child(request, name) is not None
        ]
        if extras:
            logger.warning(
                "FindItem m:CalendarView with %s (not applied: the view is the window by start)",
                ", ".join(f"m:{name}" for name in extras),
            )


def _file_as(item: Item) -> str | None:
    """The contact's display key: the stored ``eas:Contacts:FileAs``, else the FileAs computed
    from its name parts (the one :func:`serializers._contact_fields` serves as t:FileAs, so the
    ContactsView window and SortOrder agree with the names the client is shown), else None."""
    values = {p.prop_key: p.value_text for p in item.properties}
    stored = values.get(_FILE_AS_KEY)
    if stored:
        return stored
    return fieldmaps.effective_contact_names(values).get(fieldmaps.CONTACT_EFF_FILE_AS_KEY)


def _hide_masked(getter: Getter, access: AccessContext) -> Getter:
    """A value function that says nothing for an item masked for THIS viewer (private, and no
    ViewPrivateItems): an order or a group name built from its real subject would give away what
    the masked stub keeps back."""

    def value(item: Item) -> Value:
        if is_private(item) and not access.can_view_private(item.mailbox_id):
            return None
        return getter(item)

    return value


def _parse_sort_order(request: Element, access: AccessContext) -> list[tuple[Getter, bool]]:
    """``(value-getter, reverse)`` per m:SortOrder/t:FieldOrder, major->minor.

    A path no order can be built on is :class:`~..itemkeys.PathError` -- the request is answered
    ErrorUnsupportedPathForSortGroup (ErrorSchemaValidation for a name that is no property) instead
    of a page in an order the client did not ask for.
    """
    sort_order = first_child(request, "SortOrder")
    if sort_order is None:
        return []
    keys: list[tuple[Getter, bool]] = []
    for field_order in sort_order:
        if local_name(field_order.tag) != "FieldOrder":
            continue
        direction = field_order.get("Order", "Ascending")
        if direction not in ("Ascending", "Descending"):
            raise PathError(SCHEMA_VALIDATION)
        keys.append(
            (_hide_masked(getter_for(path_child(field_order)), access), direction == "Descending")
        )
    return keys


def _apply_sort(items: list[Item], keys: list[tuple[Getter, bool]]) -> list[Item]:
    """Stable multi-key sort, major->minor, final tie-break ascending mid."""
    ordered = sorted(items, key=lambda item: item.mid)  # base order = the mid tie-break
    for getter, reverse in reversed(keys):  # minor-first: the last (major) key dominates
        ordered = sorted(ordered, key=lambda item: comparable(getter(item)), reverse=reverse)
    return ordered


@dataclass(frozen=True, slots=True)
class _Grouping:
    """A parsed m:GroupBy / m:DistinguishedGroupBy ([MS-OXWSSRCH] 3.1.4.2.3)."""

    #: What items are grouped on.
    key: Getter
    #: What the groups are ordered by: the maximum / minimum of this over a group's items ...
    aggregate: Getter
    maximum: bool
    #: ... in this direction.
    descending: bool


#: The one StandardGroupByType: ConversationTopic, aggregated on when the item was received.
_STANDARD_GROUPS = {"ConversationTopic": "message:ConversationTopic"}


def _parse_grouping(request: Element, access: AccessContext) -> _Grouping | None:
    """The request's grouping, or None. Raises :class:`~..itemkeys.PathError` for a property that
    cannot group or order groups, or an element the schema does not allow."""
    group = first_child(request, "GroupBy")
    distinguished = first_child(request, "DistinguishedGroupBy")
    if group is not None and distinguished is not None:
        raise PathError(SCHEMA_VALIDATION)  # an xs:choice
    element = group if group is not None else distinguished
    if element is None:
        return None
    direction = element.get("Order", "")
    if direction not in ("Ascending", "Descending"):
        raise PathError(SCHEMA_VALIDATION)  # Order MUST be specified
    if group is not None:
        aggregate_on = first_child(group, "AggregateOn")
        if aggregate_on is None or aggregate_on.get("Aggregate") not in ("Minimum", "Maximum"):
            raise PathError(SCHEMA_VALIDATION)
        key = getter_for(path_child(group))
        aggregate = getter_for(path_child(aggregate_on))
        maximum = aggregate_on.get("Aggregate") == "Maximum"
    else:
        standard = first_child(element, "StandardGroupBy")
        uri = _STANDARD_GROUPS.get((standard.text or "").strip()) if standard is not None else None
        if uri is None:
            raise PathError(SCHEMA_VALIDATION)
        key = getter_for(_field_uri(uri))
        aggregate = getter_for(_field_uri("item:DateTimeReceived"))
        maximum = True
    return _Grouping(
        _hide_masked(key, access),
        _hide_masked(aggregate, access),
        maximum,
        direction == "Descending",
    )


def _field_uri(uri: str) -> Element:
    node = Element("FieldURI")
    node.set("FieldURI", uri)
    return node


def _group(items: list[Item], grouping: _Grouping) -> list[tuple[str, list[Item]]]:
    """``items`` (already in the order within a group they should keep) as ``(GroupIndex, items)``
    groups, ordered by the aggregate of each group -- the stable sort keeps equal groups in the
    order their first item came."""
    members: dict[object, list[Item]] = {}
    names: dict[object, str] = {}
    for item in items:
        value = grouping.key(item)
        identity = group_identity(value)
        members.setdefault(identity, []).append(item)
        names.setdefault(identity, group_index(value))

    def rank(identity: object) -> tuple[bool, object]:
        present = [v for item in members[identity] if (v := grouping.aggregate(item)) is not None]
        if not present:
            return comparable(None)
        pick = max if grouping.maximum else min
        return comparable(pick(present, key=comparable))

    ordered = sorted(members, key=rank, reverse=grouping.descending)
    return [(names[identity], members[identity]) for identity in ordered]


def _page_groups(
    groups: list[tuple[str, list[Item]]], view: IndexedView | FractionalView | None
) -> tuple[list[tuple[str, list[Item]]], Page]:
    """The page ``view`` selects out of the ITEMS of the groups taken in order (the paging counts
    items, as TotalItemsInView does), cut back into the groups it touches."""
    flat = [(number, item) for number, (_name, members) in enumerate(groups) for item in members]
    page = paginate(len(flat), view, max_rows=FIND_COUNT_LIMIT)
    shown: list[tuple[str, list[Item]]] = []
    last_group: int | None = None
    for number, item in flat[page.start : page.stop]:
        if number != last_group:
            shown.append((groups[number][0], []))
            last_group = number
        shown[-1][1].append(item)
    return shown, page


def _masked_predicate(access: AccessContext, node: Node) -> Callable[[Item], bool]:
    """The compiled QueryString predicate, wrapped so an item masked for THIS viewer
    (private and no ViewPrivateItems) is admitted unconditionally.

    Today's enumeration returns such an item masked and leaks nothing, so every
    query path must too — otherwise a content predicate over real (unmasked)
    fields would be a presence oracle. Masked items are rendered masked by the
    shared serialize tail and counted in TotalItemsInView, so their presence stays
    query-independent. Shared by the QueryString view and ContactsView's query half.
    """
    predicate = compile_predicate(node)

    def wrapped(item: Item) -> bool:
        if is_private(item) and not access.can_view_private(item.mailbox_id):
            return True
        return predicate(item)

    return wrapped


def _matched_items(
    session: Session, access: AccessContext, parent: Folder, node: Node
) -> list[Item]:
    """The full matched view for a QueryString request, newest-first."""
    mailbox = session.get(Mailbox, parent.mailbox_id)
    assert mailbox is not None  # a resolved folder's mailbox_id is a live FK
    hits = search_items(
        session,
        mailbox,
        folder_fids=[parent.fid],
        free_text=None,
        deep=False,
        predicate=_masked_predicate(access, node),
    )
    return [hit.item for hit in hits]  # newest-first via search_items' _sort_key


def _folder_items(
    session: Session, parent: Folder, narrowing: Sequence[ColumnElement[bool]] | None = None
) -> list[Item]:
    """All of a folder's normal items, newest first — the materialized default order (see
    :func:`_newest_first`). ``narrowing`` is the database pre-filter of a restriction (a superset of
    what it matches, possibly empty); given, the rows' properties, recipients and attachments are
    loaded together, for the exact test that follows."""
    statement = (
        select(Item)
        .where(Item.folder_id == parent.id, Item.is_associated.is_(False), *(narrowing or ()))
        .order_by(*_newest_first())
    )
    if narrowing is not None:
        statement = statement.options(
            selectinload(Item.properties),
            selectinload(Item.recipients),
            selectinload(Item.attachments),
        )
    return list(session.scalars(statement).all())


def _restricted(items: list[Item], matches: Predicate | None, access: AccessContext) -> list[Item]:
    """``items`` that satisfy the restriction. An item masked for THIS viewer (private, and no
    ViewPrivateItems) is kept whatever it says, so a test over its real fields cannot be used to
    find out what the masked stub keeps back (the QueryString path does the same)."""
    if matches is None:
        return items
    return [
        item
        for item in items
        if (is_private(item) and not access.can_view_private(item.mailbox_id)) or matches(Row(item))
    ]


@dataclass(slots=True)
class _ContactsView:
    max_entries: int
    initial: str | None
    final: str | None


def _parse_contacts_view(element: Element) -> _ContactsView | None:
    """Parse m:ContactsView, or None when MaxEntriesReturned is invalid.

    Non-numeric or < 1 MaxEntriesReturned is ErrorInvalidPagingMaxRows (the
    _paging contract); a present-but-empty InitialName/FinalName is treated as
    absent (an unbounded end of the range). The view holds at most
    :data:`FIND_COUNT_LIMIT` entries: that is what an absent MaxEntriesReturned means, and
    a bigger one is lowered to it.
    """
    raw = element.get("MaxEntriesReturned")
    max_entries = FIND_COUNT_LIMIT
    if raw is not None:
        try:
            asked = int(raw)
        except ValueError:
            return None
        if asked < 1:
            return None
        max_entries = min(asked, max_entries)
    return _ContactsView(
        max_entries, element.get("InitialName") or None, element.get("FinalName") or None
    )


def _display_name(item: Item) -> str:
    """The casefolded contact display key: stored FileAs, else the subject."""
    return (_file_as(item) or item.subject or "").casefold()


def _is_contact_class(message_class: str) -> bool:
    return message_class.startswith("IPM.Contact") or message_class == "IPM.DistList"


def _contacts_view_items(
    session: Session,
    access: AccessContext,
    parent: Folder,
    view: _ContactsView,
    query_node: Node | None,
    sort_keys: list[tuple[Getter, bool]],
    matches: Predicate | None = None,
) -> list[Item]:
    """The in-range contact view: contact/distlist items whose display name falls in
    [InitialName, FinalName], ordered by display name (or an explicit SortOrder).

    FinalName is inclusive by prefix too (``FinalName="smith"`` admits
    "smith, john"). A QueryString predicate (with the masked-item bypass) is ANDed
    with the class+range filter; an explicit SortOrder wins over the name order.
    """
    initial = view.initial.casefold() if view.initial else None
    final = view.final.casefold() if view.final else None
    admit = _masked_predicate(access, query_node) if query_node is not None else None

    def in_view(item: Item) -> bool:
        if not _is_contact_class(item.message_class):
            return False
        name = _display_name(item)
        if initial is not None and name < initial:
            return False
        if final is not None and not (name <= final or name.startswith(final)):
            return False
        return admit(item) if admit is not None else True

    items = _restricted(
        [item for item in _folder_items(session, parent) if in_view(item)], matches, access
    )
    if sort_keys:
        return _apply_sort(items, sort_keys)
    return sorted(items, key=lambda item: (_display_name(item), item.mid))


# --------------------------------------------------------------------------- #
# m:CalendarView
# --------------------------------------------------------------------------- #

#: ResponseCodeType values ([MS-OXWSCDATA] 2.2.5.24) a CalendarView window can earn.
_SCHEMA_VALIDATION = "ErrorSchemaValidation"
_VALUE_OUT_OF_RANGE = "ErrorValueOutOfRange"
_END_BEFORE_START = "ErrorCalendarEndDateIsEarlierThanStartDate"
_RANGE_TOO_BIG = "ErrorCalendarViewRangeTooBig"
_NOT_A_CALENDAR = "ErrorCalendarFolderIsInvalidForCalendarView"

#: The most rows one CalendarView answer carries -- Exchange's own default FindCountLimit. The
#: protocol documents no limit of its own, and a view has no offset to page with, so a request
#: that asks for more (or names no MaxEntriesReturned) gets this many and
#: ``IncludesLastItemInRange="false"``; the caller narrows the window.
_CALENDAR_VIEW_MAX_ENTRIES = 1000

#: How wide a window may be: ErrorCalendarViewRangeTooBig is "the range for calendar paging is
#: larger than two years" ([MS-OXWSCDATA] ResponseCodeType).
_CALENDAR_VIEW_MAX_YEARS = 2

#: The extremes a client writes for "no bound": .NET's DateTime.MinValue / MaxValue.
#: ErrorValueOutOfRange is "a calendar view start date or end date was set to 1/1/0001 12:00:00 AM
#: or 12/31/9999 11:59:59 PM" ([MS-OXWSCDATA]).
_VIEW_MIN = datetime(1, 1, 1)
_VIEW_MAX = datetime(9999, 12, 31, 23, 59, 59)

#: xs:dateTime as the CalendarViewType attributes are (optional zone designator).
_XS_DATETIME = re.compile(r"-?\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?")


@dataclass(frozen=True, slots=True)
class _CalendarView:
    """A validated m:CalendarView: the window (aware UTC) and how many rows to return."""

    start: datetime
    end: datetime
    max_entries: int


def _view_bound(raw: str | None, header_zone: Element | None) -> datetime | str:
    """One StartDate / EndDate as an aware UTC instant, or the response code naming the fault.

    A value with ``Z`` or an offset is read as written; a zone-less one is local to the request's
    ``t:TimeZoneContext`` zone when it has one, else UTC (the rule every EWS dateTime here
    follows). A missing or malformed attribute breaks the schema (both are ``use="required"``).
    """
    text = (raw or "").strip()
    if _XS_DATETIME.fullmatch(text) is None:
        return _SCHEMA_VALIDATION
    try:
        written = datetime.fromisoformat(text)
    except ValueError:
        return _SCHEMA_VALIDATION
    if written.replace(tzinfo=None) <= _VIEW_MIN or written.replace(tzinfo=None) >= _VIEW_MAX:
        return _VALUE_OUT_OF_RANGE
    zone = context_zone(header_zone, written.year) if written.tzinfo is None else None
    try:
        instant = _parse_ews_datetime(localize_naive(text, zone))
    except OverflowError:  # an offset pushes the instant past the calendar's ends
        return _VALUE_OUT_OF_RANGE
    return instant if instant is not None else _SCHEMA_VALIDATION


def _two_years_after(moment: datetime) -> datetime:
    """``moment`` plus :data:`_CALENDAR_VIEW_MAX_YEARS` calendar years (29 Feb lands on 28 Feb)."""
    year = moment.year + _CALENDAR_VIEW_MAX_YEARS
    try:
        return moment.replace(year=year)
    except ValueError:
        pass
    try:
        return moment.replace(year=year, day=28)
    except ValueError:  # past the last year there is: nothing can be wider than that
        return datetime.max.replace(tzinfo=UTC)


def _parse_calendar_view(element: Element, header_zone: Element | None) -> _CalendarView | str:
    """The validated m:CalendarView, or the ResponseCodeType the request is answered with.

    [MS-OXWSMTGS] 2.2.4.9 gives the view StartDate and EndDate (both required) and, through
    BasePagingType, an optional MaxEntriesReturned; [MS-OXWSCDATA] names the ways a window is
    refused, checked here in this order:

    * a missing or malformed date -> ``ErrorSchemaValidation``;
    * a date at the calendar's extreme (0001-01-01T00:00:00 / 9999-12-31T23:59:59) ->
      ``ErrorValueOutOfRange``;
    * a MaxEntriesReturned that is not a positive integer -> ``ErrorInvalidPagingMaxRows`` (as for
      the other paging views);
    * ``EndDate`` before ``StartDate`` -> ``ErrorCalendarEndDateIsEarlierThanStartDate``
      (an empty window, ``EndDate == StartDate``, is valid and matches only what spans the instant);
    * a window wider than two years -> ``ErrorCalendarViewRangeTooBig``.

    Rows are capped at :data:`_CALENDAR_VIEW_MAX_ENTRIES`; MaxEntriesReturned lowers that.
    """
    start = _view_bound(element.get("StartDate"), header_zone)
    end = _view_bound(element.get("EndDate"), header_zone)
    for bound in (start, end):
        if isinstance(bound, str):
            return bound
    assert isinstance(start, datetime) and isinstance(end, datetime)  # narrowed by the loop
    max_entries = _CALENDAR_VIEW_MAX_ENTRIES
    raw = element.get("MaxEntriesReturned")
    if raw is not None:
        try:
            asked = int(raw)
        except ValueError:
            return _PAGING_MAX_ROWS
        if asked < 1:
            return _PAGING_MAX_ROWS
        max_entries = min(asked, max_entries)
    if end < start:
        return _END_BEFORE_START
    if end > _two_years_after(start):
        return _RANGE_TOO_BIG
    return _CalendarView(start, end, max_entries)


def _is_calendar_folder(folder: Folder) -> bool:
    """Whether a CalendarView may be asked of ``folder``: it holds appointments (the
    ``IPF.Appointment`` container class, which the Calendar and its subfolders have)."""
    return folder.folder_class.lower().startswith("ipf.appointment")


def _calendar_folder_items(session: Session, folder: Folder) -> list[Item]:
    """The appointments of a calendar folder, properties loaded (every one is read to place it)."""
    statement = (
        select(Item)
        .where(
            Item.folder_id == folder.id,
            Item.is_associated.is_(False),
            Item.message_class.like("IPM.Appointment%"),
        )
        .options(selectinload(Item.properties))
        .order_by(Item.mid)
    )
    return list(session.scalars(statement).all())


def _calendar_view_rows(
    session: Session,
    folder: Folder,
    view: _CalendarView,
    matches: Predicate | None,
    access: AccessContext,
) -> tuple[list[CalendarViewEntry], int, bool]:
    """``(rows, total, includes_last)``: the first ``view.max_entries`` rows of the window by
    start that satisfy the restriction (if any), how many the whole window holds, and whether
    these reach the end of it."""
    everything = calendar_view(_calendar_folder_items(session, folder), view.start, view.end)
    if matches is not None:
        everything = [
            row
            for row in everything
            if (is_private(row.item) and not access.can_view_private(row.item.mailbox_id))
            or matches(Row(row.item, row.start, row.end))
        ]
    rows = everything[: view.max_entries]
    return rows, len(everything), len(rows) >= len(everything)


@operation("FindItem")
def handle_find_item(ctx: EwsContext) -> str:
    def error(code: str) -> str:
        return operation_response("FindItem", [response_message("FindItem", "Error", code)])

    if ctx.request.get("Traversal", "Shallow") != "Shallow":
        return error("ErrorInvalidArgument")

    # m:CalendarView is a view of its own -- the schema makes it one of the four view elements --
    # and drives the answer (the others are log-ignored, as for ContactsView below).
    calendar: _CalendarView | None = None
    calendar_el = first_child(ctx.request, "CalendarView")
    if calendar_el is not None:
        parsed_view = _parse_calendar_view(calendar_el, ctx.header.time_zone_context)
        if isinstance(parsed_view, str):
            logger.warning(
                "FindItem m:CalendarView refused (%s): StartDate=%s EndDate=%s "
                "MaxEntriesReturned=%s",
                parsed_view,
                _safe_attr(calendar_el.get("StartDate")),
                _safe_attr(calendar_el.get("EndDate")),
                _safe_attr(calendar_el.get("MaxEntriesReturned")),
            )
            return error(parsed_view)
        calendar = parsed_view
        others = [
            name
            for name in ("IndexedPageItemView", "FractionalPageItemView", "ContactsView")
            if first_child(ctx.request, name) is not None
        ]
        if others:
            logger.warning("FindItem CalendarView with %s (ignored)", ", ".join(others))

    # m:ContactsView is its own paged, name-windowed view (mutually exclusive with the
    # paging views on the wire). When present it drives paging, so the paging contract is
    # skipped and any such element is log-ignored.
    page_view: IndexedView | FractionalView | None = None
    contacts_el = first_child(ctx.request, "ContactsView")
    if calendar is not None:
        contacts_view = None
    elif contacts_el is not None:
        contacts_view = _parse_contacts_view(contacts_el)
        if contacts_view is None:
            return error(_PAGING_MAX_ROWS)
        ignored = [
            name
            for name in ("IndexedPageItemView", "FractionalPageItemView")
            if first_child(ctx.request, name) is not None
        ]
        if ignored:
            logger.warning("FindItem ContactsView with %s (paging ignored)", ", ".join(ignored))
    else:
        contacts_view = None
        if first_child(ctx.request, "SeekToConditionPageItemView") is not None:
            # The view seeks to the first item satisfying a Restriction (its Condition) and pages
            # from there; the spec says nothing of where that page starts or what it reports,
            # and a page from the wrong place is worse than none.
            logger.warning("FindItem m:SeekToConditionPageItemView refused (seek not modelled)")
            return error(_UNSUPPORTED_QUERY_FILTER)
        try:
            page_view = parse_page_view(
                ctx.request, "IndexedPageItemView", "FractionalPageItemView"
            )
        except PagingError as exc:
            return error(exc.code)

    shape = item_response_shape(ctx.request)
    extended = requested_extended_field_uris(ctx.request)

    # An empty or match-all-degrading QueryString is treated as absent —
    # the whole-folder fast path. m:Restriction is honored by nobody: it is logged
    # (session-2 evidence) and ignored, never errored, even alongside a QueryString.
    raw_query = _query_string_text(ctx.request)
    node: Node | None = parse_query_string(raw_query) if raw_query else None
    unknown_tokens = unknown_field_terms(node) if node is not None else []
    _log_find_item(ctx.request, raw_query, unknown_tokens)
    query_node = node if node is not None and not isinstance(node, MatchAll) else None
    matches: Predicate | None = None
    narrowing: list[ColumnElement[bool]] | None = None
    restriction_element = first_child(ctx.request, "Restriction")
    if restriction_element is not None:
        try:
            matches = compile_item_restriction(restriction_element)
        except RestrictionError as exc:
            return error(exc.code)
        narrowing = list(narrowing_conditions(restriction_element))
    sort_keys: list[tuple[Getter, bool]] = []
    grouping: _Grouping | None = None
    if calendar is None:  # a CalendarView is the window by start: no order of its own to ask for
        try:
            sort_keys = _parse_sort_order(ctx.request, ctx.access)
            grouping = _parse_grouping(ctx.request, ctx.access)
        except PathError as exc:
            return error(exc.code)

    def answer(reference: Element) -> str:
        # scope -> filter -> order -> page -> render. With no ContactsView, no
        # QueryString and no (supported) SortOrder — every request the enabled suites
        # send — the SQL count+offset/limit fast path by mid runs. Otherwise the view
        # materializes: contact/matched/whole-folder list, sorted, then paged.
        parent = folder_for_reference(ctx.session, ctx.mailbox, reference, access=ctx.access)
        if parent is None:
            return response_message("FindItem", "Error", "ErrorFolderNotFound")
        logger.info("FindItem parent fid=%s folder_class=%s", parent.fid, parent.folder_class)
        if calendar is not None:
            if not _is_calendar_folder(parent):
                return response_message("FindItem", "Error", _NOT_A_CALENDAR)
            try:
                rows, total, includes_last = _calendar_view_rows(
                    ctx.session, parent, calendar, matches, ctx.access
                )
            except RestrictionError as exc:  # a constant that does not fit the property
                return response_message("FindItem", "Error", exc.code)
            inner = _render_root(
                [row.item for row in rows],
                _plain_attributes(total, includes_last),
                shape=shape,
                extended=extended,
                access=ctx.access,
                server_version=ctx.header.request_server_version,
                occurrences=[row.occurrence for row in rows],
            )
            return response_message("FindItem", "Success", "NoError", inner)
        groups: list[tuple[str, list[Item]]] | None = None
        try:
            if contacts_view is not None:
                in_range = _contacts_view_items(
                    ctx.session, ctx.access, parent, contacts_view, query_node, sort_keys, matches
                )
                total = len(in_range)
                items = in_range[: contacts_view.max_entries]
                # ContactsView has no IndexedPagingOffset
                attributes = _plain_attributes(total, len(items) >= total)
                if grouping is not None:
                    groups = _group(items, grouping)
            elif query_node is None and matches is None and not sort_keys and grouping is None:
                items, page = _page(ctx.session, parent, page_view)
                attributes = page.attributes
            else:
                if query_node is not None:
                    view = _matched_items(ctx.session, ctx.access, parent, query_node)
                else:
                    # In a mailbox that is not the caller's a private item is masked, not tested
                    # (see _restricted): the database must not drop it first.
                    own = parent.mailbox_id == ctx.mailbox.id
                    view = _folder_items(
                        ctx.session, parent, narrowing if own or narrowing is None else []
                    )
                view = _restricted(view, matches, ctx.access)
                if sort_keys:
                    view = _apply_sort(view, sort_keys)
                if grouping is not None:
                    groups, page = _page_groups(_group(view, grouping), page_view)
                    items, attributes = [], page.attributes
                else:
                    page = paginate(len(view), page_view, max_rows=FIND_COUNT_LIMIT)
                    items, attributes = view[page.start : page.stop], page.attributes
        except RestrictionError as exc:  # a constant that does not fit the property
            return response_message("FindItem", "Error", exc.code)
        inner = _render_root(
            items,
            attributes,
            shape=shape,
            extended=extended,
            access=ctx.access,
            server_version=ctx.header.request_server_version,
            groups=groups,
        )
        return response_message("FindItem", "Success", "NoError", inner)

    parents = requested_parent_folder_elements(ctx.request)
    messages = answer_ids("FindItem", parents, answer, "", max_ids=MAX_PARENT_FOLDERS)
    return operation_response("FindItem", messages)
