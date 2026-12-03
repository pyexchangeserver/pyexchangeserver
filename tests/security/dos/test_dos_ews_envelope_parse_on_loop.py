"""One signed-in EWS client stalls the whole event loop with one request.

Attacker: any signed-in account (valid Basic credentials for its OWN mailbox), through BunkerWeb
(which lets 100 MB bodies through).

Attack: POST /EWS/Exchange.asmx a well-formed SOAP request whose operation element carries a few
MiB of tiny sibling elements (``<a/>`` is four bytes, so 8 MB is two million nodes, an eighth of
what the 64 MiB body cap lets through). ``handle_post``
authenticates, reads the body (cap 64 MiB, no element-count bound) and then runs
``parse_envelope`` -- a full defusedxml parse that builds the whole tree -- ON the event loop,
only to peek the operation name; ``_process_request`` then parses the same body a second time in a
worker thread while the first tree is still referenced. EAS push, SMTP, the web and every other
EWS client share that one loop and wait.

Secure behaviour asserted: while the server handles that request the loop keeps running its
timers (the longest gap between two ticks of a 5 ms timer stays under ``MAX_LOOP_GAP``) -- the
parse is off the loop, or the request is refused before a tree is built. The status the request
gets is not asserted: either answer is fine.

The fix (Bundle 3): the body is parsed ONCE, in a worker thread, by ``parse_envelope``, which feeds
the XML parser in small pieces (one call into expat keeps the GIL until it returns, from a worker
thread as much as on the loop) and refuses a request of more than ``MAX_REQUEST_ELEMENTS`` elements
with the 400 a malformed body gets, at the element that crosses the bound. The tests after the
first one pin the way it is done (parsed once, off the loop thread, in pieces) and the controls: a
request at the bound is answered, a big CreateAttachment still works, an ordinary request is
answered byte for byte as before, GetStreamingEvents still streams, the 400 / 401 answers are
unchanged and the access log still names the operation.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from defusedxml.ElementTree import DefusedXMLParser

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations import notification as notif_ops
from pyexchangeserver.ews.soap import (
    MAX_REQUEST_DEPTH,
    MAX_REQUEST_ELEMENTS,
    NS_T,
    build_request_envelope,
    parse_envelope,
)
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

#: Two million nodes in eight megabytes: 1 to 4 s of parse on the loop here (and ~80 B of tree per
#: node, held twice); the 64 MiB cap allows eight times that.
FLOOD_ELEMENTS = 2_000_000

#: What a healthy loop shows: a worker thread costs it a few dozen ms at the very worst.
MAX_LOOP_GAP = 0.3

_HEAD = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"'
    ' xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages"'
    ' xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types">'
    '<soap:Header><t:RequestServerVersion Version="Exchange2013_SP1"/></soap:Header>'
    "<soap:Body><m:GetFolder>"
    "<m:FolderShape><t:BaseShape>Default</t:BaseShape></m:FolderShape>"
    '<m:FolderIds><t:DistinguishedFolderId Id="inbox"/></m:FolderIds>'
)
_TAIL = "</m:GetFolder></soap:Body></soap:Envelope>"


def _get_folder(flood: int) -> bytes:
    """A valid GetFolder(inbox) followed by ``flood`` empty elements inside the operation."""
    return _HEAD.encode() + b"<a/>" * flood + _TAIL.encode()


class _Ticker:
    """A 5 ms timer on the running loop that records the longest gap between two of its ticks."""

    def __init__(self) -> None:
        self.max_gap = 0.0
        self.ticks = 0
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        last = time.perf_counter()
        while not self._stop.is_set():
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            self.max_gap = max(self.max_gap, now - last)
            self.ticks += 1
            last = now

    async def __aenter__(self) -> _Ticker:
        self._task = asyncio.create_task(self._run())
        await asyncio.sleep(0.05)  # let it get going
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await asyncio.sleep(0.02)
        self._stop.set()
        assert self._task is not None
        await self._task


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[TestClient]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "mallory@example.com", "pw")  # the attacker's own account
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()
        engine.dispose()


def _auth() -> dict[str, str]:
    token = base64.b64encode(b"mallory@example.com:pw").decode("ascii")
    return {"Authorization": f"Basic {token}", "Content-Type": "text/xml"}


async def test_dos1_one_authenticated_request_does_not_stall_the_event_loop(
    ews: TestClient, gc_quiet: None
) -> None:
    """A signed-in account posts 8 MB of tiny elements; the shared loop must keep ticking."""
    # Warm everything lazy (auth cache, DB connection, schema hook) with an ordinary request.
    warm = await ews.post(EWS_PATH, data=_get_folder(0), headers=_auth())
    assert warm.status == 200
    await warm.read()

    attack = _get_folder(FLOOD_ELEMENTS)
    async with _Ticker() as ticker:
        response = await ews.post(EWS_PATH, data=attack, headers=_auth())
        await response.read()

    assert ticker.max_gap < MAX_LOOP_GAP, (
        f"the event loop stalled for {ticker.max_gap:.2f} s (limit {MAX_LOOP_GAP} s) while the "
        f"server handled ONE {len(attack) / 1024 / 1024:.1f} MiB request of {FLOOD_ELEMENTS:,} "
        f"empty elements from a signed-in account (answered {response.status}); the cap allows "
        f"{64 * 1024 * 1024 // len(attack)} times that"
    )


# --------------------------------------------------------------------------- #
# The way the fix is done, and the controls
# --------------------------------------------------------------------------- #

#: What ``_get_folder`` holds besides its flood: Envelope, Header, RequestServerVersion, Body,
#: GetFolder, FolderShape, BaseShape, FolderIds and DistinguishedFolderId.
_FRAMING_ELEMENTS = 9


class _FeedSpy:
    """Every call into defusedxml's parser while it is installed: which parser, which thread, how
    many bytes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[int, int, int]] = []
        real_feed = DefusedXMLParser.feed

        def feed(parser: DefusedXMLParser, data: bytes) -> None:
            self.calls.append((id(parser), threading.get_ident(), len(data)))
            real_feed(parser, data)

        monkeypatch.setattr(DefusedXMLParser, "feed", feed)

    @property
    def parsers(self) -> set[int]:
        return {parser for parser, _thread, _size in self.calls}

    @property
    def threads(self) -> set[int]:
        return {thread for _parser, thread, _size in self.calls}

    @property
    def sizes(self) -> list[int]:
        return [size for _parser, _thread, size in self.calls]


