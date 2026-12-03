"""Drafts over EAS Sync: client Add composes a mime_blob into Drafts,
Change rewrites its recipient list, and the composed bytes render
intact cross-protocol (EWS GetItem/SendItem)."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as default_policy
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands import sync as sync_module
from pyexchangeserver.eas.commands.base import EasContext
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Attachment,
    Device,
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    RecipientType,
    SpecialFolder,
    SyncClientAdd,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from scenarios.devices import accept_change_ack_xsd_gap

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'drafts.db'}")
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


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _child(element: Element, *tags: str) -> Element:
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    return node


def _text(element: Element, tag: str) -> str:
    value = _child(element, tag).text
    assert value is not None, f"<{tag}> has no text"
    return value


def _fid(factory: sessionmaker[Session], role: SpecialFolder) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == role.value
            )
        )
        assert fid is not None
        return str(fid)


def _draft_app(
    *,
    to: str | None = "Alice Example <alice@example.com>",
    cc: str | None = None,
    bcc: str | None = None,
    subject: str | None = "Weekend plans",
    body: str | None = "Let's meet Saturday.",
    body_type: str = "1",
    send: bool = False,
) -> Element:
    app = Element("AirSync", "ApplicationData")
    if to is not None:
        app.add(Element("Email", "To", text=to))
    if cc is not None:
        app.add(Element("Email", "Cc", text=cc))
    if bcc is not None:
        app.add(Element("Email2", "Bcc", text=bcc))
    if subject is not None:
        app.add(Element("Email", "Subject", text=subject))
    if body is not None:
        body_el = app.add(Element("AirSyncBase", "Body"))
        body_el.add(Element("AirSyncBase", "Type", text=body_type))
        body_el.add(Element("AirSyncBase", "Data", text=body))
    if send:
        app.add(Element("Email2", "Send"))
    return app


def _attachment_add(
    client_id: str | None,
    name: str,
    data: bytes | str,
    *,
    content_type: str | None = "text/plain",
    method: str = "1",
    content_id: str | None = None,
    content_location: str | None = None,
    inline: str | None = None,
) -> Element:
    """One 16.x ``airsyncbase:Attachments > Add`` ([MS-ASAIRS] 2.2.2.8) as a device sends it.

    ``data`` bytes go on the wire as WBXML OPAQUE (what [MS-ASDTYPE] byte arrays use); a ``str``
    as an inline string (the XML form's base64). ``inline`` is the IsInline text; ``""`` is the
    empty ``<airsyncbase:IsInline/>`` [MS-ASEMAIL] 4.4 marks an inline image with."""
    add = Element("AirSyncBase", "Add")
    if client_id is not None:
        add.add(Element("AirSyncBase", "ClientId", text=client_id))
    add.add(Element("AirSyncBase", "Method", text=method))
    if content_type is not None:
        add.add(Element("AirSyncBase", "ContentType", text=content_type))
    if content_id is not None:
        add.add(Element("AirSyncBase", "ContentId", text=content_id))
    if content_location is not None:
        add.add(Element("AirSyncBase", "ContentLocation", text=content_location))
    if isinstance(data, bytes):
        add.add(Element("AirSyncBase", "Content", data=data))
    else:
        add.add(Element("AirSyncBase", "Content", text=data))
    add.add(Element("AirSyncBase", "DisplayName", text=name))
    if inline is not None:
        add.add(Element("AirSyncBase", "IsInline", text=inline or None))
    return add


def _attachment_delete(file_reference: str) -> Element:
    delete = Element("AirSyncBase", "Delete")
    delete.add(Element("AirSyncBase", "FileReference", text=file_reference))
    return delete


def _attachments(*edits: Element) -> Element:
    """An ``airsyncbase:Attachments`` container holding the given Add / Delete elements."""
    container = Element("AirSyncBase", "Attachments")
    for edit in edits:
        container.add(edit)
    return container


async def _prime(eas_client: EasClient, fid: str) -> str:
    return _text(await eas_client.sync(fid, "0"), "SyncKey")


async def _add(eas_client: EasClient, fid: str, key: str, app: Element, cid: str) -> Element:
    """Send one client Add; return its Responses>Add element."""
    collection = await eas_client.sync_add(fid, key, cid, app)
    return _child(collection, "Responses", "Add")


async def _create_draft(
    eas_client: EasClient, drafts: str, cid: str, app: Element | None = None
) -> str:
    """Compose a draft via Sync Add; assert Status 1 and return its ServerId."""
    key = await _prime(eas_client, drafts)
    collection = await eas_client.sync_add(
        drafts, key, cid, app if app is not None else _draft_app()
    )
    add = _child(collection, "Responses", "Add")
    assert _text(add, "Status") == "1"
    return _text(add, "ServerId")


async def _change(
    eas_client: EasClient, fid: str, server_id: str, app: Element, key: str | None = None
) -> Element:
    """Send one client Change against ``server_id`` from a freshly primed key (or the given
    ``key``, to present one a second time); return the response Collection."""
    key = key if key is not None else await _prime(eas_client, fid)
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(app)
    return await eas_client.sync(fid, key, commands=commands, body_type=1)


def _blob(factory: sessionmaker[Session], server_id: str) -> bytes:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None and item.mime_blob is not None
        return item.mime_blob


def _item_id(factory: sessionmaker[Session], server_id: str) -> str:
    """The EWS opaque ItemId for a draft's EAS ServerId (mid) — the same encoding
    a real FindItem would return, so GetItem/SendItem decode it as usual."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        return encode_item_id(mailbox.id, int(server_id))


@asynccontextmanager
async def _ews(factory: sessionmaker[Session]) -> AsyncIterator[EwsClient]:
    """An EWS client over the SAME factory the EAS client uses (cross-protocol)."""
    http = TestClient(TestServer(build_ews_app(factory)))
    await http.start_server()
    try:
        yield EwsClient(http, username="alice@example.com", password="pw")
    finally:
        await http.close()


async def test_sync_add_into_drafts_composes_mime(eas: Fixture) -> None:
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    key = await _prime(eas_client, drafts)

    add = await _add(
        eas_client,
        drafts,
        key,
        _draft_app(
            to="Alice Example <alice@example.com>",
            cc="Carol <carol@corp.example>",
            bcc="Dave <dave@corp.example>",
        ),
        "draft-1",
    )
    assert _text(add, "Status") == "1"
    server_id = _text(add, "ServerId")

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        assert item.mime_blob is not None
        assert item.subject == "Weekend plans"
        assert item.is_read is True
        assert item.message_class == "IPM.Note"
        to = [r.email_address for r in item.recipients if r.recipient_type == RecipientType.TO]
        cc = [r.email_address for r in item.recipients if r.recipient_type == RecipientType.CC]
        bcc = [r.email_address for r in item.recipients if r.recipient_type == RecipientType.BCC]
        assert to == ["alice@example.com"]
        assert cc == ["carol@corp.example"]
        assert bcc == ["dave@corp.example"]
        # The composed MIME carries To/Cc but NEVER a Bcc header (EWS parity).
        parsed = message_from_bytes(item.mime_blob, policy=default_policy)
        assert parsed["Subject"] == "Weekend plans"
        assert "alice@example.com" in parsed["To"]
        assert "carol@corp.example" in parsed["Cc"]
        assert parsed["Bcc"] is None
        assert "Saturday" in parsed.get_content()


async def test_sync_add_into_inbox_returns_status6(eas: Fixture) -> None:
    """MSASCMD_S19_TC25 shape: a client Add into a non-Drafts email collection
    is answered per-command Status 6, never composed."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    key = await _prime(eas_client, inbox)

    add = await _add(eas_client, inbox, key, _draft_app(), "inbox-add-1")
    assert _text(add, "Status") == "6"
    assert add.find("ServerId") is None
    with session_scope(factory) as session:
        assert session.scalar(select(Item)) is None  # nothing was created


async def test_sync_add_body_type4_that_is_no_message_returns_status6(eas: Fixture) -> None:
    """A MIME body is the whole message ([MS-ASEMAIL] 3.1.5.4): one that is plain text with no
    headers is no message and draws Status 6, as every Type 4 body did before it. (A real MIME
    draft is stored: tests/eas/test_draft_add.py.)"""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    key = await _prime(eas_client, drafts)

    add = await _add(eas_client, drafts, key, _draft_app(body_type="4"), "draft-mime")
    assert _text(add, "Status") == "6"
    with session_scope(factory) as session:
        assert session.scalar(select(Item)) is None


async def test_sync_add_with_send_returns_status6(eas: Fixture) -> None:
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    key = await _prime(eas_client, drafts)

    add = await _add(eas_client, drafts, key, _draft_app(send=True), "draft-send")
    assert _text(add, "Status") == "6"
    with session_scope(factory) as session:
        assert session.scalar(select(Item)) is None


async def test_sync_add_crlf_display_name_returns_status6(eas: Fixture) -> None:
    """A CRLF-embedded display name (header-injection attempt) draws Status 6,
    creates no item, and the Sync still answers 200 (a full Collection ack)."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    key = await _prime(eas_client, drafts)

    poisoned = "Eve\r\nBcc: victim@corp.example <eve@corp.example>"
    collection = await eas_client.sync_add(drafts, key, "draft-inject", _draft_app(to=poisoned))
    add = _child(collection, "Responses", "Add")
    assert _text(add, "Status") == "6"
    assert _text(collection, "Status") == "1"  # the Sync itself succeeded (200)
    with session_scope(factory) as session:
        assert session.scalar(select(Item)) is None


async def test_sync_add_html_body_roundtrips_native_body_type_2(eas: Fixture) -> None:
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    key = await _prime(eas_client, drafts)

    add = await _add(
        eas_client,
        drafts,
        key,
        _draft_app(body="<p>Bring <b>snacks</b>.</p>", body_type="2"),
        "draft-html",
    )
    server_id = _text(add, "Status") == "1" and _text(add, "ServerId")
    assert server_id
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        assert item.native_body_type == 2
        assert item.mime_blob is not None
        parsed = message_from_bytes(item.mime_blob, policy=default_policy)
        body_part = parsed.get_body(preferencelist=("html",))
        assert body_part is not None
        assert "snacks" in body_part.get_content()


# --------------------------------------------------------------------------- #
# Item 08 — EmailClass.update drafts Change branch
# --------------------------------------------------------------------------- #


async def test_draft_change_rewrites_recipient_list(eas: Fixture) -> None:
    """A 16.x full-compose Change replaces To/Cc/Bcc wholesale: To/Bcc get the new
    set, the omitted Cc is cleared, ORIG (From) survives, and the recomposed
    mime_blob shows the new To and never a Bcc header."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id = await _create_draft(
        eas_client,
        drafts,
        "draft-rw",
        _draft_app(
            to="Old To <old@corp.example>",
            cc="Old Cc <oldcc@corp.example>",
            bcc="Old Bcc <oldbcc@corp.example>",
        ),
    )

    await _change(
        eas_client,
        drafts,
        server_id,
        _draft_app(
            to="New To <new@corp.example>",
            bcc="New Bcc <newbcc@corp.example>",
            subject="Revised",
            body="Updated body.",
        ),
    )

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None

        def by(kind: RecipientType) -> list[str]:
            return [r.email_address for r in item.recipients if r.recipient_type == kind]

        assert by(RecipientType.TO) == ["new@corp.example"]
        assert by(RecipientType.CC) == []  # omitted -> cleared (snapshot semantics)
        assert by(RecipientType.BCC) == ["newbcc@corp.example"]
        assert by(RecipientType.ORIG) == ["alice@example.com"]  # From row preserved
        assert item.subject == "Revised"
        assert item.mime_blob is not None
        parsed = message_from_bytes(item.mime_blob, policy=default_policy)
        assert "new@corp.example" in parsed["To"]
        assert parsed["Bcc"] is None
        assert "Updated body." in parsed.get_content()


async def test_draft_change_dropping_cc_clears_it(eas: Fixture) -> None:
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id = await _create_draft(
        eas_client,
        drafts,
        "draft-cc",
        _draft_app(to="Keep <keep@corp.example>", cc="Drop <drop@corp.example>"),
    )

    # A Change carrying a Body but no Cc clears the Cc (present -> replace, absent
    # -> clear), while To is re-sent unchanged.
    await _change(
        eas_client,
        drafts,
        server_id,
        _draft_app(to="Keep <keep@corp.example>", body="Still going."),
    )
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        assert [r for r in item.recipients if r.recipient_type == RecipientType.CC] == []


async def test_draft_compose_change_without_body_returns_status6(eas: Fixture) -> None:
    """A compose Change (Subject/recipients) carrying no Body is refused with
    per-command Status 6 and the draft is left byte-identical — never a silent
    partial recipient wipe."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id = await _create_draft(eas_client, drafts, "draft-nobody")
    before = _blob(factory, server_id)

    collection = await _change(
        eas_client, drafts, server_id, _draft_app(subject="Edited subject", body=None)
    )
    change_resp = _child(collection, "Responses", "Change")
    assert _text(change_resp, "ServerId") == server_id
    assert _text(change_resp, "Status") == "6"
    assert _blob(factory, server_id) == before  # byte-identical, no mutation
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None and item.subject == "Weekend plans"


async def test_draft_metadata_only_change_leaves_mime_untouched(eas: Fixture) -> None:
    """A Read/Flag-only Change on a draft takes the metadata path: is_read flips,
    mime_blob is byte-identical, no Responses>Change error."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id = await _create_draft(eas_client, drafts, "draft-meta")  # is_read True on create
    before = _blob(factory, server_id)

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Email", "Read", text="0"))
    collection = await _change(eas_client, drafts, server_id, app)
    assert collection.find("Responses") is None  # a successful metadata Change adds none
    assert _blob(factory, server_id) == before
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None and item.is_read is False


async def test_meeting_draft_change_never_recomposed(eas: Fixture) -> None:
    """An IPM.Schedule.* item in Drafts (an iMIP draft) never enters the snapshot
    path — its authoritative bytes are untouched even when the Change carries a
    Body and recipients."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    authoritative = b"From: alice@example.com\r\nSubject: invite\r\n\r\nBEGIN:VCALENDAR\r\n"
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.DRAFTS.value,
            )
        )
        assert folder is not None
        item = create_item(
            session,
            folder=folder,
            message_class="IPM.Schedule.Meeting.Request",
            subject="invite",
            mime_blob=authoritative,
        )
        server_id = str(item.mid)

    await _change(eas_client, drafts, server_id, _draft_app(to="X <x@corp.example>", body="hijack"))
    assert _blob(factory, server_id) == authoritative  # bytes are authoritative


