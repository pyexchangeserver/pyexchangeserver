"""Notes-class Sync behavior ([MS-ASNOTE]) — mirrors of the MS-ASNOTE S01 cases.

Each test pins one server behavior the MS-ASNOTE Sync scenario asserts:
Categories/Subject/MessageClass/LastModifiedDate round-trip (S01_TC01), the
server ignoring a client LastModifiedDate (S01_TC03/R84), a rejected
MessageClass drawing per-command Status 6 (S01_TC05/R119), body-type conversion
to HTML/RTF (S01_TC06/R38-R40), Categories replace/delete on Change
(S01_TC07/R112/R10002), and Subject/Body preservation when a Change omits them
(S01_TC02/R113/R10003).
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.datatypes import strip_html
from pyexchangeserver.eas.dataclasses.notes import _to_html, _to_rtf
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_item,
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


def _child(element: Element, *tags: str) -> Element:
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    return node


def _text(element: Element, tag: str) -> str:
    value = _child(element, tag).text
    assert value is not None
    return value


def _notes_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.NOTES.value
            )
        )
        assert fid is not None
        return str(fid)


def _add_stored_note(
    factory: sessionmaker[Session], *, native_body_type: int, body: str, subject: str = "Note"
) -> None:
    """Create a note directly in the store, bypassing the EAS wire protocol,
    so the test can pin an arbitrary ``native_body_type``/``body`` pairing --
    e.g. the HTML-stored note an EWS client (macOS Notes) produces, which a
    Sync Add over EAS (always Type-1) cannot represent."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        notes = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.NOTES.value
            )
        )
        assert notes is not None
        create_item(
            session,
            folder=notes,
            message_class="IPM.StickyNote",
            subject=subject,
            native_body_type=native_body_type,
            body=body,
        )


def _note_app(
    *,
    subject: str | None = None,
    body: str | None = None,
    message_class: str | None = None,
    categories: list[str] | None = None,
    last_modified: str | None = None,
) -> Element:
    app = Element("AirSync", "ApplicationData")
    if subject is not None:
        app.add(Element("Notes", "Subject", text=subject))
    if message_class is not None:
        app.add(Element("Notes", "MessageClass", text=message_class))
    if last_modified is not None:
        app.add(Element("Notes", "LastModifiedDate", text=last_modified))
    if categories is not None:
        container = app.add(Element("Notes", "Categories"))
        for name in categories:
            container.add(Element("Notes", "Category", text=name))
    if body is not None:
        node = app.add(Element("AirSyncBase", "Body"))
        node.add(Element("AirSyncBase", "Type", text="1"))
        node.add(Element("AirSyncBase", "Data", text=body))
    return app


async def _client(fixture: Fixture) -> tuple[EasClient, str]:
    factory, http = fixture
    return EasClient(http, username="alice@example.com", password="pw"), _notes_fid(factory)


async def _read_note(eas_client: EasClient, fid: str, body_type: int = 1) -> Element:
    """Re-prime and resync so the single note comes back as an Add; return its
    ApplicationData."""
    primed = await eas_client.sync(fid, "0")
    listed = await eas_client.sync(fid, _text(primed, "SyncKey"), body_type=body_type)
    return _child(listed, "Commands", "Add", "ApplicationData")


async def test_add_note_round_trips_all_elements(eas: Fixture) -> None:
    """S01_TC01: a Sync Add of a note round-trips Subject, MessageClass, the
    Categories container and Body, and the response carries LastModifiedDate."""
    eas_client, fid = await _client(eas)
    key = await eas_client.sync(fid, "0")
    app = _note_app(
        subject="Groceries",
        body="Milk and eggs",
        message_class="IPM.StickyNote",
        categories=["blue category"],
    )
    result = await eas_client.sync_add(fid, _text(key, "SyncKey"), "cli-n1", app)
    assert _text(_child(result, "Responses", "Add"), "Status") == "1"

    app_data = await _read_note(eas_client, fid)
    assert _text(app_data, "Subject") == "Groceries"
    assert _text(app_data, "MessageClass") == "IPM.StickyNote"
    categories = _child(app_data, "Categories")
    assert [c.text for c in categories.children if c.tag == "Category"] == ["blue category"]
    assert _text(_child(app_data, "Body"), "Data").strip() == "Milk and eggs"
    assert app_data.find("LastModifiedDate") is not None  # R51


