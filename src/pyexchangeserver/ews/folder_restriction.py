"""The ``m:Restriction`` of a FindFolder ([MS-OXWSSRCH] 2.2.4.30 RestrictionType), evaluated.

A client finds a folder by name, class or hidden flag by sending a restriction -- one search
expression -- and expects ONLY the matching folders back (the EWS Managed API's
``FindFolders(parent, SearchFilter)``; "list the hidden folders" is ``PidTagAttributeHidden =
true``). Answering the whole tree to such a request hands the client a different folder from the
one it asked for.

Expressions ([MS-OXWSSRCH] 2.2.3, substitution group ``t:SearchExpression``): ``And`` / ``Or`` /
``Not``; ``IsEqualTo`` / ``IsNotEqualTo`` / ``IsGreaterThan`` / ``IsGreaterThanOrEqualTo`` /
``IsLessThan`` / ``IsLessThanOrEqualTo`` (a property against a constant or another property);
``Contains`` (string containment, with its ContainmentMode and ContainmentComparison);
``Exists`` (the property has a value); ``Excludes`` (an integer property has none of the bits).

The properties a folder has are the ``folder:*`` FieldURIs (FolderId, ParentFolderId, DisplayName,
FolderClass, TotalCount, UnreadCount, ChildFolderCount, DistinguishedFolderId) and the
ExtendedFieldURIs :func:`~pyexchangeserver.ews.computed_properties.folder_property_value` knows
(display name, container class, folder type, content/unread counts, subfolders, hidden, entry id).
A property a folder does not have -- another URI, a named property, ``item:Subject`` -- is simply
absent: it never equals anything, ``Exists`` is false for it, ``IsNotEqualTo`` is true, as for a
MAPI restriction on a property the object lacks. Strings compare ignoring case, as the store does;
integers and booleans compare as such.

The evaluator is generic over WHAT it evaluates: :func:`compile_restriction` takes the function
that turns a property path into a value reader, so :mod:`.item_restriction` reuses every operator
for the items of FindItem (values typed text / number / boolean / instant / list of texts / named
level).

Errors are ResponseCodeType values: a comparison against a constant that is not a number for a
number-valued property is ErrorInvalidValueForProperty, a restriction of more than 255 filters
ErrorRestrictionTooLong ([MS-OXWSCDATA]), and an expression the grammar does not have (or one with
missing operands) ErrorInvalidArgument.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from xml.etree.ElementTree import Element

from sqlalchemy.orm import Session

from ..store import Folder
from .computed_properties import (
    PID_TAG_ATTRIBUTE_HIDDEN,
    PID_TAG_CONTENT_COUNT,
    PID_TAG_CONTENT_UNREAD_COUNT,
    PID_TAG_FOLDER_TYPE,
    PID_TAG_SUBFOLDERS,
    child_folder_count,
    folder_item_counts,
    folder_property_value,
    is_entry_id_uri,
)
from .extended_property import ExtendedFieldURI, names_tag, parse_field_uri
from .folders import DISTINGUISHED_NAME_BY_ROLE, encode_folder_id
from .soap import first_child, local_name

#: A restriction of more filters than this is ErrorRestrictionTooLong ([MS-OXWSCDATA]).
MAX_FILTERS = 255


class RestrictionError(Exception):
    """A restriction the server cannot evaluate; ``code`` is the ResponseCodeType to answer."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class OpaqueId(str):
    """An opaque identifier (a FolderId, an EntryId): compared exactly, never case-folded."""

    __slots__ = ()


class Texts(tuple[str, ...]):
    """A property with several text values (a message's From has a name and an address, an item's
    Categories a list): a comparison holds when it holds for ANY of them."""

    __slots__ = ()


class Ranked(int):
    """A level the protocol names (Importance Low / Normal / High): compared as the number, and a
    constant may name it."""

    names: Mapping[str, int]

    def __new__(cls, value: int, names: Mapping[str, int]) -> Ranked:
        obj = super().__new__(cls, value)
        obj.names = names
        return obj