async def test_draft_change_with_send_returns_status6(eas: Fixture) -> None:
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id = await _create_draft(eas_client, drafts, "draft-send-change")
    before = _blob(factory, server_id)

    collection = await _change(
        eas_client, drafts, server_id, _draft_app(to="Z <z@corp.example>", send=True)
    )
    change_resp = _child(collection, "Responses", "Change")
    assert _text(change_resp, "Status") == "6"
    assert _blob(factory, server_id) == before  # draft unmodified


# --------------------------------------------------------------------------- #
# 16.1 Sync draft attachments ([MS-ASAIRS] 2.2.2.8 Attachments > Add / Delete)
# --------------------------------------------------------------------------- #


def _acknowledged(response: Element) -> dict[str, str]:
    """ClientId -> FileReference from a Responses>Add / Responses>Change's ApplicationData."""
    attachments = _child(response, "ApplicationData", "Attachments")
    assert all(node.tag == "Attachment" for node in attachments.children)
    return {_text(node, "ClientId"): _text(node, "FileReference") for node in attachments.children}


def _rows(factory: sessionmaker[Session], server_id: str) -> list[Attachment]:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        rows = sorted(item.attachments, key=lambda a: a.attach_number)
        for row in rows:
            _ = row.content  # load the deferred column before the session closes
        session.expunge_all()
        return rows


