"""eas.wbxml.decode has no element/depth cap -- memory amplification.

Attacker: (3) another signed-in account (any valid EAS Basic-auth credentials for its own
mailbox). ``eas/transport.py`` authenticates before it reads or decodes the request body
(``_process_command`` calls ``decode(body)`` right after ``read_request_body``), so this needs
credentials but nothing else: any command, any valid device, a WBXML body of repeated
content-tag bytes (``0x45``) is enough -- the decode loop (``wbxml.py`` ``decode``, tag-token
branch) pushes one nested ``Element`` per such byte with no bound on element count or nesting
depth, and a malformed/incomplete tree ("no root element decoded") is detected only AFTER the
whole tree has been built, so an invalid body costs just as much as a valid one of the same size.

Secure behaviour asserted: decoding a WBXML body must not blow memory far past the size of the
wire input -- the decoder should cap total elements / nesting depth and raise WbxmlError before
building an unbounded tree. The body here is 300 KB (not the 40 MB a real attack would send): at
the measured ~168x ratio that is already ~50 MB, so proving the amplification needs no input
anywhere near the 1 GB probe cap. 300,000 nested elements is chosen to clear BOTH halves of the
narrowest fix the evidence suggests (a ~200k total-element cap, a ~512-deep nesting cap, or
either alone, since this body nests every element inside the last, so count and depth coincide);
the bound asserted (ratio < 5x) is generous -- a decoder with either cap meets it easily, while
today's uncapped decoder misses it by more than 30x.

Added with the fix (below the verifier's test): the two limits themselves (``wbxml.MAX_ELEMENTS``,
``wbxml.MAX_DEPTH``: exactly at a limit decodes, one past it is refused); a FLAT flood of empty
elements, which the depth cap never touches, holds the decoder to a capped tree however big the
body is; the same bodies gzip'd through the real EAS app (``Content-Encoding: gzip`` is undone
before the handler, so a few hundred wire bytes become the whole body) answer 400 with bounded
memory -- the nested one for an ordinary command and for Ping, the flat one for an ordinary
command; and the controls -- a large legitimate Sync upload (300 contacts and 300 events with
every field) still decodes, with room to spare, and an ordinary gzip'd request is still answered.
"""

from __future__ import annotations

import base64
import gc
import gzip
import json
import time
import tracemalloc
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas import wbxml
from pyexchangeserver.eas.codepages import CODE_PAGE_NAMESPACES, CODE_PAGE_TOKENS
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, WBXML_CONTENT_TYPE, build_eas_app
from pyexchangeserver.eas.wbxml import Element, WbxmlError, decode, encode
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

_HEADER = bytes([0x03, 0x01, 0x6A, 0x00])  # version 1.3, public id 1, charset UTF-8, empty strtbl

#: A conservative bound: only a decoder with a real element/depth cap can stay under it.
_MAX_RATIO = 5.0


def test_decode_does_not_amplify_memory_far_past_the_input() -> None:
    # Every 0x45 byte (tag token 5 with the content bit set) pushes one more nested, unclosed
    # Element -- a command/device identity is irrelevant; this is the request body itself.
    body = _HEADER + bytes([0x45]) * 300_000

    gc.collect()
    tracemalloc.start()
    tracemalloc.reset_peak()
    try:
        decode(body)
    except WbxmlError:
        pass  # "no root element decoded": the whole tree is already built by the time this fires
    finally:
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    ratio = peak / len(body)
    assert ratio < _MAX_RATIO, (
        f"decode() turned a {len(body)} B WBXML body into a {peak / 1e6:.1f} MB tree "
        f"({ratio:.0f}x the wire size) -- there is no cap on element count or nesting depth, so "
        f"a ~40 MB body from any signed-in account (well under the 64 MiB request cap) would "
        f"amplify to multiple GB and risk an OOM kill of the whole shared process"
    )


# --------------------------------------------------------------------------- #
# Added with the fix
# --------------------------------------------------------------------------- #

#: Elements in the flat floods: 800 KB of body, which uncapped builds 136 MB of tree.
_FLOOD_ELEMENTS = 800_000
#: A flat flood builds one Element per byte, so the cap -- not the body -- sets what it costs: the
#: largest capped tree this module allows (250,000 of about 170 B) is 43 MB.
_MAX_FLAT_PEAK = 64 * 1024 * 1024
#: What a request that nests too deeply may cost the whole app: the tree stops a hundred or so
#: levels down, so this is the body itself, the response and the framework's own buffers.
_MAX_NESTED_PEAK = 16 * 1024 * 1024


