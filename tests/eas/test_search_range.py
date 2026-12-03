"""EAS Search ``Range`` -- an iPhone's ``0-100`` is answered, not refused.

Live capture (iOS 26, ``Apple-iPhone17C2/2401.446``): while the user types a recipient the phone
sends Search to the GAL store with ``<Range>0-100</Range>`` -- 101 entries, iOS always asks for
that. The server answered every one with ``Store>Status 12`` ("a Range asking for more than the
store's 100 entries", the reading of [MS-ASCMD] 2.2.3.143.3), so GAL autocomplete
never returned anything.

[MS-ASCMD] 2.2.3.143.3: Range "specifies the maximum number of matching entries to return" -- a
ceiling, so one that is higher than the store's 100 is cut to 100 (Mailbox and GAL, "Maximum
results returned"), the response ``Range`` names the entries actually carried and ``Total`` the
matches found. The spec's own Mailbox example (4.12) asks for ``0-999`` and gets Status 1.
Search Status 12 (2.2.3.177.13) is the "End of retrievable range warning": "the requested range
has gone past the end of the range of retrievable results" -- the range *starts* past the last
match. No Microsoft interop case (``S14_Search.cs``, any of TC01-TC33) sends a Range wider than
the maximum or asserts Status 12.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    SpecialFolder,
    create_db_engine,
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
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()
        engine.dispose()


def _phone(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _store(response: Element | None) -> Element:
    assert response is not None
    outer = response.find("Response")
    assert outer is not None
    store = outer.find("Store")
    assert store is not None
    return store


def _store_status(response: Element | None) -> str:
    return _field(_store(response), "Status") or ""


def _field(parent: Element | None, tag: str) -> str | None:
    assert parent is not None
    node = parent.find(tag)
    return node.text if node is not None else None


def _results(response: Element | None) -> list[Element]:
    return [c for c in _store(response).children if c.tag == "Result"]


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        fid = session.scalar(
            select(Folder.fid).where(Folder.special_role == SpecialFolder.INBOX.value)
        )
        assert fid is not None
        return str(fid)


def _mail(subject: str, index: int) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob <bob@example.net>"
    msg["To"] = "alice@example.com"
    msg["Subject"] = subject
    msg["Date"] = datetime(2026, 1, 1, 12, index % 60, tzinfo=UTC).strftime(
        "%a, %d %b %Y %H:%M:%S +0000"
    )
    msg.set_content(f"body {index}")
    return msg.as_bytes()


def _fill_inbox(factory: sessionmaker[Session], count: int, word: str = "ranged") -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        for i in range(count):
            deliver(session, mailbox, _mail(f"{word} {i:03d}", i))


def _add_users(factory: sessionmaker[Session], count: int, stem: str = "gal") -> None:
    """Directory users to fill the GAL. They never log in, so the (slow, deliberately) password
    hash is stubbed out for them."""
    with (
        mock.patch("pyexchangeserver.store.provisioning.hash_password", return_value="x"),
        session_scope(factory) as session,
    ):
        for i in range(count):
            create_user(session, f"{stem}{i:03d}@example.net", "pw", display_name=f"Dir {stem} {i}")


def _gal_search(query: str, range_: str | None = "0-100") -> Element:
    """What the iPhone sends while a recipient is typed: the GAL store, the typed text as the
    Query, and ``Options > Range`` of ``0-100``."""
    root = Element("Search", "Search")
    store = root.add(Element("Search", "Store"))
    store.add(Element("Search", "Name", text="GAL"))
    store.add(Element("Search", "Query", text=query))
    if range_ is not None:
        store.add(Element("Search", "Options")).add(Element("Search", "Range", text=range_))
    return root


def _mailbox_search(fid: str, free_text: str, range_: str | None) -> Element:
    root = Element("Search", "Search")
    store = root.add(Element("Search", "Store"))
    store.add(Element("Search", "Name", text="Mailbox"))
    and_el = store.add(Element("Search", "Query")).add(Element("Search", "And"))
    and_el.add(Element("AirSync", "Class", text="Email"))
    and_el.add(Element("AirSync", "CollectionId", text=fid))
    and_el.add(Element("Search", "FreeText", text=free_text))
    if range_ is not None:
        store.add(Element("Search", "Options")).add(Element("Search", "Range", text=range_))
    return root


# --------------------------------------------------------------------------- #
# GAL: the iPhone's request
# --------------------------------------------------------------------------- #


async def test_iphone_gal_search_0_100_for_a_partial_address_returns_the_local_user(
    eas: Fixture,
) -> None:
    """The captured request: a partial address typed so far, Range 0-100. Status 1 and the entry."""
    factory, client = eas
    with session_scope(factory) as session:
        create_user(session, "pat@livetest.example", "pw", display_name="Alex Example")
    response = await _phone(client).send("Search", _gal_search("pat@liv"))
    assert _field(response, "Status") == "1"
    assert _store_status(response) == "1"
    results = _results(response)
    assert len(results) == 1
    properties = results[0].find("Properties")
    assert properties is not None
    assert _field(properties, "DisplayName") == "Alex Example"
    assert _field(properties, "EmailAddress") == "pat@livetest.example"
    store = _store(response)
    assert _field(store, "Range") == "0-0"  # what is carried, not what was asked for
    assert _field(store, "Total") == "1"


async def test_iphone_gal_search_0_100_for_a_name_returns_the_local_user(eas: Fixture) -> None:
    _factory, client = eas
    response = await _phone(client).send("Search", _gal_search("alice"))
    assert _store_status(response) == "1"
    emails = []
    for result in _results(response):
        properties = result.find("Properties")
        assert properties is not None
        emails.append(_field(properties, "EmailAddress"))
    assert emails == ["alice@example.com"]


async def test_gal_search_with_no_match_and_0_100_is_status_1_and_the_empty_result(
    eas: Fixture,
) -> None:
    """Nothing found on the FIRST page is the ordinary no-match answer, not Status 12."""
    _factory, client = eas
    response = await _phone(client).send("Search", _gal_search("nobody-by-this-name"))
    assert _field(response, "Status") == "1"
    assert _store_status(response) == "1"
    results = _results(response)
    assert len(results) == 1 and results[0].children == []  # [MS-ASCMD] R3847
    assert _store(response).find("Range") is None


# --------------------------------------------------------------------------- #
# GAL: the clamp, the response Range / Total, paging
# --------------------------------------------------------------------------- #


async def test_gal_search_clamps_to_100_and_total_tells_the_truth(eas: Fixture) -> None:
    factory, client = eas
    _add_users(factory, 130)
    phone = _phone(client)

    ask_101 = await phone.send("Search", _gal_search("@example.net", "0-100"))
    assert _store_status(ask_101) == "1"
    assert len(_results(ask_101)) == 100
    assert _field(_store(ask_101), "Range") == "0-99"
    assert _field(_store(ask_101), "Total") == "130"

    ask_1000 = await phone.send("Search", _gal_search("@example.net", "0-999"))
    assert len(_results(ask_1000)) == 100
    assert _field(_store(ask_1000), "Range") == "0-99"

    exactly = await phone.send("Search", _gal_search("@example.net", "0-99"))
    assert len(_results(exactly)) == 100

    default = await phone.send("Search", _gal_search("@example.net", None))
    assert len(_results(default)) == 100
    assert _field(_store(default), "Range") == "0-99"

    one = await phone.send("Search", _gal_search("@example.net", "0-0"))
    assert len(_results(one)) == 1
    assert _field(_store(one), "Range") == "0-0"


async def test_gal_search_pages_on_past_the_first_100(eas: Fixture) -> None:
    factory, client = eas
    _add_users(factory, 130)
    phone = _phone(client)
    second = await phone.send("Search", _gal_search("@example.net", "100-200"))
    assert _store_status(second) == "1"
    assert len(_results(second)) == 30
    assert _field(_store(second), "Range") == "100-129"
    assert _field(_store(second), "Total") == "130"
    last = await phone.send("Search", _gal_search("@example.net", "129-300"))
    assert len(_results(last)) == 1
    assert _field(_store(last), "Range") == "129-129"
    # A window inside the matches is cut to what was asked, not to 100.
    inside = await phone.send("Search", _gal_search("@example.net", "10-14"))
    assert len(_results(inside)) == 5 and _field(_store(inside), "Range") == "10-14"


@pytest.mark.parametrize("range_", ["130-229", "200-300", "1000-1100"])
async def test_gal_search_range_starting_past_the_last_match_is_status_12(
    eas: Fixture, range_: str
) -> None:
    factory, client = eas
    _add_users(factory, 130)
    response = await _phone(client).send("Search", _gal_search("@example.net", range_))
    assert _field(response, "Status") == "1"  # the command was processed; the Store warns
    assert _store_status(response) == "12"
    assert _results(response) == []


async def test_gal_search_range_not_from_zero_with_nothing_found_is_status_12(eas: Fixture) -> None:
    _factory, client = eas
    response = await _phone(client).send("Search", _gal_search("nobody-by-this-name", "5-10"))
    assert _store_status(response) == "12"


# --------------------------------------------------------------------------- #
# Mailbox
# --------------------------------------------------------------------------- #


async def test_mailbox_search_0_100_returns_the_matches(eas: Fixture) -> None:
    """The iPhone's Range on the Mailbox store too (and the spec's own example asks for 0-999)."""
    factory, client = eas
    inbox = _inbox_fid(factory)
    _fill_inbox(factory, 3)
    phone = _phone(client)
    for range_ in ("0-100", "0-999", "0-99", None):
        response = await phone.send("Search", _mailbox_search(inbox, "ranged", range_))
        assert _field(response, "Status") == "1"
        assert _store_status(response) == "1", range_
        assert len(_results(response)) == 3
        assert _field(_store(response), "Range") == "0-2"
        assert _field(_store(response), "Total") == "3"


async def test_mailbox_search_clamps_to_100_and_pages_on(eas: Fixture) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    _fill_inbox(factory, 120)
    phone = _phone(client)

    first = await phone.send("Search", _mailbox_search(inbox, "ranged", "0-100"))
    assert _store_status(first) == "1"
    assert len(_results(first)) == 100
    assert _field(_store(first), "Range") == "0-99"
    assert _field(_store(first), "Total") == "120"

    second = await phone.send("Search", _mailbox_search(inbox, "ranged", "100-199"))
    assert _store_status(second) == "1"
    assert len(_results(second)) == 20
    assert _field(_store(second), "Range") == "100-119"
    assert _field(_store(second), "Total") == "120"


async def test_mailbox_search_range_starting_past_the_last_match_is_status_12(
    eas: Fixture,
) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    _fill_inbox(factory, 3)
    phone = _phone(client)
    for range_ in ("3-9", "100-199", "500-600"):
        response = await phone.send("Search", _mailbox_search(inbox, "ranged", range_))
        assert _field(response, "Status") == "1", range_
        assert _store_status(response) == "12", range_
        assert _results(response) == []
    # ... while a window that still reaches a match is answered.
    inside = await phone.send("Search", _mailbox_search(inbox, "ranged", "2-50"))
    assert _store_status(inside) == "1"
    assert _field(_store(inside), "Range") == "2-2"


async def test_mailbox_search_with_no_match_on_the_first_page_is_not_status_12(
    eas: Fixture,
) -> None:
    factory, client = eas
    inbox = _inbox_fid(factory)
    response = await _phone(client).send(
        "Search", _mailbox_search(inbox, "no-such-subject", "0-100")
    )
    assert _store_status(response) == "1"
    results = _results(response)
    assert len(results) == 1 and results[0].children == []
