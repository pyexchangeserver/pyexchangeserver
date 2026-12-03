"""The item response-shape model (m4c-01): the XSD order tables and the FieldURI resolution.

An ItemShape is a BaseShape plus AdditionalProperties ([MS-OXWSCORE] 3.1.4.4); the serializer
answers the BaseShape's children plus every requested child the item has, in the schema sequence
of the concrete type. These are the pure pieces of that: the order tables are checked against the
vendored XSDs, and a request's FieldURIs resolve to children by family and type.
"""

from __future__ import annotations

from xml.etree.ElementTree import fromstring

import pytest

from pyexchangeserver.ews.itemshape import (
    SEQUENCES,
    TAIL_ELEMENTS,
    XSD_TYPE,
    ItemShape,
    parse_item_shape,
)
from pyexchangeserver.ews.soap import NS_M, NS_T
from xsd_sequences import xsd_sequence

_NS = f'xmlns:m="{NS_M}" xmlns:t="{NS_T}"'


def _shape(additional: str, base: str = "IdOnly", sort_order: str = "") -> ItemShape:
    request = fromstring(
        f"<m:GetItem {_NS}><m:ItemShape><t:BaseShape>{base}</t:BaseShape>"
        f"<t:AdditionalProperties>{additional}</t:AdditionalProperties></m:ItemShape>"
        f"{sort_order}</m:GetItem>"
    )
    return parse_item_shape(request.find(f"{{{NS_M}}}ItemShape"), base)


def _uri(name: str) -> str:
    return f'<t:FieldURI FieldURI="{name}"/>'


@pytest.mark.parametrize("element", sorted(SEQUENCES))
def test_the_sequence_of_each_item_type_is_the_xsd_s(element: str) -> None:
    assert SEQUENCES[element] == xsd_sequence(XSD_TYPE[element])


def test_no_element_appears_twice_in_a_sequence() -> None:
    for element, sequence in SEQUENCES.items():
        assert len(set(sequence)) == len(sequence), element


def test_tail_elements_are_the_class_specific_children() -> None:
    assert TAIL_ELEMENTS["CalendarItem"] >= {"Start", "Recurrence", "StartTimeZone"}
    assert "Subject" not in TAIL_ELEMENTS["CalendarItem"]
    assert TAIL_ELEMENTS["Message"] == frozenset()
    assert "ResponseType" in TAIL_ELEMENTS["MeetingRequest"]
    assert "From" not in TAIL_ELEMENTS["MeetingRequest"]  # the Message branch builds MessageType


def test_a_fieldurri_names_the_child_of_its_type() -> None:
    shape = _shape(_uri("item:Subject") + _uri("calendar:Start") + _uri("task:Status"))
    assert shape.requested("CalendarItem") == {"Subject", "Start"}
    assert shape.requested("Task") == {"Subject", "Status"}
    assert shape.requested("Message") == {"Subject"}  # calendar: / task: are not a message's
    assert shape.requested("Contact") == {"Subject"}


def test_a_fieldurri_of_another_family_with_the_same_name_does_not_cross_over() -> None:
    shape = _shape(_uri("task:Recurrence"))
    assert shape.requested("Task") == {"Recurrence"}
    assert shape.requested("CalendarItem") == frozenset()
    assert _shape(_uri("calendar:Recurrence")).requested("Task") == frozenset()


def test_the_meeting_messages_answer_calendar_and_meeting_fieldurris() -> None:
    shape = _shape(
        _uri("meeting:ResponseType")
        + _uri("meeting:IsOutOfDate")
        + _uri("calendar:Start")
        + _uri("calendar:Location")
        + _uri("message:IsResponseRequested")
        + _uri("calendar:UID")
    )
    assert shape.requested("MeetingRequest") == {
        "ResponseType",
        "IsOutOfDate",
        "Start",
        "Location",
        "IsResponseRequested",
        "UID",
    }
    assert shape.requested("Message") == {"IsResponseRequested"}
    assert shape.requested("CalendarItem") == {"Start", "Location", "UID"}


def test_a_name_the_schema_does_not_define_names_nothing() -> None:
    shape = _shape(_uri("item:NoSuchThing") + _uri("calendar:Nope") + _uri("bogus:Subject"))
    for element in SEQUENCES:
        assert shape.requested(element) == frozenset()


def test_a_fieldurri_the_type_has_no_such_child_for_is_dropped() -> None:
    # calendar:Duration is a real FieldURI but is not a ContactItemType child.
    assert _shape(_uri("calendar:Duration")).requested("Contact") == frozenset()
    # contacts:Alias is a Contact child, not a Message one
    assert _shape(_uri("contacts:Alias")).requested("Message") == frozenset()


def test_sort_keys_and_restrictions_are_not_part_of_the_shape() -> None:
    sort = (
        "<m:SortOrder><t:FieldOrder Order='Descending'>"
        + _uri("item:DateTimeReceived")
        + "</t:FieldOrder></m:SortOrder>"
    )
    shape = _shape(_uri("item:Subject"), sort_order=sort)
    assert shape.fields == {"item:Subject"}


def test_a_bare_idonly_shape_asks_for_nothing() -> None:
    shape = parse_item_shape(
        fromstring(f"<m:ItemShape {_NS}><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>"), "IdOnly"
    )
    assert shape.id_only and shape.fields == frozenset()
    assert shape.requested("CalendarItem") == frozenset()


def test_indexed_fieldurris_name_their_dictionary_and_entries() -> None:
    shape = _shape(
        '<t:IndexedFieldURI FieldURI="contacts:EmailAddress" FieldIndex="EmailAddress1"/>'
        '<t:IndexedFieldURI FieldURI="contacts:PhoneNumber" FieldIndex="MobilePhone"/>'
        '<t:IndexedFieldURI FieldURI="contacts:PhoneNumber" FieldIndex="HomePhone"/>'
        '<t:IndexedFieldURI FieldURI="contacts:PhysicalAddress:Street" FieldIndex="Home"/>'
        '<t:IndexedFieldURI FieldURI="contacts:PhysicalAddress:City" FieldIndex="Home"/>'
    )
    assert shape.requested("Contact") == {"EmailAddresses", "PhoneNumbers", "PhysicalAddresses"}
    assert shape.entry_keys("EmailAddresses") == {"EmailAddress1"}
    assert shape.entry_keys("PhoneNumbers") == {"MobilePhone", "HomePhone"}
    assert shape.address_parts() == {"Home": {"Street", "City"}}
    assert shape.requested("Message") == frozenset()


def test_a_dictionary_asked_for_whole_or_under_default_is_not_restricted() -> None:
    both = _shape(
        _uri("contacts:EmailAddresses")
        + '<t:IndexedFieldURI FieldURI="contacts:EmailAddress" FieldIndex="EmailAddress1"/>'
    )
    assert both.entry_keys("EmailAddresses") is None
    default = _shape(
        '<t:IndexedFieldURI FieldURI="contacts:EmailAddress" FieldIndex="EmailAddress1"/>',
        base="Default",
    )
    assert default.entry_keys("EmailAddresses") is None
    assert default.requested("Contact") == {"EmailAddresses"}


def test_a_header_index_names_internet_message_headers() -> None:
    shape = _shape('<t:IndexedFieldURI FieldURI="item:InternetMessageHeader" FieldIndex="X-Foo"/>')
    assert shape.requested("Message") == {"InternetMessageHeaders"}
    assert shape.entry_keys("InternetMessageHeaders") == {"X-Foo"}
    assert shape.requested("Contact") == {"InternetMessageHeaders"}  # an ItemType child