def _mime_parts(factory: sessionmaker[Session], server_id: str) -> list[EmailMessage]:
    parsed = message_from_bytes(_blob(factory, server_id), policy=default_policy)
    assert isinstance(parsed, EmailMessage)
    return [part for part in parsed.iter_attachments() if isinstance(part, EmailMessage)]


async def _create_draft_with_attachments(
    eas_client: EasClient, drafts: str, *edits: Element, cid: str = "draft-att"
) -> tuple[str, Element]:
    """Sync-Add a draft carrying the given attachment Adds; return (ServerId, Responses>Add)."""
    app = _draft_app()
    app.add(_attachments(*edits))
    key = await _prime(eas_client, drafts)
    add = await _add(eas_client, drafts, key, app, cid)
    assert _text(add, "Status") == "1"
    return _text(add, "ServerId"), add


async def test_draft_add_with_attachments_stores_rows_and_mime(eas: Fixture) -> None:
    """A Drafts Add carrying attachments keeps them: an Attachment row each, and a part of the
    stored MIME each, in the order sent, with the sent name, type and bytes."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    server_id, _ = await _create_draft_with_attachments(
        _client(client),
        drafts,
        _attachment_add("c-1", "weekend-plan.txt", b"plan: hike", content_type="text/plain"),
        _attachment_add("c-2", "map.png", b"\x89PNG\r\n\x1a\n\x00\xff", content_type="image/png"),
    )

    rows = _rows(factory, server_id)
    assert [(r.attach_number, r.name, r.content_type, r.content) for r in rows] == [
        (0, "weekend-plan.txt", "text/plain", b"plan: hike"),
        (1, "map.png", "image/png", b"\x89PNG\r\n\x1a\n\x00\xff"),
    ]
    assert [r.size for r in rows] == [10, 10]
    assert not any(r.is_inline for r in rows)
    parts = _mime_parts(factory, server_id)
    assert [(p.get_filename(), p.get_content_type(), p.get_content()) for p in parts[:1]] == [
        ("weekend-plan.txt", "text/plain", "plan: hike")
    ]
    assert [(p.get_filename(), p.get_content_type()) for p in parts] == [
        ("weekend-plan.txt", "text/plain"),
        ("map.png", "image/png"),
    ]
    assert parts[1].get_content() == b"\x89PNG\r\n\x1a\n\x00\xff"
    assert "Saturday" in _blob(factory, server_id).decode("utf-8", "replace")  # the body stays


async def test_draft_add_response_maps_each_client_id_to_its_file_reference(eas: Fixture) -> None:
    """Responses>Add carries ApplicationData > Attachments > Attachment{ClientId, FileReference}
    per [MS-ASEMAIL] 4.4 — after Status — and each reference fetches ITS attachment."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, add = await _create_draft_with_attachments(
        eas_client,
        drafts,
        _attachment_add("first", "a.txt", b"AAAA"),
        _attachment_add("second", "b.bin", b"BBBB\x00", content_type="application/octet-stream"),
        _attachment_add("third", "c.txt", b"CC"),
    )
    assert [c.tag for c in add.children] == ["ClientId", "ServerId", "Status", "ApplicationData"]

    acks = _acknowledged(add)
    assert set(acks) == {"first", "second", "third"}
    assert len(set(acks.values())) == 3
    for client_id, expected in (("first", b"AAAA"), ("second", b"BBBB\x00"), ("third", b"CC")):
        fetch = await eas_client.fetch_attachment(acks[client_id])
        assert _text(fetch, "Status") == "1"
        assert base64.b64decode(_text(_child(fetch, "Properties"), "Data")) == expected
    assert acks["first"] == f"{server_id}:0"  # the scheme every other surface uses


async def test_draft_add_without_attachments_answers_with_its_conversation_identity_only(
    eas: Fixture,
) -> None:
    """A draft saved with no attachments is answered with ClientId, ServerId, Status and an
    ApplicationData holding just its ConversationId and ConversationIndex ([MS-ASEMAIL] 2.2.2.19 /
    2.2.2.20: "when the client adds a new draft item, the server response will contain" them) --
    no Attachments, as it had none. (This once answered with no ApplicationData.)"""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    key = await _prime(eas_client, drafts)
    add = await _add(eas_client, drafts, key, _draft_app(), "plain")
    assert [c.tag for c in add.children] == ["ClientId", "ServerId", "Status", "ApplicationData"]
    assert [c.tag for c in _child(add, "ApplicationData").children] == [
        "ConversationId",
        "ConversationIndex",
    ]