def _nested(depth: int) -> bytes:
    """A well-formed document ``depth`` levels deep: ``depth`` opened elements, all closed."""
    return _HEADER + bytes([0x45]) * depth + bytes([0x01]) * depth


def _flat(count: int) -> bytes:
    """A well-formed document of ``count`` elements: a root holding ``count - 1`` empty ones."""
    return _HEADER + bytes([0x45]) + bytes([0x06]) * (count - 1) + bytes([0x01])


def _refused_with_peak(body: bytes) -> tuple[bool, int]:
    """Whether ``decode`` refused ``body``, and the most memory it held while it did."""
    gc.collect()
    tracemalloc.start()
    tracemalloc.reset_peak()
    refused = False
    try:
        decode(body)
    except WbxmlError:
        refused = True
    finally:
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    return refused, peak


def test_a_document_at_the_element_limit_decodes_and_one_past_it_is_refused() -> None:
    limit = wbxml.MAX_ELEMENTS
    assert len(decode(_flat(limit)).children) == limit - 1
    with pytest.raises(WbxmlError):
        decode(_flat(limit + 1))


def test_a_document_at_the_depth_limit_decodes_and_one_past_it_is_refused() -> None:
    limit = wbxml.MAX_DEPTH
    node = decode(_nested(limit))
    for _ in range(limit - 1):
        node = node.children[0]
    assert not node.children  # the limit-th level is the innermost
    with pytest.raises(WbxmlError):
        decode(_nested(limit + 1))


def test_a_flat_flood_of_elements_costs_a_capped_tree_not_the_size_of_the_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The depth cap never sees this body (one level, siblings only): the element cap does. A
    small cap makes the measurement cheap (tracemalloc slows a quarter of a million elements to
    seconds); the real cap's cost is measured through the app below."""
    cap = 20_000
    monkeypatch.setattr(wbxml, "MAX_ELEMENTS", cap)
    refused, peak = _refused_with_peak(_flat(10 * cap))
    assert refused, f"{10 * cap:,} elements in one document were all built"
    assert peak < cap * 250, (  # about 170 B an element, with room to spare
        f"decode() held {peak / 1e6:.1f} MB building a tree of {cap:,} elements from a "
        f"{10 * cap // 1000} KB flat body: the cap does not bound the tree"
    )


def _fields(page: int, *, skip: frozenset[str] = frozenset()) -> list[Element]:
    """One leaf element for every tag of code page ``page`` (a record "with all its fields")."""
    ns = CODE_PAGE_NAMESPACES[page]
    return [
        Element(ns, tag, text="a field value")
        for tag in CODE_PAGE_TOKENS[page].values()
        if tag not in skip
    ]


def _contact() -> Element:
    add = Element("AirSync", "Add")
    add.add(Element("AirSync", "ClientId", text="c1"))
    data = add.add(Element("AirSync", "ApplicationData"))
    data.children.extend(_fields(1) + _fields(12))  # Contacts and Contacts2
    return add


def _attendees(parent: Element, count: int) -> None:
    attendees = parent.add(Element("Calendar", "Attendees"))
    for n in range(count):
        attendee = attendees.add(Element("Calendar", "Attendee"))
        attendee.add(Element("Calendar", "Email", text=f"guest{n}@example.com"))
        attendee.add(Element("Calendar", "Name", text=f"Guest {n}"))
        attendee.add(Element("Calendar", "AttendeeStatus", text="3"))
        attendee.add(Element("Calendar", "AttendeeType", text="1"))


def _event() -> Element:
    """A deep calendar item: every Calendar field, twenty attendees, and ten exceptions of sixteen
    fields that each carry attendees of their own (Sync > ... > Exception > Attendee > Email is
    eleven levels, as deep as the deepest document the existing EAS tests build)."""
    containers = frozenset({"Attendees", "Attendee", "Exceptions", "Exception"})
    add = Element("AirSync", "Add")
    add.add(Element("AirSync", "ClientId", text="e1"))
    data = add.add(Element("AirSync", "ApplicationData"))
    data.children.extend(_fields(4, skip=containers))
    _attendees(data, 20)
    exceptions = data.add(Element("Calendar", "Exceptions"))
    for _ in range(10):
        exception = exceptions.add(Element("Calendar", "Exception"))
        exception.children.extend(_fields(4, skip=containers)[:16])
        _attendees(exception, 2)
    return add


