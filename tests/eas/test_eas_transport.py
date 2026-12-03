"""End-to-end EAS transport tests driven by the Layer-2 synthetic client.

The EasClient speaks real base64 queries + WBXML over an in-process aiohttp
server, exercising the whole stack: query parse, Basic auth, WBXML codec,
dispatch, and the FolderSync handler over the reviewed sync engine.
"""

from __future__ import annotations

import base64
import gzip
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, WBXML_CONTENT_TYPE, build_eas_app
from pyexchangeserver.eas.wbxml import Element, decode, encode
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
        create_user(session, "alice@example.com", "pw", display_name="Alice")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient, *, password: str = "pw") -> EasClient:
    return EasClient(client, username="alice@example.com", password=password)


def _child(element: Element, tag: str) -> Element:
    found = element.find(tag)
    assert found is not None, f"missing <{tag}>"
    return found


def _text(element: Element, tag: str) -> str:
    value = _child(element, tag).text
    assert value is not None
    return value


def _adds(folder_sync_response: Element) -> list[Element]:
    return [c for c in _child(folder_sync_response, "Changes").children if c.tag == "Add"]


async def test_options_advertises_versions_and_commands(eas: Fixture) -> None:
    _factory, client = eas
    headers = await _make_client(client).options()
    assert "16.1" in headers["MS-ASProtocolVersions"]
    assert "FolderSync" in headers["MS-ASProtocolCommands"]
    assert headers["MS-Server-ActiveSync"] == "16.1"


async def test_folder_sync_from_zero_returns_all_default_folders(eas: Fixture) -> None:
    _factory, client = eas
    response = await _make_client(client).folder_sync("0")
    assert _text(response, "Status") == "1"
    new_key = _text(response, "SyncKey")
    assert new_key != "0"

    adds = _adds(response)
    assert len(adds) == 11  # ten default child folders + the virtual RI cache
    names = {_text(a, "DisplayName") for a in adds}
    assert {"Inbox", "Calendar", "Contacts", "Tasks", "Notes"} <= names
    # Every folder parents to the root, mapped to ParentId "0".
    assert all(_text(a, "ParentId") == "0" for a in adds)
    inbox = next(a for a in adds if _text(a, "DisplayName") == "Inbox")
    assert _text(inbox, "Type") == "2"


async def test_priming_includes_virtual_recipient_info_cache(eas: Fixture) -> None:
    """S02_TC07 precondition: the hierarchy surfaces a Type-19 RI-cache entry
    (Exchange 2013+ behavior) so the suite can resolve its CollectionId."""
    _factory, client = eas
    response = await _make_client(client).folder_sync("0")
    adds = _adds(response)
    ri = next(a for a in adds if _text(a, "Type") == "19")
    assert _text(ri, "ServerId") == "RI"
    assert _text(ri, "ParentId") == "0"
    assert _text(ri, "DisplayName") == "RecipientInfo"
    # Count covers the virtual entry along with the real folders.
    assert _text(_child(response, "Changes"), "Count") == str(len(adds))


async def test_recipient_info_cache_only_on_priming(eas: Fixture) -> None:
    _factory, client = eas
    eas_client = _make_client(client)
    key = _text(await eas_client.folder_sync("0"), "SyncKey")
    # The virtual entry has no store row, so no delta ever mentions it —
    # as an Add, Update, or Delete.
    incremental = await eas_client.folder_sync(key)
    assert [c.tag for c in _child(incremental, "Changes").children] == ["Count"]
    # A re-prime is a full baseline and announces it again.
    reprimed = await eas_client.folder_sync("0")
    assert any(_text(a, "ServerId") == "RI" for a in _adds(reprimed))


async def test_folder_sync_is_incremental_after_priming(eas: Fixture) -> None:
    _factory, client = eas
    eas_client = _make_client(client)
    first = await eas_client.folder_sync("0")
    second = await eas_client.folder_sync(_text(first, "SyncKey"))
    assert _text(second, "Status") == "1"
    assert _adds(second) == []
    assert _text(_child(second, "Changes"), "Count") == "0"


async def test_folder_sync_reports_a_new_folder(eas: Fixture) -> None:
    factory, client = eas
    eas_client = _make_client(client)
    key = _text(await eas_client.folder_sync("0"), "SyncKey")

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        root_fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.ROOT.value,
            )
        )
        create_folder(session, mailbox_id=mailbox.id, parent_fid=root_fid, display_name="Projects")

    adds = _adds(await eas_client.folder_sync(key))
    assert [_text(a, "DisplayName") for a in adds] == ["Projects"]
    assert _text(adds[0], "Type") == "12"  # user-created mail folder


async def _plain_query_folder_sync(
    client: TestClient, *, device_id: str = "PlainDev1", device_type: str = "TestClient"
) -> Element:
    """POST a FolderSync using the plain-text query form ([MS-ASHTTP] 2.2.1.1.1.1)."""
    request = Element("FolderHierarchy", "FolderSync")
    request.add(Element("FolderHierarchy", "SyncKey", text="0"))
    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    response = await client.post(
        f"{EAS_PATH}?Cmd=FolderSync&User=alice&DeviceId={device_id}&DeviceType={device_type}",
        data=encode(request),
        headers={"Authorization": f"Basic {token}", "Content-Type": WBXML_CONTENT_TYPE},
    )
    assert response.status == 200
    return decode(await response.read())