async def test_draft_add_attachment_without_client_id_is_stored_but_not_acknowledged(
    eas: Fixture,
) -> None:
    """ClientId is what ties an answer to an attachment; without one the attachment is still kept
    and there is simply nothing to acknowledge."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    server_id, add = await _create_draft_with_attachments(
        _client(client), drafts, _attachment_add(None, "anon.txt", b"no id")
    )
    # Nothing to acknowledge: the ApplicationData carries the conversation identity, no Attachments.
    assert _child(add, "ApplicationData").find("Attachments") is None
    assert [r.name for r in _rows(factory, server_id)] == ["anon.txt"]


async def test_draft_add_inline_attachment_is_an_inline_part(eas: Fixture) -> None:
    """IsInline + ContentId + ContentLocation: an inline row and an inline MIME part carrying the
    Content-ID (without the angle brackets in the row, with them on the wire)."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    server_id, _ = await _create_draft_with_attachments(
        _client(client),
        drafts,
        _attachment_add(
            "img",
            "photo.jpg",
            b"\xff\xd8\xffJFIF",
            content_type="image/jpeg",
            content_id="febc806d-5c32@phone",
            content_location="http://example.test/photo.jpg",
            inline="",  # the empty <airsyncbase:IsInline/>
        ),
        _attachment_add("file", "notes.txt", b"n", content_id="<wrapped@phone>", inline="0"),
    )

    inline, plain = _rows(factory, server_id)
    assert inline.is_inline and inline.content_id == "febc806d-5c32@phone"
    assert inline.content_location == "http://example.test/photo.jpg"
    assert not plain.is_inline and plain.content_id == "wrapped@phone"  # brackets are not the id
    part, other = _mime_parts(factory, server_id)
    assert part.get_content_disposition() == "inline"
    assert part["Content-ID"] == "<febc806d-5c32@phone>"
    assert part["Content-Location"] == "http://example.test/photo.jpg"
    assert other.get_content_disposition() == "attachment"


async def test_draft_add_embedded_message_attachment(eas: Fixture) -> None:
    """Method 5 ([MS-ASEMAIL] 4.4): the Content is a whole message, sent with no ContentType; it is
    stored as message/rfc822 and keeps its bytes."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eml = b"Subject: Test email\r\nFrom: z@corp.example\r\n\r\nforwarded body\r\n"
    server_id, add = await _create_draft_with_attachments(
        _client(client),
        drafts,
        _attachment_add("eml", "EmailAttachment450.eml", eml, content_type=None, method="5"),
    )
    (row,) = _rows(factory, server_id)
    assert (row.name, row.content_type, row.content) == (
        "EmailAttachment450.eml",
        "message/rfc822",
        eml,
    )
    assert set(_acknowledged(add)) == {"eml"}


async def test_draft_add_inline_string_content_is_base64(eas: Fixture) -> None:
    """The XML form of a byte array is base64 text, so a Content sent as an inline string (not
    OPAQUE) is decoded; line-wrapped base64 is fine."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    encoded = base64.b64encode(b"decoded from text").decode("ascii")
    server_id, _ = await _create_draft_with_attachments(
        _client(client),
        drafts,
        _attachment_add("t", "t.dat", encoded[:8] + "\n" + encoded[8:], content_type=None),
    )
    (row,) = _rows(factory, server_id)
    assert row.content == b"decoded from text"
    assert row.content_type == "application/octet-stream"  # no ContentType, no known extension


async def test_draft_add_guesses_missing_content_type_and_refuses_multipart(eas: Fixture) -> None:
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    server_id, _ = await _create_draft_with_attachments(
        _client(client),
        drafts,
        _attachment_add("g", "report.pdf", b"%PDF-", content_type=None),
        _attachment_add("m", "nested.bin", b"x", content_type="multipart/mixed; boundary=zz"),
        _attachment_add("p", "params.txt", b"y", content_type="Text/Plain; charset=utf-8"),
    )
    rows = _rows(factory, server_id)
    assert [r.content_type for r in rows] == [
        "application/pdf",
        "application/octet-stream",
        "text/plain",
    ]
    # The rows and the MIME parts agree one-to-one even for the hostile multipart type.
    assert len(_mime_parts(factory, server_id)) == 3


async def test_draft_with_an_attached_invite_stays_a_plain_note(eas: Fixture) -> None:
    """An .ics the user attaches to a draft (METHOD:REQUEST and all) is just a file: the draft is
    not classed as a meeting request, so it stays editable by later Changes."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    invite = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\nPRODID:-//x//EN\r\n"
        b"BEGIN:VEVENT\r\nUID:abc\r\nDTSTAMP:20260801T080000Z\r\nDTSTART:20260901T090000Z\r\n"
        b"DTEND:20260901T100000Z\r\nSUMMARY:Lunch\r\nORGANIZER:mailto:bob@corp.example\r\n"
        b"ATTENDEE:mailto:alice@example.com\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    server_id, _ = await _create_draft_with_attachments(
        eas_client,
        drafts,
        _attachment_add("ics", "lunch.ics", invite, content_type="text/calendar"),
    )
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        assert item.message_class == "IPM.Note" and list(item.properties) == []

    app = _draft_app(subject="Lunch?", body="See the invite.")
    app.add(_attachments(_attachment_add("pdf", "menu.pdf", b"%PDF-")))
    await _change(eas_client, drafts, server_id, app)
    assert [r.name for r in _rows(factory, server_id)] == ["lunch.ics", "menu.pdf"]
    accept_change_ack_xsd_gap()


@pytest.mark.parametrize(
    "bad",
    [
        _attachment_add("bad", "a.txt", "***not base64***"),
        _attachment_add("bad", "evil\r\nBcc: x@evil.example", b"x"),
        _attachment_add("bad", "a.txt", b"x", content_id="id\r\nX-Evil: 1"),
        _attachment_add("bad", "a.txt", b"x", content_location="http://x/\nX-Evil: 1"),
    ],
    ids=["undecodable-content", "name-injection", "contentid-injection", "location-injection"],
)
async def test_draft_add_malformed_attachment_is_status6_and_creates_nothing(
    eas: Fixture, bad: Element
) -> None:
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    key = await _prime(eas_client, drafts)
    app = _draft_app()
    app.add(_attachments(_attachment_add("ok", "fine.txt", b"fine"), bad))

    add = await _add(eas_client, drafts, key, app, "bad-att")

    assert _text(add, "Status") == "6"
    assert add.find("ServerId") is None and add.find("ApplicationData") is None
    with session_scope(factory) as session:
        assert session.scalar(select(Item)) is None


async def test_draft_add_with_send_and_attachments_is_still_status6(eas: Fixture) -> None:
    """email2:Send over Sync stays declined (Status 6) even when the draft carries attachments."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    key = await _prime(eas_client, drafts)
    app = _draft_app(send=True)
    app.add(_attachments(_attachment_add("s", "a.txt", b"a")))

    add = await _add(eas_client, drafts, key, app, "send-att")

    assert _text(add, "Status") == "6"
    with session_scope(factory) as session:
        assert session.scalar(select(Item)) is None


