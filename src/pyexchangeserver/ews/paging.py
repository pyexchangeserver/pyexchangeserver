"""Paged views of a find result ([MS-OXWSSRCH] 2.2.4.14 FractionalPageViewType, 2.2.4.16
IndexedPageViewType; the paging attributes are [MS-OXWSCDATA] 2.2.8.1).

A Find operation may carry one paging view -- indexed (an ``Offset`` from the ``Beginning`` or the
``End`` of the ordered result) or fractional (a ``Numerator`` / ``Denominator`` position in it) --
each with an optional ``MaxEntriesReturned``. This module is the page arithmetic and the response
attributes for a result that is already filtered and ordered as a list; FindFolder is its user
(the item side, :mod:`pyexchangeserver.ews.operations.finditem`, keeps its own SQL fast path).

The errors are the ResponseCodeType ones: a non-positive or non-numeric ``MaxEntriesReturned`` is
ErrorInvalidPagingMaxRows, an unusable indexed view ErrorInvalidIndexedPagingParameters ("the
offset for indexed paging is less than 0"), an unusable fractional one
ErrorInvalidFractionalPagingParameters ("a numerator greater than the denominator, a numerator
less than 0, or a denominator less than or equal to 0").
"""

from __future__ import annotations

from dataclasses import dataclass
from xml.etree.ElementTree import Element

from .soap import first_child

PAGING_MAX_ROWS = "ErrorInvalidPagingMaxRows"
PAGING_INDEXED = "ErrorInvalidIndexedPagingParameters"
PAGING_FRACTIONAL = "ErrorInvalidFractionalPagingParameters"


class PagingError(Exception):
    """A paging view the request got wrong; ``code`` is the ResponseCodeType to answer."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class IndexedView:
    max_entries: int | None
    offset: int
    base_point: str  # "Beginning" | "End"


@dataclass(frozen=True, slots=True)
class FractionalView:
    max_entries: int | None
    numerator: int
    denominator: int


@dataclass(frozen=True, slots=True)
class Page:
    """The slice of the ordered result a view selects, and what the response says about it."""

    start: int
    stop: int
    includes_last: bool
    #: The ``FindResponsePagingAttributes`` for the response element, as ``name="value"`` text.
    attributes: str


#: The attributes of every paging view are ``xs:int`` ([MS-OXWSSRCH] 2.2.4.5 / 2.2.4.14 / 2.2.4.16);
#: a number outside that range is no number the view can use, and is refused with the view's own
#: code instead of reaching the database (a 20-digit Offset used to be an HTTP 500).
_INT_MIN, _INT_MAX = -(2**31), 2**31 - 1


def _int_attribute(node: Element, name: str, error: str) -> int | None:
    raw = node.get(name)
    if raw is None:
        return None
    try:
        value = int(raw.strip())
    except ValueError:
        raise PagingError(error) from None
    if not _INT_MIN <= value <= _INT_MAX:
        raise PagingError(error)
    return value


def _max_entries(node: Element) -> int | None:
    value = _int_attribute(node, "MaxEntriesReturned", PAGING_MAX_ROWS)
    if value is not None and value < 1:
        raise PagingError(PAGING_MAX_ROWS)
    return value


def parse_page_view(
    request: Element, indexed_name: str, fractional_name: str
) -> IndexedView | FractionalView | None:
    """The request's paging view, or None when it has none (one page of everything, up to the
    ceiling :func:`paginate` is given).

    ``indexed_name`` / ``fractional_name`` are the element names of the operation's two views
    (``IndexedPageFolderView`` / ``FractionalPageFolderView``). Raises :class:`PagingError`.
    """
    indexed = first_child(request, indexed_name)
    fractional = first_child(request, fractional_name)
    if indexed is not None and fractional is not None:
        raise PagingError("ErrorInvalidArgument")  # an xs:choice: at most one view
    if indexed is not None:
        base_point = indexed.get("BasePoint", "Beginning")
        if base_point not in ("Beginning", "End"):
            raise PagingError(PAGING_INDEXED)
        offset = _int_attribute(indexed, "Offset", PAGING_INDEXED)
        if offset is not None and offset < 0:
            raise PagingError(PAGING_INDEXED)
        return IndexedView(_max_entries(indexed), offset or 0, base_point)
    if fractional is not None:
        numerator = _int_attribute(fractional, "Numerator", PAGING_FRACTIONAL)
        denominator = _int_attribute(fractional, "Denominator", PAGING_FRACTIONAL)
        if numerator is None or denominator is None:
            raise PagingError(PAGING_FRACTIONAL)
        if numerator < 0 or denominator <= 0 or numerator > denominator:
            raise PagingError(PAGING_FRACTIONAL)
        return FractionalView(_max_entries(fractional), numerator, denominator)
    return None


def paginate(
    total: int, view: IndexedView | FractionalView | None, *, max_rows: int | None = None
) -> Page:
    """The page ``view`` selects out of ``total`` ordered entries.

    * No view: everything, in one page.
    * Indexed from the ``Beginning``: ``MaxEntriesReturned`` entries from ``Offset``; from the
      ``End``: the page ends ``Offset`` entries before the last. ``IndexedPagingOffset`` is the
      offset to ask for the next page from the same base point.
    * Fractional: the page starts at entry ``total * Numerator / Denominator`` (rounded down);
      ``NumeratorOffset`` / ``AbsoluteDenominator`` are the position of the entry after the page
      over the actual total, to be sent back as the next ``Numerator`` / ``Denominator``.

    ``IncludesLastItemInRange`` is whether the page reaches the far end of the result in the
    direction of paging (the last entry for ``Beginning`` and fractional views, the first for
    ``End``).

    ``max_rows`` is a ceiling on the page (None: none, as for FindFolder): a view that names no
    ``MaxEntriesReturned``, or a bigger one, gets that many entries, and so does no view at all,
    whose page then says it did not reach the end when the result is longer.
    """
    if view is None:
        stop = total if max_rows is None else min(total, max_rows)
        includes_last = stop >= total
        attributes = (
            f'TotalItemsInView="{total}" IncludesLastItemInRange="{_xml_bool(includes_last)}"'
        )
        return Page(0, stop, includes_last, attributes)
    limit = view.max_entries
    if max_rows is not None:
        limit = max_rows if limit is None else min(limit, max_rows)
    if isinstance(view, IndexedView):
        if view.base_point == "End":
            stop = max(0, total - view.offset)
            start = 0 if limit is None else max(0, stop - limit)
            includes_last = start == 0
        else:
            start = min(view.offset, total)
            stop = total if limit is None else min(total, start + limit)
            includes_last = stop >= total
        attributes = (
            f'IndexedPagingOffset="{view.offset + (stop - start)}" '
            f'TotalItemsInView="{total}" IncludesLastItemInRange="{_xml_bool(includes_last)}"'
        )
        return Page(start, stop, includes_last, attributes)
    start = total * view.numerator // view.denominator
    stop = total if limit is None else min(total, start + limit)
    includes_last = stop >= total
    attributes = (
        f'NumeratorOffset="{stop}" AbsoluteDenominator="{total}" '
        f'TotalItemsInView="{total}" IncludesLastItemInRange="{_xml_bool(includes_last)}"'
    )
    return Page(start, stop, includes_last, attributes)


def _xml_bool(value: bool) -> str:
    return "true" if value else "false"
