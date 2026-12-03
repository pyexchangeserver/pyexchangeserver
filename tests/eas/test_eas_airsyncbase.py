"""MS-ASAIRS AirSyncBase Body serialization (byte-based truncation + AllOrNone).

Linux-native mirrors of the MS-ASAIRS S02_BodyPreference asserts against our
``_serialize_body`` / ``serialize_email``:

* Truncation and EstimatedDataSize are measured in *bytes*, not characters
  ([MS-ASAIRS] 2.2.2.20.1 / 2.2.2.40.2) — a multi-byte UTF-8 body proves it.
* Truncated flag semantics (S02_TC03/TC05/TC06): TRUE only when the full byte
  size exceeds TruncationSize; EstimatedDataSize is always the full size.
* AllOrNone=1 suppresses the partial Data on a truncated body (S02_TC02,
  MS-ASAIRS_R376/R377) while still reporting Truncated.
* Multiple-BodyPreference selection returns the native (plain) type's truncated
  data (S02_TC08 shape).
* NativeBodyType (S02_TC01/TC13) and the Body child order pinned by AirSyncBase.xsd
  (Type, EstimatedDataSize, Truncated, Data).
* An end-to-end Sync with a TruncationSize truncates the wire body (S02_TC03/TC05).
"""

from __future__ import annotations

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
    BodyPreference,
    _serialize_body,
    serialize_email,
)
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
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]


# --- direct _serialize_body unit tests (no DB) ----------------------------- #


def _body(
    content: str | bytes,
    prefs: list[BodyPreference],
    *,
    native: int = 1,
) -> Element:
    """Serialize a Body for a transient item with the given native content.

    A str is a text native body; bytes are treated as the MIME blob (Type 4).
    """
    if isinstance(content, bytes):
        item = Item(native_body_type=native, mime_blob=content)
    else:
        item = Item(native_body_type=native, body=content)
    return _serialize_body(item, prefs)


def _tag_text(body: Element, tag: str) -> str | None:
    node = body.find(tag)
    return node.text if node is not None else None


def test_truncation_is_byte_based_ascii() -> None:
    """ASCII plain body truncated to 4 bytes -> first 4 chars, Truncated=1,
    EstimatedDataSize is the full 10-byte size (S02_TC03/TC05 shape)."""
    body = _body("0123456789", [BodyPreference(type=1, truncation_size=4)])
    assert _tag_text(body, "Type") == "1"
    assert _tag_text(body, "EstimatedDataSize") == "10"
    assert _tag_text(body, "Truncated") == "1"
    assert _tag_text(body, "Data") == "0123"


def test_truncation_drops_split_multibyte_char() -> None:
    """'aβc' is 4 UTF-8 bytes (β is 2). A 2-byte cut keeps 'a' and drops the
    split β — a character cut would wrongly keep 'aβ'. Proves byte semantics."""
    assert "aβc".encode() == b"a\xce\xb2c"
    body = _body("aβc", [BodyPreference(type=1, truncation_size=2)])
    assert _tag_text(body, "EstimatedDataSize") == "4"
    assert _tag_text(body, "Truncated") == "1"
    assert _tag_text(body, "Data") == "a"


def test_estimated_data_size_is_byte_count_not_char_count() -> None:
    """'béé' is 3 characters but 5 UTF-8 bytes; untruncated EstimatedDataSize
    reports 5, and the whole body comes back."""
    body = _body("béé", [BodyPreference(type=1, truncation_size=100)])
    assert _tag_text(body, "EstimatedDataSize") == "5"
    assert _tag_text(body, "Truncated") == "0"
    assert _tag_text(body, "Data") == "béé"


def test_not_truncated_when_size_not_exceeded() -> None:
    """TruncationSize larger than the body: full content, Truncated=0
    (S02_TC04/TC06)."""
    body = _body("0123456789", [BodyPreference(type=1, truncation_size=100)])
    assert _tag_text(body, "Truncated") == "0"
    assert _tag_text(body, "Data") == "0123456789"


def test_absent_truncation_size_returns_full_body() -> None:
    """No TruncationSize -> the entire body is used regardless of type
    (S02_TC07, MS-ASAIRS_R300)."""
    body = _body("0123456789", [BodyPreference(type=1)])
    assert _tag_text(body, "Truncated") == "0"
    assert _tag_text(body, "Data") == "0123456789"


def test_all_or_none_suppresses_data_when_truncated() -> None:
    """AllOrNone=1 + data exceeding TruncationSize: reported Truncated with the
    full EstimatedDataSize but NO Data (S02_TC02, MS-ASAIRS_R376/R377)."""
    body = _body("0123456789", [BodyPreference(type=1, truncation_size=4, all_or_none=True)])
    assert _tag_text(body, "EstimatedDataSize") == "10"
    assert _tag_text(body, "Truncated") == "1"
    assert body.find("Data") is None


