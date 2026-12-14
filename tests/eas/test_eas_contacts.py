"""Contacts-class Sync behavior ([MS-ASCNTC]) — mirrors of the MS-ASCNTC S01 cases.

Pins the container + validation behavior the Contacts work package adds on top
of the flat scalar surface: Categories/Children round-trip alongside Contacts2
scalars (S01_TC01), a Picture over 48 KB drawing per-command Status 6
(S01_TC05/R384), the containers being preserved through an AssistantName-only
Change primed with airsync:Supported (S01_TC02/R177/R188), up to 300
Category/Child children (S01_TC06/TC07), and Body truncation honoring
TruncationSize (S01_TC08/TC09). Scalar ghosting itself is covered in
test_flat_ghosting.py. The final two tests are cross-protocol: a Picture
set over EAS Sync Add reads back over EWS as the synthetic
contact-photo bridge (``t:HasPicture`` + ``t:FileAttachment/@IsContactPhoto``),
and the reverse — a photo written over EWS CreateAttachment reads
back as EAS Sync's Picture element. See test_ews_contact_photo.py
for the EWS-only cases of both directions.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element as EwsElement
from xml.sax.saxutils import quoteattr

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Folder,
    Item,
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


def _contacts_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.CONTACTS.value
            )
        )
        assert fid is not None
        return str(fid)


async def _client(fixture: Fixture) -> tuple[EasClient, str]:
    factory, http = fixture
    return EasClient(http, username="alice@example.com", password="pw"), _contacts_fid(factory)


def _container(
    app: Element, ns: str, container_tag: str, child_tag: str, values: list[str]
) -> None:
    node = app.add(Element(ns, container_tag))
    for value in values:
        node.add(Element(ns, child_tag, text=value))


async def _read_contact(eas_client: EasClient, fid: str, body_type: int = 1) -> Element:
    primed = await eas_client.sync(fid, "0")
    listed = await eas_client.sync(fid, _text(primed, "SyncKey"), body_type=body_type)
    return _child(listed, "Commands", "Add", "ApplicationData")


def _change_status(collection: Element) -> str | None:
    """The Responses/Change/Status text for a Sync's Collection, or None when
    the Change succeeded. A successful Change gets no Responses entry at
    all — only a failure does (the unknown-ServerId Change shape,
    [MS-ASCMD] R4447, and the same shape :class:`UnsupportedChangeError`
    draws) — so ``None`` here means accepted, never "unknown"."""
    responses = collection.find("Responses")
    if responses is None:
        return None
    change = responses.find("Change")
    if change is None:
        return None
    status = change.find("Status")
    return status.text if status is not None else None


async def _add_photo_contact(
    eas_client: EasClient, fid: str, key: str, client_id: str, file_as: str, picture: str
) -> tuple[str, str]:
    """Add a contact carrying ``picture`` as its Picture; return
    ``(server_id, next_sync_key)``."""
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Contacts", "FileAs", text=file_as))
    app.add(Element("Contacts", "Picture", text=picture))
    result = await eas_client.sync_add(fid, key, client_id, app)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    return server_id, _text(result, "SyncKey")


def _picture_change_commands(server_id: str, *fields: Element) -> Element:
    """A ``Commands/Change`` carrying ``fields`` under ApplicationData for
    ``server_id`` — ``fields`` may be empty to omit Picture entirely
    (the ghosting case)."""
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    changed = change.add(Element("AirSync", "ApplicationData"))
    for field in fields:
        changed.add(field)
    return commands


async def test_add_contact_round_trips_containers_and_contacts2(eas: Fixture) -> None:
    """S01_TC01: scalars from both the Contacts and Contacts2 code pages, the
    Categories and Children containers, and Body all round-trip."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Contacts", "FileAs", text="Carol Jones"))
    app.add(Element("Contacts", "FirstName", text="Carol"))
    app.add(Element("Contacts", "RadioPhoneNumber", text="555-0100"))
    app.add(Element("Contacts2", "AccountName", text="Contact1"))
    app.add(Element("Contacts2", "IMAddress", text="carol@im.example"))
    body = app.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "Data", text="notes for carol"))
    _container(app, "Contacts", "Categories", "Category", ["work", "vip"])
    _container(app, "Contacts", "Children", "Child", ["Sam"])

    result = await eas_client.sync_add(fid, key, "cli-c1", app)
    assert _text(_child(result, "Responses", "Add"), "Status") == "1"

    data = await _read_contact(eas_client, fid)
    assert _text(data, "FileAs") == "Carol Jones"
    assert _text(data, "RadioPhoneNumber") == "555-0100"
    assert _text(data, "AccountName") == "Contact1"  # Contacts2 code page
    assert _text(data, "IMAddress") == "carol@im.example"
    assert _text(_child(data, "Body"), "Data").strip() == "notes for carol"
    assert [c.text for c in _child(data, "Categories").children if c.tag == "Category"] == [
        "work",
        "vip",
    ]
    assert [c.text for c in _child(data, "Children").children if c.tag == "Child"] == ["Sam"]


