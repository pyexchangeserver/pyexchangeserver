"""Find ([MS-ASCMD] 2.2.1.2) — the 16.1 mailbox/GAL search command.

Find is the streamlined successor to Search: a flat ``MailBoxSearchCriterion``
(Query of airsync:Class / airsync:CollectionId / FreeText, plus Range and
DeepTraversal options) instead of Search's And/Or query tree. The mailbox facet
runs over the same additive
:func:`pyexchangeserver.store.search.search_items` the Search command uses; the
GAL facet (``GalSearchCriterion``) serves ``gal:DisplayName`` +
``gal:EmailAddress`` per active-user hit from the shared
:func:`pyexchangeserver.store.search.gal_hits` (no other GAL attributes are
stored).

Status ([MS-ASCMD] 2.2.3.162.6 Status(Find)) has two scopes — the Find element
(global) and the Response element (per-search). A missing/empty SearchId is an
invalid parameter (Status 2). A CollectionId that resolves to no folder means
the client's folder hierarchy is stale (Status 3, FolderSync required). A Range
that does not begin with 0 is a per-Response Status 4, one that is not ``m-n`` with
0 <= m <= n <= 999 ([MS-ASCMD] 2.2.3.143.1) a per-Response Status 2. Otherwise the command
succeeds (Status 1) and returns one Result per match, then the ``Range`` of entries returned
and the ``Total`` found -- or, when nothing matched, no Result and no Range at all
([MS-ASCMD] R38391805), distinct from Search's empty Result.
"""

from __future__ import annotations

from ...store import RecipientType
from ...store.search import SearchHit, gal_hits, search_items
from ..dataclasses import is_served
from ..dataclasses.datatypes import format_email_datetime, parse_int
from ..wbxml import Element
from .base import EasContext, command, folder_by_fid, mailbox_for
from .search import DEFAULT_WINDOW
from .sync import EAS_CLASS_BY_FOLDER_CLASS

FIND = "Find"
AIRSYNC = "AirSync"
EMAIL = "Email"
GAL = "GAL"


def _criterion(request: Element | None) -> tuple[Element | None, bool]:
    """The ExecuteSearch criterion element and whether it is a GAL search."""
    execute = request.find("ExecuteSearch") if request is not None else None
    if execute is None:
        return None, False
    gal = execute.find("GalSearchCriterion")
    if gal is not None:
        return gal, True
    return execute.find("MailBoxSearchCriterion"), False


def _query_fields(criterion: Element) -> tuple[str | None, str | None]:
    """(CollectionId, FreeText) from a mailbox criterion's Query."""
    query = criterion.find("Query")
    if query is None:
        return None, None
    cid_el = query.find("CollectionId")
    free_el = query.find("FreeText")
    return (
        cid_el.text if cid_el is not None else None,
        free_el.text if free_el is not None else None,
    )


def _range(criterion: Element) -> tuple[int, int] | None:
    options = criterion.find("Options")
    range_el = options.find("Range") if options is not None else None
    if range_el is None or not range_el.text:
        return None
    start, _, end = range_el.text.partition("-")
    lo, hi = parse_int(start), parse_int(end)
    if lo is None or hi is None:
        return None
    return lo, hi


#: [MS-ASCMD] 2.2.3.143.1: a Find Range is "m-n" with 0 <= m <= n <= 999.
MAX_RANGE_INDEX = 999


def _range_invalid(criterion: Element) -> bool:
    """Whether the criterion carries a Range that is not ``m-n`` with 0 <= m <= n <= 999."""
    options = criterion.find("Options")
    range_el = options.find("Range") if options is not None else None
    if range_el is None:
        return False
    rng = _range(criterion)
    return rng is None or not 0 <= rng[0] <= rng[1] <= MAX_RANGE_INDEX


def _add_range(resp: Element, start: int, returned: int) -> None:
    """The response ``Range``: which entries of the matches this answer carries."""
    if returned:
        resp.add(Element(FIND, "Range", text=f"{start}-{start + returned - 1}"))


def _gal_query_text(criterion: Element) -> str:
    """The GalSearchCriterion's query text — a text-bearing ``Query`` or a
    ``Query>FreeText`` child; empty means every active user matches."""
    query = criterion.find("Query")
    if query is None:
        return ""
    free = query.find("FreeText")
    if free is not None and free.text:
        return free.text
    return query.text or ""


def _find_gal(ctx: EasContext, response: Element, criterion: Element) -> Element:
    """The GAL facet: one Result of gal:DisplayName + gal:EmailAddress per hit."""
    if _range_invalid(criterion):
        response.add(Element(FIND, "Status", text="1"))
        response.add(Element(FIND, "Response")).add(Element(FIND, "Status", text="2"))
        return response
    hits = gal_hits(ctx.session, _gal_query_text(criterion).casefold())
    rng = _range(criterion)
    if rng is not None and rng[0] != 0:
        # One command, one Range semantics: a Range that does not begin with 0
        # is a per-Response Status 4, exactly as on the mailbox path
        # ([MS-ASCMD] R72172518, S23_TC03).
        response.add(Element(FIND, "Status", text="1"))
        response.add(Element(FIND, "Response")).add(Element(FIND, "Status", text="4"))
        return response
    total = len(hits)
    page = hits[rng[0] : rng[1] + 1] if rng is not None else hits[:DEFAULT_WINDOW]
    response.add(Element(FIND, "Status", text="1"))
    resp = response.add(Element(FIND, "Response"))
    resp.add(Element(FIND, "Status", text="1"))
    for name, email in page:
        properties = resp.add(Element(FIND, "Result")).add(Element(FIND, "Properties"))
        properties.add(Element(GAL, "DisplayName", text=name))
        properties.add(Element(GAL, "EmailAddress", text=email))
    _add_range(resp, rng[0] if rng is not None else 0, len(page))
    resp.add(Element(FIND, "Total", text=str(total)))
    return response