#: A property value: text, a whole number, a boolean, an instant, a list of texts -- or None, the
#: property being absent.
Value = str | int | float | bool | datetime | Texts | None

_COMPARISONS = frozenset(
    {
        "IsEqualTo",
        "IsNotEqualTo",
        "IsGreaterThan",
        "IsGreaterThanOrEqualTo",
        "IsLessThan",
        "IsLessThanOrEqualTo",
    }
)
_PATHS = frozenset({"FieldURI", "ExtendedFieldURI", "IndexedFieldURI"})

#: The ExtendedFieldURI tags whose value is a number / a boolean (the rest are text).
_INTEGER_TAGS = (
    (PID_TAG_FOLDER_TYPE, "Integer"),
    (PID_TAG_CONTENT_COUNT, "Integer"),
    (PID_TAG_CONTENT_UNREAD_COUNT, "Integer"),
)
_BOOLEAN_TAGS = (
    (PID_TAG_ATTRIBUTE_HIDDEN, "Boolean"),
    (PID_TAG_SUBFOLDERS, "Boolean"),
)


@dataclass(slots=True)
class FolderValues:
    """Looks up the properties of ONE folder for the evaluator (a count is read when asked for)."""

    session: Session
    folder: Folder

    def field(self, uri: str) -> Value:
        """A ``folder:*`` FieldURI's value (None for one this folder / server has no value for)."""
        folder = self.folder
        if uri == "folder:DisplayName":
            return folder.display_name
        if uri == "folder:FolderClass":
            return folder.folder_class or None
        if uri == "folder:FolderId":
            return OpaqueId(encode_folder_id(folder.mailbox_id, folder.fid))
        if uri == "folder:ParentFolderId":
            if folder.parent_fid is None:
                return None
            return OpaqueId(encode_folder_id(folder.mailbox_id, folder.parent_fid))
        if uri == "folder:TotalCount":
            return folder_item_counts(self.session, folder)[0]
        if uri == "folder:UnreadCount":
            return folder_item_counts(self.session, folder)[1]
        if uri == "folder:ChildFolderCount":
            return child_folder_count(self.session, folder)
        if uri == "folder:DistinguishedFolderId":
            return DISTINGUISHED_NAME_BY_ROLE.get(folder.special_role or "")
        return None

    def extended(self, uri: ExtendedFieldURI) -> Value:
        """An ExtendedFieldURI's value, typed by the property (None when absent)."""
        text = folder_property_value(self.session, self.folder, uri)
        if text is None:
            return None
        if any(names_tag(uri, tag, kind) for tag, kind in _BOOLEAN_TAGS):
            return text == "true"
        if any(names_tag(uri, tag, kind) for tag, kind in _INTEGER_TAGS):
            return int(text)
        if is_entry_id_uri(uri):
            return OpaqueId(text)
        return text


#: What a restriction compiles to: a test of ONE thing (a folder's :class:`FolderValues`, an item
#: ...) that the path readers it was compiled with know how to read.
Predicate = Callable[[Any], bool]
#: Turns a property path element (FieldURI / ExtendedFieldURI / IndexedFieldURI) into the reader of
#: its value; raises :class:`RestrictionError` for a path the restriction cannot be about.
PathReader = Callable[[Element], Callable[[Any], Value]]


# --------------------------------------------------------------------------- #
# Comparison
# --------------------------------------------------------------------------- #


def _fold(text: str) -> str:
    return text.casefold()