#: The suite's 35-character device identity (S21_TC10/TC11), past the 32 limit.
_OVERSIZED_IDENTITY = "123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


async def test_oversized_device_type_returns_status_109(eas: Fixture) -> None:
    """S21_TC10 mirror ([MS-ASCMD] R4830): a DeviceType past the 32-char limit
    draws root Status 109 in the command's own shape — and nothing else."""
    _factory, client = eas
    response = await _plain_query_folder_sync(client, device_type=_OVERSIZED_IDENTITY)
    assert (response.ns, response.tag) == ("FolderHierarchy", "FolderSync")
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "109"


async def test_oversized_device_id_returns_status_108(eas: Fixture) -> None:
    """S21_TC11 mirror ([MS-ASCMD] R4828): a DeviceId past the 32-char limit
    draws root Status 108; a 32-char one still passes."""
    _factory, client = eas
    response = await _plain_query_folder_sync(client, device_id=_OVERSIZED_IDENTITY)
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "108"
    # Boundary guard: exactly 32 characters is a valid device identity.
    ok = await _plain_query_folder_sync(client, device_id="D" * 32)
    assert _text(ok, "Status") == "1"


async def test_folder_sync_with_out_of_schema_child_returns_102(eas: Fixture) -> None:
    """S21_TC07 mirror ([MS-ASCMD] R4815): a FolderSync request carrying an
    element outside its schema (an airsyncbase:FileReference) draws Status 102."""
    _factory, client = eas
    request = Element("FolderHierarchy", "FolderSync")
    request.add(Element("AirSyncBase", "FileReference", text="0"))
    response = await _make_client(client).send("FolderSync", request)
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "102"


async def test_folder_sync_unknown_token_child_returns_102_not_400(eas: Fixture) -> None:
    """S21_TC07 on the wire: the Interop suite serializes the FolderSync
    FileReference in the FolderHierarchy namespace, where it has no assigned
    token, so its WBXML encoder emits an *unknown* tag token (0xFF on code
    page 7). The decoder must tolerate the unknown token — surfacing it as a
    placeholder element — so the FolderSync handler's strict-schema check still
    fires and answers WBXML Status 102, instead of the decode aborting and the
    transport returning HTTP 400 (the earlier failure)."""
    _factory, client = eas
    # header; SWITCH_PAGE->7; FolderSync(0x16|content=0x56); unknown 0xFF(content);
    # STR_I "0"; END (FileReference); END (FolderSync).
    body = (
        bytes([0x03, 0x01, 0x6A, 0x00, 0x00, 0x07, 0x56, 0xFF, 0x03])
        + b"0\x00"
        + bytes([0x01, 0x01])
    )
    response = await client.post(
        _base64_query_url("FolderSync"), data=body, headers=_basic_auth_headers()
    )
    assert response.status == 200  # NOT 400
    tree = decode(await response.read())
    assert [c.tag for c in tree.children] == ["Status"]
    assert _text(tree, "Status") == "102"


async def test_bad_sync_key_returns_status_9(eas: Fixture) -> None:
    _factory, client = eas
    response = await _make_client(client).folder_sync("not-a-valid-key")
    assert _text(response, "Status") == "9"
    # Error responses carry Status only ([MS-ASCMD] 2.2.3.166.4).
    assert response.find("SyncKey") is None
    assert response.find("Changes") is None


async def test_missing_credentials_yield_401(eas: Fixture) -> None:
    _factory, client = eas
    resp = await client.options("/Microsoft-Server-ActiveSync")  # OPTIONS needs no auth
    assert resp.status == 200
    with pytest.raises(EasClientError) as excinfo:
        await _make_client(client, password="wrong").folder_sync("0")
    assert excinfo.value.status == 401


async def test_domain_qualified_basic_username(eas: Fixture) -> None:
    """.NET's Basic module sends "domain\\user" when a domain is configured on
    the credential (the Interop suites do); it must resolve to user@domain."""
    _factory, client = eas
    qualified = EasClient(client, username="example.com\\alice", password="pw")
    assert _text(await qualified.folder_sync("0"), "Status") == "1"


async def test_basic_username_is_case_insensitive(eas: Fixture) -> None:
    _factory, client = eas
    for username in ("Alice@Example.COM", "EXAMPLE.com\\ALICE"):
        response = await EasClient(client, username=username, password="pw").folder_sync("0")
        assert _text(response, "Status") == "1"


async def test_domain_qualified_username_with_wrong_domain_is_401(eas: Fixture) -> None:
    _factory, client = eas
    wrong = EasClient(client, username="other.example\\alice", password="pw")
    with pytest.raises(EasClientError) as excinfo:
        await wrong.folder_sync("0")
    assert excinfo.value.status == 401


