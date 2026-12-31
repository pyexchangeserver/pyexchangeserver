"""EAS Search ([MS-ASCMD] 2.2.1.16) and Find (2.2.1.2) — mailbox + GAL facets.

Linux mirrors of the MS-ASCMD S14_Search / S23_Find asserts at the 16.1 profile:
the mailbox result shape (Class/LongId/CollectionId/Properties + Range/Total),
free-text subject matching, DeepTraversal, Range paging, and the query
well-formedness Status codes (8 SearchTooComplex, 2 invalid, Find 2/3/4).
The GAL facet (Search Store=GAL / Find GalSearchCriterion) serves
gal:DisplayName + gal:EmailAddress per active user over the shared
store.search.gal_hits; the S14/S23 GAL-attribute cases stay disabled (no GAL
attribute columns).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_folder,
    create_session_factory,
    create_user,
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


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _child(element: Element | None, *tags: str) -> Element:
    assert element is not None
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    return node


def _text(element: Element | None, tag: str) -> str:
    value = _child(element, tag).text
    assert value is not None, f"<{tag}> has no text"
    return value


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        fid = session.scalar(
            select(Folder.fid).where(Folder.special_role == SpecialFolder.INBOX.value)
        )
        assert fid is not None
        return str(fid)


def _mail(subject: str, *, to: str = "alice@example.com", index: int = 0) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob <bob@example.net>"
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = datetime(2026, 1, 1, 12, index, tzinfo=UTC).strftime(
        "%a, %d %b %Y %H:%M:%S +0000"
    )
    msg.set_content(f"body {index}")
    return msg.as_bytes()


def _deliver(factory: sessionmaker[Session], *subjects: str, folder_fid: int | None = None) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = None
        if folder_fid is not None:
            folder = session.scalar(
                select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.fid == folder_fid)
            )
        for i, subject in enumerate(subjects):
            if folder is not None:
                deliver(session, mailbox, _mail(subject, index=i), folder=folder)
            else:
                deliver(session, mailbox, _mail(subject, index=i))


def _add_user(
    factory: sessionmaker[Session], address: str, display_name: str, *, active: bool = True
) -> None:
    with session_scope(factory) as session:
        user = create_user(session, address, "pw", display_name=display_name)
        user.is_active = active


# --------------------------------------------------------------------------- #
# Request builders
# --------------------------------------------------------------------------- #


def _store(name: str = "Mailbox") -> tuple[Element, Element]:
    root = Element("Search", "Search")
    store = root.add(Element("Search", "Store"))
    store.add(Element("Search", "Name", text=name))
    return root, store


def _mailbox_search(
    *,
    collection_id: str | None = None,
    classes: tuple[str, ...] = (),
    free_text: str | None = None,
    deep: bool = False,
    range_: str | None = None,
) -> Element:
    root, store = _store()
    query = store.add(Element("Search", "Query"))
    and_el = query.add(Element("Search", "And"))
    for name in classes:
        and_el.add(Element("AirSync", "Class", text=name))
    if collection_id is not None:
        and_el.add(Element("AirSync", "CollectionId", text=collection_id))
    if free_text is not None:
        and_el.add(Element("Search", "FreeText", text=free_text))
    options = store.add(Element("Search", "Options"))
    if range_ is not None:
        options.add(Element("Search", "Range", text=range_))
    if deep:
        options.add(Element("Search", "DeepTraversal"))
    return root


def _gal_search(*, query: str | None = None, range_: str | None = None) -> Element:
    root, store = _store("GAL")
    if query is not None:
        store.add(Element("Search", "Query", text=query))
    if range_ is not None:
        store.add(Element("Search", "Options")).add(Element("Search", "Range", text=range_))
    return root


def _store_status(response: Element | None) -> str | None:
    resp = _child(response, "Response") if response is not None else None
    store = resp.find("Store") if resp is not None else None
    status = store.find("Status") if store is not None else None
    return status.text if status is not None else None


def _results(response: Element | None) -> list[Element]:
    store = _child(response, "Response", "Store")
    return [c for c in store.children if c.tag == "Result"]


# --------------------------------------------------------------------------- #
# Search — success shape
# --------------------------------------------------------------------------- #


async def test_search_matches_subject(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, "zebra alpha", "zebra beta", "unrelated")
    inbox = _inbox_fid(factory)

    response = await _client(client).send(
        "Search", _mailbox_search(collection_id=inbox, classes=("Email",), free_text="zebra")
    )
    assert _text(response, "Status") == "1"  # global success status
    assert _store_status(response) == "1"
    results = _results(response)
    assert len(results) == 2
    for result in results:
        assert _text(result, "Class") == "Email"
        assert _text(result, "CollectionId") == inbox
        assert result.find("LongId") is not None
        props = _child(result, "Properties")
        assert props.children  # non-empty property bag
        assert props.find("Subject") is not None
    assert _text(_child(response, "Response", "Store"), "Total") == "2"


async def test_search_result_children_follow_xsd_order(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, "ordered subject")
    inbox = _inbox_fid(factory)
    response = await _client(client).send(
        "Search", _mailbox_search(collection_id=inbox, free_text="ordered")
    )
    result = _results(response)[0]
    order = ["Class", "LongId", "CollectionId", "Properties"]
    tags = [c.tag for c in result.children]
    positions = [order.index(t) for t in tags if t in order]
    assert positions == sorted(positions), f"Result children out of XSD order: {tags}"
    assert tags == order


async def test_search_hit_on_meeting_request_leaves_out_meeting_message_type(
    eas: Fixture,
) -> None:
    """email2:MeetingMessageType is not a SearchProperties member (SearchResponse.xsd), so a hit
    on a meeting request carries the MeetingRequest block but not that item-level sibling
    (the conftest schema hook fails the test if the response is not schema-valid)."""
    factory, client = eas
    organizer = Party(email="carol@remote.example", name="Carol")
    alice = Party(email="alice@example.com", name="Alice")
    vcalendar = build_vcalendar(
        uid="search-leak-1",
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary="Quarterly planning",
        organizer=organizer,
        attendees=[alice],
        method="REQUEST",
    )
    mime = build_meeting_email(
        organizer=organizer,
        attendees=[alice],
        subject="Quarterly planning",
        vcalendar=vcalendar,
        method="REQUEST",
    )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, mime)
    inbox = _inbox_fid(factory)

    response = await _client(client).send(
        "Search", _mailbox_search(collection_id=inbox, classes=("Email",), free_text="planning")
    )
    results = _results(response)
    assert len(results) == 1
    props = _child(results[0], "Properties")
    assert props.find("MeetingRequest") is not None
    assert props.find("MeetingMessageType") is None


async def test_search_no_match_returns_single_empty_result(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, "hello world")
    inbox = _inbox_fid(factory)
    response = await _client(client).send(
        "Search", _mailbox_search(collection_id=inbox, classes=("Email",), free_text="xyzzy")
    )
    assert _store_status(response) == "1"
    results = _results(response)
    assert len(results) == 1  # exactly one empty Result ([MS-ASCMD] R3847)
    assert results[0].children == []


async def test_search_range_paging(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, "paged one", "paged two")
    inbox = _inbox_fid(factory)
    response = await _client(client).send(
        "Search", _mailbox_search(collection_id=inbox, free_text="paged", range_="0-0")
    )
    assert _store_status(response) == "1"
    assert len(_results(response)) == 1  # Range 0-0 -> one item ([MS-ASCMD] R3729)
    store = _child(response, "Response", "Store")
    assert _text(store, "Total") == "2"  # total exceeds the returned page
    assert _text(store, "Range") == "0-0"


async def test_search_is_case_insensitive(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, "MixedCaseKEYWORD tail")
    inbox = _inbox_fid(factory)
    response = await _client(client).send(
        "Search", _mailbox_search(collection_id=inbox, free_text="mixedcasekeyword")
    )
    assert len(_results(response)) == 1


async def test_search_deep_traversal_includes_subfolder(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        sub = create_folder(
            session, mailbox_id=mailbox.id, parent_fid=int(inbox), display_name="Sub"
        )
        sub_fid = sub.fid
    _deliver(factory, "alpha in inbox")
    _deliver(factory, "alpha in sub", folder_fid=sub_fid)

    deep = await _client(client).send(
        "Search", _mailbox_search(collection_id=inbox, free_text="alpha", deep=True)
    )
    assert len(_results(deep)) == 2

    shallow = await _client(client).send(
        "Search", _mailbox_search(collection_id=inbox, free_text="alpha", deep=False)
    )
    assert len(_results(shallow)) == 1  # subfolder excluded without DeepTraversal


# --------------------------------------------------------------------------- #
# Search — query well-formedness (Status 8 / 2)
# --------------------------------------------------------------------------- #


async def test_search_multiple_and_is_too_complex(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    root, store = _store()
    query = store.add(Element("Search", "Query"))
    query.add(Element("Search", "And")).add(Element("AirSync", "CollectionId", text=inbox))
    query.add(Element("Search", "And"))  # a second And -> too complex
    response = await _client(client).send("Search", root)
    assert _store_status(response) == "8"
    assert _text(response, "Status") == "1"  # global status required even on error


@pytest.mark.parametrize(
    "tag_ns,tag",
    [
        ("AirSync", "Class"),
        ("AirSync", "CollectionId"),
        ("Search", "FreeText"),
        ("Search", "GreaterThan"),
        ("Search", "LessThan"),
    ],
)
async def test_search_element_outside_and_is_too_complex(
    eas: Fixture, tag_ns: str, tag: str
) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    root, store = _store()
    query = store.add(Element("Search", "Query"))
    query.add(Element(tag_ns, tag, text="Email"))  # placed OUTSIDE the And -> Status 8
    and_el = query.add(Element("Search", "And"))
    and_el.add(Element("AirSync", "CollectionId", text=inbox))
    and_el.add(Element("Search", "FreeText", text="x"))
    response = await _client(client).send("Search", root)
    assert _store_status(response) == "8"
    assert _text(response, "Status") == "1"  # global status required even on error


async def test_search_or_is_too_complex(eas: Fixture) -> None:
    """S14_TC30: an <Or> query is too complex (store Status 8). The global
    Search/Status MUST still be present (=1) — its absence deserializes to null
    on the typed client and NREs, which is what TC30 exercises (the sibling
    too-complex cases send raw WBXML and read only the store status)."""
    factory, client = eas
    root, store = _store()
    query = store.add(Element("Search", "Query"))
    or_el = query.add(Element("Search", "Or"))
    or_el.add(Element("AirSync", "Class", text="Email"))
    or_el.add(Element("Search", "FreeText", text="k"))
    response = await _client(client).send("Search", root)
    assert _store_status(response) == "8"
    assert _text(response, "Status") == "1"  # the element TC30 NRE'd on when absent


async def test_search_foreign_element_in_and_is_invalid(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    root, store = _store()
    query = store.add(Element("Search", "Query"))
    and_el = query.add(Element("Search", "And"))
    and_el.add(Element("AirSync", "Class", text="Email"))
    and_el.add(Element("AirSync", "CollectionId", text=inbox))
    and_el.add(Element("Search", "FreeText", text="k"))
    and_el.add(Element("Email", "To", text="alice@example.com"))  # not a search parameter
    response = await _client(client).send("Search", root)
    assert _store_status(response) == "2"


# --------------------------------------------------------------------------- #
# Find
# --------------------------------------------------------------------------- #


def _find(
    *,
    search_id: str | None = "s1",
    collection_id: str | None = None,
    free_text: str | None = None,
    range_: str | None = None,
    gal: bool = False,
) -> Element:
    root = Element("Find", "Find")
    if search_id is not None:
        root.add(Element("Find", "SearchId", text=search_id))
    execute = root.add(Element("Find", "ExecuteSearch"))
    if gal:
        crit = execute.add(Element("Find", "GalSearchCriterion"))
        crit.add(Element("Find", "Query", text=free_text or ""))
        if range_ is not None:
            crit.add(Element("Find", "Options")).add(Element("Find", "Range", text=range_))
        return root
    crit = execute.add(Element("Find", "MailBoxSearchCriterion"))
    query = crit.add(Element("Find", "Query"))
    query.add(Element("AirSync", "Class", text="Email"))
    if collection_id is not None:
        query.add(Element("AirSync", "CollectionId", text=collection_id))
    if free_text is not None:
        query.add(Element("Find", "FreeText", text=free_text))
    options = crit.add(Element("Find", "Options"))
    if range_ is not None:
        options.add(Element("Find", "Range", text=range_))
    return root


def _find_response_status(response: Element | None) -> str | None:
    resp = response.find("Response") if response is not None else None
    status = resp.find("Status") if resp is not None else None
    return status.text if status is not None else None


def _find_results(response: Element | None) -> list[Element]:
    resp = _child(response, "Response")
    return [c for c in resp.children if c.tag == "Result"]


async def test_find_mailbox_success(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, "wombat sighting")
    inbox = _inbox_fid(factory)
    response = await _client(client).send("Find", _find(collection_id=inbox, free_text="wombat"))
    assert _text(response, "Status") == "1"  # global
    assert _find_response_status(response) == "1"
    results = _find_results(response)
    assert len(results) == 1
    result = results[0]
    assert [c.tag for c in result.children] == ["Class", "ServerId", "CollectionId", "Properties"]
    assert _text(result, "CollectionId") == inbox
    assert _child(result, "Properties", "Subject") is not None


async def test_find_empty_search_id_is_invalid(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    response = await _client(client).send(
        "Find", _find(search_id="", collection_id=inbox, free_text="x")
    )
    assert _text(response, "Status") == "2"
    assert _find_response_status(response) == "2"


async def test_find_bad_collection_requires_folder_sync(eas: Fixture) -> None:
    factory, client = eas
    response = await _client(client).send("Find", _find(collection_id="-1", free_text="x"))
    assert _text(response, "Status") == "3"  # FolderSync required


async def test_find_no_match_omits_result(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, "present subject")
    inbox = _inbox_fid(factory)
    response = await _client(client).send(
        "Find", _find(collection_id=inbox, free_text="absent-keyword")
    )
    assert _find_response_status(response) == "1"
    assert _find_results(response) == []  # no Result element at all


async def test_find_range_not_starting_zero_status_4(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, "ranged subject")
    inbox = _inbox_fid(factory)
    response = await _client(client).send(
        "Find", _find(collection_id=inbox, free_text="ranged", range_="2-5")
    )
    assert _find_response_status(response) == "4"


async def test_find_matched_items_pages(eas: Fixture) -> None:
    factory, client = eas
    _deliver(factory, "kiwi one", "kiwi two")
    inbox = _inbox_fid(factory)
    response = await _client(client).send(
        "Find", _find(collection_id=inbox, free_text="kiwi", range_="0-5")
    )
    assert _find_response_status(response) == "1"
    assert len(_find_results(response)) == 2


# --------------------------------------------------------------------------- #
# GAL facet (Search Store=GAL / Find GalSearchCriterion)
# --------------------------------------------------------------------------- #


async def test_search_gal_matches_name_fragment_and_address(eas: Fixture) -> None:
    factory, client = eas
    _add_user(factory, "bob@example.net", "Bob Builder")

    by_name = await _client(client).send("Search", _gal_search(query="builder"))
    assert _text(by_name, "Status") == "1"
    assert _store_status(by_name) == "1"
    results = _results(by_name)
    assert len(results) == 1
    props = _child(results[0], "Properties")
    assert [c.tag for c in props.children] == ["DisplayName", "EmailAddress"]
    assert _text(props, "DisplayName") == "Bob Builder"
    assert _text(props, "EmailAddress") == "bob@example.net"
    store = _child(by_name, "Response", "Store")
    assert _text(store, "Range") == "0-0"
    assert _text(store, "Total") == "1"

    by_address = await _client(client).send("Search", _gal_search(query="bob@example"))
    results = _results(by_address)
    assert len(results) == 1
    assert _text(_child(results[0], "Properties"), "EmailAddress") == "bob@example.net"


async def test_search_gal_excludes_inactive_user(eas: Fixture) -> None:
    factory, client = eas
    _add_user(factory, "bob@example.net", "Gal Match One")
    _add_user(factory, "carol@example.net", "Gal Match Two", active=False)
    response = await _client(client).send("Search", _gal_search(query="gal match"))
    results = _results(response)
    assert len(results) == 1
    assert _text(_child(results[0], "Properties"), "EmailAddress") == "bob@example.net"


async def test_search_gal_range_paging(eas: Fixture) -> None:
    factory, client = eas
    _add_user(factory, "u1@example.net", "Paged Gal One")
    _add_user(factory, "u2@example.net", "Paged Gal Two")
    _add_user(factory, "u3@example.net", "Paged Gal Three")
    response = await _client(client).send("Search", _gal_search(query="paged gal", range_="0-1"))
    assert _store_status(response) == "1"
    results = _results(response)
    assert len(results) == 2
    emails = [_text(_child(r, "Properties"), "EmailAddress") for r in results]
    assert emails == ["u1@example.net", "u2@example.net"]  # id order
    store = _child(response, "Response", "Store")
    assert _text(store, "Range") == "0-1"
    assert _text(store, "Total") == "3"


async def test_search_gal_no_match_returns_single_empty_result(eas: Fixture) -> None:
    factory, client = eas
    response = await _client(client).send("Search", _gal_search(query="zzz-no-such-user"))
    assert _text(response, "Status") == "1"
    assert _store_status(response) == "1"
    results = _results(response)
    assert len(results) == 1  # the pre-facet single-empty-Result shape, preserved
    assert results[0].children == []
    store = _child(response, "Response", "Store")
    assert store.find("Range") is None and store.find("Total") is None


async def test_search_document_library_still_empty_success(eas: Fixture) -> None:
    """A non-Mailbox, non-GAL store keeps the pre-facet empty-success shape."""
    factory, client = eas
    root, store = _store("DocumentLibrary")
    store.add(Element("Search", "Query", text="anything"))
    response = await _client(client).send("Search", root)
    assert _text(response, "Status") == "1"
    assert _store_status(response) == "1"
    results = _results(response)
    assert len(results) == 1
    assert results[0].children == []
    store_el = _child(response, "Response", "Store")
    assert [c.tag for c in store_el.children] == ["Status", "Result"]


async def test_find_gal_matches_user(eas: Fixture) -> None:
    factory, client = eas
    _add_user(factory, "bob@example.net", "Bob Builder")
    response = await _client(client).send("Find", _find(gal=True, free_text="builder"))
    assert _text(response, "Status") == "1"
    assert _find_response_status(response) == "1"
    results = _find_results(response)
    assert len(results) == 1
    props = _child(results[0], "Properties")
    assert [c.tag for c in props.children] == ["DisplayName", "EmailAddress"]
    assert _text(props, "DisplayName") == "Bob Builder"
    assert _text(props, "EmailAddress") == "bob@example.net"
    assert _text(_child(response, "Response"), "Total") == "1"


async def test_find_gal_range_respected(eas: Fixture) -> None:
    factory, client = eas
    _add_user(factory, "u1@example.net", "Ranged Gal One")
    _add_user(factory, "u2@example.net", "Ranged Gal Two")
    response = await _client(client).send(
        "Find", _find(gal=True, free_text="ranged gal", range_="0-0")
    )
    assert _find_response_status(response) == "1"
    results = _find_results(response)
    assert len(results) == 1
    assert _text(_child(results[0], "Properties"), "EmailAddress") == "u1@example.net"
    assert _text(_child(response, "Response"), "Total") == "2"


async def test_find_gal_range_not_starting_zero_status_4(eas: Fixture) -> None:
    """The mailbox path's Range guard applies to the GAL branch too
    ([MS-ASCMD] R72172518, S23_TC03 semantics — one command, one Range rule)."""
    factory, client = eas
    _add_user(factory, "bob@example.net", "Bob Builder")
    response = await _client(client).send(
        "Find", _find(gal=True, free_text="builder", range_="1-5")
    )
    assert _text(response, "Status") == "1"
    assert _find_response_status(response) == "4"
    assert _find_results(response) == []


async def test_find_gal_no_match_no_results_total_zero(eas: Fixture) -> None:
    factory, client = eas
    response = await _client(client).send("Find", _find(gal=True, free_text="zzz-no-such-user"))
    assert _find_response_status(response) == "1"
    assert _find_results(response) == []  # no Result element at all
    assert _text(_child(response, "Response"), "Total") == "0"


async def test_find_gal_empty_query_returns_all_active_users(eas: Fixture) -> None:
    """An empty needle matches every active user (the hoisted _gal_hits contract:
    substring '' matches everything) — inactive users stay excluded."""
    factory, client = eas
    _add_user(factory, "bob@example.net", "Bob Builder")
    _add_user(factory, "carol@example.net", "Carol Gone", active=False)
    response = await _client(client).send("Find", _find(gal=True))
    results = _find_results(response)
    emails = [_text(_child(r, "Properties"), "EmailAddress") for r in results]
    assert emails == ["alice@example.com", "bob@example.net"]  # id order, active only


async def test_find_gal_takes_the_words_of_a_name_in_any_order(eas: Fixture) -> None:
    factory, client = eas
    _add_user(factory, "bob@example.net", "Bob Builder")
    _add_user(factory, "bobby@example.net", "Bobby Tables")
    _add_user(factory, "rebobuilder@example.net", "Reb Obuilder")
    for text in ("Bob Builder", "builder bob", "Builder, Bob", "builder bob@"):
        response = await _client(client).send("Find", _find(gal=True, free_text=text))
        emails = [_text(_child(r, "Properties"), "EmailAddress") for r in _find_results(response)]
        assert emails == ["bob@example.net"], text


async def test_find_gal_query_freetext_child_form(eas: Fixture) -> None:
    """A GAL Query carrying a FreeText child (instead of bare text) is accepted."""
    factory, client = eas
    _add_user(factory, "bob@example.net", "Bob Builder")
    root = Element("Find", "Find")
    root.add(Element("Find", "SearchId", text="s1"))
    crit = root.add(Element("Find", "ExecuteSearch")).add(Element("Find", "GalSearchCriterion"))
    crit.add(Element("Find", "Query")).add(Element("Find", "FreeText", text="builder"))
    response = await _client(client).send("Find", root)
    results = _find_results(response)
    assert len(results) == 1
    assert _text(_child(results[0], "Properties"), "DisplayName") == "Bob Builder"
