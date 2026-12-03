"""A deeply-nested EWS SOAP body amplifies memory on parse.

Attacker: (3) another signed-in account. ``ews/transport.py``'s ``handle_post`` authenticates
(Basic auth) before reading the request body, then calls ``parse_envelope(body)`` -- confirmed by
reading ``ews/transport.py`` (the ``read_request_body`` / ``_process_request`` call sequence) --
so this is reachable only with valid credentials, but nothing else gates it. ``parse_envelope``
(``ews/soap.py``) runs ``SafeET.fromstring(body)`` (defusedxml: entity expansion and external
references are blocked, so this is not a classic XML bomb) with no bound on nesting depth or
element count ahead of the parse; the request-body cap is 64 MiB (``config.http_max_body_bytes``).

Secure behaviour asserted: parsing a deeply-nested (not entity-bomb) SOAP body must not inflate
memory far past the size of the document itself. The body here is small (~220 KB of 20,000
nesting levels, independently measured at a steady ~27x ratio up to 100,000 levels through this
exact function) so proving the amplification needs nothing near the 64 MiB request cap or the
1 GB probe limit.

The fix (Bundle 3): ``parse_envelope`` stops, with ``SoapParseError`` (the 400 a malformed body
gets), at the element that crosses ``MAX_REQUEST_DEPTH`` levels of nesting or
``MAX_REQUEST_ELEMENTS`` elements, so the tree never outgrows the bound and the rest of the body is
never read; the same for ``MAX_REQUEST_ATTRIBUTES`` attributes and for a start tag or comment of
more than 64 KiB (the same amplification by other shapes). The first test therefore measures the
memory of a parse that is REFUSED; the tests after it pin the refusals, the exact bounds and the
controls: every recorded Mac request is far inside them, a large batch is read, a body fed to the
parser in pieces reads exactly as one fed whole, and defusedxml's protections are what they were.
"""

from __future__ import annotations

import gc
import json
import time
import tracemalloc
from pathlib import Path
from xml.etree.ElementTree import Element, tostring

import pytest
from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException

from pyexchangeserver.ews.soap import (
    _MAX_MARKUP_BYTES,
    _PARSE_CHUNK_BYTES,
    MAX_REQUEST_ATTRIBUTES,
    MAX_REQUEST_DEPTH,
    MAX_REQUEST_ELEMENTS,
    SoapParseError,
    parse_envelope,
)

_HEAD = (
    b'<?xml version="1.0"?>'
    b'<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"'
    b' xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages"'
    b' xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types">'
    b"<soap:Body><m:GetFolder>"
)
_TAIL = b"</m:GetFolder></soap:Body></soap:Envelope>"


def test_parse_envelope_does_not_amplify_memory_far_past_the_input() -> None:
    depth = 20_000
    body = _HEAD + b"<t:a>" * depth + b"x" + b"</t:a>" * depth + _TAIL

    gc.collect()
    tracemalloc.start()
    tracemalloc.reset_peak()
    try:
        parse_envelope(body)
    except SoapParseError:
        pass  # refused at MAX_REQUEST_DEPTH: the memory of that refusal is what is measured
    finally:
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    ratio = peak / len(body)
    assert ratio < 5.0, (
        f"parse_envelope() turned a {len(body)} B deeply-nested (non-entity-bomb) SOAP body into "
        f"a {peak / 1e6:.1f} MB tree ({ratio:.0f}x the wire size) -- there is no nesting-depth or "
        f"element-count bound ahead of the parse, so a ~60 MB request from any signed-in account "
        f"(within the 64 MiB cap) could cost on the order of 1.5-2 GB per request"
    )


# --------------------------------------------------------------------------- #
# The refusal, the bounds, and the controls
# --------------------------------------------------------------------------- #

#: Envelope, Body and GetFolder: the levels (and elements) ``_HEAD`` opens before a test's own.
_OPEN_LEVELS = 3


def _nested(levels: int) -> bytes:
    """``levels`` nested ``t:a`` elements inside the operation."""
    return _HEAD + b"<t:a>" * levels + b"</t:a>" * levels + _TAIL


def _flat(count: int) -> bytes:
    """``count`` empty sibling elements inside the operation."""
    return _HEAD + b"<a/>" * count + _TAIL


def _peak(body: bytes) -> int:
    """Peak traced memory of parsing ``body``, whether it is read or refused."""
    gc.collect()
    tracemalloc.start()
    tracemalloc.reset_peak()
    try:
        parse_envelope(body)
    except SoapParseError:
        pass
    finally:
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    return peak


