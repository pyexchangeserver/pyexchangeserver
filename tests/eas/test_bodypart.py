"""Bundle R1 / B1 -- airsyncbase:BodyPart for a BodyPartPreference ([MS-ASAIRS] 2.2.2.10/11).

BodyPreference -> Body (unchanged), BodyPartPreference -> BodyPart, both -> both, each only when
asked. The iPhone path (BodyPreference only, no Preview, no AllOrNone, no BodyPartPreference) must
come out as before: the replay corpora (``tests/device/replay``) pin whole transcripts, and the
tests here pin the shape of the captured iPhone Sync request and that it leaves nothing new behind.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.email import (
    BodyPartPreference,
    parse_body_part_preferences,
    serialize_email,
)
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Item,
    Mailbox,
    SpecialFolder,
    SyncState,
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

HTML = (
    "<html><body><p>" + "The quick brown fox jumps over the lazy dog. " * 6 + "</p></body></html>"
)
SHORT_HTML = "<html><body>Hello there, short mail</body></html>"


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'bp.db'}")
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


def _mailbox(session: Session) -> Mailbox:
    user = session.scalar(select(User).where(User.primary_address == "alice@example.com"))
    assert user is not None
    box = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert box is not None
    return box


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        folder = folder_by_role(session, _mailbox(session).id, SpecialFolder.INBOX)
        assert folder is not None
        return str(folder.fid)


def _mail(subject: str, html: str = HTML, *, html_only: bool = False) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob <bob@example.net>"
    msg["To"] = "Alice <alice@example.com>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject}@example.net>"
    if html_only:
        msg.set_content(html, subtype="html")
        return msg.as_bytes()
    msg.set_content("plain version " + subject)
    msg.add_alternative(html, subtype="html")
    return msg.as_bytes()


def _deliver(factory: sessionmaker[Session], raw: bytes) -> int:
    with session_scope(factory) as session:
        return deliver(session, _mailbox(session), raw, folder_role=SpecialFolder.INBOX).mid


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _part_pref(
    options: Element,
    *,
    type_: int = 2,
    truncation: int | None = None,
    all_or_none: bool | None = None,
    preview: int | None = None,
) -> None:
    pref = options.add(Element("AirSyncBase", "BodyPartPreference"))
    pref.add(Element("AirSyncBase", "Type", text=str(type_)))
    if truncation is not None:
        pref.add(Element("AirSyncBase", "TruncationSize", text=str(truncation)))
    if all_or_none is not None:
        pref.add(Element("AirSyncBase", "AllOrNone", text="1" if all_or_none else "0"))
    if preview is not None:
        pref.add(Element("AirSyncBase", "Preview", text=str(preview)))


def _body_pref(options: Element, type_: int, truncation: int | None = None) -> None:
    pref = options.add(Element("AirSyncBase", "BodyPreference"))
    pref.add(Element("AirSyncBase", "Type", text=str(type_)))
    if truncation is not None:
        pref.add(Element("AirSyncBase", "TruncationSize", text=str(truncation)))


def _path(element: Element | None, *tags: str) -> Element:
    """The descendant ``tags`` leads to (each must exist)."""
    for tag in tags:
        assert element is not None
        element = element.find(tag)
    assert element is not None
    return element


async def _sync(
    client: EasClient, fid: str, key: str, options: Element | None = None
) -> tuple[Element, str]:
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    if key != "0":
        collection.add(Element("AirSync", "GetChanges", text="1"))
    if options is not None:
        collection.add(options)
    response = await client.send("Sync", request)
    assert response is not None
    got = _path(response, "Collections", "Collection")
    return got, _path(got, "SyncKey").text or ""


def _first_add_data(collection: Element) -> Element:
    commands = collection.find("Commands")
    assert commands is not None
    add = next(c for c in commands.children if c.tag == "Add")
    app = add.find("ApplicationData")
    assert app is not None
    return app


async def _synced(
    eas: Fixture,
    options: Element | None,
    html: str = HTML,
    subject: str = "m",
    *,
    html_only: bool = False,
) -> Element:
    factory, http = eas
    fid = _inbox_fid(factory)
    _deliver(factory, _mail(subject, html, html_only=html_only))
    client = _client(http)
    _, key = await _sync(client, fid, "0", options)
    got, _ = await _sync(client, fid, key, options)
    return _first_add_data(got)


def _text(element: Element | None, tag: str) -> str | None:
    node = element.find(tag) if element is not None else None
    return node.text if node is not None else None


def _tags(element: Element) -> list[str]:
    return [child.tag for child in element.children]


def _options(*, body: bool = False, part: dict | None = None) -> Element:
    options = Element("AirSync", "Options")
    if body:
        _body_pref(options, 1, 500)
    if part is not None:
        _part_pref(options, **part)
    return options


# --- Sync -----------------------------------------------------------------------------------


async def test_sync_serves_the_body_part_when_asked(eas: Fixture) -> None:
    app = await _synced(eas, _options(part={}))
    part = app.find("BodyPart")
    assert part is not None
    # Status, Type, EstimatedDataSize, Truncated, Data, in the schema's order.
    assert _tags(part) == ["Status", "Type", "EstimatedDataSize", "Truncated", "Data"]
    assert _text(part, "Status") == "1" and _text(part, "Type") == "2"
    assert _text(part, "Truncated") == "0"
    assert (_text(part, "Data") or "").rstrip() == HTML
    assert int(_text(part, "EstimatedDataSize") or 0) >= len(HTML.encode())


async def test_both_preferences_give_both_elements(eas: Fixture) -> None:
    app = await _synced(eas, _options(body=True, part={"truncation": 40}))
    body, part = app.find("Body"), app.find("BodyPart")
    assert body is not None and part is not None
    assert _text(body, "Type") == "1"  # the BodyPreference's own answer, plain text
    assert _text(part, "Type") == "2" and _text(part, "Truncated") == "1"
    assert len((_text(part, "Data") or "").encode()) == 40


async def test_body_preference_alone_gets_no_body_part(eas: Fixture) -> None:
    app = await _synced(eas, _options(body=True))
    assert app.find("Body") is not None
    assert app.find("BodyPart") is None


async def test_truncation_all_or_none_and_default(eas: Fixture) -> None:
    # TC03/TC05: truncated data returned (AllOrNone false or absent)
    for flag in (False, None):
        part = (await _synced(eas, _options(part={"truncation": 8, "all_or_none": flag}))).find(
            "BodyPart"
        )
        assert part is not None
        assert _text(part, "Truncated") == "1"
        assert _text(part, "Data") == HTML[:8]
        assert int(_text(part, "EstimatedDataSize") or 0) >= len(HTML.encode())


async def test_all_or_none_true_withholds_a_truncated_part(eas: Fixture) -> None:
    """TC02 (R376): AllOrNone with a part over TruncationSize -> Truncated, no Data, Status 1."""
    part = (await _synced(eas, _options(part={"truncation": 2, "all_or_none": True}))).find(
        "BodyPart"
    )
    assert part is not None
    assert _text(part, "Status") == "1" and _text(part, "Truncated") == "1"
    assert part.find("Data") is None
    assert _text(part, "EstimatedDataSize") != "0"


async def test_all_or_none_true_returns_all_when_it_fits(eas: Fixture) -> None:
    """TC01 (R373) and TC04/TC06: a part within TruncationSize comes whole."""
    for pref in (
        {"truncation": 4000, "all_or_none": True},
        {"truncation": 4000, "all_or_none": False},
        {"truncation": 4000},
    ):
        part = (await _synced(eas, _options(part=pref), SHORT_HTML)).find("BodyPart")
        assert part is not None
        assert (_text(part, "Data") or "").rstrip() == SHORT_HTML
        assert _text(part, "Truncated") == "0"


async def test_all_or_none_is_ignored_without_a_truncation_size(eas: Fixture) -> None:
    """TC07 (R294, R400): no TruncationSize -> the entire content whatever AllOrNone says."""
    for flag in (True, False):
        part = (await _synced(eas, _options(part={"all_or_none": flag}))).find("BodyPart")
        assert part is not None
        assert (_text(part, "Data") or "").rstrip() == HTML
        assert _text(part, "Truncated") == "0"


async def test_preview_is_the_plain_text_and_within_the_limit(eas: Fixture) -> None:
    """TC08 (R255, R256): Preview present, at most N characters, found in the part's text."""
    part = (
        await _synced(
            eas,
            _options(part={"preview": 18}),
            "<html><body>Body4455667788 and more text</body></html>",
            html_only=True,
        )
    ).find("BodyPart")
    assert part is not None
    preview = _text(part, "Preview")
    assert preview and len(preview) <= 18
    assert preview in (_text(part, "Data") or "")
    assert _tags(part)[-1] == "Preview"