def _node(root: Element, tag: str) -> Element:
    found = root.find(f".//{tag}")
    assert found is not None, f"missing {tag}"
    return found


def _client(ews: TestClient) -> EwsClient:
    return EwsClient(ews, username="mallory@example.com", password="pw")


async def test_dos1_the_body_is_parsed_once_and_not_on_the_loop_thread(
    ews: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One parse per request (it used to be two), in a worker thread (it used to start on the
    thread the loop runs on, which is this test's thread)."""
    spy = _FeedSpy(monkeypatch)

    response = await ews.post(EWS_PATH, data=_get_folder(0), headers=_auth())

    assert response.status == 200
    assert len(spy.parsers) == 1, f"the body was parsed {len(spy.parsers)} times"
    assert threading.get_ident() not in spy.threads, "the body was parsed on the event loop"


def test_dos1_a_big_body_reaches_the_xml_parser_in_pieces(monkeypatch: pytest.MonkeyPatch) -> None:
    """One call into expat keeps the GIL until it returns (a 64 MiB attachment is a fifth of a
    second of scanning, a stall for the loop whatever thread it runs in); between two calls of a
    few dozen KiB every other thread gets its turn."""
    spy = _FeedSpy(monkeypatch)
    content = base64.b64encode(os.urandom(3 * 1024 * 1024))
    body = _HEAD.encode() + b"<t:Content>" + content + b"</t:Content>" + _TAIL.encode()

    parse_envelope(body)

    assert len(spy.sizes) > 1, "the whole body went to the parser in one call"
    assert max(spy.sizes) <= 256 * 1024, f"a piece of {max(spy.sizes):,} bytes"
    assert sum(spy.sizes) == len(body)


async def test_dos1_a_request_past_the_element_bound_is_a_400_and_one_at_it_is_answered(
    ews: TestClient,
) -> None:
    """The bound is exact, and the request past it gets the 400 a malformed body gets."""
    at_bound = await ews.post(
        EWS_PATH, data=_get_folder(MAX_REQUEST_ELEMENTS - _FRAMING_ELEMENTS), headers=_auth()
    )
    assert at_bound.status == 200
    await at_bound.read()

    past = await ews.post(
        EWS_PATH, data=_get_folder(MAX_REQUEST_ELEMENTS - _FRAMING_ELEMENTS + 1), headers=_auth()
    )
    assert past.status == 400
    assert await past.text() == "too many elements"


async def test_dos1_the_largest_allowed_request_does_not_stall_the_event_loop(
    ews: TestClient, gc_quiet: None
) -> None:
    """A request of exactly the allowed element count is parsed whole (a tenth of a second of
    parsing and ten MiB of tree); the loop keeps ticking meanwhile."""
    warm = await ews.post(EWS_PATH, data=_get_folder(0), headers=_auth())
    await warm.read()

    request = _get_folder(MAX_REQUEST_ELEMENTS - _FRAMING_ELEMENTS)
    async with _Ticker() as ticker:
        response = await ews.post(EWS_PATH, data=request, headers=_auth())
        await response.read()

    assert response.status == 200
    assert ticker.max_gap < MAX_LOOP_GAP, f"the loop stalled for {ticker.max_gap:.2f} s"


async def test_dos1_one_start_tag_of_half_a_million_attributes_does_not_stall_the_event_loop(
    ews: TestClient, gc_quiet: None
) -> None:
    """The same stall without one element too many: a start tag is built whole, all its
    attributes at once (a million of them: 280 MB, seconds with the GIL held), so a tag that is
    still open past the markup bound is refused."""
    warm = await ews.post(EWS_PATH, data=_get_folder(0), headers=_auth())
    await warm.read()
    attributes = b"".join(b' a%d=""' % number for number in range(500_000))
    attack = _HEAD.encode() + b"<a" + attributes + b"/>" + _TAIL.encode()

    async with _Ticker() as ticker:
        response = await ews.post(EWS_PATH, data=attack, headers=_auth())
        await response.read()

    assert response.status == 400
    assert ticker.max_gap < MAX_LOOP_GAP, f"the loop stalled for {ticker.max_gap:.2f} s"


async def test_dos1_a_large_create_attachment_still_works(ews: TestClient) -> None:
    """Control: the Mac attaches a file as ONE t:Content text node of base64 -- no byte cap on the
    body, only on the elements and their nesting -- and reads the same bytes back."""
    client = _client(ews)
    (draft,) = await client.create_item(
        "SaveOnly", subject="a draft with a big file", body="see attached", saved_folder="drafts"
    )
    assert draft.get("ResponseClass") == "Success"
    item_id = _node(draft, f"{{{NS_T}}}ItemId").get("Id")
    assert item_id
    content = os.urandom(6 * 1024 * 1024)  # 8 MiB of base64 on the wire

    (created,) = await client.create_attachment(
        item_id, "big.bin", "application/octet-stream", content
    )

    assert created.get("ResponseClass") == "Success"
    attachment_id = _node(created, f"{{{NS_T}}}AttachmentId").get("Id")
    assert attachment_id
    (fetched,) = await client.get_attachment(attachment_id)
    assert fetched.get("ResponseClass") == "Success"
    assert base64.b64decode(_node(fetched, f"{{{NS_T}}}Content").text or "") == content


#: What GetFolder(inbox) answered on a fresh mailbox before this fix, byte for byte.
_GET_FOLDER_ANSWER = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"'
    ' xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages"'
    ' xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types">'
    '<soap:Header><t:ServerVersionInfo MajorVersion="15" MinorVersion="0"'
    ' MajorBuildNumber="1497" MinorBuildNumber="0" Version="Exchange2013_SP1"/></soap:Header>'
    "<soap:Body><m:GetFolderResponse><m:ResponseMessages>"
    '<m:GetFolderResponseMessage ResponseClass="Success"><m:ResponseCode>NoError</m:ResponseCode>'
    "<m:Folders><t:Folder>"
    '<t:FolderId Id="AAMkADUwNzk0NTc4LTRkNjItNzgyYS01YWE1LTNjYzM2OTk2MGZmMAAJAEYt0ku0cReO6g=="'
    ' ChangeKey="CK2"/>'
    '<t:ParentFolderId Id="AAMkADUwNzk0NTc4LTRkNjItNzgyYS01YWE1LTNjYzM2OTk2MGZm'
    'MAAJAEYt0ku0cReO6Q==" ChangeKey="CK1"/>'
    "<t:FolderClass>IPF.Note</t:FolderClass><t:DisplayName>Inbox</t:DisplayName>"
    "<t:TotalCount>0</t:TotalCount><t:ChildFolderCount>0</t:ChildFolderCount>"
    "<t:EffectiveRights><t:CreateAssociated>true</t:CreateAssociated>"
    "<t:CreateContents>true</t:CreateContents><t:CreateHierarchy>true</t:CreateHierarchy>"
    "<t:Delete>true</t:Delete><t:Modify>true</t:Modify><t:Read>true</t:Read>"
    "<t:ViewPrivateItems>true</t:ViewPrivateItems></t:EffectiveRights>"
    "<t:UnreadCount>0</t:UnreadCount></t:Folder></m:Folders>"
    "</m:GetFolderResponseMessage></m:ResponseMessages></m:GetFolderResponse>"
    "</soap:Body></soap:Envelope>"
)

#: The typed answer to an operation the server does not implement, byte for byte.
_UNSUPPORTED_ANSWER = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"'
    ' xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages"'
    ' xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types">'
    '<soap:Header><t:ServerVersionInfo MajorVersion="15" MinorVersion="0"'
    ' MajorBuildNumber="1497" MinorBuildNumber="0" Version="Exchange2013_SP1"/></soap:Header>'
    "<soap:Body><m:FrobnicateResponse><m:ResponseMessages>"
    '<m:FrobnicateResponseMessage ResponseClass="Error">'
    "<m:MessageText>Operation not supported: Frobnicate</m:MessageText>"
    "<m:ResponseCode>ErrorInvalidRequest</m:ResponseCode>"
    "<m:DescriptiveLinkKey>0</m:DescriptiveLinkKey>"
    "</m:FrobnicateResponseMessage></m:ResponseMessages></m:FrobnicateResponse>"
    "</soap:Body></soap:Envelope>"
)


