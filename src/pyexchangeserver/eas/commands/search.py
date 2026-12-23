"""Search ([MS-ASCMD] 2.2.1.16) — query the mailbox store (or GAL/DocumentLibrary).

The **Mailbox** facet (``Store/Name = Mailbox``) is a read-only
free-text/subject query over one or more collections, with DeepTraversal,
Range paging, and the ``Result`` shape MS-ASHTTP later needs (Class/LongId/
CollectionId/Properties). The store search itself lives in the additive
:func:`pyexchangeserver.store.search.search_items`; this handler is the WBXML
projection plus the query-well-formedness rules that decide the Status code.

Status handling ([MS-ASCMD] 2.2.3.162.12): the per-store scope status lives at
``Search/Response/Store/Status`` (this is what the suite reads for every case,
including the error cases sent as raw WBXML). A query that misplaces a
recognized element outside the ``And`` container, uses ``Or`` outside it, or repeats
``And`` is *too complex* -> Status 8; an ``And`` carrying an element that is not
a valid search parameter is *invalid* -> Status 2. A successful command also
carries a global ``Search/Status`` of 1 (the value the typed clients read off
the top level).

The ``And`` may carry ``Class``, ``CollectionId``, ``FreeText``, ``ConversationId`` (only the
items of that conversation), ``GreaterThan`` / ``LessThan`` (``email:DateReceived`` after / before
a ``Value``) and one ``Or`` of ``FreeText`` / ``GreaterThan`` / ``LessThan`` (any of them); every
part must hold.

``Range`` ([MS-ASCMD] 2.2.3.143.3) "specifies the maximum number of matching entries to return",
``m-n`` zero-based inclusive, and the same table caps a Mailbox and a GAL answer at 100 entries.
The request is **clamped**, not refused: the iPhone asks for ``0-100`` (101 entries) on every
keystroke of a recipient, and the spec's own Mailbox example asks for ``0-999`` and gets its
results (Status 1). The answer holds at most 100 entries, its ``Range`` names the entries actually
carried and its ``Total`` the matches found, so a client can page on. Store Status 12 ("End of
retrievable range warning", 2.2.3.177.13) is for a Range that *starts* past the last match -- the
requested range "has gone past the end of the range of retrievable results".

The **GAL** facet (``Store/Name = GAL``) serves ``gal:DisplayName`` +
``gal:EmailAddress`` per active-user hit from the shared
:func:`pyexchangeserver.store.search.gal_hits` — no other GAL attributes are
stored. DocumentLibrary (and any other non-Mailbox store) stays out of scope;
a request naming one gets an empty successful store rather than a 501, so a
mis-scoped request never crashes the endpoint.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from ...content.recurrence import parse_instant
from ...store import Item
from ...store.search import SearchHit, gal_hits, search_items, text_matches
from ..dataclasses import BodyPartPreference, BodyPreference, for_folder, is_served
from ..dataclasses.calendar import SYNC_ONLY
from ..dataclasses.datatypes import parse_int
from ..dataclasses.email import (
    _conversation_id_value,
    parse_body_part_preferences,
    parse_body_preferences,
    serialize_for_request,
)
from ..wbxml import Element
from .base import EasContext, command, mailbox_for
from .sync import EAS_CLASS_BY_FOLDER_CLASS

SEARCH = "Search"
AIRSYNC = "AirSync"
GAL = "GAL"

#: The most entries one Mailbox / GAL answer holds -- also what a request with no Range gets
#: ([MS-ASCMD] 2.2.3.143.3: default Range 0-99, "maximum results returned" 100).
MAX_RESULTS = 100
DEFAULT_WINDOW = MAX_RESULTS
#: Store Status 12, "End of retrievable range warning" ([MS-ASCMD] 2.2.3.177.13): the requested
#: range starts beyond the last result that can be returned.
STATUS_END_OF_RANGE = "12"

#: Recognized query elements that are only valid inside the ``And`` container;
#: any of these as a direct child of ``Query`` makes the search too complex
#: ([MS-ASCMD] R923/R2032/R3105/R3143/R3220/R2086 -> Status 8).
_AND_ONLY = frozenset(
    {"Class", "CollectionId", "FreeText", "ConversationId", "GreaterThan", "LessThan"}
)
#: Serializer children that are not members of SearchResponse.xsd's SearchProperties choice, so a
#: Search ``Properties`` leaves them out: the item-level ``email2:MeetingMessageType``
#: ([MS-ASEMAIL] 2.2.2.47) a meeting request carries when it is synced (S14 Search validates
#: every Result against the schema, and a hit on a meeting request would otherwise break it), and
#: the day an orphan instance is (:data:`~..dataclasses.calendar.SYNC_ONLY`).
_NOT_SEARCHABLE = frozenset({("Email2", "MeetingMessageType"), SYNC_ONLY})

#: Elements a mailbox ``And`` may contain. Anything else is an invalid search
#: parameter ([MS-ASCMD] R4329 -> Status 2; S14_TC11 smuggles in an email:To).
_AND_ALLOWED = _AND_ONLY | {"Or"}
#: What an ``Or`` may hold ([MS-ASCMD] 2.2.3.126); a recognized query element anywhere else is too
#: complex (8), an unknown one invalid (2).
_OR_ALLOWED = frozenset({"FreeText", "GreaterThan", "LessThan"})
_OR_TOO_COMPLEX = (_AND_ONLY | {"And", "Or"}) - _OR_ALLOWED


def _first(element: Element | None, tag: str) -> Element | None:
    return element.find(tag) if element is not None else None


def _mailbox_query_status(query: Element) -> str | None:
    """Well-formedness of a mailbox Query; None when it is acceptable.

    Returns ``"8"`` (SearchTooComplex) for an ``Or`` outside an ``And``, a repeated ``And`` or
    ``Or``, or a recognized query element placed outside ``And`` (or inside an ``Or`` it does not
    belong in); ``"2"`` for a foreign element inside ``And`` / ``Or``.
    """
    ands = [c for c in query.children if c.tag == "And"]
    if any(c.tag == "Or" for c in query.children):
        return "8"
    if len(ands) > 1:
        return "8"
    for child in query.children:
        if child.tag != "And" and child.tag in _AND_ONLY:
            return "8"
    inside = ands[0].children if ands else []
    for child in inside:
        if child.tag not in _AND_ALLOWED:
            return "2"
    ors = [c for c in inside if c.tag == "Or"]
    if len(ors) > 1:
        return "8"
    for or_el in ors:
        for child in or_el.children:
            if child.tag in _OR_TOO_COMPLEX:
                return "8"
            if child.tag not in _OR_ALLOWED:
                return "2"
    return None


Predicate = Callable[[Item], bool]


@dataclass(slots=True)
class _Criteria:
    """The parts of a mailbox ``And``: the scope (CollectionIds, Classes), the term
    ``search_items`` matches (FreeText) and the tests every hit must pass."""

    collection_ids: list[str] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    free_text: str | None = None
    tests: list[Predicate] = field(default_factory=list)


def _guid_hex(value: str) -> str:
    """A GUID spelled any way a client might (braces, dashes, either case) as bare lower hex."""
    return re.sub(r"[^0-9a-f]", "", value.lower())


def _date_test(element: Element, *, after: bool) -> Predicate | None:
    """The ``GreaterThan`` / ``LessThan`` on ``email:DateReceived``, as a test; None if the
    element is not a well-formed one (``DateReceived`` before a dateTime ``Value``)."""
    tags = [child.tag for child in element.children]
    if tags[:2] != ["DateReceived", "Value"]:
        return None
    limit = parse_instant(element.children[1].text)
    if limit is None:
        return None

    def test(item: Item) -> bool:
        received = item.date_received
        return received is not None and (received > limit if after else received < limit)

    return test


def _or_test(or_el: Element) -> Predicate | None:
    """An ``Or`` of FreeText / GreaterThan / LessThan terms: any one holds. None when a term is
    malformed. An empty ``Or`` says nothing and so admits everything."""
    terms: list[Predicate] = []
    for child in or_el.children:
        if child.tag == "FreeText":
            needle = child.text or ""
            terms.append(lambda item, needle=needle: text_matches(item, needle))
        else:
            term = _date_test(child, after=child.tag == "GreaterThan")
            if term is None:
                return None
            terms.append(term)
    if not terms:
        return lambda _item: True
    return lambda item: any(term(item) for term in terms)


def _and_criteria(query: Element) -> _Criteria | None:
    """The criteria drawn from the query's ``And``; None when one of its terms is malformed
    (the request is invalid, Status 2)."""
    ands = [c for c in query.children if c.tag == "And"]
    scope = ands[0] if ands else query
    criteria = _Criteria()
    free_texts: list[str] = []
    for child in scope.children:
        if child.tag == "CollectionId" and child.text:
            criteria.collection_ids.append(child.text)
        elif child.tag == "Class" and child.text:
            criteria.classes.append(child.text)
        elif child.tag == "FreeText" and child.text:
            free_texts.append(child.text)
        elif child.tag == "ConversationId":
            raw = child.data.hex() if child.data is not None else (child.text or "")
            wanted = _guid_hex(raw)
            if not wanted:
                return None
            criteria.tests.append(
                lambda item, wanted=wanted: _guid_hex(_conversation_id_value(item)) == wanted
            )
        elif child.tag in ("GreaterThan", "LessThan"):
            test = _date_test(child, after=child.tag == "GreaterThan")
            if test is None:
                return None
            criteria.tests.append(test)
        elif child.tag == "Or":
            test = _or_test(child)
            if test is None:
                return None
            criteria.tests.append(test)
    criteria.free_text = free_texts[0] if free_texts else None
    return criteria


def _range(options: Element | None) -> tuple[int, int] | None:
    """Parse the last ``Range`` option ("m-n", zero-based inclusive)."""
    if options is None:
        return None
    ranges = [c.text for c in options.children if c.tag == "Range" and c.text]
    if not ranges:
        return None
    start, _, end = ranges[-1].partition("-")
    lo, hi = parse_int(start), parse_int(end)
    if lo is None or hi is None:
        return None
    return lo, hi


def _page[T](hits: list[T], options: Element | None) -> tuple[int, list[T]] | None:
    """The slice of ``hits`` a Search answer carries, as ``(start, entries)``.

    No ``Range``: the default 0-99. A ``Range`` of ``m-n`` is the *most* the client wants
    ([MS-ASCMD] 2.2.3.143.3), so an ``n`` that asks for more than :data:`MAX_RESULTS` entries is cut
    to ``m + 99`` (an iPhone's ``0-100`` is answered with 100 entries, ``Range`` 0-99) -- never
    refused. None when the range starts past the end of the matches (``m`` > 0 and ``m`` at or
    after the last one): Status 12, "the requested range has gone past the end of the range of
    retrievable results". A first page (``m`` = 0) with nothing to show is not that -- it is the
    ordinary no-match answer.
    """
    rng = _range(options)
    if rng is None:
        return 0, hits[:MAX_RESULTS]
    start, end = rng
    if start > 0 and start >= len(hits):
        return None
    end = min(end, start + MAX_RESULTS - 1)
    return start, hits[start : end + 1]


def _serialize_result(
    hit: SearchHit, prefs: list[BodyPreference], body_parts: Sequence[BodyPartPreference] = ()
) -> Element:
    """One ``Result`` per the SearchResponse XSD: Class, LongId, CollectionId,
    Properties (the item's data-class fields re-parented under Search)."""
    result = Element(SEARCH, "Result")
    eas_class = EAS_CLASS_BY_FOLDER_CLASS.get(hit.folder.folder_class, "Email")
    result.add(Element(AIRSYNC, "Class", text=eas_class))
    result.add(Element(SEARCH, "LongId", text=f"{hit.folder.fid}:{hit.item.mid}"))
    result.add(Element(AIRSYNC, "CollectionId", text=str(hit.folder.fid)))
    properties = result.add(Element(SEARCH, "Properties"))
    data_class = for_folder(hit.folder.folder_class) or for_folder("IPF.Note")
    assert data_class is not None
    # Reuse the class serializer's field elements (email:*/airsyncbase:*/...),
    # all valid members of the SearchProperties choice, under a Search container.
    properties.children = [
        child
        for child in serialize_for_request(data_class, hit.item, prefs, body_parts).children
        if (child.ns, child.tag) not in _NOT_SEARCHABLE
    ]
    return result


def _gal_store(ctx: EasContext, store_el: Element, response: Element) -> Element:
    """The GAL store: one Result of gal:DisplayName + gal:EmailAddress per hit.

    The needle is the ``Store>Query`` element's text (no query tree); paging
    and the ``Range``/``Total`` tail follow the mailbox pattern, and a no-match
    answer keeps the single-empty-``Result`` shape the facet had before.
    """
    query_el = store_el.find("Query")
    needle = (query_el.text or "").casefold() if query_el is not None else ""
    hits = gal_hits(ctx.session, needle)
    total = len(hits)
    window = _page(hits, store_el.find("Options"))
    if window is None:
        _store_error(response, STATUS_END_OF_RANGE)
        return response
    start, page = window
    response.add(Element(SEARCH, "Status", text="1"))
    store = response.add(Element(SEARCH, "Response")).add(Element(SEARCH, "Store"))
    store.add(Element(SEARCH, "Status", text="1"))
    if not page:
        # No matches: a single empty Result element ([MS-ASCMD] R3847).
        store.add(Element(SEARCH, "Result"))
        return response
    for name, email in page:
        properties = store.add(Element(SEARCH, "Result")).add(Element(SEARCH, "Properties"))
        properties.add(Element(GAL, "DisplayName", text=name))
        properties.add(Element(GAL, "EmailAddress", text=email))
    store.add(Element(SEARCH, "Range", text=f"{start}-{start + len(page) - 1}"))
    store.add(Element(SEARCH, "Total", text=str(total)))
    return response


def _store_error(response: Element, status: str) -> None:
    """Report a per-Store error, with the required top-level ``Search/Status``.

    The Search response carries two Status elements ([MS-ASCMD] 2.2.3.177.13): a
    global ``Search/Status`` (child of ``Search``, valid values 1/3) that "indicates
    only that the overall Search command request was processed correctly", followed
    by the per-``Store`` status carrying the specific too-complex (8) / invalid (2)
    code. The global Status is *required* and must precede ``Response`` in the
    schema — a too-complex query is still processed correctly, so it is 1. Omitting
    it is the S14_TC30 bug: the typed clients read ``response.Status`` first (the
    adapter's timeout-retry check does ``Status.Equals("10")``), and a missing
    global Status deserializes to null and NREs. The sibling too-complex cases
    (TC02-TC05) send raw WBXML and read only the store status, so they never
    exercise the typed path; TC30 sends its ``<Or>`` query through the typed Search
    adapter and is the only one that does.
    """
    response.add(Element(SEARCH, "Status", text="1"))
    store = response.add(Element(SEARCH, "Response")).add(Element(SEARCH, "Store"))
    store.add(Element(SEARCH, "Status", text=status))


@command("Search")
def handle_search(ctx: EasContext) -> Element:
    response = Element(SEARCH, "Search")
    store_el = _first(ctx.request, "Store")
    if store_el is None:
        _store_error(response, "2")  # no Store: invalid request
        return response

    name_el = store_el.find("Name")
    if name_el is not None and name_el.text == "GAL":
        return _gal_store(ctx, store_el, response)
    if name_el is not None and name_el.text not in (None, "Mailbox"):
        # DocumentLibrary (and any other non-Mailbox store) is out of scope:
        # answer an empty success rather than 501 so a mis-scoped request never
        # fails the endpoint.
        response.add(Element(SEARCH, "Status", text="1"))
        store = response.add(Element(SEARCH, "Response")).add(Element(SEARCH, "Store"))
        store.add(Element(SEARCH, "Status", text="1"))
        store.add(Element(SEARCH, "Result"))
        return response

    query_el = store_el.find("Query")
    status = _mailbox_query_status(query_el) if query_el is not None else "2"
    if status is not None:
        _store_error(response, status)
        return response
    assert query_el is not None

    criteria = _and_criteria(query_el)
    if criteria is None:
        _store_error(response, "2")  # a GreaterThan / LessThan / ConversationId we cannot read
        return response
    collection_ids, classes, free_text = (
        criteria.collection_ids,
        criteria.classes,
        criteria.free_text,
    )
    options_el = store_el.find("Options")
    deep = options_el is not None and options_el.find("DeepTraversal") is not None
    prefs = parse_body_preferences(options_el)
    body_parts = parse_body_part_preferences(options_el)

    if collection_ids:
        folder_fids: list[int] | None = [
            fid for cid in collection_ids if (fid := parse_int(cid)) is not None
        ]
    else:
        folder_fids = None  # no CollectionId: search the whole mailbox

    mailbox = mailbox_for(ctx.session, ctx.user)
    hits = [
        h
        for h in search_items(
            ctx.session, mailbox, folder_fids=folder_fids, free_text=free_text, deep=deep
        )
        if is_served(h.item.message_class, h.folder.folder_class)
    ]
    if classes:
        allowed = set(classes)
        hits = [
            h
            for h in hits
            if EAS_CLASS_BY_FOLDER_CLASS.get(h.folder.folder_class, "Email") in allowed
        ]
    for test in criteria.tests:
        hits = [h for h in hits if test(h.item)]

    total = len(hits)
    window = _page(hits, options_el)
    if window is None:
        _store_error(response, STATUS_END_OF_RANGE)
        return response
    start, page = window

    response.add(Element(SEARCH, "Status", text="1"))
    store = response.add(Element(SEARCH, "Response")).add(Element(SEARCH, "Store"))
    store.add(Element(SEARCH, "Status", text="1"))
    if not page:
        # No matches: a single empty Result element ([MS-ASCMD] R3847).
        store.add(Element(SEARCH, "Result"))
        return response
    for hit in page:
        store.add(_serialize_result(hit, prefs, body_parts))
    store.add(Element(SEARCH, "Range", text=f"{start}-{start + len(page) - 1}"))
    store.add(Element(SEARCH, "Total", text=str(total)))
    return response