async def test_draft_add_retransmit_does_not_duplicate_attachments(eas: Fixture) -> None:
    """A re-presented Add (same ClientId) is the ClientId dedupe path: the original ServerId, no
    second draft, no second set of attachments."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, _ = await _create_draft_with_attachments(
        eas_client, drafts, _attachment_add("a", "a.txt", b"a"), cid="same-add"
    )
    app = _draft_app()
    app.add(_attachments(_attachment_add("a", "a.txt", b"a")))
    key = await _prime(eas_client, drafts)
    again = await _add(eas_client, drafts, key, app, "same-add")

    assert _text(again, "ServerId") == server_id and _text(again, "Status") == "1"
    assert [r.name for r in _rows(factory, server_id)] == ["a.txt"]
    with session_scope(factory) as session:
        assert len(session.scalars(select(Item)).all()) == 1


def _attachment_records(factory: sessionmaker[Session]) -> list[tuple[str, str, int]]:
    """The replay records of draft attachments: (collection_key, ClientId, ordinal)."""
    with session_scope(factory) as session:
        return sorted(
            (row.collection_key, row.client_id, row.server_mid)
            for row in session.scalars(select(SyncClientAdd))
            if ":att:" in row.collection_key
        )


async def test_draft_add_retransmit_returns_the_original_file_references(eas: Fixture) -> None:
    """A retransmitted Add (same SyncKey, same ClientIds) is answered exactly as the original was:
    the same ServerId and the same ClientId -> FileReference pairs, and still one draft with its
    two attachments — so a phone whose first answer was lost can still fetch or remove them."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    key = await _prime(eas_client, drafts)
    app = _draft_app()
    app.add(
        _attachments(_attachment_add("a", "a.txt", b"AAA"), _attachment_add("b", "b.txt", b"BBB"))
    )
    first = await _add(eas_client, drafts, key, app, "lost-answer")
    original = _acknowledged(first)

    replay = await _add(eas_client, drafts, key, app, "lost-answer")

    assert [c.tag for c in replay.children] == ["ClientId", "ServerId", "Status", "ApplicationData"]
    assert _text(replay, "ServerId") == _text(first, "ServerId") and _text(replay, "Status") == "1"
    assert _acknowledged(replay) == original
    assert [(r.attach_number, r.name) for r in _rows(factory, _text(first, "ServerId"))] == [
        (0, "a.txt"),
        (1, "b.txt"),
    ]
    assert _attachment_records(factory) == [
        (f"{drafts}:att:{_text(first, 'ServerId')}", "a", 0),
        (f"{drafts}:att:{_text(first, 'ServerId')}", "b", 1),
    ]
    with session_scope(factory) as session:
        assert len(session.scalars(select(Item)).all()) == 1
    fetch = await eas_client.fetch_attachment(_acknowledged(replay)["b"])
    assert base64.b64decode(_text(_child(fetch, "Properties"), "Data")) == b"BBB"


async def test_draft_change_replayed_with_a_stale_sync_key_adds_the_file_once(
    eas: Fixture,
) -> None:
    """The same Change presented twice with the same (now stale) SyncKey: the file is attached
    once, the replay is answered with the original FileReference, and the MIME holds it once."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, _ = await _create_draft_with_attachments(
        eas_client, drafts, _attachment_add("one", "one.txt", b"first")
    )
    key = await _prime(eas_client, drafts)
    app = _draft_app(subject="Revised", body="Two files.")
    app.add(_attachments(_attachment_add("two", "two.txt", b"second")))

    first = await _change(eas_client, drafts, server_id, app, key)
    replay = await _change(eas_client, drafts, server_id, app, key)

    original = _acknowledged(_child(first, "Responses", "Change"))
    assert set(original) == {"two"}
    assert _acknowledged(_child(replay, "Responses", "Change")) == original
    assert [(r.attach_number, r.name, r.content) for r in _rows(factory, server_id)] == [
        (0, "one.txt", b"first"),
        (1, "two.txt", b"second"),
    ]
    assert [p.get_filename() for p in _mime_parts(factory, server_id)] == ["one.txt", "two.txt"]
    assert original["two"] == f"{server_id}:1"
    accept_change_ack_xsd_gap()


async def test_draft_attachments_only_change_replayed_adds_the_file_once(eas: Fixture) -> None:
    """The same replay on the no-Body path: nothing is recomposed or bumped the second time."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, _ = await _create_draft_with_attachments(
        eas_client, drafts, _attachment_add("one", "one.txt", b"first")
    )
    key = await _prime(eas_client, drafts)
    app = Element("AirSync", "ApplicationData")
    app.add(_attachments(_attachment_add("two", "two.txt", b"second")))

    first = await _change(eas_client, drafts, server_id, app, key)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        change_number = item.change_number
    replay = await _change(eas_client, drafts, server_id, app, key)

    assert _acknowledged(_child(replay, "Responses", "Change")) == _acknowledged(
        _child(first, "Responses", "Change")
    )
    assert [r.name for r in _rows(factory, server_id)] == ["one.txt", "two.txt"]
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None and item.change_number == change_number
    accept_change_ack_xsd_gap()


async def test_draft_change_with_a_new_client_id_still_adds(eas: Fixture) -> None:
    """Only a ClientId the server has seen on THIS draft is a replay: a new one on a later Change
    attaches, and the same ClientId on another draft is that draft's own attachment."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, _ = await _create_draft_with_attachments(
        eas_client, drafts, _attachment_add("a", "a.txt", b"a")
    )
    other_id, _ = await _create_draft_with_attachments(
        eas_client, drafts, _attachment_add("a", "other-a.txt", b"oa"), cid="other-draft"
    )
    refs: dict[str, str] = {}
    for client_id, name, data in (("b", "b.txt", b"b"), ("c", "c.txt", b"c")):
        app = _draft_app(body=f"Adding {name}.")
        app.add(_attachments(_attachment_add(client_id, name, data)))
        collection = await _change(eas_client, drafts, server_id, app)
        refs.update(_acknowledged(_child(collection, "Responses", "Change")))
    app = _draft_app(body="Adding the other draft's b.")
    app.add(_attachments(_attachment_add("b", "other-b.txt", b"ob")))
    other_change = await _change(eas_client, drafts, other_id, app)

    assert [r.name for r in _rows(factory, server_id)] == ["a.txt", "b.txt", "c.txt"]
    assert refs == {"b": f"{server_id}:1", "c": f"{server_id}:2"}
    assert [r.name for r in _rows(factory, other_id)] == ["other-a.txt", "other-b.txt"]
    assert _acknowledged(_child(other_change, "Responses", "Change")) == {"b": f"{other_id}:1"}
    accept_change_ack_xsd_gap()


async def test_draft_change_overlapping_replay_is_arbitrated_by_the_record(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two copies of one Change can both read "not seen yet": the unique record arbitrates. The
    loser's duplicate attachment is rolled back with its failed recording and the Change runs
    again, now seeing the winner's — one attachment, the winner's reference."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, _ = await _create_draft_with_attachments(
        eas_client, drafts, _attachment_add("one", "one.txt", b"first")
    )
    with session_scope(factory) as session:  # the winner's copy has already recorded "two"
        device = session.scalar(select(Device))
        assert device is not None
        session.add(
            SyncClientAdd(
                device_id=device.id,
                collection_key=f"{drafts}:att:{server_id}",
                client_id="two",
                server_mid=1,
            )
        )
    real = sync_module._seen_attachments
    reads: list[dict[str, int]] = []

    def stale_first_read(
        ctx: EasContext, folder: Folder, mid: int, client_ids: Sequence[str]
    ) -> dict[str, int]:
        found = {} if not reads else real(ctx, folder, mid, client_ids)
        reads.append(found)
        return found

    monkeypatch.setattr(sync_module, "_seen_attachments", stale_first_read)
    app = _draft_app(body="Overlap.")
    app.add(_attachments(_attachment_add("two", "two.txt", b"second")))

    collection = await _change(eas_client, drafts, server_id, app)

    assert reads == [{}, {"two": 1}]  # the first attempt read stale, the retry saw the record
    assert _acknowledged(_child(collection, "Responses", "Change")) == {"two": f"{server_id}:1"}
    assert [r.name for r in _rows(factory, server_id)] == ["one.txt"]  # no duplicate was kept
    accept_change_ack_xsd_gap()


async def test_draft_add_with_a_repeated_attachment_client_id_is_status6(eas: Fixture) -> None:
    """A ClientId names one attachment: two Adds sharing one are malformed, and nothing is made."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    key = await _prime(eas_client, drafts)
    app = _draft_app()
    app.add(
        _attachments(_attachment_add("dup", "a.txt", b"a"), _attachment_add("dup", "b.txt", b"b"))
    )

    add = await _add(eas_client, drafts, key, app, "dup-ids")

    assert _text(add, "Status") == "6"
    with session_scope(factory) as session:
        assert session.scalar(select(Item)) is None
    assert _attachment_records(factory) == []