async def test_add_contact_picture_over_48kb_status_6(eas: Fixture) -> None:
    """S01_TC05/R384: a Picture over 48 KB of base64 content fails the Add with
    per-command Status 6; a small Picture is accepted."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    big = Element("AirSync", "ApplicationData")
    big.add(Element("Contacts", "FileAs", text="Big"))
    big.add(Element("Contacts", "Picture", text="A" * (48 * 1024 + 1)))
    result = await eas_client.sync_add(fid, key, "cli-c2", big)
    assert _text(_child(result, "Responses", "Add"), "Status") == "6"

    small = Element("AirSync", "ApplicationData")
    small.add(Element("Contacts", "FileAs", text="Small"))
    small.add(Element("Contacts", "Picture", text="aW1hZ2UtYnl0ZXM="))
    result = await eas_client.sync_add(fid, key, "cli-c3", small)
    assert _text(_child(result, "Responses", "Add"), "Status") == "1"


async def test_add_contact_picture_invalid_base64_status_6(eas: Fixture) -> None:
    """Fix #4: a Picture under the 48 KB cap but not valid base64 (e.g. "abc")
    must draw the same per-command Status 6 as an oversized one — storing it
    verbatim would make the EWS read bridge
    (:mod:`pyexchangeserver.ews.serializers`, which shares this bag byte-for-
    byte) raise binascii.Error on every later GetItem/FindItem."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    bad = Element("AirSync", "ApplicationData")
    bad.add(Element("Contacts", "FileAs", text="Bad"))
    bad.add(Element("Contacts", "Picture", text="abc"))
    result = await eas_client.sync_add(fid, key, "cli-c2b", bad)
    assert _text(_child(result, "Responses", "Add"), "Status") == "6"

    # And confirmed not stored at all — mirrors the oversized-Picture guard.
    factory, _http = eas
    with session_scope(factory) as session:
        assert session.scalar(select(Item).where(Item.message_class == "IPM.Contact")) is None


async def test_add_contact_picture_bad_base64_status_6(eas: Fixture) -> None:
    """The Picture create guard also rejects a small-enough-but-not-valid
    base64 payload with per-command Status 6 — the same check EWS
    CreateAttachment's ``_store_contact_photo`` applies to the shared
    ``eas:Contacts:Picture`` bag, so no client can write a value into it that
    the EWS read bridge (:func:`pyexchangeserver.ews.serializers
    ._contact_photo_file_attachment`) can't decode."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    bad = Element("AirSync", "ApplicationData")
    bad.add(Element("Contacts", "FileAs", text="Bad Picture"))
    bad.add(Element("Contacts", "Picture", text="<not&valid!base64>"))
    result = await eas_client.sync_add(fid, key, "cli-c4", bad)
    assert _text(_child(result, "Responses", "Add"), "Status") == "6"


async def test_add_contact_picture_wrapped_base64_accepted_and_normalized(eas: Fixture) -> None:
    """xs:base64Binary's lexical space permits ASCII whitespace between
    quartets (MIME's 76-column line-wrapping is a common, fully conformant
    instance), so a client wrapping its Picture payload must still succeed —
    and the value read back must be the NORMALIZED (unwrapped) form, since
    that is what gets stored (:func:`pyexchangeserver.eas.dataclasses.contacts
    .normalize_picture_base64`)."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    unwrapped = "aW1hZ2UtYnl0ZXM="
    wrapped = "aW1hZ2Ut\r\nYnl0ZXM="
    assert base64.b64decode(wrapped.replace("\r\n", "")) == base64.b64decode(unwrapped)

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Contacts", "FileAs", text="Wrapped"))
    app.add(Element("Contacts", "Picture", text=wrapped))
    result = await eas_client.sync_add(fid, key, "cli-c5", app)
    assert _text(_child(result, "Responses", "Add"), "Status") == "1"

    data = await _read_contact(eas_client, fid)
    assert _text(data, "Picture") == unwrapped