def parse_instant(text: str) -> datetime | None:
    """An xs:dateTime constant as an aware UTC instant (a zone-less one is UTC), or None."""
    try:
        parsed = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _coerce_constant(like: Value, text: str) -> Value:
    """The constant ``text`` as the type of the property value it is compared with."""
    if isinstance(like, Texts) and like:
        return text
    if isinstance(like, bool):
        lowered = text.strip().lower()
        if lowered in ("true", "1"):
            return True
        if lowered in ("false", "0"):
            return False
        raise RestrictionError("ErrorInvalidValueForProperty")
    if isinstance(like, Ranked):
        named = like.names.get(text.strip())
        if named is not None:
            return named
    if isinstance(like, int):
        try:
            return int(text.strip())
        except ValueError:
            raise RestrictionError("ErrorInvalidValueForProperty") from None
    if isinstance(like, float):
        try:
            return float(text.strip())
        except ValueError:
            raise RestrictionError("ErrorInvalidValueForProperty") from None
    if isinstance(like, datetime):
        instant = parse_instant(text)
        if instant is None:
            raise RestrictionError("ErrorInvalidValueForProperty")
        return instant
    return text


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _order(left: Value, right: Value) -> int | None:
    """-1 / 0 / 1 for ``left`` against ``right`` (text folded; booleans, numbers and instants as
    such), None when they are not comparable (text against a number)."""
    if isinstance(left, str) and isinstance(right, str):
        if isinstance(left, OpaqueId) or isinstance(right, OpaqueId):
            return (left > right) - (left < right)  # identifiers: exact
        a, b = _fold(left), _fold(right)
        return (a > b) - (a < b)
    if isinstance(left, datetime) and isinstance(right, datetime):
        a_time, b_time = _utc(left), _utc(right)
        return (a_time > b_time) - (a_time < b_time)
    if isinstance(left, int | float) and isinstance(right, int | float):
        return (left > right) - (left < right)
    return None


def _compare(op: str, left: Value, right: Value) -> bool:
    """``left <op> right``; an absent operand makes everything false but ``IsNotEqualTo``. A list
    of texts holds when ANY of them does (IsNotEqualTo: when NONE of them is equal)."""
    if isinstance(left, Texts) or isinstance(right, Texts):
        if op == "IsNotEqualTo":
            return not _compare("IsEqualTo", left, right)
        lefts = left if isinstance(left, Texts) else (left,)
        rights = right if isinstance(right, Texts) else (right,)
        return any(_compare(op, a, b) for a in lefts for b in rights)
    if left is None or right is None:
        return op == "IsNotEqualTo" and not (left is None and right is None)
    order = _order(left, right)
    if order is None:
        return op == "IsNotEqualTo"  # text against a number: never equal, never ordered
    return {
        "IsEqualTo": order == 0,
        "IsNotEqualTo": order != 0,
        "IsGreaterThan": order > 0,
        "IsGreaterThanOrEqualTo": order >= 0,
        "IsLessThan": order < 0,
        "IsLessThanOrEqualTo": order <= 0,
    }[op]