async def test_draft_change_adds_attachment_and_keeps_the_earlier_one(eas: Fixture) -> None:
    """add-then-change: a Change that attaches another file leaves the first untouched (Attachments
    Add/Delete are deltas, not a snapshot), answers with the new FileReference, and the MIME has
    both."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, add = await _create_draft_with_attachments(
        eas_client, drafts, _attachment_add("one", "one.txt", b"first")
    )
    first_ref = _acknowledged(add)["one"]

    app = _draft_app(subject="Revised", body="Now with two files.")
    app.add(_attachments(_attachment_add("two", "two.txt", b"second")))
    collection = await _change(eas_client, drafts, server_id, app)

    change = _child(collection, "Responses", "Change")
    assert [c.tag for c in change.children] == ["ServerId", "Status", "ApplicationData"]
    assert _text(change, "ServerId") == server_id and _text(change, "Status") == "1"
    acks = _acknowledged(change)
    assert set(acks) == {"two"} and acks["two"] != first_ref
    assert [(r.attach_number, r.name, r.content) for r in _rows(factory, server_id)] == [
        (0, "one.txt", b"first"),
        (1, "two.txt", b"second"),
    ]
    assert [p.get_filename() for p in _mime_parts(factory, server_id)] == ["one.txt", "two.txt"]
    fetch = await eas_client.fetch_attachment(acks["two"])
    assert base64.b64decode(_text(_child(fetch, "Properties"), "Data")) == b"second"
    accept_change_ack_xsd_gap()


async def test_draft_change_without_attachments_keeps_them(eas: Fixture) -> None:
    """The commonest edit: the user fixes the subject; the Change carries no Attachments and no
    attachment is lost (from the rows or from the rebuilt MIME)."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, add = await _create_draft_with_attachments(
        eas_client,
        drafts,
        _attachment_add("a", "a.txt", b"AAA"),
        _attachment_add("b", "b.txt", b"BBB"),
    )

    collection = await _change(
        eas_client, drafts, server_id, _draft_app(subject="Typo fixed", body="Edited.")
    )

    assert collection.find("Responses") is None  # nothing to say about a plain successful Change
    assert [r.name for r in _rows(factory, server_id)] == ["a.txt", "b.txt"]
    assert [p.get_filename() for p in _mime_parts(factory, server_id)] == ["a.txt", "b.txt"]
    acks = _acknowledged(add)
    fetch = await eas_client.fetch_attachment(acks["b"])
    assert base64.b64decode(_text(_child(fetch, "Properties"), "Data")) == b"BBB"


async def test_draft_change_deletes_attachment_by_file_reference(eas: Fixture) -> None:
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, add = await _create_draft_with_attachments(
        eas_client,
        drafts,
        _attachment_add("a", "keep.txt", b"keep"),
        _attachment_add("b", "drop.txt", b"drop"),
    )
    acks = _acknowledged(add)

    app = _draft_app(body="Removed one file.")
    app.add(_attachments(_attachment_delete(acks["b"])))
    collection = await _change(eas_client, drafts, server_id, app)

    assert collection.find("Responses") is None  # a successful Delete is not answered
    assert [r.name for r in _rows(factory, server_id)] == ["keep.txt"]
    assert [p.get_filename() for p in _mime_parts(factory, server_id)] == ["keep.txt"]
    assert b"drop" not in _blob(factory, server_id)
    gone = await eas_client.fetch_attachment(acks["b"])
    assert _text(gone, "Status") == "15"  # ItemOperations: invalid attachment id
    kept = await eas_client.fetch_attachment(acks["a"])
    assert _text(kept, "Status") == "1"


async def test_draft_change_attachments_only_leaves_the_rest_of_the_draft(eas: Fixture) -> None:
    """A Change that carries just Attachments (no Body, no compose field) edits only the
    attachments: subject, recipients and body are as they were, and the Add is answered."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, add = await _create_draft_with_attachments(
        eas_client, drafts, _attachment_add("old", "old.txt", b"old")
    )
    app = Element("AirSync", "ApplicationData")
    app.add(
        _attachments(
            _attachment_delete(_acknowledged(add)["old"]),
            _attachment_add("new", "new.txt", b"new"),
        )
    )

    collection = await _change(eas_client, drafts, server_id, app)

    change = _child(collection, "Responses", "Change")
    assert set(_acknowledged(change)) == {"new"}
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        assert item.subject == "Weekend plans" and (item.body or "").startswith(
            "Let's meet Saturday"
        )
        to = [r.email_address for r in item.recipients if r.recipient_type == RecipientType.TO]
        assert to == ["alice@example.com"]
    assert [r.name for r in _rows(factory, server_id)] == ["new.txt"]
    assert [p.get_filename() for p in _mime_parts(factory, server_id)] == ["new.txt"]
    accept_change_ack_xsd_gap()


async def test_draft_change_stale_or_foreign_file_reference_deletes_nothing(eas: Fixture) -> None:
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, _ = await _create_draft_with_attachments(
        eas_client, drafts, _attachment_add("a", "a.txt", b"a")
    )
    other_id, _ = await _create_draft_with_attachments(
        eas_client, drafts, _attachment_add("o", "other.txt", b"o"), cid="other-draft"
    )
    app = _draft_app(body="Still here.")
    app.add(
        _attachments(
            _attachment_delete(f"{other_id}:0"),  # another draft's attachment
            _attachment_delete(f"{server_id}:99"),  # no such ordinal
            _attachment_delete("garbage"),
            _attachment_delete("1:2:3"),
        )
    )

    collection = await _change(eas_client, drafts, server_id, app)

    assert collection.find("Responses") is None
    assert [r.name for r in _rows(factory, server_id)] == ["a.txt"]
    assert [r.name for r in _rows(factory, other_id)] == ["other.txt"]


async def test_draft_change_with_only_stale_deletes_leaves_the_draft_untouched(
    eas: Fixture,
) -> None:
    """A Change whose every Delete names nothing that is there recomposes nothing: the draft's
    bytes and its change number are as they were."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, _ = await _create_draft_with_attachments(
        eas_client, drafts, _attachment_add("a", "a.txt", b"a")
    )
    before = _blob(factory, server_id)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        change_number = item.change_number
    app = Element("AirSync", "ApplicationData")
    app.add(_attachments(_attachment_delete(f"{server_id}:42")))

    collection = await _change(eas_client, drafts, server_id, app)

    assert collection.find("Responses") is None
    assert _blob(factory, server_id) == before
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None and item.change_number == change_number