def _formatted(display_name: str, address: str) -> str:
    return f"{display_name} <{address}>" if display_name else address


def _find_properties(hit: SearchHit) -> Element:
    """A Find ``Properties`` element (the restricted FindProperties field set)."""
    item = hit.item
    properties = Element(FIND, "Properties")
    properties.add(Element(EMAIL, "Subject", text=item.subject))
    sender = next((r for r in item.recipients if r.recipient_type == RecipientType.ORIG), None)
    if sender is not None:
        properties.add(
            Element(EMAIL, "From", text=_formatted(sender.display_name, sender.email_address))
        )
    if item.date_received is not None:
        received = format_email_datetime(item.date_received)
        properties.add(Element(EMAIL, "DateReceived", text=received))
    to = [r for r in item.recipients if r.recipient_type == RecipientType.TO]
    if to:
        properties.add(
            Element(
                EMAIL, "DisplayTo", text="; ".join(r.display_name or r.email_address for r in to)
            )
        )
    properties.add(Element(EMAIL, "Importance", text="1"))
    properties.add(Element(EMAIL, "Read", text="1" if item.is_read else "0"))
    if item.body_preview:
        properties.add(Element(FIND, "Preview", text=item.body_preview))
    properties.add(Element(FIND, "HasAttachments", text="1" if item.attachments else "0"))
    return properties


def _serialize_result(hit: SearchHit) -> Element:
    """One Find ``Result``: Class, ServerId, CollectionId, Properties."""
    result = Element(FIND, "Result")
    eas_class = EAS_CLASS_BY_FOLDER_CLASS.get(hit.folder.folder_class, "Email")
    result.add(Element(AIRSYNC, "Class", text=eas_class))
    result.add(Element(AIRSYNC, "ServerId", text=str(hit.item.mid)))
    result.add(Element(AIRSYNC, "CollectionId", text=str(hit.folder.fid)))
    result.add(_find_properties(hit))
    return result


@command("Find")
def handle_find(ctx: EasContext) -> Element:
    response = Element(FIND, "Find")
    search_id = ctx.request.find("SearchId") if ctx.request is not None else None
    if search_id is None or not search_id.text:
        # Missing/empty SearchId -> invalid parameter, both scopes ([MS-ASCMD]
        # R72172512/R72172521, S23_TC02).
        response.add(Element(FIND, "Status", text="2"))
        response.add(Element(FIND, "Response")).add(Element(FIND, "Status", text="2"))
        return response

    criterion, is_gal = _criterion(ctx.request)
    if criterion is None:
        # No recognized criterion: answer an empty success rather than 501.
        response.add(Element(FIND, "Status", text="1"))
        response.add(Element(FIND, "Response")).add(Element(FIND, "Status", text="1"))
        return response
    if is_gal:
        return _find_gal(ctx, response, criterion)

    mailbox = mailbox_for(ctx.session, ctx.user)
    collection_id, free_text = _query_fields(criterion)
    folder_fids: list[int] | None = None
    if collection_id is not None:
        fid = parse_int(collection_id)
        folder = folder_by_fid(ctx.session, mailbox, fid) if fid is not None else None
        if folder is None or fid is None:
            # Unresolvable collection -> the folder hierarchy is out of date
            # ([MS-ASCMD] R72172515, S23_TC08).
            response.add(Element(FIND, "Status", text="3"))
            return response
        folder_fids = [fid]

    if _range_invalid(criterion):
        response.add(Element(FIND, "Status", text="1"))
        response.add(Element(FIND, "Response")).add(Element(FIND, "Status", text="2"))
        return response
    rng = _range(criterion)
    if rng is not None and rng[0] != 0:
        # A Range that does not begin with 0 -> per-Response Status 4
        # ([MS-ASCMD] R72172518, S23_TC03).
        response.add(Element(FIND, "Status", text="1"))
        response.add(Element(FIND, "Response")).add(Element(FIND, "Status", text="4"))
        return response

    options_el = criterion.find("Options")
    deep = options_el is not None and options_el.find("DeepTraversal") is not None
    hits = [
        h
        for h in search_items(
            ctx.session, mailbox, folder_fids=folder_fids, free_text=free_text, deep=deep
        )
        if is_served(h.item.message_class, h.folder.folder_class)
    ]
    total = len(hits)
    page = hits[rng[0] : rng[1] + 1] if rng is not None else hits[:DEFAULT_WINDOW]

    response.add(Element(FIND, "Status", text="1"))
    resp = response.add(Element(FIND, "Response"))
    resp.add(Element(FIND, "Status", text="1"))
    # No matches: the Result element is omitted entirely ([MS-ASCMD] R38391805,
    # S23_TC06) — unlike Search, which emits one empty Result.
    for hit in page:
        resp.add(_serialize_result(hit))
    _add_range(resp, 0, len(page))
    resp.add(Element(FIND, "Total", text=str(total)))
    return response