def _sync_upload(contacts: int, events: int) -> Element:
    """One Sync that adds ``contacts`` contacts and ``events`` events, every field filled."""
    sync = Element("AirSync", "Sync")
    collection = sync.add(Element("AirSync", "Collections")).add(Element("AirSync", "Collection"))
    collection.add(Element("AirSync", "SyncKey", text="3"))
    collection.add(Element("AirSync", "CollectionId", text="5"))
    commands = collection.add(Element("AirSync", "Commands"))
    commands.children.extend(_contact() for _ in range(contacts))
    commands.children.extend(_event() for _ in range(events))
    return sync


def _size(root: Element) -> tuple[int, int]:
    """``(elements, depth)`` of a tree."""
    count, deepest = 0, 0
    pending = [(root, 1)]
    while pending:
        element, depth = pending.pop()
        count, deepest = count + 1, max(deepest, depth)
        pending.extend((child, depth + 1) for child in element.children)
    return count, deepest


def test_a_large_legitimate_sync_upload_still_decodes() -> None:
    """Control: 300 contacts and 300 events, every field filled, in one Sync. Far more than a
    client sends (the server answers a Sync of more than 200 commands with Status 4), and it must
    still decode."""
    upload = _sync_upload(contacts=300, events=300)
    assert _size(upload)[0] > 100_000  # the fixture really is big
    assert decode(encode(upload)) == upload


def test_the_limits_leave_room_over_a_large_legitimate_sync_upload() -> None:
    """The limits are not something a real upload brushes: the element cap sits at least 1.5x over
    the upload above (149,406 elements) and the depth cap at least ten times over its deepest
    calendar item. The existing EAS tests build requests of at most 4,005 elements (a MoveItems
    of 1,001) and responses of 2,607, both at most 11 levels deep."""
    elements, depth = _size(_sync_upload(contacts=300, events=300))
    assert depth == 11  # the deepest document the existing EAS tests build
    assert elements * 3 <= wbxml.MAX_ELEMENTS * 2, (
        "the element cap leaves under 1.5x on a big upload"
    )
    assert depth * 10 <= wbxml.MAX_DEPTH, "the depth cap leaves under 10x on a deep calendar"


Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()
        engine.dispose()


def _gzipped_post_args(command: str, body: bytes) -> tuple[str, bytes, dict[str, str]]:
    query = build_base64_query(
        EasQuery(
            command=command,
            device_id="Parse1Device",
            device_type="TestClient",
            protocol_version="16.1",
        )
    )
    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    headers = {
        "Authorization": f"Basic {token}",
        "Content-Type": WBXML_CONTENT_TYPE,
        "Content-Encoding": "gzip",
    }
    return f"{EAS_PATH}?{quote(query, safe='')}", gzip.compress(body), headers


def _ordinary(command: str) -> bytes:
    """A small, valid request for ``command`` (a priming FolderSync, a Ping that draws Status 4)."""
    if command == "FolderSync":
        request = Element("FolderHierarchy", "FolderSync")
        request.add(Element("FolderHierarchy", "SyncKey", text="0"))
        return encode(request)
    return encode(Element("Ping", "Ping"))


async def _post_gzipped(client: TestClient, command: str, body: bytes) -> tuple[int, int]:
    """``(HTTP status, tracemalloc peak above what was held before)`` of one gzip'd request."""
    url, wire, headers = _gzipped_post_args(command, body)
    gc.collect()
    tracemalloc.start()
    try:
        before, _peak = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        response = await client.post(url, data=wire, headers=headers)
        await response.read()
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return response.status, peak - before


