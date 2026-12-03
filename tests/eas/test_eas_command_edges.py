"""EAS commands: Search (Range 12), ItemOperations Range, Find Range, Sync on a vanished
collection.

* Mailbox Search used to accept ConversationId / GreaterThan / LessThan and ignore them (the
  query matched everything), and answered ``And > Or`` with Status 2 although [MS-ASCMD]
  2.2.3.126 makes ``Or`` a child of ``And``.
* An attachment Fetch refused ``Options > Range`` (command Status 2) and never honoured it.
* A Search ``Range`` asking for more than the store's 100 entries is cut to 100, not refused
  (b18: [MS-ASCMD] 2.2.3.143.3 "maximum number of matching entries"); Store Status 12 is a Range
  that starts past the last match (2.2.3.177.13). A Find answer carries its ``Range`` next to
  ``Total``.
* A Sync of a collection the server does not have answers 12 (FolderSync required).
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.email import _conversation_id_value
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    delete_folder,
    delete_item,
    init_schema,
    session_scope,
)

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


def _phone(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _child(element: Element | None, *tags: str) -> Element:
    assert element is not None
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    return node


def _text(element: Element | None, *tags: str) -> str:
    value = _child(element, *tags).text
    assert value is not None
    return value


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        fid = session.scalar(
            select(Folder.fid).where(Folder.special_role == SpecialFolder.INBOX.value)
        )
        assert fid is not None
        return str(fid)


def _mail(subject: str, *, body: str = "hello") -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob <bob@example.net>"
    msg["To"] = "alice@example.com"
    msg["Subject"] = subject
    msg.set_content(body)
    return msg.as_bytes()


def _file_mail() -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob <bob@example.net>"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "with a file"
    msg.set_content("see attached")
    msg.add_attachment(
        b"0123456789ABCDEFGHIJ", maintype="application", subtype="octet-stream", filename="d.bin"
    )
    return msg.as_bytes()


def _deliver(
    factory: sessionmaker[Session], subject: str, *, received: datetime | None = None
) -> tuple[int, str]:
    """File a message in the Inbox; return ``(mid, ConversationId hex)``."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, _mail(subject))
        if received is not None:
            item.date_received = received
        # The ConversationId the server SERVES for it (a message with no Message-ID has none
        # stored; the serializer derives a stable one, and so must the search).
        return item.mid, _conversation_id_value(item)


# --------------------------------------------------------------------------- #
# Search
# --------------------------------------------------------------------------- #


def _search(and_children: list[Element], *, options: list[Element] | None = None) -> Element:
    root = Element("Search", "Search")
    store = root.add(Element("Search", "Store"))
    store.add(Element("Search", "Name", text="Mailbox"))
    query = store.add(Element("Search", "Query"))
    and_el = query.add(Element("Search", "And"))
    for child in and_children:
        and_el.add(child)
    if options:
        opts = store.add(Element("Search", "Options"))
        for option in options:
            opts.add(option)
    return root


def _cid(fid: str) -> Element:
    return Element("AirSync", "CollectionId", text=fid)


def _greater(value: str) -> Element:
    node = Element("Search", "GreaterThan")
    node.add(Element("Email", "DateReceived"))
    node.add(Element("Search", "Value", text=value))
    return node


def _less(value: str) -> Element:
    node = Element("Search", "LessThan")
    node.add(Element("Email", "DateReceived"))
    node.add(Element("Search", "Value", text=value))
    return node


def _or(*children: Element) -> Element:
    node = Element("Search", "Or")
    for child in children:
        node.add(child)
    return node


def _free(text: str) -> Element:
    return Element("Search", "FreeText", text=text)


async def _subjects(client: TestClient, request: Element) -> list[str] | str:
    """The Subjects of a Search's results; or the Store status if it is not 1."""
    response = await _phone(client).send("Search", request)
    store_status = _text(response, "Response", "Store", "Status")
    if store_status != "1":
        return store_status
    store = _child(response, "Response", "Store")
    return [
        _text(result, "Properties", "Subject")
        for result in store.children
        if result.tag == "Result" and result.find("Properties") is not None
    ]