def _strip_marks(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _normaliser(comparison: str | None) -> Callable[[str], str]:
    """The text normalisation a ContainmentComparison asks for (none: ignore case, the
    behaviour of every non-Exact value and of an absent attribute)."""
    if comparison == "Exact":
        return lambda text: text
    if comparison == "IgnoreNonSpacingCharacters":
        return _strip_marks
    if comparison in (None, "IgnoreCase", "Loose", "LooseAndIgnoreCase"):
        return _fold
    return lambda text: _fold(_strip_marks(text))  # ...AndIgnoreNonSpacing(Characters)


def _contains(mode: str, haystack: str, needle: str) -> bool:
    if mode == "FullString":
        return haystack == needle
    if mode == "Prefixed":
        return haystack.startswith(needle)
    if mode == "PrefixOnWords":
        return any(word.startswith(needle) for word in haystack.split())
    if mode == "ExactPhrase":
        return f" {needle} " in f" {' '.join(haystack.split())} "
    return needle in haystack  # Substring (the default)


# --------------------------------------------------------------------------- #
# Compilation
# --------------------------------------------------------------------------- #


def _path_getter(path: Element) -> Callable[[Any], Value]:
    """The folder reader of a property path (a folder's properties: :class:`FolderValues`)."""
    kind = local_name(path.tag)
    if kind == "FieldURI":
        uri = path.get("FieldURI", "")
        return lambda values: values.field(uri)
    if kind == "ExtendedFieldURI":
        extended = parse_field_uri(path)
        if extended is None:
            return lambda values: None  # a URI whose attributes conflict names nothing
        return lambda values: values.extended(extended)
    return lambda values: None  # IndexedFieldURI: folders have no indexed properties


def _operand(parent: Element, name: str) -> Element:
    node = first_child(parent, name)
    if node is None:
        raise RestrictionError("ErrorInvalidArgument")
    return node


def _first_path(parent: Element) -> Element:
    for child in parent:
        if local_name(child.tag) in _PATHS:
            return child
    raise RestrictionError("ErrorInvalidArgument")


class _Compiler:
    def __init__(self, path_reader: PathReader) -> None:
        self.filters = 0
        self.path_reader = path_reader

    def expression(self, node: Element) -> Predicate:
        self.filters += 1
        if self.filters > MAX_FILTERS:
            raise RestrictionError("ErrorRestrictionTooLong")
        name = local_name(node.tag)
        if name in ("And", "Or"):
            parts = [self.expression(child) for child in node]
            if not parts:
                raise RestrictionError("ErrorInvalidArgument")
            if name == "And":
                return lambda values: all(part(values) for part in parts)
            return lambda values: any(part(values) for part in parts)
        if name == "Not":
            children = list(node)
            if len(children) != 1:
                raise RestrictionError("ErrorInvalidArgument")
            inner = self.expression(children[0])
            return lambda values: not inner(values)
        if name == "Exists":
            getter = self.path_reader(_first_path(node))
            return lambda values: getter(values) is not None
        if name == "Excludes":
            getter = self.path_reader(_first_path(node))
            mask = _operand(node, "Bitmask").get("Value", "")
            try:
                bits = int(mask.strip(), 0)
            except ValueError:
                raise RestrictionError("ErrorInvalidValueForProperty") from None

            def excludes(values: Any) -> bool:
                value = getter(values)
                if value is None:
                    return False
                if not isinstance(value, int) or isinstance(value, bool):
                    # [MS-OXWSCDATA]: "MUST be returned if an Excludes restriction is performed
                    # on a non-integer property"
                    raise RestrictionError("ErrorUnsupportedPathForQuery")
                return not value & bits

            return excludes
        if name == "Contains":
            return self.contains(node)
        if name in _COMPARISONS:
            return self.comparison(name, node)
        raise RestrictionError("ErrorInvalidArgument")

    def comparison(self, op: str, node: Element) -> Predicate:
        left = self.path_reader(_first_path(node))
        other = _operand(node, "FieldURIOrConstant")
        constant = first_child(other, "Constant")
        if constant is not None:
            text = constant.get("Value", "")

            def against_constant(values: Any) -> bool:
                value = left(values)
                return _compare(op, value, _coerce_constant(value, text))

            return against_constant
        right = self.path_reader(_first_path(other))
        return lambda values: _compare(op, left(values), right(values))

    def contains(self, node: Element) -> Predicate:
        getter = self.path_reader(_first_path(node))
        needle = _operand(node, "Constant").get("Value", "")
        mode = node.get("ContainmentMode", "Substring")
        normalise = _normaliser(node.get("ContainmentComparison"))
        wanted = normalise(needle)

        def contained(values: Any) -> bool:
            value = getter(values)
            if value is None:
                return False
            texts = value if isinstance(value, Texts) else (_contained_text(value),)
            return any(_contains(mode, normalise(text), wanted) for text in texts)

        return contained


def _contained_text(value: Value) -> str:
    """The text a Contains looks into: a text as it is, anything else as it reads."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def compile_restriction(restriction: Element, path_reader: PathReader = _path_getter) -> Predicate:
    """The predicate an ``m:Restriction`` element stands for. Raises :class:`RestrictionError`.

    ``path_reader`` reads a property path of the thing restricted (the folders' by default)."""
    expressions = list(restriction)
    if len(expressions) != 1:
        raise RestrictionError("ErrorInvalidArgument")
    return _Compiler(path_reader).expression(expressions[0])