@pytest.mark.parametrize(
    ("command", "body", "bound"),
    [
        pytest.param(
            "FolderSync",
            _HEADER + bytes([0x45]) * 300_000,
            _MAX_NESTED_PEAK,
            id="folder_sync-nested",
        ),
        pytest.param("Ping", _HEADER + bytes([0x45]) * 300_000, _MAX_NESTED_PEAK, id="ping-nested"),
        pytest.param("FolderSync", _flat(_FLOOD_ELEMENTS), _MAX_FLAT_PEAK, id="folder_sync-flat"),
    ],
)
async def test_a_gzipped_bomb_through_the_real_app_is_http_400_and_bounded(
    eas: Fixture, command: str, body: bytes, bound: int
) -> None:
    """A few hundred wire bytes (the body gzip's to under 1.2 KB) that unpack to 300 KB - 800 KB."""
    _factory, client = eas
    await _post_gzipped(client, command, _ordinary(command))  # lazy setup (auth cache, device row)

    status, peak = await _post_gzipped(client, command, body)

    assert status == 400, f"HTTP {status} for a {len(body):,} B bomb sent to {command}"
    assert peak < bound, (
        f"{peak / 1e6:.0f} MB held while answering one gzip'd {command} of "
        f"{len(gzip.compress(body)):,} wire bytes (limit {bound / 1e6:.0f} MB)"
    )


async def test_an_ordinary_gzipped_request_is_still_answered(eas: Fixture) -> None:
    """Control: the same route with an ordinary request."""
    _factory, client = eas
    for command in ("FolderSync", "Ping"):
        status, _peak = await _post_gzipped(client, command, _ordinary(command))
        assert status == 200, command


# --------------------------------------------------------------------------- #
# Follow-up: an element's inline strings are joined once, and a total token budget
#
# The element and depth caps bound what `decode` BUILDS. Two more ways to hold a worker for seconds
# with a small (gzip'd) request build almost nothing: many inline strings in one element, each of
# which re-copied the text so far (the time grew with the square of their number), and a long run
# of tokens that make no element at all (page switches). The first is fixed in how the strings are
# joined; the second by a budget on the tokens read.
# --------------------------------------------------------------------------- #

#: Inline strings in the flood element: a 1.8 MB body (1.8 KB gzip'd). Each one re-copied the text
#: so far, which took 5.3 s of CPU on the accepted decoder and takes 0.5 s now.
_STRING_FLOOD = 600_000
#: CPU seconds of the test's own thread the string flood may take: generous for a loaded 2-CPU box,
#: where the wall clock runs several times over the CPU time but this stays what it is.
_MAX_FLOOD_CPU = 2.0
#: Page switches in the no-op flood: a 20 MB body (19 KB gzip'd), read to its end in 3.4 s of CPU
#: before the budget; the budget refuses it after a million tokens, 0.4 s.
_SWITCH_FLOOD = 10_000_000
_MAX_REFUSAL_CPU = 1.5
#: The same flood sent through the app, three budgets' worth (6 MB, 6 KB gzip'd): no need for more.
_APP_SWITCH_FLOOD = 3_000_000
#: The most tokens in any document of the existing EAS tests: a MoveItems of 1,001 moves (4,005
#: elements); next come a GetItemEstimate of 1,001 and of 1,000 collections (10,015 and 10,005).
#: Counted off the wire with a decode-recording plugin over the 50 tests that decode a body of 2,000
#: bytes or more (a smaller body cannot hold 2,000 tokens). The recorded traffic is counted live
#: below.
_LARGEST_TOKENS_IN_TESTS = 11_014


def _string(text: str) -> bytes:
    """One inline-string token."""
    return b"\x03" + text.encode("utf-8") + b"\x00"


def _shape(element: Element) -> tuple[str, str | None, bytes | None, list[object]]:
    return (element.tag, element.text, element.data, [_shape(c) for c in element.children])


_SYNC, _RESPONSES, _LEAF, _END = bytes([0x45]), bytes([0x46]), bytes([0x06]), bytes([0x01])
_OPAQUE_ZZ = bytes([0xC3, 0x02]) + b"zz"