# --------------------------------------------------------------------------- #
# The Picture guard on Change, not just Add — a Change carrying <Picture>
# reaches the same shared bag through the generic FlatDataClass Change path,
# which has no field-specific validation of its own, so this guard is what
# keeps the ceiling/well-formedness checks from being bypassed on every
# SUBSEQUENT edit of an existing contact (the common case, not just Add).
# --------------------------------------------------------------------------- #


async def test_change_contact_picture_bad_base64_status_6_leaves_bag_intact(
    eas: Fixture,
) -> None:
    """A Change that CARRIES a malformed Picture is refused with per-command
    Status 6 (:class:`~pyexchangeserver.eas.dataclasses.email.UnsupportedChangeError`,
    the same contract the draft Change path uses) and the existing bag is left
    byte-identical — validated before any mutation, mirroring
    :meth:`ContactsClass.create`'s guard on Add."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    original = "aW1hZ2UtYnl0ZXM="
    server_id, key = await _add_photo_contact(eas_client, fid, key, "cli-c6", "Photo Pat", original)

    commands = _picture_change_commands(
        server_id, Element("Contacts", "Picture", text="<not&valid!base64>")
    )
    result = await eas_client.sync(fid, key, commands=commands, body_type=1)
    assert _change_status(result) == "6"

    data = await _read_contact(eas_client, fid)
    assert _text(data, "Picture") == original


async def test_change_contact_picture_over_48kb_status_6(eas: Fixture) -> None:
    """The 48 KB ceiling (R384) applies on Change exactly like Add — an
    oversized Picture Change is refused with Status 6 and the existing bag is
    left untouched."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    original = "aW1hZ2UtYnl0ZXM="
    server_id, key = await _add_photo_contact(
        eas_client, fid, key, "cli-c7", "Photo Riley", original
    )

    commands = _picture_change_commands(
        server_id, Element("Contacts", "Picture", text="A" * (48 * 1024 + 1))
    )
    result = await eas_client.sync(fid, key, commands=commands, body_type=1)
    assert _change_status(result) == "6"

    data = await _read_contact(eas_client, fid)
    assert _text(data, "Picture") == original


async def test_change_contact_picture_wrapped_base64_accepted_and_normalized(
    eas: Fixture,
) -> None:
    """A Change carrying line-wrapped (but valid) base64 Picture text is
    accepted (no per-command failure) and the NORMALIZED form is what gets
    stored — mirroring Add's :func:`normalize_picture_base64` handling."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    server_id, key = await _add_photo_contact(
        eas_client, fid, key, "cli-c8", "Photo Quinn", "aW1hZ2UtYnl0ZXM="
    )

    unwrapped = "aW1hZ2UtYnl0ZXM="
    wrapped = "aW1hZ2Ut\r\nYnl0ZXM="
    commands = _picture_change_commands(server_id, Element("Contacts", "Picture", text=wrapped))
    result = await eas_client.sync(fid, key, commands=commands, body_type=1)
    assert _change_status(result) is None  # accepted — no per-command failure

    data = await _read_contact(eas_client, fid)
    assert _text(data, "Picture") == unwrapped


async def test_change_contact_omitting_picture_keeps_existing_photo(eas: Fixture) -> None:
    """``keep_on_omit`` regression fence: a Change that OMITS ``<Picture>``
    entirely must still ghost (preserve) the existing photo untouched — the
    Change-side guard validates only when the element is actually present, so
    it must never turn an omission into a clear or a rejection."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    original = "aW1hZ2UtYnl0ZXM="
    server_id, key = await _add_photo_contact(eas_client, fid, key, "cli-c9", "Photo Sam", original)

    # Change carries only FileAs — Picture is omitted, not present-and-empty.
    commands = _picture_change_commands(
        server_id, Element("Contacts", "FileAs", text="Photo Sam Edited")
    )
    result = await eas_client.sync(fid, key, commands=commands, body_type=1)
    assert _change_status(result) is None  # accepted

    data = await _read_contact(eas_client, fid)
    assert _text(data, "FileAs") == "Photo Sam Edited"
    assert _text(data, "Picture") == original