def _basic_auth_headers() -> dict[str, str]:
    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    return {"Authorization": f"Basic {token}", "Content-Type": WBXML_CONTENT_TYPE}


def _base64_query_url(command: str) -> str:
    """Build the URL with a base64 query value ([MS-ASHTTP] 2.2.1.1.1.2)."""
    query = build_base64_query(
        EasQuery(
            command=command,
            device_id="TestDevice1",
            device_type="TestClient",
            protocol_version="16.1",
        )
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


def _folder_sync_body(sync_key: str = "0") -> bytes:
    request = Element("FolderHierarchy", "FolderSync")
    request.add(Element("FolderHierarchy", "SyncKey", text=sync_key))
    return encode(request)


async def test_gzip_accept_encoding_draws_gzip_response(eas: Fixture) -> None:
    """S01_TC02 mirror ([MS-ASHTTP] R197/R214): a request advertising
    Accept-Encoding: gzip gets Content-Encoding: gzip, and the body
    decompresses to the WBXML command response."""
    _factory, client = eas
    response = await client.post(
        _base64_query_url("FolderSync"),
        data=_folder_sync_body(),
        headers={**_basic_auth_headers(), "Accept-Encoding": "gzip"},
        auto_decompress=False,
    )
    assert response.status == 200
    assert response.headers["Content-Encoding"] == "gzip"
    tree = decode(gzip.decompress(await response.read()))
    assert (tree.ns, tree.tag) == ("FolderHierarchy", "FolderSync")


async def test_no_accept_encoding_draws_identity_response(eas: Fixture) -> None:
    """S01_TC02 mirror ([MS-ASHTTP] R412/R215): without Accept-Encoding: gzip
    the response carries no Content-Encoding header at all."""
    _factory, client = eas
    response = await client.post(
        _base64_query_url("FolderSync"),
        data=_folder_sync_body(),
        headers=_basic_auth_headers(),
        skip_auto_headers=("Accept-Encoding",),  # the client adds it by default
    )
    assert response.status == 200
    assert "Content-Encoding" not in response.headers
    tree = decode(await response.read())  # body is plain WBXML
    assert (tree.ns, tree.tag) == ("FolderHierarchy", "FolderSync")


async def test_unsupported_protocol_version_is_http_400(eas: Fixture) -> None:
    """S02_TC01 mirror ([MS-ASHTTP] R176/R188/R177): a base64 query with
    version byte 191 ("19.1") draws HTTP 400 — on every attempt, not just the
    first — while a supported version (161) still succeeds."""
    _factory, client = eas
    unsupported = EasClient(
        client, username="alice@example.com", password="pw", protocol_version="19.1"
    )
    for _ in range(2):
        with pytest.raises(EasClientError) as excinfo:
            await unsupported.folder_sync("0")
        assert excinfo.value.status == 400
    assert _text(await _make_client(client).folder_sync("0"), "Status") == "1"


async def test_plain_query_without_version_stays_accepted(eas: Fixture) -> None:
    """Plain-text queries carry no version field ([MS-ASHTTP] 2.2.1.1.1.1) —
    the parsed protocol_version is None, which must remain accepted."""
    _factory, client = eas
    response = await _plain_query_folder_sync(client, device_id="NoVersionDev")
    assert _text(response, "Status") == "1"


async def test_folder_sync_response_headers_only_on_folder_sync(eas: Fixture) -> None:
    """S01_TC05/TC06 mirror ([MS-ASHTTP] R1202): FolderSync responses carry
    X-MS-RP, MS-ASProtocolCommands, and MS-ASProtocolVersions; other commands'
    responses (here, Sync) carry none of the three — parity with Exchange."""
    _factory, client = eas
    trio = ("X-MS-RP", "MS-ASProtocolCommands", "MS-ASProtocolVersions")

    folder_sync = await client.post(
        _base64_query_url("FolderSync"), data=_folder_sync_body(), headers=_basic_auth_headers()
    )
    assert folder_sync.status == 200
    for name in trio:
        assert name in folder_sync.headers, f"missing {name}"
    assert "16.1" in folder_sync.headers["X-MS-RP"]
    prime = decode(await folder_sync.read())
    inbox = next(a for a in _adds(prime) if _text(a, "DisplayName") == "Inbox")

    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text="0"))
    collection.add(Element("AirSync", "CollectionId", text=_text(inbox, "ServerId")))
    sync = await client.post(
        _base64_query_url("Sync"), data=encode(request), headers=_basic_auth_headers()
    )
    assert sync.status == 200
    for name in trio:
        assert name not in sync.headers, f"unexpected {name}"


def test_status_ns_map_covers_every_registered_command() -> None:
    """Drift guard: the Status-144 shape needs a root namespace per command."""
    from pyexchangeserver.eas.commands import REGISTRY
    from pyexchangeserver.eas.transport import _STATUS_NS_BY_COMMAND

    assert set(REGISTRY) <= set(_STATUS_NS_BY_COMMAND)
