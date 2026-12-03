"""The typed ``ErrorInvalidRequest`` of an unimplemented operation is XSD-valid.

Most EWS operations answer with ``m:<Op>Response`` > ``m:ResponseMessages`` > one message per
item. A third of the unregistered ones do not: their response element IS a
``ResponseMessageType`` (``ResponseClass`` on the element itself, no collection), and GetPersona's
answer is ``m:GetPersonaResponseMessage`` as the Body child. The typed answer used to be the batch
shape for all of them, which the schemas reject ("attribute ResponseClass is required",
"m:ResponseMessages not expected"). ``tests/support/schema_validation.py`` now validates a typed
answer against the shape the operation's own schema gives (and an operation with no schema against a
stand-in of the same kind), so none of this is skipped any more.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from lxml import etree  # ty: ignore[unresolved-import]  (no stubs; compiled module)

import schema_validation as sv
from pyexchangeserver.ews.soap import (
    SINGLE_MESSAGE_OPERATIONS,
    build_response_envelope,
    typed_error_response,
)

_XS = "{http://www.w3.org/2001/XMLSchema}"
_SCHEMA_DIRS = (sv.SCHEMA_DIR / "ews", sv.SCHEMA_DIR / "ews-spec")


def _xsd_response_kinds() -> tuple[dict[str, str], set[str]]:
    """``(single-message *Response elements -> their type, batch *Response elements)`` of the
    schema set: a type chain that reaches ResponseMessageType but not BaseResponseMessageType is a
    single message."""
    parents: dict[str, str | None] = {}
    elements: dict[str, str] = {}
    for directory in _SCHEMA_DIRS:
        for path in sorted(Path(directory).glob("*.xsd")):
            root = etree.parse(str(path)).getroot()
            for complex_type in root.iter(f"{_XS}complexType"):
                if complex_type.get("name"):
                    extension = complex_type.find(f".//{_XS}extension")
                    parents[complex_type.get("name")] = (
                        extension.get("base").split(":")[-1] if extension is not None else None
                    )
            for element in root.findall(f"{_XS}element"):
                name, type_name = element.get("name"), element.get("type")
                if name and name.endswith("Response") and type_name:
                    elements[name] = type_name.split(":")[-1]

    def chain(type_name: str | None) -> list[str]:
        out: list[str] = []
        while type_name:
            out.append(type_name)
            type_name = parents.get(type_name)
        return out

    single = {n: t for n, t in elements.items() if "ResponseMessageType" in chain(t)}
    single = {n: t for n, t in single.items() if "BaseResponseMessageType" not in chain(t)}
    batch = {n for n, t in elements.items() if "BaseResponseMessageType" in chain(t)}
    return single, batch


def _unregistered(name: str) -> bool:
    return not sv._is_registered(name.removesuffix("Response"))


def test_single_message_operations_are_exactly_what_the_schemas_say() -> None:
    """The set in ``ews/soap.py`` is derived from the XSDs: a schema refresh must update it."""
    single, _batch = _xsd_response_kinds()
    derived = {n.removesuffix("Response") for n in single if _unregistered(n)}
    assert derived <= SINGLE_MESSAGE_OPERATIONS
    # GetMailTips has no XSD in the set (its protocol document is not part of Microsoft's
    # validation suite); it is a single-message operation as well.
    assert SINGLE_MESSAGE_OPERATIONS - derived == {"GetMailTips"}


def _against_the_operations_own_schema(xml: str) -> list[str]:
    """The messages of validating the answer's root against the operation's real XSD element."""
    root = etree.fromstring(xml.encode())[1][0]
    if sv.ews_schema().validate(root):
        return []
    return [error.message for error in sv.ews_schema().error_log]


@pytest.mark.parametrize("operation", sorted(SINGLE_MESSAGE_OPERATIONS - {"GetMailTips"}))
def test_a_single_message_operation_answers_with_the_message_itself(operation: str) -> None:
    xml = build_response_envelope(typed_error_response(operation))
    assert f'<m:{operation}Response ResponseClass="Error">' in xml
    assert "<m:ResponseMessages>" not in xml
    assert sv.validate_ews(xml) == []
    # Against the operation's own schema the answer is valid but for the payload an error does
    # not carry: nothing else (no ResponseMessages, no missing attribute, nothing out of order).
    for message in _against_the_operations_own_schema(xml):
        assert "Missing child element(s)" in message, message


def test_getmailtips_is_checked_against_a_bare_response_message() -> None:
    """No XSD names GetMailTipsResponse; the stand-in check still pins the common members."""
    xml = build_response_envelope(typed_error_response("GetMailTips"))
    assert sv.validate_ews(xml) == []
    broken = xml.replace("<m:MessageText>", "<m:Bogus/><m:MessageText>")
    assert sv.validate_ews(broken), "the stand-in check must catch a malformed answer"


def test_every_unregistered_batch_operation_of_the_schemas_is_valid() -> None:
    _single, batch = _xsd_response_kinds()
    for name in sorted(n for n in batch if _unregistered(n)):
        operation = name.removesuffix("Response")
        xml = build_response_envelope(typed_error_response(operation))
        assert sv.validate_ews(xml) == [], operation
        for message in _against_the_operations_own_schema(xml):
            assert "Missing child element(s)" in message, (operation, message)


def test_getpersona_answers_with_the_response_message_element() -> None:
    """[MS-OXWSPERS] 3.1.4.2: the output part is ``tns:GetPersonaResponseMessage``; there is no
    ``m:GetPersonaResponse`` element."""
    xml = build_response_envelope(typed_error_response("GetPersona"))
    assert "<m:GetPersonaResponse>" not in xml
    assert '<m:GetPersonaResponseMessage ResponseClass="Error">' in xml
    assert sv.validate_ews(xml) == []
    for message in _against_the_operations_own_schema(xml):
        assert "Missing child element(s)" in message, message


def test_findpeople_is_the_message_itself() -> None:
    xml = build_response_envelope(typed_error_response("FindPeople"))
    assert '<m:FindPeopleResponse ResponseClass="Error">' in xml
    assert sv.validate_ews(xml) == []
    assert _against_the_operations_own_schema(xml) == []


def test_an_operation_nobody_defined_is_checked_as_a_batch_answer() -> None:
    """``NoSuchOperation`` has no schema anywhere: it is validated as a batch answer."""
    xml = build_response_envelope(typed_error_response("NoSuchOperation"))
    assert "<m:NoSuchOperationResponseMessage ResponseClass=" in xml
    violations, skipped = sv._validate_ews(xml)
    assert (violations, skipped) == ([], [])
    # ... and the stand-in check is a real check: the answer must be valid in its members.
    wrong = xml.replace("<m:MessageText>", "<m:Bogus/><m:MessageText>")
    assert sv.validate_ews(wrong)


def test_message_text_precedes_the_response_code() -> None:
    xml = typed_error_response("GetReminders", message_text="Operation not supported")
    assert xml.index("<m:MessageText>") < xml.index("<m:ResponseCode>")
    assert "<m:DescriptiveLinkKey>0</m:DescriptiveLinkKey>" in xml


def test_a_message_text_with_markup_is_escaped() -> None:
    xml = typed_error_response("NoSuchOperation", message_text="a <b> & c")
    assert "<m:MessageText>a &lt;b&gt; &amp; c</m:MessageText>" in xml