async def test_change_contact_empty_picture_still_clears_it(eas: Fixture) -> None:
    """An explicitly empty ``<Picture/>`` remains the pre-existing "clear the
    photo" signal: the Change-side guard only validates NON-EMPTY Picture
    text, so a legitimate clear must never be rejected."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")
    server_id, key = await _add_photo_contact(
        eas_client, fid, key, "cli-c10", "Photo Tara", "aW1hZ2UtYnl0ZXM="
    )

    commands = _picture_change_commands(server_id, Element("Contacts", "Picture", text=""))
    result = await eas_client.sync(fid, key, commands=commands, body_type=1)
    assert _change_status(result) is None  # accepted, not a rejection

    data = await _read_contact(eas_client, fid)
    assert _text(data, "Picture") == ""


async def test_containers_survive_ghosted_change(eas: Fixture) -> None:
    """S01_TC02/R177/R188: primed with Supported naming only AssistantName, an
    AssistantName-only Change ghosts (preserves) the omitted Categories and
    Children containers."""
    eas_client, fid = await _client(eas)
    supported = Element("AirSync", "Supported")
    supported.add(Element("Contacts", "AssistantName"))
    # Prime declaring the Supported set that governs ghosting for this collection.
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text="0"))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    collection.add(supported)
    primed = await eas_client.send("Sync", request)
    assert primed is not None
    key = _text(_child(primed, "Collections", "Collection"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Contacts", "FileAs", text="Carol"))
    app.add(Element("Contacts", "AssistantName", text="Assistant"))
    _container(app, "Contacts", "Categories", "Category", ["work"])
    _container(app, "Contacts", "Children", "Child", ["Sam"])
    result = await eas_client.sync_add(fid, key, "cli-c4", app)
    server_id = _text(_child(result, "Responses", "Add"), "ServerId")
    key = _text(result, "SyncKey")

    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    changed = Element("AirSync", "ApplicationData")
    changed.add(Element("Contacts", "AssistantName", text="EditedAssistant"))
    change.add(changed)
    await eas_client.sync(fid, key, commands=commands, body_type=1)

    data = await _read_contact(eas_client, fid)
    assert _text(data, "AssistantName") == "EditedAssistant"  # applied
    assert [c.text for c in _child(data, "Categories").children if c.tag == "Category"] == ["work"]
    assert [c.text for c in _child(data, "Children").children if c.tag == "Child"] == ["Sam"]


async def test_containers_accept_300_children(eas: Fixture) -> None:
    """S01_TC06/TC07: Categories and Children each accept up to 300 elements."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    categories = [f"Category{i}" for i in range(1, 301)]
    children = [f"Child{i}" for i in range(1, 301)]
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Contacts", "FileAs", text="Many"))
    _container(app, "Contacts", "Categories", "Category", categories)
    _container(app, "Contacts", "Children", "Child", children)
    await eas_client.sync_add(fid, key, "cli-c5", app)

    data = await _read_contact(eas_client, fid)
    assert len([c for c in _child(data, "Categories").children if c.tag == "Category"]) == 300
    assert len([c for c in _child(data, "Children").children if c.tag == "Child"]) == 300


async def test_body_truncation_honored(eas: Fixture) -> None:
    """S01_TC08/TC09: a TruncationSize smaller than the body truncates the
    Body/Data; without it the full body is returned."""
    eas_client, fid = await _client(eas)
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Contacts", "FileAs", text="Noted"))
    body = app.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "Data", text="0123456789ABCDEF"))
    await eas_client.sync_add(fid, key, "cli-c6", app)

    primed = await eas_client.sync(fid, "0")
    truncated = await eas_client.sync(fid, _text(primed, "SyncKey"), body_type=1, truncation_size=8)
    body_el = _child(_child(truncated, "Commands", "Add", "ApplicationData"), "Body")
    assert _text(body_el, "Data") == "01234567"
    assert _text(body_el, "Truncated") == "1"

    full = await _read_contact(eas_client, fid)
    assert _text(_child(full, "Body"), "Data").strip() == "0123456789ABCDEF"


# --------------------------------------------------------------------------- #
# Cross-protocol: the contact-photo bridge
# --------------------------------------------------------------------------- #

EasEwsFixture = tuple[sessionmaker[Session], TestClient, TestClient]