async def test_dos1_an_ordinary_request_is_answered_byte_for_byte_as_before(
    ews: TestClient,
) -> None:
    """Control: status, content type and every byte of the answer to GetFolder(inbox), and to an
    operation the server does not implement, are what they were with the parse on the loop."""
    response = await ews.post(EWS_PATH, data=_get_folder(0), headers=_auth())
    assert response.status == 200
    assert response.headers["Content-Type"] == "text/xml; charset=utf-8"
    assert (await response.read()).decode("utf-8") == _GET_FOLDER_ANSWER

    unsupported = _get_folder(0).replace(b"<m:GetFolder>", b"<m:Frobnicate>")
    unsupported = unsupported.replace(b"</m:GetFolder>", b"</m:Frobnicate>")
    response = await ews.post(EWS_PATH, data=unsupported, headers=_auth())
    assert response.status == 200
    assert response.headers["Content-Type"] == "text/xml; charset=utf-8"
    assert (await response.read()).decode("utf-8") == _UNSUPPORTED_ANSWER


async def _stream_to_its_end(ews: TestClient, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Subscribe, open a GetStreamingEvents of one minute (patched to 0.1 s) and return the
    envelopes it sent, in order, once the server has closed it."""
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.1)
    subscribe = build_request_envelope(
        '<m:Subscribe><m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
        "<t:EventTypes><t:EventType>NewMailEvent</t:EventType></t:EventTypes>"
        "</m:StreamingSubscriptionRequest></m:Subscribe>"
    )
    subscribed = await ews.post(EWS_PATH, data=subscribe.encode(), headers=_auth())
    found = re.search(r"<m:SubscriptionId>([^<]+)</m:SubscriptionId>", await subscribed.text())
    assert found is not None, "no SubscriptionId in the answer to the Subscribe"
    subscription_id = found.group(1)
    request = build_request_envelope(
        "<m:GetStreamingEvents><m:SubscriptionIds>"
        f"<t:SubscriptionId>{subscription_id}</t:SubscriptionId></m:SubscriptionIds>"
        "<m:ConnectionTimeout>1</m:ConnectionTimeout></m:GetStreamingEvents>"
    )

    response = await ews.post(EWS_PATH, data=request.encode(), headers=_auth())

    assert response.status == 200
    assert response.headers.get("Transfer-Encoding") == "chunked"
    return (await response.read()).decode("utf-8").split('<?xml version="1.0"')[1:]


async def test_dos1_get_streaming_events_still_streams(
    ews: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: a GetStreamingEvents with a ConnectionTimeout still takes the long-poll branch --
    chunked, an ``OK`` envelope at once and a ``Closed`` one at the deadline."""
    envelopes = await _stream_to_its_end(ews, monkeypatch)

    assert len(envelopes) >= 2, "the stream sent no more than its closing envelope"
    assert "<m:ConnectionStatus>OK</m:ConnectionStatus>" in envelopes[0]
    assert "<m:ConnectionStatus>Closed</m:ConnectionStatus>" in envelopes[-1]


async def test_dos1_a_long_poll_request_is_parsed_once_and_not_on_the_loop_thread(
    ews: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one parse serves the streaming branch too (it used to be parsed twice, the first time
    on the loop, to learn the ConnectionTimeout)."""
    spy = _FeedSpy(monkeypatch)

    await _stream_to_its_end(ews, monkeypatch)  # two requests: the Subscribe and the stream

    assert len(spy.parsers) == 2, f"{len(spy.parsers)} parses for two requests"
    assert threading.get_ident() not in spy.threads, "a request was parsed on the event loop"


async def test_dos1_wrong_credentials_are_a_401_and_the_body_is_never_parsed(
    ews: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: authentication comes before the body is read, so a request that is refused costs
    the server no parse at all, whatever it carries."""
    spy = _FeedSpy(monkeypatch)
    token = base64.b64encode(b"mallory@example.com:not-the-password").decode("ascii")

    response = await ews.post(
        EWS_PATH,
        data=_get_folder(MAX_REQUEST_ELEMENTS),
        headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
    )

    assert response.status == 401
    assert response.headers["WWW-Authenticate"] == 'Basic realm="pyexchangeserver"'
    assert spy.calls == []


_BARE_ENVELOPE = b'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">%s</s:Envelope>'


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b"", "malformed XML"),
        (b"<soap:Envelope", "malformed XML"),
        (b"<a/>", "root element is not a SOAP Envelope"),
        (_BARE_ENVELOPE % b"", "SOAP envelope has no Body"),
        (_BARE_ENVELOPE % b"<s:Body/>", "SOAP Body is empty"),
    ],
)
async def test_dos1_a_body_that_is_no_envelope_is_still_a_400(
    ews: TestClient, body: bytes, reason: str
) -> None:
    """Control: the parse error reaches the client as it did when it was raised on the loop."""
    response = await ews.post(EWS_PATH, data=body, headers=_auth())

    assert response.status == 400
    assert await response.text() == reason


