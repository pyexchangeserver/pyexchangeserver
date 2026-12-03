"""End-to-end EWS GetFolder tests driven by the Layer-2 synthetic client.

The EwsClient speaks real SOAP 1.1 envelopes + Basic auth over an in-process
aiohttp server, exercising the whole stack: envelope parse, Basic auth,
body-name dispatch, and the GetFolder handler over the store.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import decode_change_key, decode_folder_id
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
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
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _response_code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _folder_element(message: Element) -> Element:
    """The single ``t:*Folder`` child of a successful response message."""
    folders = message.find(_m("Folders"))
    assert folders is not None, "missing <m:Folders>"
    folder = next(iter(folders), None)
    assert folder is not None, "<m:Folders> is empty"
    return folder


async def test_missing_credentials_get_basic_challenge(ews: Fixture) -> None:
    """A POST without Authorization is met with a 401 Basic challenge."""
    _factory, client = ews
    envelope = build_request_envelope("<m:GetFolder/>")
    response = await client.post(
        EWS_PATH, data=envelope.encode("utf-8"), headers={"Content-Type": "text/xml"}
    )
    assert response.status == 401
    assert response.headers["WWW-Authenticate"].startswith("Basic")


async def test_get_folder_inbox_default_shape(ews: Fixture) -> None:
    _factory, client = ews
    (message,) = await _make_client(client).get_folder("inbox")
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    folder = _folder_element(message)
    assert folder.tag == _t("Folder")  # mail folder -> generic t:Folder
    folder_id = folder.find(_t("FolderId"))
    assert folder_id is not None
    assert folder_id.get("Id")
    change_key = folder_id.get("ChangeKey")
    assert change_key is not None and decode_change_key(change_key) is not None
    display = folder.find(_t("DisplayName"))
    assert display is not None and display.text == "Inbox"


async def test_get_folder_calendar_is_calendar_folder(ews: Fixture) -> None:
    _factory, client = ews
    (message,) = await _make_client(client).get_folder("calendar")
    assert message.get("ResponseClass") == "Success"
    assert _folder_element(message).tag == _t("CalendarFolder")


async def test_get_folder_resolves_searchfolders_root(ews: Fixture) -> None:
    """The DistinguishedFolderId "searchfolders" resolves to the Finder root.

    Real Exchange exposes the Search Folders root to EWS; MS-OXWSSYNC's cleanup
    addresses it by this distinguished name. It is a generic (non-IPM) folder, so
    it serializes as a plain t:Folder.
    """
    _factory, client = ews
    (message,) = await _make_client(client).get_folder("searchfolders")
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    folder = _folder_element(message)
    assert folder.tag == _t("Folder")  # non-IPM container -> generic t:Folder
    display = folder.find(_t("DisplayName"))
    assert display is not None and display.text == "Finder"


async def test_get_folder_emits_folder_class(ews: Fixture) -> None:
    """AllProperties carries t:FolderClass (MS-OXWSFOLD S04 asserts its value).

    The class is the folder's MAPI container class: IPF.Note for a mail folder,
    IPF.Appointment for the Calendar.
    """
    _factory, client = ews
    ews_client = _make_client(client)
    (inbox,) = await ews_client.get_folder("inbox", shape="AllProperties")
    folder = _folder_element(inbox)
    folder_class = folder.find(_t("FolderClass"))
    assert folder_class is not None and folder_class.text == "IPF.Note"

    (calendar,) = await ews_client.get_folder("calendar", shape="AllProperties")
    calendar_class = _folder_element(calendar).find(_t("FolderClass"))
    assert calendar_class is not None and calendar_class.text == "IPF.Appointment"


async def test_folder_class_precedes_display_name(ews: Fixture) -> None:
    """t:FolderClass sits before t:DisplayName, its BaseFolderType schema slot."""
    _factory, client = ews
    (message,) = await _make_client(client).get_folder("inbox", shape="AllProperties")
    children = [child.tag for child in _folder_element(message)]
    assert children.index(_t("FolderClass")) < children.index(_t("DisplayName"))


async def test_id_only_shape_omits_display_name(ews: Fixture) -> None:
    _factory, client = ews
    (message,) = await _make_client(client).get_folder("inbox", shape="IdOnly")
    assert message.get("ResponseClass") == "Success"
    folder = _folder_element(message)
    assert folder.find(_t("FolderId")) is not None
    assert folder.find(_t("DisplayName")) is None
    assert folder.find(_t("FolderClass")) is None


async def test_unknown_distinguished_name_is_folder_not_found(ews: Fixture) -> None:
    """A distinguished name with no backing role fails with ErrorFolderNotFound."""
    _factory, client = ews
    body_xml = (
        "<m:GetFolder>"
        "<m:FolderShape><t:BaseShape>Default</t:BaseShape></m:FolderShape>"
        '<m:FolderIds><t:DistinguishedFolderId Id="archiveroot"/></m:FolderIds>'
        "</m:GetFolder>"
    )
    response = await _make_client(client).call(body_xml)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetFolderResponseMessage')}")
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorFolderNotFound"


async def test_folder_id_round_trips_to_same_folder(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _make_client(client)
    (message,) = await ews_client.get_folder("inbox")
    folder_id = _folder_element(message).find(_t("FolderId"))
    assert folder_id is not None
    opaque = folder_id.get("Id")
    assert opaque is not None

    # The opaque Id decodes to the store's inbox row...
    decoded = decode_folder_id(opaque)
    assert decoded is not None
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox_fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert inbox_fid is not None
        assert decoded == (mailbox.id, inbox_fid)

    # ...and a follow-up GetFolder by that Id returns the same folder.
    (by_id,) = await ews_client.get_folder(opaque)
    assert by_id.get("ResponseClass") == "Success"
    returned = _folder_element(by_id).find(_t("FolderId"))
    assert returned is not None and returned.get("Id") == opaque


async def test_unknown_operation_returns_typed_error(ews: Fixture) -> None:
    """A well-formed request for an in-contract-but-unregistered operation gets a
    typed ErrorInvalidRequest ResponseMessage at HTTP 200, not a bare soap:Client
    fault (graceful-degradation dispatcher).

    Uses ConvertId as the unregistered-op exemplar (a real Exchange2013_SP1
    element with no handler): ExpandDL, the exemplar this test used before,
    is now a registered handler over the DistList Members
    store, so it no longer takes this path — see
    tests/ews/test_ews_expanddl.py for its real behavior."""
    _factory, client = ews
    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    response = await client.post(
        EWS_PATH,
        data=build_request_envelope("<m:ConvertId/>").encode("utf-8"),
        headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
    )
    assert response.status == 200
    body = await response.read()
    assert b"<m:ConvertIdResponse" in body
    assert b'ResponseClass="Error"' in body
    assert b"<m:ResponseCode>ErrorInvalidRequest</m:ResponseCode>" in body
    assert b"ConvertId" in body  # echoed in MessageText
    # Real Exchange stamps ServerVersionInfo on every response including faults;
    # the EWS Interop proxy schema-validates it on all of them (R1339).
    assert b"<t:ServerVersionInfo" in body


async def test_malformed_xml_returns_400(ews: Fixture) -> None:
    """Authenticated but unparseable body -> HTTP 400, not a SOAP fault."""
    _factory, client = ews
    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    response = await client.post(
        EWS_PATH,
        data=b"<not-an-envelope",
        headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
    )
    assert response.status == 400


async def test_get_folder_id_only_with_additional_properties(ews: Fixture) -> None:
    """FOLD S04 TC01/TC02/TC06: an IdOnly base shape + AdditionalProperties
    (folder:FolderClass + folder:EffectiveRights) pulls exactly those two elements
    onto the FolderId, and nothing else (no DisplayName)."""
    _factory, client = ews
    body_xml = (
        "<m:GetFolder>"
        "<m:FolderShape><t:BaseShape>IdOnly</t:BaseShape>"
        "<t:AdditionalProperties>"
        '<t:FieldURI FieldURI="folder:FolderClass"/>'
        '<t:FieldURI FieldURI="folder:EffectiveRights"/>'
        "</t:AdditionalProperties>"
        "</m:FolderShape>"
        '<m:FolderIds><t:DistinguishedFolderId Id="calendar"/></m:FolderIds>'
        "</m:GetFolder>"
    )
    response = await _make_client(client).call(body_xml)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetFolderResponseMessage')}")
    folder = _folder_element(message)
    assert folder.tag == _t("CalendarFolder")
    assert folder.find(_t("FolderClass")) is not None
    rights = folder.find(_t("EffectiveRights"))
    assert rights is not None and [c.tag.split("}")[-1] for c in rights] == [
        "CreateAssociated",
        "CreateContents",
        "CreateHierarchy",
        "Delete",
        "Modify",
        "Read",
        "ViewPrivateItems",
    ]
    assert folder.find(_t("DisplayName")) is None  # not requested


async def test_full_shape_emits_effective_rights(ews: Fixture) -> None:
    """A non-IdOnly GetFolder carries EffectiveRights (Exchange emits it in both
    Default and AllProperties); FOLD S07_TC03 reads it back without naming the
    FieldURI. IdOnly still omits it."""
    _factory, client = ews
    for shape in ("Default", "AllProperties"):
        (message,) = await _make_client(client).get_folder("inbox", shape=shape)
        assert _folder_element(message).find(_t("EffectiveRights")) is not None
    (id_only,) = await _make_client(client).get_folder("inbox", shape="IdOnly")
    assert _folder_element(id_only).find(_t("EffectiveRights")) is None