async def test_a_plain_text_message_is_offered_as_html(eas: Fixture) -> None:
    factory, http = eas
    fid = _inbox_fid(factory)
    msg = EmailMessage()
    msg["From"] = "bob@example.net"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "plain"
    msg["Message-ID"] = "<plain@example.net>"
    msg.set_content("a < b & c\nsecond line")
    _deliver(factory, msg.as_bytes())
    client = _client(http)
    options = _options(part={})
    _, key = await _sync(client, fid, "0", options)
    got, _ = await _sync(client, fid, key, options)
    part = _first_add_data(got).find("BodyPart")
    assert part is not None and _text(part, "Type") == "2"
    assert "a &lt; b &amp; c" in (_text(part, "Data") or "")


async def test_body_part_preferences_are_sticky_per_collection(eas: Fixture) -> None:
    factory, http = eas
    fid = _inbox_fid(factory)
    _deliver(factory, _mail("one"))
    client = _client(http)
    _, key = await _sync(client, fid, "0", _options(part={"truncation": 30}))
    _deliver(factory, _mail("two"))
    got, key = await _sync(client, fid, key)  # no Options: the previous block governs
    part = _first_add_data(got).find("BodyPart")
    assert part is not None and _text(part, "Truncated") == "1"
    _deliver(factory, _mail("three"))
    got, key = await _sync(client, fid, key, _options(body=True))  # replaced: no BodyPart now
    assert _first_add_data(got).find("BodyPart") is None