async def test_draft_change_malformed_attachment_is_status6_and_changes_nothing(
    eas: Fixture,
) -> None:
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, _ = await _create_draft_with_attachments(
        eas_client, drafts, _attachment_add("a", "a.txt", b"a")
    )
    before = _blob(factory, server_id)
    app = _draft_app(subject="Must not land", body="Must not land.")
    app.add(_attachments(_attachment_add("bad", "b.txt", "***not base64***")))

    collection = await _change(eas_client, drafts, server_id, app)

    change = _child(collection, "Responses", "Change")
    assert _text(change, "Status") == "6" and change.find("ApplicationData") is None
    assert _blob(factory, server_id) == before
    assert [r.name for r in _rows(factory, server_id)] == ["a.txt"]


async def test_non_drafts_add_with_attachments_is_status6(eas: Fixture) -> None:
    """Only Drafts composes: an Inbox Add carrying Attachments draws the usual Status 6
    (MSASCMD_S19_TC25 shape) and creates nothing."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = _client(client)
    key = await _prime(eas_client, inbox)

    app = _draft_app()
    app.add(_attachments(_attachment_add("i", "a.txt", b"a")))
    add = await _add(eas_client, inbox, key, app, "inbox-att")

    assert _text(add, "Status") == "6"
    assert add.find("ApplicationData") is None
    with session_scope(factory) as session:
        assert session.scalar(select(Item)) is None


async def test_non_drafts_change_with_attachments_applies_only_the_metadata(eas: Fixture) -> None:
    """Outside Drafts a Change is Read/Flag/Categories only ([MS-ASCMD] 2.2.3.24): Attachments in it
    are not applied (no row, no MIME change) and draw no acknowledgement."""
    factory, client = eas
    inbox = _fid(factory, SpecialFolder.INBOX)
    msg = EmailMessage()
    msg["From"] = "Ext Sender <ext@example.net>"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "Inbound"
    msg.set_content("hi")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        server_id = str(deliver(session, mailbox, msg.as_bytes()).mid)
    before = _blob(factory, server_id)
    eas_client = _client(client)

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Email", "Read", text="1"))
    app.add(_attachments(_attachment_add("x", "x.txt", b"x")))
    collection = await _change(eas_client, inbox, server_id, app)

    assert collection.find("Responses") is None
    assert _rows(factory, server_id) == [] and _blob(factory, server_id) == before
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None and item.is_read is True


async def test_ews_getitem_shows_the_draft_attachments_and_their_bytes(eas: Fixture) -> None:
    """What macOS Mail reads: GetItem on the draft lists the attachments with filename, content
    type, size, inline flag and ContentId; GetAttachment returns the bytes; MimeContent carries
    them. After the phone deletes one, EWS no longer shows it."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, add = await _create_draft_with_attachments(
        eas_client,
        drafts,
        _attachment_add("doc", "plan.pdf", b"%PDF-1.4 plan", content_type="application/pdf"),
        _attachment_add(
            "img", "pic.png", b"\x89PNG", content_type="image/png", content_id="pic@x", inline=""
        ),
    )
    item_id = _item_id(factory, server_id)

    async with _ews(factory) as ews_client:
        (message,) = await ews_client.get_item(item_id, include_mime=True)
        files = message.findall(f".//{{{NS_T}}}Attachments/{{{NS_T}}}FileAttachment")
        listed = {
            f.findtext(f"{{{NS_T}}}Name"): (
                f.findtext(f"{{{NS_T}}}ContentType"),
                f.findtext(f"{{{NS_T}}}Size"),
                f.findtext(f"{{{NS_T}}}IsInline"),
                f.findtext(f"{{{NS_T}}}ContentId"),
            )
            for f in files
        }
        assert listed == {
            "plan.pdf": ("application/pdf", "13", "false", None),
            "pic.png": ("image/png", "4", "true", "pic@x"),
        }
        mime_el = message.find(f".//{{{NS_T}}}MimeContent")
        assert mime_el is not None and mime_el.text
        mime = message_from_bytes(base64.b64decode(mime_el.text), policy=default_policy)
        assert sorted(p.get_filename() for p in mime.iter_attachments()) == ["pic.png", "plan.pdf"]
        (pdf_node,) = [f for f in files if f.findtext(f"{{{NS_T}}}Name") == "plan.pdf"]
        pdf_id_el = pdf_node.find(f"{{{NS_T}}}AttachmentId")
        assert pdf_id_el is not None
        pdf_id = pdf_id_el.get("Id") or ""
        (got,) = await ews_client.get_attachment(pdf_id)
        content = got.find(f".//{{{NS_T}}}Content")
        assert content is not None and base64.b64decode(content.text or "") == b"%PDF-1.4 plan"

        app = _draft_app(body="Dropped the PDF.")
        app.add(_attachments(_attachment_delete(_acknowledged(add)["doc"])))
        await _change(eas_client, drafts, server_id, app)
        (after,) = await ews_client.get_item(item_id)
        names = [
            f.findtext(f"{{{NS_T}}}Name")
            for f in after.findall(f".//{{{NS_T}}}Attachments/{{{NS_T}}}FileAttachment")
        ]
        assert names == ["pic.png"]


async def test_ews_senditem_relays_sync_added_attachments_exactly_once(eas: Fixture) -> None:
    """SendItem recomposes from the stored MIME plus any rows beyond what the MIME already holds;
    a draft whose attachments came over Sync (rows AND MIME) must not be relayed with them twice,
    and one that EWS adds to afterwards gets only the new one appended."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id, _ = await _create_draft_with_attachments(
        eas_client,
        drafts,
        _attachment_add("a", "a.txt", b"AAA"),
        _attachment_add(
            "p", "p.png", b"PNG", content_type="image/png", content_id="p@x", inline=""
        ),
    )
    item_id = _item_id(factory, server_id)

    async with _ews(factory) as ews_client:
        (created,) = await ews_client.create_attachment(item_id, "late.txt", "text/plain", b"LATE")
        assert created.get("ResponseClass") == "Success"
        (resp,) = await ews_client.send_item(item_id)
        assert resp.get("ResponseClass") == "Success"

    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        # The draft is addressed to Alice herself, so nothing is relayed: the row is the record of
        # the send and holds no copy of the message. The message that
        # went out is the one delivered to her Inbox.
        assert message.mime_blob == b""
        inbox = session.scalar(
            select(Folder.id).where(Folder.special_role == SpecialFolder.INBOX.value)
        )
        delivered = session.scalar(
            select(Item).where(Item.folder_id == inbox, Item.subject == "Weekend plans")
        )
        assert delivered is not None and delivered.mime_blob is not None
        sent = message_from_bytes(delivered.mime_blob, policy=default_policy)
        assert isinstance(sent, EmailMessage)
        names = [p.get_filename() for p in sent.iter_attachments()]
        assert sorted(n for n in names if n) == ["a.txt", "late.txt", "p.png"]
        assert len(names) == 3


async def test_ews_attached_draft_keeps_attachment_over_eas_change(eas: Fixture) -> None:
    """A draft whose attachment lives only as an Attachment row (the EWS
    CreateAttachment shape) keeps that attachment in the recomposed MIME after an
    EAS compose Change — compose_from_store re-appends the stored rows."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id = await _create_draft(
        eas_client, drafts, "draft-att", _draft_app(to="R <r@corp.example>")
    )

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None
        item.attachments.append(
            Attachment(
                name="report.pdf",
                content_type="application/pdf",
                content=b"%PDF-1.4 fake",
                size=12,
                attach_number=0,
            )
        )
        session.flush()

    await _change(
        eas_client,
        drafts,
        server_id,
        _draft_app(to="R <r@corp.example>", body="With the report attached."),
    )
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(server_id)))
        assert item is not None and item.mime_blob is not None
        parsed = message_from_bytes(item.mime_blob, policy=default_policy)
        filenames = [part.get_filename() for part in parsed.iter_attachments()]
        assert "report.pdf" in filenames