#: (document body, the tree it must give): text is the strings of an element in the order they came.
_JOINED = {
    "several_pieces": (
        _SYNC + _string("ab") + _string("") + _string("c") + _END,
        ("Sync", "abc", None, []),
    ),
    "empty_first_piece": (_SYNC + _string("") + _string("x") + _END, ("Sync", "x", None, [])),
    "only_empty_pieces": (_SYNC + _string("") + _string("") + _END, ("Sync", "", None, [])),
    "one_piece": (_SYNC + _string("solo") + _END, ("Sync", "solo", None, [])),
    "no_piece": (_SYNC + _LEAF + _END, ("Sync", None, None, [("Responses", None, None, [])])),
    "non_ascii": (_SYNC + _string("é") + _string("日本") + _END, ("Sync", "é日本", None, [])),
    "nested_elements": (
        _SYNC
        + _string("p1")
        + _RESPONSES
        + _string("c1")
        + _string("c2")
        + _END
        + _string("p2")
        + _END,
        ("Sync", "p1p2", None, [("Responses", "c1c2", None, [])]),
    ),
    "tail_text_after_a_child": (
        _SYNC + _string("x") + _LEAF + _string("y") + _END,
        ("Sync", "xy", None, [("Responses", None, None, [])]),
    ),
    "siblings_keep_their_own": (
        _SYNC
        + _RESPONSES
        + _string("a")
        + _string("b")
        + _END
        + _RESPONSES
        + _string("c")
        + _string("d")
        + _END
        + _END,
        ("Sync", None, None, [("Responses", "ab", None, []), ("Responses", "cd", None, [])]),
    ),
    "text_beside_opaque_data": (
        _SYNC + _string("t1") + _OPAQUE_ZZ + _string("t2") + _END,
        ("Sync", "t1t2", b"zz", []),
    ),
    "opaque_data_first": (
        _SYNC + _OPAQUE_ZZ + _string("t1") + _string("t2") + _END,
        ("Sync", "t1t2", b"zz", []),
    ),
}


@pytest.mark.parametrize("name", _JOINED)
def test_the_inline_strings_of_an_element_are_joined_as_before(name: str) -> None:
    """Control: the strings of an element come out concatenated in the order they arrived, whatever
    sits between them (an empty one, a child, opaque data), as they always did."""
    body, expected = _JOINED[name]
    assert _shape(decode(_HEADER + body)) == expected


def test_many_inline_strings_in_one_element_decode_in_bounded_time(gc_quiet: None) -> None:
    """The strings of one element used to be joined by `text = text + piece`, which copies the
    whole text each time: the time grew with the square of their number, and the element cap and
    the depth cap never see them (one element)."""
    body = _HEADER + _SYNC + _string("a") * _STRING_FLOOD + _END
    started = time.thread_time()
    tree = decode(body)
    took = time.thread_time() - started
    assert tree.text == "a" * _STRING_FLOOD
    assert took < _MAX_FLOOD_CPU, (
        f"decode() took {took:.1f} s of CPU for {_STRING_FLOOD:,} inline strings in one element "
        f"({len(body) / 1e6:.1f} MB; limit {_MAX_FLOOD_CPU} s)"
    )


# --- the token budget ------------------------------------------------------- #

#: Each kind of token, as the bytes that carry it, and how many tokens that is.
_FILLERS = {
    "page_switch": (bytes([0x00, 0x00]), 1),
    "inline_string": (_string("a"), 1),
    "opaque_data": (bytes([0xC3, 0x01, 0x7A]), 1),
    "empty_element": (_LEAF, 1),
    "element_and_its_end": (_RESPONSES + _END, 2),
}


