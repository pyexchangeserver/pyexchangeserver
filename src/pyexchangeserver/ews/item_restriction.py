"""The ``m:Restriction`` of a FindItem ([MS-OXWSSRCH] 2.2.4.30 RestrictionType), evaluated.

A client finds items by what they say -- the EWS Managed API's ``FindItems(folder, SearchFilter)``,
exchangelib's ``filter(subject='x')``, Outlook for Mac's folder search: ``IsEqualTo(item:Subject,
"...")`` -- and expects ONLY the matching items back, counted (``TotalItemsInView``) and paged as
the matches. Answering the whole folder to such a request is the worst kind of wrong: it looks like
a result.

The expressions are the ones FindFolder evaluates (:mod:`.folder_restriction`: And / Or / Not,
the six comparisons -- against a constant or another property --, Contains with its
ContainmentMode and ContainmentComparison, Exists, Excludes); what is new here is WHAT they are
about: :mod:`.itemkeys` reads an item's properties as typed values (text, number, boolean,
instant, the list of a message's From name and address or an item's categories, the named level of
an Importance). A property path the server cannot read is ``ErrorUnsupportedPathForQuery``
([MS-OXWSCDATA]: "the property path cannot be used within a restriction") -- never a restriction
that quietly holds for everything.

The restriction narrows the folder BEFORE the result is sorted and paged. The cheap parts of it
(the instants, IsRead, the item class, the subject) are also handed to the database as a
pre-filter -- always a superset of what the exact test keeps, so it never costs a match; the exact
test then runs over those rows.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from xml.etree.ElementTree import Element

from sqlalchemy import ColumnElement, and_, func, or_

from ..store import Item
from .folder_restriction import (
    Predicate,
    RestrictionError,
    Value,
    compile_restriction,
    parse_instant,
)
from .itemkeys import PathError, Row, query_reader_for
from .soap import first_child, local_name

__all__ = ["RestrictionError", "Row", "compile_item_restriction", "narrowing_conditions"]


def _reader(path: Element) -> Callable[[Row], Value]:
    try:
        return query_reader_for(path)
    except PathError as exc:
        raise RestrictionError(exc.code) from None


def compile_item_restriction(restriction: Element) -> Predicate:
    """The predicate (over a :class:`~.itemkeys.Row`) an ``m:Restriction`` stands for. Raises
    :class:`RestrictionError`."""
    return compile_restriction(restriction, _reader)


# --------------------------------------------------------------------------- #
# The database pre-filter
# --------------------------------------------------------------------------- #

_INSTANT_COLUMNS = {
    "item:DateTimeReceived": Item.date_received,
    "item:DateTimeSent": Item.date_sent,
    "item:DateTimeCreated": Item.created_at,
    "item:LastModifiedTime": Item.updated_at,
}
_ORDERINGS = {
    "IsEqualTo": lambda column, value: column == value,
    "IsGreaterThan": lambda column, value: column > value,
    "IsGreaterThanOrEqualTo": lambda column, value: column >= value,
    "IsLessThan": lambda column, value: column < value,
    "IsLessThanOrEqualTo": lambda column, value: column <= value,
}
_PLAIN_CONTAINMENT = (None, "IgnoreCase", "Loose", "LooseAndIgnoreCase")
#: A subject with a character outside printable ASCII: SQLite's lower() leaves those alone while
#: the exact test case-folds them (ß -> ss), so such a row can never be ruled out in SQL.
_NON_ASCII = "*[^ -~]*"


def _operands(node: Element) -> tuple[str, str] | None:
    """``(FieldURI, constant)`` of a comparison of a property with a constant, else None."""
    path = next((c for c in node if local_name(c.tag) == "FieldURI"), None)
    other = first_child(node, "FieldURIOrConstant")
    constant = first_child(other, "Constant") if other is not None else None
    if path is None or constant is None:
        return None
    return path.get("FieldURI", ""), constant.get("Value", "")


def _condition(node: Element) -> ColumnElement[bool] | None:
    """The database test that holds for every item ``node`` can match, or None when SQL cannot
    say (the exact test then decides alone)."""
    name = local_name(node.tag)
    if name == "Contains":
        path = next((c for c in node if local_name(c.tag) == "FieldURI"), None)
        needle = first_child(node, "Constant")
        if (
            path is None
            or needle is None
            or path.get("FieldURI") != "item:Subject"
            or node.get("ContainmentMode", "Substring") != "Substring"
            or node.get("ContainmentComparison") not in _PLAIN_CONTAINMENT
        ):
            return None
        text = needle.get("Value", "")
        if not text.isascii():
            return None
        return or_(
            func.lower(Item.subject).contains(text.lower(), autoescape=True),
            Item.subject.op("GLOB")(_NON_ASCII),
        )
    ordering = _ORDERINGS.get(name)
    operands = _operands(node)
    if ordering is None or operands is None:
        return None
    uri, text = operands
    column = _INSTANT_COLUMNS.get(uri)
    if column is not None:
        instant = parse_instant(text)
        if instant is None:
            return None
        # a missing instant (a draft has no DateTimeReceived) satisfies no comparison
        return and_(column.is_not(None), ordering(column, instant))
    if name != "IsEqualTo":
        return None
    if uri == "message:IsRead" and text.strip().lower() in ("true", "false", "1", "0"):
        return Item.is_read.is_(text.strip().lower() in ("true", "1"))
    if uri == "item:ItemClass" and text.isascii():
        return func.lower(Item.message_class) == text.lower()
    if uri == "item:Subject" and text.isascii():
        return or_(func.lower(Item.subject) == text.lower(), Item.subject.op("GLOB")(_NON_ASCII))
    return None


def narrowing_conditions(restriction: Element) -> Sequence[ColumnElement[bool]]:
    """Database conditions every item the restriction can match satisfies: those of its top-level
    And's terms (or of the one expression) that SQL can state exactly."""
    expressions = list(restriction)
    if len(expressions) != 1:
        return ()
    top = expressions[0]
    terms = list(top) if local_name(top.tag) == "And" else [top]
    return [condition for term in terms if (condition := _condition(term)) is not None]