# --------------------------------------------------------------------------- #
# Item 09 — draft serialization riders + cross-protocol render proof
# --------------------------------------------------------------------------- #


async def test_draft_serializes_with_isdraft_and_bcc_over_eas(eas: Fixture) -> None:
    """A Drafts-role item serializes email2:IsDraft=1 and its Bcc (the composer's
    own copy); a delivered Inbox message emits no IsDraft."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    await _create_draft(
        eas_client,
        drafts,
        "isdraft",
        _draft_app(to="Bob <bob@corp.example>", bcc="Dave <dave@corp.example>"),
    )
    key = await _prime(eas_client, drafts)
    app = _child(
        await eas_client.sync(drafts, key, body_type=1), "Commands", "Add", "ApplicationData"
    )
    assert _text(app, "IsDraft") == "1"
    assert "dave@corp.example" in _text(app, "Bcc")

    # A delivered Inbox message is not a draft -> no IsDraft rider.
    inbox = _fid(factory, SpecialFolder.INBOX)
    msg = EmailMessage()
    msg["From"] = "Ext Sender <ext@example.net>"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "Inbound"
    msg.set_content("hi")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, msg.as_bytes())
    ikey = await _prime(eas_client, inbox)
    iapp = _child(
        await eas_client.sync(inbox, ikey, body_type=1), "Commands", "Add", "ApplicationData"
    )
    assert iapp.find("IsDraft") is None


async def test_eas_draft_renders_over_ews_getitem_mimecontent(eas: Fixture) -> None:
    """After an EAS Sync-Add draft, EWS GetItem(IncludeMimeContent=true) returns
    t:MimeContent whose bytes carry the real To/Subject/body (not a degraded
    synthesis)."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id = await _create_draft(
        eas_client, drafts, "xproto-ews", _draft_app(to="Bob <bob@corp.example>", body="Full body.")
    )
    item_id = _item_id(factory, server_id)

    async with _ews(factory) as ews_client:
        (msg,) = await ews_client.get_item(item_id, include_mime=True)
        assert msg.get("ResponseClass") == "Success"
        mime_el = msg.find(f".//{{{NS_T}}}MimeContent")
        assert mime_el is not None and mime_el.text
        raw = base64.b64decode(mime_el.text)
    parsed = message_from_bytes(raw, policy=default_policy)
    assert "bob@corp.example" in parsed["To"]
    assert parsed["Subject"] == "Weekend plans"
    assert "Full body." in parsed.get_content()


async def test_eas_draft_sends_over_ews_senditem(eas: Fixture) -> None:
    """EWS SendItem submits an EAS-created draft successfully (the blob path) and
    consumes the draft."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id = await _create_draft(
        eas_client, drafts, "xproto-send", _draft_app(to="Bob <bob@corp.example>")
    )
    item_id = _item_id(factory, server_id)

    async with _ews(factory) as ews_client:
        (resp,) = await ews_client.send_item(item_id)
        assert resp.get("ResponseClass") == "Success"
    with session_scope(factory) as session:  # SendItem consumes the draft
        assert session.scalar(select(Item).where(Item.mid == int(server_id))) is None


async def test_eas_bcc_draft_sends_over_ews_senditem_delivers_bcc(eas: Fixture) -> None:
    """The stored draft's BCC row reaches RCPT TO. The rows-only
    contract keeps Bcc out of the composed blob, so SendItem's envelope is the
    blob headers unioned with the recipient rows — while the queued wire MIME
    still carries no Bcc header (submission strips it either way)."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id = await _create_draft(
        eas_client,
        drafts,
        "xproto-bcc-send",
        _draft_app(to="Bob <bob@corp.example>", bcc="Dave <dave@corp.example>"),
    )
    item_id = _item_id(factory, server_id)

    async with _ews(factory) as ews_client:
        (resp,) = await ews_client.send_item(item_id)
        assert resp.get("ResponseClass") == "Success"
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        # Header-derived order (To) first, then the rows-only BCC addition.
        assert json.loads(message.envelope_to) == ["bob@corp.example", "dave@corp.example"]
        # Wire privacy is submission's job and survives: no Bcc header queued.
        parsed = message_from_bytes(message.mime_blob, policy=default_policy)
        assert parsed["Bcc"] is None
        # Sending still consumes the draft.
        assert session.scalar(select(Item).where(Item.mid == int(server_id))) is None


async def test_bccless_draft_senditem_envelope_unchanged(eas: Fixture) -> None:
    """Invariant: for a duplicate-free To/Cc-only draft (no BCC
    rows) the union envelope is exactly the header-derived list submit would
    have computed on its own — byte-identical behavior for Bcc-less drafts."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    eas_client = _client(client)
    server_id = await _create_draft(
        eas_client,
        drafts,
        "xproto-nobcc-send",
        _draft_app(to="Bob <bob@corp.example>", cc="Carol <carol@corp.example>"),
    )
    item_id = _item_id(factory, server_id)

    async with _ews(factory) as ews_client:
        (resp,) = await ews_client.send_item(item_id)
        assert resp.get("ResponseClass") == "Success"
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None
        assert json.loads(message.envelope_to) == ["bob@corp.example", "carol@corp.example"]


async def test_ews_saveonly_draft_serializes_over_eas_with_isdraft_and_bcc(eas: Fixture) -> None:
    """Converse parity: an EWS CreateItem(SaveOnly) draft carrying a Bcc syncs
    down over EAS with IsDraft=1 and its Bcc visible (composer's own copy)."""
    factory, client = eas
    drafts = _fid(factory, SpecialFolder.DRAFTS)
    async with _ews(factory) as ews_client:
        (created,) = await ews_client.create_item(
            "SaveOnly",
            subject="From EWS",
            body="Composed in Outlook.",
            to=["bob@corp.example"],
            cc=["carol@corp.example"],
            bcc=["dave@corp.example"],
            saved_folder="drafts",
        )
        assert created.get("ResponseClass") == "Success"

    eas_client = _client(client)
    key = await _prime(eas_client, drafts)
    app = _child(
        await eas_client.sync(drafts, key, body_type=1), "Commands", "Add", "ApplicationData"
    )
    assert _text(app, "Subject") == "From EWS"
    assert _text(app, "IsDraft") == "1"
    assert "dave@corp.example" in _text(app, "Bcc")