@pytest.mark.parametrize("filler", _FILLERS)
def test_the_token_budget_counts_every_kind_of_token(
    filler: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document of exactly the budget decodes, one more token is refused: for a tag, an END, an
    inline string, opaque data and a page switch alike (the root's tag and END are two tokens)."""
    budget = 60
    monkeypatch.setattr(wbxml, "MAX_TOKENS", budget)
    unit, tokens = _FILLERS[filler]
    fits = (budget - 2) // tokens
    decode(_HEADER + _SYNC + unit * fits + _END)
    with pytest.raises(WbxmlError):
        decode(_HEADER + _SYNC + unit * (fits + 1) + _END)


def test_a_long_run_of_noop_tokens_is_refused_quickly(gc_quiet: None) -> None:
    """Page switches make no element: the caps on elements and depth never see them, and the loop
    read a 20 MB body to its end. The budget refuses it after a million tokens."""
    body = _HEADER + _SYNC + bytes([0x00, 0x00]) * _SWITCH_FLOOD + _END
    started = time.thread_time()
    with pytest.raises(WbxmlError):
        decode(body)
    took = time.thread_time() - started
    assert took < _MAX_REFUSAL_CPU, (
        f"{took:.1f} s of CPU to refuse {_SWITCH_FLOOD:,} page switches "
        f"(limit {_MAX_REFUSAL_CPU} s)"
    )


async def _status_of_gzipped(client: TestClient, command: str, body: bytes) -> int:
    """The HTTP status of one gzip'd request (`_post_gzipped` also traces memory, which slows a
    loop of a million tokens several times over)."""
    url, wire, headers = _gzipped_post_args(command, body)
    response = await client.post(url, data=wire, headers=headers)
    await response.read()
    return response.status


@pytest.mark.parametrize("command", ["FolderSync", "Ping"])
async def test_a_gzipped_run_of_noop_tokens_is_http_400_through_the_real_app(
    eas: Fixture, command: str
) -> None:
    """A 6 KB gzip'd request that unpacks to 3,000,000 page switches (6 MB)."""
    _factory, client = eas
    assert await _status_of_gzipped(client, command, _ordinary(command)) == 200  # lazy setup
    body = _HEADER + _SYNC + bytes([0x00, 0x00]) * _APP_SWITCH_FLOOD + _END

    status = await _status_of_gzipped(client, command, body)

    assert status == 400, f"HTTP {status} for {_APP_SWITCH_FLOOD:,} page switches sent to {command}"


def _tokens(body: bytes) -> int:
    """How many tokens `decode` reads from a document `encode` wrote (its loop's passes), counted
    off the wire, independently of `decode`: the header is four single bytes."""
    pos, count = 4, 0
    while pos < len(body):
        token = body[pos]
        pos += 1
        count += 1
        if token == 0x00:  # SWITCH_PAGE: a page byte follows
            pos += 1
        elif token == 0x03:  # STR_I: up to a NUL
            pos = body.index(0, pos) + 1
        elif token == 0xC3:  # OPAQUE: a multi-byte length, then that many bytes
            length = 0
            while True:
                byte = body[pos]
                pos += 1
                length = (length << 7) | (byte & 0x7F)
                if not byte & 0x80:
                    break
            pos += length
    return count


def test_the_wire_token_count_is_what_the_budget_of_decode_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control for the counter the tests below rely on: on a document with every kind of token
    (including opaque data with a two-byte length) the smallest budget `decode` accepts is the
    count taken off the wire."""
    upload = _sync_upload(contacts=2, events=1)
    upload.add(Element("ItemOperations", "Data", data=bytes(range(256))))
    body = encode(upload)
    expected = _tokens(body)
    monkeypatch.setattr(wbxml, "MAX_TOKENS", expected)
    decode(body)
    monkeypatch.setattr(wbxml, "MAX_TOKENS", expected - 1)
    with pytest.raises(WbxmlError):
        decode(body)


def test_a_large_legitimate_sync_upload_stays_under_the_token_budget() -> None:
    """The upload of the control above (149,406 elements) is 429,913 tokens: 2.9 for each element,
    under half the budget. (The control itself decodes it with the real budget.)"""
    tokens = _tokens(encode(_sync_upload(contacts=300, events=300)))
    assert tokens * 2 <= wbxml.MAX_TOKENS, f"{tokens:,} tokens of a {wbxml.MAX_TOKENS:,} budget"


def _recorded_token_counts() -> list[int]:
    """The token count of every EAS body in the recorded transcripts (`tests/device`: the synthetic
    corpus and the real one)."""
    counts: list[int] = []
    device = Path(__file__).resolve().parents[2] / "device"
    synthetic = sorted(device.glob("replay/corpus/*.jsonl"))
    real = sorted(device.glob("real/corpus_real/*.jsonl"))
    assert synthetic and real, "the recorded transcripts are not where this test reads them"
    for path in [*synthetic, *real]:
        for line in path.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            if record.get("proto") != "EAS":
                continue
            for side in ("request", "response"):
                body = record[side].get("wbxml_b64") if isinstance(record.get(side), dict) else None
                if body:
                    counts.append(_tokens(base64.b64decode(body)))
    return counts


def test_the_token_budget_is_ten_times_over_the_largest_traffic_seen() -> None:
    """Recorded traffic (185 bodies, at most 947 tokens: an iPhone's Sync response) and the existing
    EAS tests (at most 11,014) both sit at least ten times under the budget."""
    recorded = _recorded_token_counts()
    assert len(recorded) > 100, "the recorded transcripts were not found"
    largest = max(max(recorded), _LARGEST_TOKENS_IN_TESTS)
    assert 10 * largest <= wbxml.MAX_TOKENS, (
        f"a budget of {wbxml.MAX_TOKENS:,} tokens is under ten times the largest document "
        f"seen ({largest:,})"
    )