def test_a_body_nested_past_the_bound_is_refused_as_a_parse_error() -> None:
    with pytest.raises(SoapParseError, match="nested too deeply"):
        parse_envelope(_nested(20_000))


def test_the_depth_bound_is_exact() -> None:
    parse_envelope(_nested(MAX_REQUEST_DEPTH - _OPEN_LEVELS))  # the deepest element is AT the bound
    with pytest.raises(SoapParseError, match="nested too deeply"):
        parse_envelope(_nested(MAX_REQUEST_DEPTH - _OPEN_LEVELS + 1))


def test_the_element_bound_is_exact() -> None:
    parse_envelope(_flat(MAX_REQUEST_ELEMENTS - _OPEN_LEVELS))  # exactly MAX_REQUEST_ELEMENTS
    with pytest.raises(SoapParseError, match="too many elements"):
        parse_envelope(_flat(MAX_REQUEST_ELEMENTS - _OPEN_LEVELS + 1))


def test_a_flood_of_elements_costs_no_more_memory_for_being_longer() -> None:
    """The parse stops at the bound: eight times the elements, the same tree."""
    at_the_bound = _peak(_flat(MAX_REQUEST_ELEMENTS))
    eight_times = _peak(_flat(8 * MAX_REQUEST_ELEMENTS))

    assert eight_times < at_the_bound * 1.5, (
        f"{eight_times / 1e6:.1f} MB for {8 * MAX_REQUEST_ELEMENTS:,} elements, "
        f"{at_the_bound / 1e6:.1f} MB for {MAX_REQUEST_ELEMENTS:,}"
    )


# More ways to the same amplification, beyond the row's "depth and element bounds": attributes (a
# start tag is built whole, a million of them become ~25 times their size in one step and one call
# that holds the GIL; spread over tags they are the same ratio), and text broken up by comments,
# which is joined again at every break.


def test_a_start_tag_of_a_million_attributes_is_refused_while_it_is_still_open() -> None:
    attributes = b"".join(b' a%d=""' % number for number in range(1_000_000))
    body = _HEAD + b"<a" + attributes + b"/>" + _TAIL  # 11 MB: a 280 MB tree before the bound

    with pytest.raises(SoapParseError, match="markup too long"):
        parse_envelope(body)

    assert _peak(body) < len(body) / 10


def _attributes(count: int, *, per_tag: int = 5_000) -> bytes:
    """``count`` attributes, every name different, on tags of ``per_tag`` of them (each tag is
    under the markup bound, so the tag bound alone does not stop this)."""
    tags = []
    for first in range(0, count, per_tag):
        names = b"".join(
            b' x%d=""' % number for number in range(first, min(first + per_tag, count))
        )
        tags.append(b"<a" + names + b"/>")
    return _HEAD + b"".join(tags) + _TAIL


def test_the_attribute_bound_is_exact() -> None:
    parse_envelope(_attributes(MAX_REQUEST_ATTRIBUTES))
    with pytest.raises(SoapParseError, match="too many attributes"):
        parse_envelope(_attributes(MAX_REQUEST_ATTRIBUTES + 1))


def test_attributes_spread_over_many_tags_cost_no_more_memory_for_being_more() -> None:
    """Under the tag bound a body of 5,000-attribute tags is 20 times its size in memory (every
    name a new string): 1.3 GB for 64 MiB. The parse stops at the bound instead."""
    at_the_bound = _peak(_attributes(MAX_REQUEST_ATTRIBUTES + 1))
    eight_times = _peak(_attributes(8 * MAX_REQUEST_ATTRIBUTES))

    assert eight_times < at_the_bound * 1.5, (
        f"{eight_times / 1e6:.1f} MB for {8 * MAX_REQUEST_ATTRIBUTES:,} attributes, "
        f"{at_the_bound / 1e6:.1f} MB for {MAX_REQUEST_ATTRIBUTES:,}"
    )