def test_all_or_none_returns_data_when_not_truncated() -> None:
    """AllOrNone=1 but data within TruncationSize: full content returned,
    Truncated=0 (S02_TC01)."""
    body = _body("0123456789", [BodyPreference(type=1, truncation_size=100, all_or_none=True)])
    assert _tag_text(body, "Truncated") == "0"
    assert _tag_text(body, "Data") == "0123456789"


def test_multiple_body_preference_selects_native_plain() -> None:
    """Two preferences (HTML AllOrNone-8, plain-18) on a plain-native item: the
    server returns the plain type truncated to 18-equivalent (here 5), Truncated
    (S02_TC08). The first (HTML/AllOrNone) preference does not suppress it."""
    prefs = [
        BodyPreference(type=2, truncation_size=3, all_or_none=True),
        BodyPreference(type=1, truncation_size=5),
    ]
    body = _body("0123456789", prefs, native=1)
    assert _tag_text(body, "Type") == "1"
    assert _tag_text(body, "Truncated") == "1"
    assert _tag_text(body, "Data") == "01234"


def test_mime_body_served_as_latin1_with_byte_size() -> None:
    """Type 4 (MIME) is a byte run: EstimatedDataSize is its byte length and the
    Data round-trips a raw '<' via latin-1 (never OPAQUE)."""
    mime = b"Message-ID: <a@b.example>\r\n\r\nhi"
    body = _body(mime, [BodyPreference(type=4, mime_support=2)])
    assert _tag_text(body, "Type") == "4"
    assert _tag_text(body, "EstimatedDataSize") == str(len(mime))
    assert _tag_text(body, "Truncated") == "0"
    assert _tag_text(body, "Data") == mime.decode("latin-1")


def test_mime_body_truncates_by_byte() -> None:
    """A Type 4 MIME body truncated to 5 bytes returns those 5 bytes, Truncated=1,
    with the full EstimatedDataSize."""
    mime = b"0123456789abcdef"
    body = _body(mime, [BodyPreference(type=4, truncation_size=5, mime_support=2)])
    assert _tag_text(body, "EstimatedDataSize") == "16"
    assert _tag_text(body, "Truncated") == "1"
    assert _tag_text(body, "Data") == "01234"


def test_body_child_order_matches_xsd() -> None:
    """AirSyncBase.xsd Body sequence: Type, EstimatedDataSize, Truncated, Data."""
    body = _body("0123456789", [BodyPreference(type=1, truncation_size=4)])
    assert [c.tag for c in body.children] == [
        "Type",
        "EstimatedDataSize",
        "Truncated",
        "Data",
    ]


# --- serialize_email / delivery + Sync tests ------------------------------- #


def _message(subject: str, body: str, *, html: bool = False) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject}@example.net>"
    if html:
        msg.set_content("plain fallback")
        msg.add_alternative(f"<html><body>{body}</body></html>", subtype="html")
    else:
        msg.set_content(body)
    return msg.as_bytes()


def _deliver(factory: sessionmaker[Session], raw: bytes) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, raw)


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


def test_native_body_type_plain_and_html(eas: Fixture) -> None:
    """NativeBodyType is 1 for a plaintext message and 2 for an HTML one
    (S02_TC01 R237 / S02_TC13 R238)."""
    factory, _client = eas
    _deliver(factory, _message("Plain", "hello plain"))
    _deliver(factory, _message("Html", "hello html", html=True))
    with session_scope(factory) as session:
        plain = session.scalar(select(Item).where(Item.subject == "Plain"))
        html = session.scalar(select(Item).where(Item.subject == "Html"))
        assert plain is not None and html is not None
        plain_app = serialize_email(plain, [BodyPreference(type=1)])
        html_app = serialize_email(html, [BodyPreference(type=2)])
    plain_native = plain_app.find("NativeBodyType")
    html_native = html_app.find("NativeBodyType")
    assert plain_native is not None and plain_native.text == "1"
    assert html_native is not None and html_native.text == "2"
    # HTML item served as HTML: Body Type matches the native type (R2411).
    html_body = html_app.find("Body")
    assert html_body is not None and _tag_text(html_body, "Type") == "2"


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert inbox is not None
        return str(inbox.fid)


async def test_sync_truncates_body_on_the_wire(eas: Fixture) -> None:
    """End-to-end (S02_TC03/TC05): a Sync BodyPreference with TruncationSize 8
    over a 16-char body returns Truncated=1 and the first 8 bytes of Data."""
    factory, client = eas
    _deliver(factory, _message("Trunc", "ABCDEFGHIJKLMNOP"))
    fid = _inbox_fid(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    first = await eas_client.sync(fid, "0")
    key = first.find("SyncKey")
    assert key is not None and key.text is not None

    listed = await eas_client.sync(fid, key.text, body_type=1, truncation_size=8)
    commands = listed.find("Commands")
    assert commands is not None
    add = commands.find("Add")
    assert add is not None
    app = add.find("ApplicationData")
    assert app is not None
    body = app.find("Body")
    assert body is not None
    assert _tag_text(body, "Truncated") == "1"
    assert _tag_text(body, "Data") == "ABCDEFGH"