def test_the_parser_reads_the_spec_example_order_and_one_per_type() -> None:
    options = Element("AirSync", "Options")
    pref = options.add(Element("AirSyncBase", "BodyPartPreference"))
    pref.add(Element("AirSyncBase", "Type", text="2"))
    pref.add(Element("AirSyncBase", "AllOrNone", text="1"))  # before TruncationSize, as 2.2.2.3.1
    pref.add(Element("AirSyncBase", "TruncationSize", text="50"))
    _part_pref(options, type_=2, truncation=9)  # a second one for Type 2 is ignored
    assert parse_body_part_preferences(options) == [
        BodyPartPreference(type=2, truncation_size=50, all_or_none=True)
    ]
    assert parse_body_part_preferences(None) == []


# --- ItemOperations Fetch and Search -----------------------------------------------------------


async def test_item_operations_fetch_serves_the_body_part(eas: Fixture) -> None:
    factory, http = eas
    fid = _inbox_fid(factory)
    mid = _deliver(factory, _mail("fetch"))
    request = Element("ItemOperations", "ItemOperations")
    fetch = request.add(Element("ItemOperations", "Fetch"))
    fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
    fetch.add(Element("AirSync", "CollectionId", text=fid))
    fetch.add(Element("AirSync", "ServerId", text=str(mid)))
    options = fetch.add(Element("ItemOperations", "Options"))
    _part_pref(options, truncation=12, all_or_none=False, preview=10)
    response = await _client(http).send("ItemOperations", request)
    assert response is not None
    props = _path(response, "Response", "Fetch", "Properties")
    part = props.find("BodyPart")
    assert part is not None
    assert _text(part, "Status") == "1" and _text(part, "Truncated") == "1"
    assert _text(part, "Data") == HTML[:12]
    assert 0 < len(_text(part, "Preview") or "") <= 10


async def test_search_serves_the_body_part(eas: Fixture) -> None:
    factory, http = eas
    fid = _inbox_fid(factory)
    _deliver(factory, _mail("zebra"))
    root = Element("Search", "Search")
    store = root.add(Element("Search", "Store"))
    store.add(Element("Search", "Name", text="Mailbox"))
    and_el = store.add(Element("Search", "Query")).add(Element("Search", "And"))
    and_el.add(Element("AirSync", "Class", text="Email"))
    and_el.add(Element("AirSync", "CollectionId", text=fid))
    and_el.add(Element("Search", "FreeText", text="zebra"))
    options = store.add(Element("Search", "Options"))
    _part_pref(options, truncation=2, all_or_none=True)
    response = await _client(http).send("Search", root)
    assert response is not None
    part = _path(response, "Response", "Store", "Result", "Properties").find("BodyPart")
    assert part is not None
    assert _text(part, "Truncated") == "1" and part.find("Data") is None


# --- The Apple path stays as it was -------------------------------------------------------------


def _iphone_options() -> Element:
    """The Options block the iPhone's Sync carries (tests/device/real/corpus_real, iOS 26, EAS
    16.1)."""
    options = Element("AirSync", "Options")
    options.add(Element("AirSync", "FilterType", text="5"))
    options.add(Element("AirSync", "MIMETruncation", text="1"))
    options.add(Element("AirSync", "Conflict", text="0"))
    options.add(Element("AirSync", "MIMESupport", text="0"))
    _body_pref(options, 1, 500)
    return options


async def test_the_iphone_sync_request_shape_is_untouched(eas: Fixture) -> None:
    factory, http = eas
    fid = _inbox_fid(factory)
    _deliver(factory, _mail("apple"))
    client = _client(http)
    _, key = await _sync(client, fid, "0", _iphone_options())
    got, _ = await _sync(client, fid, key, _iphone_options())
    app = _first_add_data(got)
    assert app.find("BodyPart") is None
    body = app.find("Body")
    assert body is not None
    assert _tags(body) == ["Type", "EstimatedDataSize", "Truncated", "Data"]
    assert _text(body, "Type") == "1"
    # What the server remembers for the collection holds no body-part key at all.
    with session_scope(factory) as session:
        state = session.scalar(select(SyncState).where(SyncState.collection_key == fid))
        assert state is not None and state.cached_options is not None
        assert "body_part_prefs" not in json.loads(state.cached_options)


async def test_serializing_without_body_parts_is_the_plain_call(eas: Fixture) -> None:
    factory, _http = eas
    _deliver(factory, _mail("same"))
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "same"))
        assert item is not None
        from pyexchangeserver.eas.dataclasses.email import BodyPreference

        prefs = [BodyPreference(type=1, truncation_size=500)]
        plain = serialize_email(item, prefs)
        assert serialize_email(item, prefs, None, ()) == plain
        assert plain.find("BodyPart") is None