def _find_item_restricted_by(levels: int) -> bytes:
    """FindItem on the inbox, restricted by ``levels`` nested ``t:Not`` around one ``t:Exists``:
    the deepest element, the ``t:FieldURI``, is ``levels + 6`` deep."""
    return build_request_envelope(
        '<m:FindItem Traversal="Shallow"><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>'
        "</m:ItemShape><m:Restriction>"
        + "<t:Not>" * levels
        + '<t:Exists><t:FieldURI FieldURI="item:Subject"/></t:Exists>'
        + "</t:Not>" * levels
        + "</m:Restriction><m:ParentFolderIds>"
        '<t:DistinguishedFolderId Id="inbox"/></m:ParentFolderIds></m:FindItem>'
    ).encode()


@pytest.mark.parametrize(
    ("levels", "code"),
    [
        (10, "NoError"),
        (254, "NoError"),  # the longest restriction the server answers: 255 filters, 260 deep
        (255, "ErrorRestrictionTooLong"),  # the protocol's own limit still speaks for itself
        (MAX_REQUEST_DEPTH - 6, "ErrorRestrictionTooLong"),  # the deepest element allowed
    ],
)
async def test_dos1_a_restriction_nested_as_deep_as_the_server_answers_is_still_answered(
    ews: TestClient, levels: int, code: str
) -> None:
    """Control: the nesting bound sits above anything the handlers' own limits let through, so
    the typed answers of ``folder_restriction.MAX_FILTERS`` (255) are still the ones clients get."""
    response = await ews.post(EWS_PATH, data=_find_item_restricted_by(levels), headers=_auth())

    assert response.status == 200
    match = re.search(r"<m:ResponseCode>(\w+)</m:ResponseCode>", await response.text())
    assert match is not None and match.group(1) == code


async def test_dos1_one_level_past_the_nesting_bound_is_a_400(ews: TestClient) -> None:
    response = await ews.post(
        EWS_PATH, data=_find_item_restricted_by(MAX_REQUEST_DEPTH - 5), headers=_auth()
    )

    assert response.status == 400
    assert await response.text() == "elements nested too deeply"


async def test_dos1_the_access_line_still_names_the_operation_and_version(
    ews: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Control: the access record's ``op`` and ``ver`` come from the tree the thread parsed."""
    with caplog.at_level(logging.INFO, logger="pyexchangeserver.access"):
        response = await ews.post(EWS_PATH, data=_get_folder(0), headers=_auth())
        await response.read()

    (line,) = [r.getMessage() for r in caplog.records if r.name == "pyexchangeserver.access"]
    assert "op=GetFolder" in line
    assert "ver=Exchange2013_SP1" in line