async def test_add_note_invalid_message_class_status_6(eas: Fixture) -> None:
    """S01_TC05/R119: a MessageClass that is not IPM.StickyNote[.*] fails the
    Add with per-command Status 6."""
    eas_client, fid = await _client(eas)
    key = await eas_client.sync(fid, "0")
    app = _note_app(subject="X", body="Y", message_class="IPM.invalidClass")
    result = await eas_client.sync_add(fid, _text(key, "SyncKey"), "cli-n2", app)
    assert _text(_child(result, "Responses", "Add"), "Status") == "6"


async def test_server_ignores_client_last_modified_date(eas: Fixture) -> None:
    """S01_TC03/R84: a LastModifiedDate in the request is ignored; the server
    reports its own last-modified instant instead."""
    eas_client, fid = await _client(eas)
    key = await eas_client.sync(fid, "0")
    app = _note_app(subject="Dated", body="B", last_modified="20000101T000000Z")
    await eas_client.sync_add(fid, _text(key, "SyncKey"), "cli-n3", app)

    app_data = await _read_note(eas_client, fid)
    assert _text(app_data, "LastModifiedDate") != "20000101T000000Z"


async def test_change_without_body_preserves_body_and_applies_fields(eas: Fixture) -> None:
    """S01_TC02/R113: a Change that omits Body does not delete it; Subject and
    MessageClass in the Change are applied."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    add = _note_app(subject="Old", body="scribbles", message_class="IPM.StickyNote")
    result = await eas_client.sync_add(fid, key, "cli-n4", add)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    key = _text(result, "SyncKey")

    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(_note_app(subject="New", message_class="IPM.StickyNote.MSASNOTE"))
    await eas_client.sync(fid, key, commands=commands, body_type=1)

    app_data = await _read_note(eas_client, fid)
    assert _text(app_data, "Subject") == "New"
    assert _text(app_data, "MessageClass") == "IPM.StickyNote.MSASNOTE"
    assert _text(_child(app_data, "Body"), "Data").strip() == "scribbles"  # preserved


async def test_change_omitting_subject_preserves_it(eas: Fixture) -> None:
    """S01_TC07/R10003: an omitted Subject in a Change is not an implicit delete."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    add = _note_app(subject="Keep", body="B", message_class="IPM.StickyNote")
    result = await eas_client.sync_add(fid, key, "cli-n5", add)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    key = _text(result, "SyncKey")

    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(_note_app(message_class="IPM.StickyNote.X"))  # no Subject, no Categories
    await eas_client.sync(fid, key, commands=commands, body_type=1)

    app_data = await _read_note(eas_client, fid)
    assert _text(app_data, "Subject") == "Keep"