@pytest_asyncio.fixture
async def eas_and_ews(tmp_path: Path) -> AsyncIterator[EasEwsFixture]:
    """Both the EAS and EWS apps over one store — the Picture bag is the
    shared cross-protocol surface, so a photo set on one protocol reads on
    the other."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas_ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    eas_http = TestClient(TestServer(build_eas_app(factory)))
    ews_http = TestClient(TestServer(build_ews_app(factory)))
    await eas_http.start_server()
    await ews_http.start_server()
    try:
        yield factory, eas_http, ews_http
    finally:
        await eas_http.close()
        await ews_http.close()


def _ews_m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _ews_t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _ews_single_item(message: EwsElement) -> EwsElement:
    items = message.find(_ews_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    return item


async def test_eas_set_photo_visible_over_ews(eas_and_ews: EasEwsFixture) -> None:
    """A Picture set over EAS Add/Sync reads back over EWS as the synthetic
    contact-photo bridge: t:HasPicture plus a t:FileAttachment carrying
    IsContactPhoto=true, with no real Attachment row involved."""
    factory, eas_http, ews_http = eas_and_ews
    eas_client, fid = await _client((factory, eas_http))
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    picture_bytes = b"\xff\xd8\xff\xe0stable-eas-set-photo-bytes\n"
    picture_b64 = base64.b64encode(picture_bytes).decode("ascii")
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Contacts", "FileAs", text="Photo Carol"))
    app.add(Element("Contacts", "Picture", text=picture_b64))
    result = await eas_client.sync_add(fid, key, "cli-photo", app)
    assert _text(_child(result, "Responses", "Add"), "Status") == "1"

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Contact"))
        assert item is not None
        item_id = encode_item_id(mailbox.id, item.mid)

    ews_client = EwsClient(ews_http, username="alice@example.com", password="pw")
    (message,) = await ews_client.get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    ews_item = _ews_single_item(message)

    has_picture = ews_item.find(_ews_t("HasPicture"))
    assert has_picture is not None and has_picture.text == "true"

    attachments = ews_item.find(_ews_t("Attachments"))
    assert attachments is not None
    (file_attachment,) = list(attachments)
    is_contact_photo = file_attachment.find(_ews_t("IsContactPhoto"))
    assert is_contact_photo is not None and is_contact_photo.text == "true"

    attachment_id_el = file_attachment.find(_ews_t("AttachmentId"))
    assert attachment_id_el is not None
    attachment_id = attachment_id_el.get("Id")
    assert attachment_id

    (served,) = await ews_client.get_attachment(attachment_id)
    assert served.get("ResponseClass") == "Success"
    served_content = served.find(
        f"{_ews_m('Attachments')}/{_ews_t('FileAttachment')}/{_ews_t('Content')}"
    )
    assert served_content is not None
    content_text = served_content.text
    assert content_text is not None
    assert content_text == picture_b64
    assert base64.b64decode(content_text) == picture_bytes


async def test_ews_written_photo_reads_back_over_eas(eas_and_ews: EasEwsFixture) -> None:
    """The reverse loop: a Mac sets a contact's photo via EWS
    CreateAttachment(IsContactPhoto) into the same Picture bag; an iPhone
    reads it back over EAS Sync, byte-for-byte equal — no real Attachment row
    involved on either side."""
    factory, eas_http, ews_http = eas_and_ews
    eas_client, fid = await _client((factory, eas_http))
    key = _text(await eas_client.sync(fid, "0"), "SyncKey")

    app = Element("AirSync", "ApplicationData")
    app.add(Element("Contacts", "FileAs", text="Photo Ivan"))
    result = await eas_client.sync_add(fid, key, "cli-photo-write", app)
    assert _text(_child(result, "Responses", "Add"), "Status") == "1"

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Contact"))
        assert item is not None
        item_id = encode_item_id(mailbox.id, item.mid)

    picture_bytes = b"\xff\xd8\xff\xe0stable-ews-set-photo-bytes\n"
    picture_b64 = base64.b64encode(picture_bytes).decode("ascii")
    ews_client = EwsClient(ews_http, username="alice@example.com", password="pw")
    # EwsClient.create_attachment has no IsContactPhoto flag, so the wire body
    # is hand-rolled here (mirroring its own shape).
    body_xml = (
        "<m:CreateAttachment>"
        f"<m:ParentItemId Id={quoteattr(item_id)}/>"
        "<m:Attachments><t:FileAttachment>"
        "<t:Name>ContactPicture.jpg</t:Name>"
        "<t:ContentType>image/jpeg</t:ContentType>"
        "<t:IsContactPhoto>true</t:IsContactPhoto>"
        f"<t:Content>{picture_b64}</t:Content>"
        "</t:FileAttachment></m:Attachments>"
        "</m:CreateAttachment>"
    )
    response = await ews_client.call(body_xml)
    (created,) = response.findall(
        f"{_ews_m('ResponseMessages')}/{_ews_m('CreateAttachmentResponseMessage')}"
    )
    assert created.get("ResponseClass") == "Success"

    data = await _read_contact(eas_client, fid)
    assert _text(data, "Picture") == picture_b64
    assert base64.b64decode(_text(data, "Picture")) == picture_bytes


async def _rename_over_eas(
    eas_and_ews: tuple[sessionmaker[Session], TestClient, TestClient],
    ews_fields_xml: str,
    *names: Element,
) -> dict[str, str | None]:
    """An EWS-created contact renamed by an iPhone-style Change (no FileAs); the FileAs and
    DisplayName an EWS client reads afterwards."""
    factory, eas_http, ews_http = eas_and_ews
    ews_client = EwsClient(ews_http, username="alice@example.com", password="pw")
    (created,) = await ews_client.create_pim_item("Contact", ews_fields_xml)
    node = created.find(f".//{{{NS_T}}}ItemId")
    assert node is not None
    item_id = node.get("Id") or ""
    eas_client, fid = await _client((factory, eas_http))
    primed = await eas_client.sync(fid, "0")
    listed = await eas_client.sync(fid, _text(primed, "SyncKey"))
    server_id = _text(_child(listed, "Commands", "Add"), "ServerId")
    result = await eas_client.sync(
        fid,
        _text(listed, "SyncKey"),
        commands=_picture_change_commands(server_id, *names),
    )
    assert _change_status(result) is None
    (read,) = await ews_client.get_item(item_id, shape="AllProperties")
    return {
        name: (found.text if (found := read.find(f".//{{{NS_T}}}{name}")) is not None else None)
        for name in ("FileAs", "DisplayName")
    }


def _new_name() -> tuple[Element, Element]:
    return (
        Element("Contacts", "FirstName", text="John"),
        Element("Contacts", "LastName", text="Jones"),
    )


async def test_a_rename_without_file_as_moves_a_file_as_the_old_name_gave(
    eas_and_ews: tuple[sessionmaker[Session], TestClient, TestClient],
) -> None:
    """The stored "Smith, John" is what the default rule builds from John Smith: renaming the
    contact over EAS (which sends no FileAs) renames what an EWS client reads too."""
    read = await _rename_over_eas(
        eas_and_ews,
        "<t:FileAs>Smith, John</t:FileAs><t:GivenName>John</t:GivenName>"
        "<t:Surname>Smith</t:Surname>",
        *_new_name(),
    )
    assert read == {"FileAs": "Jones, John", "DisplayName": "Jones, John"}


async def test_a_rename_without_file_as_follows_the_contacts_mapping(
    eas_and_ews: tuple[sessionmaker[Session], TestClient, TestClient],
) -> None:
    read = await _rename_over_eas(
        eas_and_ews,
        "<t:FileAsMapping>LastSpaceFirst</t:FileAsMapping><t:GivenName>John</t:GivenName>"
        "<t:Surname>Smith</t:Surname>",
        *_new_name(),
    )
    assert read == {"FileAs": "Jones John", "DisplayName": "Jones John"}


async def test_a_rename_keeps_a_file_as_somebody_set_to_something_else(
    eas_and_ews: tuple[sessionmaker[Session], TestClient, TestClient],
) -> None:
    read = await _rename_over_eas(
        eas_and_ews,
        "<t:FileAs>The Dentist</t:FileAs><t:GivenName>John</t:GivenName>"
        "<t:Surname>Smith</t:Surname>",
        *_new_name(),
    )
    assert read["FileAs"] == "The Dentist"


async def test_a_rename_keeps_a_file_as_under_the_none_mapping(
    eas_and_ews: tuple[sessionmaker[Session], TestClient, TestClient],
) -> None:
    read = await _rename_over_eas(
        eas_and_ews,
        "<t:FileAsMapping>None</t:FileAsMapping><t:FileAs>Smith, John</t:FileAs>"
        "<t:GivenName>John</t:GivenName><t:Surname>Smith</t:Surname>",
        *_new_name(),
    )
    assert read["FileAs"] == "Smith, John"