async def test_search_by_conversation_id_returns_only_that_conversation(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    _mid, conversation = _deliver(factory, "Project plan")
    _deliver(factory, "Lunch on Friday")

    for spelling in (conversation, conversation.lower(), conversation[:8] + "-" + conversation[8:]):
        subjects = await _subjects(
            client, _search([_cid(inbox), Element("Search", "ConversationId", text=spelling)])
        )
        assert subjects == ["Project plan"], spelling  # not the whole folder


async def test_search_by_conversation_id_sent_as_opaque_bytes(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    _mid, conversation = _deliver(factory, "Project plan")
    _deliver(factory, "Lunch on Friday")
    opaque = Element("Search", "ConversationId", data=bytes.fromhex(conversation))
    assert await _subjects(client, _search([_cid(inbox), opaque])) == ["Project plan"]


async def test_search_for_a_conversation_nobody_has_is_empty(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    _deliver(factory, "Project plan")
    nobody = Element("Search", "ConversationId", text="0" * 32)
    assert await _subjects(client, _search([_cid(inbox), nobody])) == []


async def test_search_received_since_filters_by_date(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    _deliver(factory, "old", received=datetime(2026, 1, 1, tzinfo=UTC))
    _deliver(factory, "middle", received=datetime(2026, 3, 1, tzinfo=UTC))
    _deliver(factory, "new", received=datetime(2026, 5, 1, tzinfo=UTC))

    after = await _subjects(client, _search([_cid(inbox), _greater("2026-02-01T00:00:00.000Z")]))
    assert sorted(after) == ["middle", "new"]
    before = await _subjects(client, _search([_cid(inbox), _less("2026-02-01T00:00:00.000Z")]))
    assert before == ["old"]
    window = await _subjects(
        client,
        _search([_cid(inbox), _greater("2026-02-01T00:00:00Z"), _less("2026-04-01T00:00:00Z")]),
    )
    assert window == ["middle"]


async def test_search_and_combines_text_and_date(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    _deliver(factory, "report old", received=datetime(2026, 1, 1, tzinfo=UTC))
    _deliver(factory, "report new", received=datetime(2026, 5, 1, tzinfo=UTC))
    _deliver(factory, "other new", received=datetime(2026, 5, 2, tzinfo=UTC))
    subjects = await _subjects(
        client, _search([_cid(inbox), _free("report"), _greater("2026-02-01T00:00:00.000Z")])
    )
    assert subjects == ["report new"]


async def test_search_or_inside_and_is_accepted_and_matches_any_term(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    _deliver(factory, "alpha", received=datetime(2026, 1, 1, tzinfo=UTC))
    _deliver(factory, "beta", received=datetime(2026, 3, 1, tzinfo=UTC))
    _deliver(factory, "gamma", received=datetime(2026, 5, 1, tzinfo=UTC))

    # (FreeText "alpha") OR (received after 2026-04-01): alpha and gamma, not beta.
    either = await _subjects(
        client,
        _search([_cid(inbox), _or(_free("alpha"), _greater("2026-04-01T00:00:00.000Z"))]),
    )
    assert sorted(either) == ["alpha", "gamma"]
    # The Or is one part of the And: every other part still has to hold.
    narrowed = await _subjects(
        client,
        _search(
            [
                _cid(inbox),
                _free("a"),  # alpha, beta, gamma all contain an a ...
                _or(_free("alpha"), _greater("2026-04-01T00:00:00.000Z")),
            ]
        ),
    )
    assert sorted(narrowed) == ["alpha", "gamma"]


async def test_search_or_in_and_is_not_status_2_any_more(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    _deliver(factory, "alpha")
    result = await _subjects(client, _search([_cid(inbox), _or(_free("alpha"))]))
    assert result == ["alpha"]


async def test_search_or_still_too_complex_at_the_top_and_when_repeated(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    top = Element("Search", "Search")
    store = top.add(Element("Search", "Store"))
    store.add(Element("Search", "Name", text="Mailbox"))
    store.add(Element("Search", "Query")).add(_or(_free("x")))
    assert await _subjects(client, top) == "8"  # S14_TC30
    twice = _search([_cid(inbox), _or(_free("x")), _or(_free("y"))])
    assert await _subjects(client, twice) == "8"


async def test_search_or_with_a_misplaced_or_foreign_term(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    nested = _or(Element("AirSync", "CollectionId", text=inbox))
    assert await _subjects(client, _search([_cid(inbox), nested])) == "8"
    foreign = _or(Element("Email", "To", text="x"))
    assert await _subjects(client, _search([_cid(inbox), foreign])) == "2"


@pytest.mark.parametrize(
    "bad",
    [
        Element("Search", "GreaterThan"),  # nothing in it
        Element("Search", "ConversationId"),  # no value
    ],
)
async def test_search_malformed_terms_are_invalid(eas: Fixture, bad: Element) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    assert await _subjects(client, _search([_cid(inbox), bad])) == "2"


async def test_search_date_term_with_an_unreadable_value_is_invalid(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    assert await _subjects(client, _search([_cid(inbox), _greater("last tuesday")])) == "2"


# --------------------------------------------------------------------------- #
# Search / Find Range
# --------------------------------------------------------------------------- #


async def test_search_range_over_the_store_maximum_is_cut_not_refused(eas: Fixture) -> None:
    """b18: was ``..._is_status_12`` -- 0-100 (an iPhone's Range) drew Status 12 and no rows. The
    Range is the most the client wants ([MS-ASCMD] 2.2.3.143.3); Status 12 (2.2.3.177.13) is for a
    range that starts past the end of the results."""
    factory, client = eas
    inbox = _inbox_fid(factory)
    _deliver(factory, "alpha")
    too_big = [Element("Search", "Range", text="0-100")]  # 101 entries
    assert await _subjects(client, _search([_cid(inbox)], options=too_big)) == ["alpha"]
    exactly = [Element("Search", "Range", text="0-99")]  # the default window, 100 entries
    assert await _subjects(client, _search([_cid(inbox)], options=exactly)) == ["alpha"]
    paging = [Element("Search", "Range", text="100-199")]  # starts past the one match
    assert await _subjects(client, _search([_cid(inbox)], options=paging)) == "12"


async def test_status_12_still_carries_the_global_status(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    # b18: was Range 0-500 (too wide); Status 12 is now a Range that starts past the matches.
    response = await _phone(client).send(
        "Search", _search([_cid(inbox)], options=[Element("Search", "Range", text="100-500")])
    )
    assert _text(response, "Status") == "1"  # processed correctly; the Store says "range"
    assert _text(response, "Response", "Store", "Status") == "12"


async def test_gal_search_range_over_the_maximum_is_cut_not_refused(eas: Fixture) -> None:
    """b18: was ``..._is_status_12``; the GAL answers a Range wider than 100 with its entries."""
    _factory, client = eas

    def gal(range_: str) -> Element:
        root = Element("Search", "Search")
        store = root.add(Element("Search", "Store"))
        store.add(Element("Search", "Name", text="GAL"))
        store.add(Element("Search", "Query", text="alice"))
        store.add(Element("Search", "Options")).add(Element("Search", "Range", text=range_))
        return root

    response = await _phone(client).send("Search", gal("0-150"))
    assert _text(response, "Response", "Store", "Status") == "1"
    assert _text(response, "Response", "Store", "Total") == "1"
    # ... and a Range that starts past the matches is the Status 12 warning.
    response = await _phone(client).send("Search", gal("5-150"))
    assert _text(response, "Response", "Store", "Status") == "12"


def _find(range_: str | None = None, *, gal: bool = False) -> Element:
    root = Element("Find", "Find")
    root.add(Element("Find", "SearchId", text="s1"))
    execute = root.add(Element("Find", "ExecuteSearch"))
    crit = execute.add(Element("Find", "GalSearchCriterion" if gal else "MailBoxSearchCriterion"))
    crit.add(Element("Find", "Query")).add(Element("Find", "FreeText", text="a"))
    if range_ is not None:
        crit.add(Element("Find", "Options")).add(Element("Find", "Range", text=range_))
    return root


async def test_find_answers_range_next_to_total(eas: Fixture) -> None:
    factory, client = eas
    for subject in ("alpha", "beta", "gamma"):
        _deliver(factory, subject)
    response = await _phone(client).send("Find", _find("0-1"))
    resp = _child(response, "Response")
    tags = [child.tag for child in resp.children]
    assert tags.count("Result") == 2
    assert _text(resp, "Range") == "0-1"
    assert _text(resp, "Total") == "3"
    assert tags.index("Range") < tags.index("Total")  # the FindResponse.xsd sequence


async def test_find_default_window_names_its_range_too(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, "alpha")
    response = await _phone(client).send("Find", _find())
    assert _text(response, "Response", "Range") == "0-0"


async def test_find_without_matches_has_neither_result_nor_range(eas: Fixture) -> None:
    _factory, client = eas
    response = await _phone(client).send("Find", _find("0-9"))
    resp = _child(response, "Response")
    assert resp.find("Result") is None and resp.find("Range") is None
    assert _text(resp, "Total") == "0"


@pytest.mark.parametrize("bad", ["5-2", "0-1000", "abc", "-3", "0-"])
async def test_find_range_outside_0_to_999_is_invalid(eas: Fixture, bad: str) -> None:
    _factory, client = eas
    response = await _phone(client).send("Find", _find(bad))
    assert _text(response, "Status") == "1"
    assert _text(response, "Response", "Status") == "2"


async def test_find_range_not_starting_at_zero_is_still_status_4(eas: Fixture) -> None:
    _factory, client = eas
    response = await _phone(client).send("Find", _find("3-9"))
    assert _text(response, "Response", "Status") == "4"


# --------------------------------------------------------------------------- #
# ItemOperations Range on an attachment
# --------------------------------------------------------------------------- #


async def _attachment_reference(factory: sessionmaker[Session], client: TestClient) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _file_mail())
    fid = _inbox_fid(factory)
    phone = _phone(client)
    key = _text(await phone.sync(fid, "0"), "SyncKey")
    added = await phone.sync(fid, key, body_type=1)
    attachment = _child(added, "Commands", "Add", "ApplicationData", "Attachments", "Attachment")
    return _text(attachment, "FileReference")


def _fetch_attachment(reference: str, range_: str | None) -> Element:
    request = Element("ItemOperations", "ItemOperations")
    fetch = request.add(Element("ItemOperations", "Fetch"))
    fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
    fetch.add(Element("AirSyncBase", "FileReference", text=reference))
    if range_ is not None:
        fetch.add(Element("ItemOperations", "Options")).add(
            Element("ItemOperations", "Range", text=range_)
        )
    return request


async def _ranged(client: TestClient, reference: str, range_: str | None) -> Element:
    response = await _phone(client).send("ItemOperations", _fetch_attachment(reference, range_))
    assert response is not None
    assert _text(response, "Status") == "1"  # the command itself is fine
    return _child(response, "Response", "Fetch")


async def test_attachment_fetch_honours_a_range(eas: Fixture) -> None:
    factory, client = eas
    reference = await _attachment_reference(factory, client)

    fetch = await _ranged(client, reference, "5-9")

    assert _text(fetch, "Status") == "1"
    properties = _child(fetch, "Properties")
    assert _text(properties, "Range") == "5-9"
    assert _text(properties, "Total") == "20"
    assert base64.b64decode(_text(properties, "Data")) == b"56789"
    order = [child.tag for child in properties.children]
    assert order.index("Range") < order.index("Total") < order.index("Data")


async def test_attachment_range_past_the_end_is_cut_to_the_file(eas: Fixture) -> None:
    factory, client = eas
    reference = await _attachment_reference(factory, client)
    fetch = await _ranged(client, reference, "15-999")
    properties = _child(fetch, "Properties")
    assert _text(properties, "Range") == "15-19"  # the server's range is the authoritative one
    assert base64.b64decode(_text(properties, "Data")) == b"FGHIJ"
    assert _text(properties, "Total") == "20"


async def test_attachment_range_from_the_start_and_the_whole_file(eas: Fixture) -> None:
    factory, client = eas
    reference = await _attachment_reference(factory, client)
    head = await _ranged(client, reference, "0-0")
    assert base64.b64decode(_text(head, "Properties", "Data")) == b"0"
    whole = await _ranged(client, reference, "0-19")
    assert base64.b64decode(_text(whole, "Properties", "Data")) == b"0123456789ABCDEFGHIJ"


@pytest.mark.parametrize("bad", ["20-25", "30-40", "9-2", "abc", "", "5-", "-5"])
async def test_attachment_range_that_cannot_be_served_is_status_8(eas: Fixture, bad: str) -> None:
    factory, client = eas
    reference = await _attachment_reference(factory, client)
    fetch = await _ranged(client, reference, bad)
    assert _text(fetch, "Status") == "8"  # "the byte-range is invalid or too large"
    assert fetch.find("Properties") is None


async def test_attachment_fetch_without_a_range_is_unchanged(eas: Fixture) -> None:
    factory, client = eas
    reference = await _attachment_reference(factory, client)
    fetch = await _ranged(client, reference, None)
    properties = _child(fetch, "Properties")
    assert base64.b64decode(_text(properties, "Data")) == b"0123456789ABCDEFGHIJ"
    assert properties.find("Range") is None and properties.find("Total") is None


async def test_one_bad_range_does_not_spoil_the_other_fetches(eas: Fixture) -> None:
    factory, client = eas
    reference = await _attachment_reference(factory, client)
    request = Element("ItemOperations", "ItemOperations")
    for range_ in ("50-60", "0-3"):
        fetch = request.add(Element("ItemOperations", "Fetch"))
        fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
        fetch.add(Element("AirSyncBase", "FileReference", text=reference))
        fetch.add(Element("ItemOperations", "Options")).add(
            Element("ItemOperations", "Range", text=range_)
        )
    response = await _phone(client).send("ItemOperations", request)
    fetches = _child(response, "Response").children
    assert [_text(f, "Status") for f in fetches] == ["8", "1"]


async def test_range_on_an_item_fetch_is_still_a_command_error(eas: Fixture) -> None:
    """S08_TC02: Range does not apply to a Mailbox item Fetch -- unchanged."""
    factory, client = eas
    mid, _conversation = _deliver(factory, "plain mail")
    request = Element("ItemOperations", "ItemOperations")
    fetch = request.add(Element("ItemOperations", "Fetch"))
    fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
    fetch.add(Element("AirSync", "CollectionId", text=_inbox_fid(factory)))
    fetch.add(Element("AirSync", "ServerId", text=str(mid)))
    fetch.add(Element("ItemOperations", "Options")).add(Element("ItemOperations", "Range"))
    response = await _phone(client).send("ItemOperations", request)
    assert _text(response, "Status") == "2"


# --------------------------------------------------------------------------- #
# Sync on a vanished collection
# --------------------------------------------------------------------------- #


async def test_sync_of_a_collection_that_is_gone_answers_status_12(eas: Fixture) -> None:
    _factory, client = eas
    phone = _phone(client)
    await phone.folder_sync("0")
    for collection_id in ("987654", "not-a-number"):
        result = await phone.sync(collection_id, "0")
        assert _text(result, "Status") == "12", collection_id
        assert _text(result, "CollectionId") == collection_id


async def test_sync_of_a_folder_the_mac_deleted_asks_for_a_folder_sync(eas: Fixture) -> None:
    factory, client = eas
    phone = _phone(client)
    first = await phone.folder_sync("0")
    key = _text(first, "SyncKey")
    created = await phone.folder_create(key, "Short lived")
    folder_id = _text(created, "ServerId")
    sync_key = _text(await phone.sync(folder_id, "0"), "SyncKey")
    await phone.sync_poll(folder_id, sync_key, body_type=1)

    with session_scope(factory) as session:
        folder = session.scalar(select(Folder).where(Folder.fid == int(folder_id)))
        assert folder is not None
        delete_folder(session, folder)

    result = await phone.sync_poll(folder_id, sync_key, body_type=1)
    assert result is not None and _text(result, "Status") == "12"


async def test_item_scope_status_8_is_unchanged_for_a_fetch_of_a_deleted_item(
    eas: Fixture,
) -> None:
    """MSASCMD_S19_TC52: the ServerId of a Fetch is gone -> item Status 8 (not 12)."""
    factory, client = eas
    mid, _conversation = _deliver(factory, "will vanish")
    fid = _inbox_fid(factory)
    phone = _phone(client)
    key = _text(await phone.sync(fid, "0"), "SyncKey")
    synced = await phone.sync(fid, key, body_type=1)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        delete_item(session, item)
    commands = Element("AirSync", "Commands")
    commands.add(Element("AirSync", "Fetch")).add(Element("AirSync", "ServerId", text=str(mid)))
    result = await phone.sync(fid, _text(synced, "SyncKey"), commands=commands, body_type=1)
    responses = _child(result, "Responses")
    assert _text(responses, "Fetch", "Status") == "8"