def test_a_long_attribute_value_is_read_up_to_the_markup_bound() -> None:
    """Control: the bound is on one tag, and far above any identifier or search text."""
    value = b"y" * (_MAX_MARKUP_BYTES // 2)

    _header, operation = parse_envelope(_HEAD + b'<a x="' + value + b'"/>' + _TAIL)

    assert len(operation[0].get("x", "")) == len(value)


def test_a_start_tag_longer_than_the_markup_bound_is_refused() -> None:
    value = b"y" * (_MAX_MARKUP_BYTES + 2 * _PARSE_CHUNK_BYTES)

    with pytest.raises(SoapParseError, match="markup too long"):
        parse_envelope(_HEAD + b'<a x="' + value + b'"/>' + _TAIL)


@pytest.mark.parametrize(
    "unit",
    [b"<!---->", b"<?p?>", b"ab<!---->", b"ab<?p?>"],
    ids=["comment", "pi", "text+comment", "text+pi"],
)
def test_a_flood_of_comments_or_processing_instructions_is_refused_at_the_element_bound(
    unit: bytes,
) -> None:
    """They count as elements. ``ab<!---->`` repeated cost 25 s of CPU for 8 MiB (and the square
    of the size beyond), on the event loop; now it is refused after the first 100,000."""
    body = _HEAD + unit * (8 * 1024 * 1024 // len(unit)) + _TAIL

    started = time.thread_time()
    with pytest.raises(SoapParseError, match="too many elements"):
        parse_envelope(body)

    assert time.thread_time() - started < 5.0


def test_a_few_comments_and_processing_instructions_are_read_as_before() -> None:
    body = b'<?xml version="1.0"?><!-- a request -->' + _HEAD.split(b"?>", 1)[1]
    body += b"<!-- inside -->text<?pi data?>more" + _TAIL

    _header, operation = parse_envelope(body)

    assert operation.tag.endswith("}GetFolder")
    assert operation.text == "textmore"


# The shape of the recorded Mac traffic (``tests/device``): the numbers the bounds were set from.

_DEVICE = Path(__file__).resolve().parents[2] / "device"
_RECORDED = [
    *sorted((_DEVICE / "real" / "corpus_real").glob("real_macos_*.jsonl")),
    _DEVICE / "replay" / "corpus" / "macos_ews_bringup.jsonl",
]
assert len(_RECORDED) == 4 and all(path.is_file() for path in _RECORDED), _RECORDED


def _recorded_requests() -> list[bytes]:
    bodies: list[bytes] = []
    for path in _RECORDED:
        for line in path.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            if record.get("proto") == "EWS" and record["request"].get("text"):
                bodies.append(record["request"]["text"].encode("utf-8"))
    return bodies


def _shape(body: bytes) -> tuple[int, int]:
    """(elements, deepest level) of a document, counted without the code under test."""
    elements = 0
    deepest = 0
    pending: list[tuple[Element, int]] = [(SafeET.fromstring(body), 1)]
    while pending:
        element, level = pending.pop()
        elements += 1
        deepest = max(deepest, level)
        pending.extend((child, level + 1) for child in element)
    return elements, deepest


def test_every_recorded_mac_request_is_read_and_far_inside_the_bounds() -> None:
    """The bounds are at least ten times the largest request the Mac ever sent (51 elements, 10
    levels in the recorded traffic of 2026-10), and each of them is read."""
    bodies = _recorded_requests()
    assert len(bodies) > 50, "the recorded corpus was not found"

    shapes = [_shape(body) for body in bodies]
    for body in bodies:
        parse_envelope(body)
    assert 10 * max(elements for elements, _deepest in shapes) <= MAX_REQUEST_ELEMENTS
    assert 10 * max(deepest for _elements, deepest in shapes) <= MAX_REQUEST_DEPTH


def _calendar_item(number: int) -> bytes:
    attendees = b"".join(
        b"<t:Attendee><t:Mailbox><t:EmailAddress>guest%d.%d@example.com</t:EmailAddress>"
        b"</t:Mailbox></t:Attendee>" % (number, guest)
        for guest in range(5)
    )
    return (
        b"<t:CalendarItem><t:Subject>Meeting %d</t:Subject>"
        b'<t:Body BodyType="Text">agenda</t:Body>'
        b"<t:Start>2026-10-26T09:00:00Z</t:Start><t:End>2026-10-26T10:00:00Z</t:End>"
        b"<t:Location>Room %d</t:Location>"
        b"<t:RequiredAttendees>%s</t:RequiredAttendees>"
        b"<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
        b"<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence>"
        b"<t:NumberedRecurrence><t:StartDate>2026-10-26Z</t:StartDate>"
        b"<t:NumberOfOccurrences>10</t:NumberOfOccurrences></t:NumberedRecurrence></t:Recurrence>"
        b"</t:CalendarItem>" % (number, number, attendees)
    )


def test_a_create_item_of_a_thousand_calendar_items_is_read() -> None:
    """Control: a batch far larger than any client sends (about 29,000 elements) still parses,
    every item in place."""
    items = b"".join(_calendar_item(number) for number in range(1000))
    body = _HEAD.replace(b"GetFolder", b"CreateItem") + b"<m:Items>" + items + b"</m:Items>"
    body += _TAIL.replace(b"GetFolder", b"CreateItem")
    assert _shape(body)[0] > 25_000

    _header, operation = parse_envelope(body)

    (container,) = operation
    assert len(container) == 1000
    location = container[999].find(".//{*}Location")
    assert location is not None and location.text == "Room 999"


# A body fed to the parser in pieces reads exactly as one fed whole.


def _operation_xml(body: bytes) -> bytes:
    """What ``fromstring`` makes of the first child of ``soap:Body`` -- the whole-document read."""
    root = SafeET.fromstring(body)
    return tostring(root[-1][0])


@pytest.mark.parametrize("shift", range(10))
def test_text_split_across_two_pieces_reads_as_one_piece(shift: int) -> None:
    """A multi-byte character (2, 3 and 4 bytes here) cut by the edge of a piece."""
    text = "é€😀" * 8  # 9 bytes a round
    fill = b"x" * (_PARSE_CHUNK_BYTES - len(_HEAD) + shift - 2)
    body = _HEAD + fill + text.encode("utf-8") + _TAIL
    assert len(body) > _PARSE_CHUNK_BYTES

    _header, operation = parse_envelope(body)

    assert (operation.text or "").endswith(text)
    assert tostring(operation) == _operation_xml(body)


@pytest.mark.parametrize("extra", [-1, 0, 1])
@pytest.mark.parametrize("pieces", [1, 2, 5])
def test_a_body_of_whole_pieces_reads_as_one_piece(pieces: int, extra: int) -> None:
    """Bodies whose length is a whole number of pieces, and one byte either side."""
    fill = b"y" * (pieces * _PARSE_CHUNK_BYTES - len(_HEAD) - len(_TAIL) + extra)
    body = _HEAD + fill + _TAIL
    assert len(body) == pieces * _PARSE_CHUNK_BYTES + extra

    _header, operation = parse_envelope(body)

    assert tostring(operation) == _operation_xml(body)


def test_a_utf16_body_split_across_pieces_reads_as_one_piece() -> None:
    declaration = '<?xml version="1.0" encoding="utf-16"?>'
    document = (_HEAD + "é€😀 ".encode() * 20_000 + _TAIL).decode("utf-8").split("?>", 1)[1]
    body = (declaration + document).encode("utf-16")
    assert len(body) > 3 * _PARSE_CHUNK_BYTES

    _header, operation = parse_envelope(body)

    assert tostring(operation) == _operation_xml(body)
    assert (operation.text or "").startswith("é€😀 é€😀")


# defusedxml's protections, exactly as they were: no entity declarations, no external references.

_ENTITY_BOMB = (
    b'<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
    b'<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>'
)


@pytest.mark.parametrize(
    "doctype",
    [
        b'<!DOCTYPE soap:Envelope [<!ENTITY e "value">]>',
        b'<!DOCTYPE soap:Envelope [<!ENTITY % e "value">]>',
        b'<!DOCTYPE soap:Envelope [<!ENTITY e SYSTEM "file:///etc/passwd">]>',
        _ENTITY_BOMB,
    ],
    ids=["entity", "parameter-entity", "external-entity", "entity-bomb"],
)
@pytest.mark.parametrize(
    "lead",
    [b"", b" " * (3 * _PARSE_CHUNK_BYTES)],
    ids=["first-piece", "fourth-piece"],
)
def test_an_entity_declaration_is_still_refused_in_whichever_piece_it_arrives(
    doctype: bytes, lead: bytes
) -> None:
    body = lead + doctype + _HEAD.split(b"?>", 1)[1] + _TAIL

    with pytest.raises(SoapParseError, match="malformed XML") as refused:
        parse_envelope(body)

    assert isinstance(refused.value.__cause__, DefusedXmlException)


def test_a_doctype_without_entities_is_still_accepted() -> None:
    """``fromstring`` allowed a DTD (only entities and external references are refused); so does
    the bounded parser."""
    body = b'<!DOCTYPE soap:Envelope SYSTEM "http://example.invalid/soap.dtd">'
    body += _HEAD.split(b"?>", 1)[1] + _TAIL

    _header, operation = parse_envelope(body)

    assert operation.tag.endswith("}GetFolder")
