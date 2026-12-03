"""t:ExtendedProperty / t:ExtendedFieldURI ([MS-OXWSXPROP]) — MAPI named/tagged
properties on an item, round-tripped over CreateItem -> GetItem.

A PathToExtendedFieldType identifies a property one of two ways: a **PropertyTag**
(a hex/short MAPI tag, standalone) or a **named property** — a property set
(``DistinguishedPropertySetId`` xor ``PropertySetId``) plus a name key
(``PropertyName`` xor ``PropertyId``). ``PropertyType`` (a ``MapiPropertyTypeType``)
is always required. :func:`parse_field_uri` returns None for any conflicting
combination (the CreateItem cases assert an Error response for those); a valid
URI is stored under a canonical :func:`store_key` and re-emitted by
:func:`extended_property_xml` when GetItem's AdditionalProperties names it.
"""

from __future__ import annotations

from dataclasses import dataclass
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

from .. import replystate
from .soap import local_name

#: PathToExtendedFieldType attributes, in the schema's attribute order.
_ATTRS = (
    "DistinguishedPropertySetId",
    "PropertySetId",
    "PropertyTag",
    "PropertyName",
    "PropertyId",
    "PropertyType",
)

#: Store-property key prefix for a serialized ExtendedFieldURI identity.
_KEY_PREFIX = "ews:xprop:"


@dataclass(frozen=True, slots=True)
class ExtendedFieldURI:
    distinguished_property_set_id: str | None = None
    property_set_id: str | None = None
    property_tag: str | None = None
    property_name: str | None = None
    property_id: str | None = None
    property_type: str | None = None

    @property
    def is_array(self) -> bool:
        return (self.property_type or "").endswith("Array")


def _valid(uri: ExtendedFieldURI) -> bool:
    """The PathToExtendedFieldType mutual-exclusion rules ([MS-OXWSXPROP] §2.2.4.1)."""
    if uri.property_type is None:
        return False
    has_tag = uri.property_tag is not None
    has_dpsid = uri.distinguished_property_set_id is not None
    has_psid = uri.property_set_id is not None
    has_name = uri.property_name is not None
    has_id = uri.property_id is not None
    if has_tag:  # a tag is standalone: no set id, no name/id
        return not (has_dpsid or has_psid or has_name or has_id)
    if has_dpsid and has_psid:  # exactly one property set
        return False
    if has_name and has_id:  # exactly one name key
        return False
    # A named property needs exactly one set id AND exactly one name key together.
    return (has_dpsid or has_psid) and (has_name or has_id)


def parse_field_uri(element: Element) -> ExtendedFieldURI | None:
    """A ``t:ExtendedFieldURI`` element -> a validated URI, or None if the attribute
    combination conflicts (the caller maps that to an Error response)."""
    if local_name(element.tag) != "ExtendedFieldURI":
        return None
    values = {attr: element.get(attr) for attr in _ATTRS}
    uri = ExtendedFieldURI(
        distinguished_property_set_id=values["DistinguishedPropertySetId"],
        property_set_id=values["PropertySetId"],
        property_tag=values["PropertyTag"],
        property_name=values["PropertyName"],
        property_id=values["PropertyId"],
        property_type=values["PropertyType"],
    )
    return uri if _valid(uri) else None


def store_key(uri: ExtendedFieldURI) -> str:
    """A canonical, collision-free key for the property identity (type excluded so a
    read that names the same identity finds the stored value).

    PidTagLastVerbExecuted / PidTagLastVerbExecutionTime (0x1081 / 0x1082, a bare PropertyTag in
    any spelling) are the message's reply state, which EAS serves too: they map onto the rows
    :mod:`pyexchangeserver.replystate` keeps, not an ``ews:xprop`` row of their own."""
    if not (
        uri.distinguished_property_set_id
        or uri.property_set_id
        or uri.property_name
        or uri.property_id
    ):
        number = tag_number(uri)
        if number == replystate.TAG_LAST_VERB:
            return replystate.LAST_VERB_KEY
        if number == replystate.TAG_LAST_VERB_TIME:
            return replystate.LAST_VERB_TIME_KEY
    parts = [
        uri.distinguished_property_set_id or "",
        uri.property_set_id or "",
        uri.property_tag or "",
        uri.property_name or "",
        uri.property_id or "",
    ]
    return _KEY_PREFIX + "|".join(parts)


def _field_uri_xml(uri: ExtendedFieldURI) -> str:
    attrs = {
        "DistinguishedPropertySetId": uri.distinguished_property_set_id,
        "PropertySetId": uri.property_set_id,
        "PropertyTag": uri.property_tag,
        "PropertyName": uri.property_name,
        "PropertyId": uri.property_id,
        "PropertyType": uri.property_type,
    }
    rendered = " ".join(f'{name}="{escape(value)}"' for name, value in attrs.items() if value)
    return f"<t:ExtendedFieldURI {rendered}/>"


#: The multi-value separator stored between StringArray entries.
_ARRAY_SEP = "\x1f"


def extended_property_xml(uri: ExtendedFieldURI, stored: str) -> str:
    """A ``t:ExtendedProperty`` element from a URI + its stored string value. A
    StringArray-typed property emits ``t:Values`` (split on the stored separator)."""
    if uri.is_array:
        values = "".join(f"<t:Value>{escape(v)}</t:Value>" for v in stored.split(_ARRAY_SEP))
        body = f"<t:Values>{values}</t:Values>"
    else:
        body = f"<t:Value>{escape(stored)}</t:Value>"
    return f"<t:ExtendedProperty>{_field_uri_xml(uri)}{body}</t:ExtendedProperty>"


def read_value(element: Element) -> str:
    """The stored string form of a ``t:ExtendedProperty``'s value — a single
    ``t:Value`` verbatim, or ``t:Values`` joined on the separator."""
    values = [child for child in element if local_name(child.tag) == "Values"]
    if values:
        return _ARRAY_SEP.join((v.text or "") for v in values[0] if local_name(v.tag) == "Value")
    for child in element:
        if local_name(child.tag) == "Value":
            return child.text or ""
    return ""


def tag_number(uri: ExtendedFieldURI) -> int | None:
    """The MAPI property id of a PropertyTag URI as a number, or None for a named property.

    Accepts every spelling :class:`PropertyTagType` ([MS-OXWSXPROP] 2.2.4.3) allows and a few
    clients add: hex with or without leading zeros in either case ("0xfff", "0X0FFF"), and
    decimal ("4095"). Out of the 16-bit tag range reads as None.
    """
    text = (uri.property_tag or "").strip()
    if not text:
        return None
    try:
        number = int(text, 0)
    except ValueError:
        try:
            number = int(text)  # a decimal with leading zeros, which base 0 refuses
        except ValueError:
            return None
    return number if 0 <= number <= 0xFFFF else None


def names_tag(uri: ExtendedFieldURI, tag: int, property_type: str) -> bool:
    """True iff ``uri`` is the tagged property ``tag`` of MAPI type ``property_type``
    ("Binary", "Boolean", ...), in whatever spelling the client wrote the tag."""
    return uri.property_type == property_type and tag_number(uri) == tag