async def test_change_categories_replace_then_delete(eas: Fixture) -> None:
    """S01_TC07/R10002/R112: a Change carrying Categories replaces the whole set
    (a removed child is dropped); a Change omitting Categories deletes it."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    add = _note_app(
        subject="Cats", body="B", message_class="IPM.StickyNote", categories=["blue", "red"]
    )
    result = await eas_client.sync_add(fid, key, "cli-n6", add)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    key = _text(result, "SyncKey")

    # Change to a single category: the removed "red" must be gone (R10002).
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(_note_app(categories=["blue"]))
    await eas_client.sync(fid, key, commands=commands, body_type=1)

    app_data = await _read_note(eas_client, fid)
    kept = [c.text for c in _child(app_data, "Categories").children if c.tag == "Category"]
    assert kept == ["blue"]

    # Change omitting Categories entirely: the property is deleted (R112).
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    key = _text(await eas_client.sync(fid, key, body_type=1), "SyncKey")
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(_note_app(message_class="IPM.StickyNote.Y"))
    await eas_client.sync(fid, key, commands=commands, body_type=1)

    app_data = await _read_note(eas_client, fid)
    assert app_data.find("Categories") is None


async def test_body_type_conversion_plain_html_rtf(eas: Fixture) -> None:
    """S01_TC06/R38-R40: the stored plain body is offered as plain (Type 1),
    HTML (Type 2) or base64 RTF (Type 3) per the client's BodyPreference."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    await eas_client.sync_add(
        fid, key, "cli-n7", _note_app(subject="B", body="hello", message_class="IPM.StickyNote")
    )

    plain = _child(await _read_note(eas_client, fid, body_type=1), "Body")
    assert _text(plain, "Type") == "1"
    assert _text(plain, "Data").strip() == "hello"

    html_body = _child(await _read_note(eas_client, fid, body_type=2), "Body")
    assert _text(html_body, "Type") == "2"
    assert "<html>" in _text(html_body, "Data").lower()

    rtf_body = _child(await _read_note(eas_client, fid, body_type=3), "Body")
    assert _text(rtf_body, "Type") == "3"
    decoded = base64.b64decode(_text(rtf_body, "Data")).decode("utf-8")
    assert "hello" in decoded and decoded.startswith("{\\rtf")


async def test_stored_html_note_type2_returns_verbatim(eas: Fixture) -> None:
    """A note created over EWS (e.g. macOS Notes sending BodyType="HTML") is
    stored with native_body_type=2 and a raw-HTML body. A Type-2 request must
    return that HTML verbatim -- not escaped, not re-wrapped in another
    <html><body> envelope -- otherwise iOS renders the raw markup instead of
    the note."""
    factory, http = eas
    stored = "<html><head></head><body>Test<div>123</div></body></html>"
    _add_stored_note(factory, native_body_type=2, body=stored)
    eas_client, fid = await _client((factory, http))

    body = _child(await _read_note(eas_client, fid, body_type=2), "Body")
    assert _text(body, "Type") == "2"
    assert _text(body, "Data") == stored


async def test_stored_html_note_type1_returns_stripped_plain(eas: Fixture) -> None:
    """The same stored-HTML note, requested as Type-1 (plain text), is
    stripped of markup rather than returned as raw HTML verbatim."""
    factory, http = eas
    stored = "<html><head></head><body>Test<div>123</div></body></html>"
    _add_stored_note(factory, native_body_type=2, body=stored)
    eas_client, fid = await _client((factory, http))

    body = _child(await _read_note(eas_client, fid, body_type=1), "Body")
    assert _text(body, "Type") == "1"
    data = _text(body, "Data")
    assert data == strip_html(stored)
    assert "<" not in data


async def test_stored_plain_note_body_conversion_unchanged(eas: Fixture) -> None:
    """A plain-stored note (native_body_type=1, the only kind a Sync Add over
    EAS itself can create) is byte-identical to the pre-fix behavior: Type-2
    wraps+escapes via _to_html, Type-1 returns the stored string verbatim,
    Type-3 wraps via _to_rtf. Proves the HTML-body fix leaves the plain path
    untouched."""
    factory, http = eas
    stored = "hello world"
    _add_stored_note(factory, native_body_type=1, body=stored)
    eas_client, fid = await _client((factory, http))

    html_body = _child(await _read_note(eas_client, fid, body_type=2), "Body")
    assert _text(html_body, "Data") == _to_html(stored)

    plain_body = _child(await _read_note(eas_client, fid, body_type=1), "Body")
    assert _text(plain_body, "Data") == stored

    rtf_body = _child(await _read_note(eas_client, fid, body_type=3), "Body")
    assert _text(rtf_body, "Data") == _to_rtf(stored)
