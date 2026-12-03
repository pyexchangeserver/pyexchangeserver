"""The error codes and MessageText Exchange gives, and the cancellation Sent copy.

The error codes:
* an id that is not an id at all is ``ErrorInvalidIdMalformed`` (empty: ``ErrorInvalidIdEmpty``;
  a folder's where an item's belongs: ``ErrorCannotUseFolderIdForItemId``, and the reverse), while a
  well-formed id that names something gone or foreign stays ``ErrorItemNotFound`` /
  ``ErrorFolderNotFound``. They used to be one not-found code, which a client cannot tell from "the
  item was deleted";
* MoveItem / CopyItem to a destination that is not there is ``ErrorFolderNotFound``
  (``ErrorInvalidIdMalformed`` for a garbage destination id), not ``ErrorMoveCopyFailed``;
* a request that names no item at all no longer draws the schema-invalid empty ``ResponseMessages``;
* every error ResponseMessage carries ``MessageText`` and ``DescriptiveLinkKey`` (also pinned by the
  typed-error tests), and every response code the server can emit is a member of the schema's
  ``ResponseCodeType`` (``ErrorInvalidRule`` and ``ErrorRuleNotFound`` were not).

The cancellation Sent copy: DeleteItem with
``SendMeetingCancellations="SendToAllAndSaveCopy"`` files the CANCEL in Sent Items (it was sent
without a copy, exactly as for ``SendOnlyToAll``).
"""

from __future__ import annotations

import ast
import re
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import schema_validation as sv
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.errormessages import MESSAGE_TEXT, message_text
from pyexchangeserver.ews.folders import (
    DISTINGUISHED_ROLE_BY_NAME,
    UNBACKED_DISTINGUISHED_NAMES,
    encode_folder_id,
)
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

OWNER = "alice@example.com"
MALFORMED = "ErrorInvalidIdMalformed"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'codes.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw")
        create_user(session, "bob@example.com", "pw")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _alice(client: TestClient) -> EwsClient:
    return EwsClient(client, username=OWNER, password="pw")


def _mailbox_id(factory: sessionmaker[Session], address: str = OWNER) -> int:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=address)))
        assert mailbox is not None
        return mailbox.id


def _inbox_folder_id(factory: sessionmaker[Session], address: str = OWNER) -> str:
    with session_scope(factory) as session:
        mailbox_id = _mailbox_id(factory, address)
        folder = folder_by_role(session, mailbox_id, SpecialFolder.INBOX)
        assert folder is not None
        return encode_folder_id(mailbox_id, folder.fid)


def _code(response: Element, message: str) -> str:
    found = response.find(f"{_m('ResponseMessages')}/{_m(message)}")
    assert found is not None, message
    code = found.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _only_message(response: Element) -> Element:
    messages = response.find(_m("ResponseMessages"))
    assert messages is not None
    (message,) = list(messages)
    return message


# --------------------------------------------------------------------------- #
# Item ids
# --------------------------------------------------------------------------- #


def _get_item(item_id: str) -> str:
    return (
        "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )


async def test_k78_an_item_id_that_is_garbage_is_malformed_not_not_found(ews: Fixture) -> None:
    _factory, client = ews
    response = await _alice(client).call(_get_item("this-is-not-an-id"))
    assert _code(response, "GetItemResponseMessage") == MALFORMED


async def test_k78_an_empty_item_id_is_invalid_id_empty(ews: Fixture) -> None:
    _factory, client = ews
    response = await _alice(client).call(_get_item(""))
    assert _code(response, "GetItemResponseMessage") == "ErrorInvalidIdEmpty"


async def test_k78_a_folder_id_where_an_item_id_belongs(ews: Fixture) -> None:
    factory, client = ews
    response = await _alice(client).call(_get_item(_inbox_folder_id(factory)))
    assert _code(response, "GetItemResponseMessage") == "ErrorCannotUseFolderIdForItemId"


async def test_k78_a_well_formed_id_of_nothing_is_still_not_found(ews: Fixture) -> None:
    """Gone, or somebody else's: indistinguishable (no existence leak)."""
    factory, client = ews
    mine = encode_item_id(_mailbox_id(factory), 99999)
    theirs = encode_item_id(_mailbox_id(factory, "bob@example.com"), 99999)
    for item_id in (mine, theirs):
        response = await _alice(client).call(_get_item(item_id))
        assert _code(response, "GetItemResponseMessage") == "ErrorItemNotFound"


@pytest.mark.parametrize("element", ["DeleteItem", "MoveItem", "CopyItem"])
async def test_k78_the_malformed_id_reaches_the_other_item_operations(
    ews: Fixture, element: str
) -> None:
    factory, client = ews
    attr = ' DeleteType="HardDelete"' if element == "DeleteItem" else ""
    to_folder = (
        f'<m:ToFolderId><t:FolderId Id="{_inbox_folder_id(factory)}"/></m:ToFolderId>'
        if element != "DeleteItem"
        else ""
    )
    response = await _alice(client).call(
        f"<m:{element}{attr}>{to_folder}"
        f'<m:ItemIds><t:ItemId Id="garbage"/></m:ItemIds></m:{element}>'
    )
    assert _code(response, f"{element}ResponseMessage") == MALFORMED


# --------------------------------------------------------------------------- #
# Folder ids
# --------------------------------------------------------------------------- #


async def test_k78_a_folder_id_that_is_garbage_is_malformed(ews: Fixture) -> None:
    _factory, client = ews
    for op, body in (
        (
            "GetFolder",
            "<m:GetFolder><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape></m:FolderShape>"
            '<m:FolderIds><t:FolderId Id="nonsense"/></m:FolderIds></m:GetFolder>',
        ),
        (
            "DeleteFolder",
            '<m:DeleteFolder DeleteType="HardDelete"><m:FolderIds><t:FolderId Id="nonsense"/>'
            "</m:FolderIds></m:DeleteFolder>",
        ),
        (
            "EmptyFolder",
            '<m:EmptyFolder DeleteType="HardDelete" DeleteSubFolders="false"><m:FolderIds>'
            '<t:FolderId Id="nonsense"/></m:FolderIds></m:EmptyFolder>',
        ),
        (
            "MarkAllItemsAsRead",
            "<m:MarkAllItemsAsRead><m:ReadFlag>true</m:ReadFlag><m:FolderIds>"
            '<t:FolderId Id="nonsense"/></m:FolderIds></m:MarkAllItemsAsRead>',
        ),
        (
            "FindFolder",
            '<m:FindFolder Traversal="Shallow"><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape>'
            '</m:FolderShape><m:ParentFolderIds><t:FolderId Id="nonsense"/></m:ParentFolderIds>'
            "</m:FindFolder>",
        ),
    ):
        response = await _alice(client).call(body)
        assert _code(response, f"{op}ResponseMessage") == MALFORMED, op


async def test_k78_an_item_id_where_a_folder_id_belongs(ews: Fixture) -> None:
    factory, client = ews
    item_id = encode_item_id(_mailbox_id(factory), 1)
    response = await _alice(client).call(
        "<m:GetFolder><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape></m:FolderShape>"
        f'<m:FolderIds><t:FolderId Id="{item_id}"/></m:FolderIds></m:GetFolder>'
    )
    assert _code(response, "GetFolderResponseMessage") == "ErrorCannotUseItemIdForFolderId"


async def test_k78_a_well_formed_folder_id_of_nothing_is_still_not_found(ews: Fixture) -> None:
    factory, client = ews
    gone = encode_folder_id(_mailbox_id(factory), 99999)
    response = await _alice(client).call(
        "<m:GetFolder><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape></m:FolderShape>"
        f'<m:FolderIds><t:FolderId Id="{gone}"/></m:FolderIds></m:GetFolder>'
    )
    # q1-04: Exchange answers a well-formed FolderId of a gone folder ErrorItemNotFound.
    assert _code(response, "GetFolderResponseMessage") == "ErrorItemNotFound"


# --------------------------------------------------------------------------- #
# MoveItem / CopyItem destination
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("element", ["MoveItem", "CopyItem"])
@pytest.mark.parametrize(
    ("destination", "expected"),
    [
        pytest.param('<t:FolderId Id="garbage"/>', MALFORMED, id="garbage-id"),
        pytest.param("", "ErrorFolderNotFound", id="no-folder-named"),
    ],
)
async def test_k78_a_destination_that_is_not_there(
    ews: Fixture, element: str, destination: str, expected: str
) -> None:
    factory, client = ews
    item_id = encode_item_id(_mailbox_id(factory), 1)
    response = await _alice(client).call(
        f"<m:{element}><m:ToFolderId>{destination}</m:ToFolderId>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:{element}>'
    )
    assert _code(response, f"{element}ResponseMessage") == expected


@pytest.mark.parametrize("element", ["MoveItem", "CopyItem"])
async def test_k78_a_well_formed_destination_of_nothing_is_folder_not_found(
    ews: Fixture, element: str
) -> None:
    factory, client = ews
    gone = encode_folder_id(_mailbox_id(factory), 99999)
    item_id = encode_item_id(_mailbox_id(factory), 1)
    response = await _alice(client).call(
        f'<m:{element}><m:ToFolderId><t:FolderId Id="{gone}"/></m:ToFolderId>'
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:{element}>'
    )
    assert _code(response, f"{element}ResponseMessage") == "ErrorFolderNotFound"


# --------------------------------------------------------------------------- #
# An empty request, MessageText, and the code set
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "body",
    [
        '<m:DeleteItem DeleteType="HardDelete"><m:ItemIds/></m:DeleteItem>',
        '<m:DeleteFolder DeleteType="HardDelete"><m:FolderIds/></m:DeleteFolder>',
        '<m:MoveItem><m:ToFolderId><t:DistinguishedFolderId Id="inbox"/></m:ToFolderId>'
        "<m:ItemIds/></m:MoveItem>",
    ],
)
async def test_k78_a_request_naming_nothing_has_no_empty_response_messages(
    ews: Fixture, body: str
) -> None:
    """XSD-validated by the hook: the empty m:ResponseMessages it used to produce is invalid."""
    _factory, client = ews
    response = await _alice(client).call(body)
    messages = response.find(_m("ResponseMessages"))
    assert messages is not None and len(messages) == 1
    (only,) = list(messages)
    assert only.get("ResponseClass") == "Error"
    assert only.findtext(_m("ResponseCode")) == "ErrorSchemaValidation"


async def test_k78_an_error_message_has_its_text_and_link_key_in_schema_order(
    ews: Fixture,
) -> None:
    _factory, client = ews
    response = await _alice(client).call(_get_item("this-is-not-an-id"))
    message = _only_message(response)
    assert [child.tag for child in message][:3] == [
        _m("MessageText"),
        _m("ResponseCode"),
        _m("DescriptiveLinkKey"),
    ]
    assert message.findtext(_m("MessageText")) == message_text(MALFORMED)


async def test_k78_a_success_message_has_neither(ews: Fixture) -> None:
    factory, client = ews
    response = await _alice(client).call(
        "<m:GetFolder><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape></m:FolderShape>"
        '<m:FolderIds><t:DistinguishedFolderId Id="inbox"/></m:FolderIds></m:GetFolder>'
    )
    message = _only_message(response)
    assert message.find(_m("MessageText")) is None
    assert message.find(_m("DescriptiveLinkKey")) is None


def _response_code_literals() -> set[str]:
    """Every string constant of the EWS package that looks like a response code."""
    codes: set[str] = set()
    root = Path(__file__).resolve().parents[2] / "src" / "pyexchangeserver" / "ews"
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and re.fullmatch(r"Error[A-Z][A-Za-z]+", node.value)
            ):
                codes.add(node.value)
    return codes


def _response_code_type() -> set[str]:
    schema = (sv.SCHEMA_DIR / "ews" / "MS-OXWSCDATA-messages.xsd").read_text(encoding="utf-8")
    body = re.search(r'<xs:simpleType name="ResponseCodeType">(.*?)</xs:simpleType>', schema, re.S)
    assert body is not None
    return set(re.findall(r'value="(\w+)"', body.group(1)))


def test_k78_every_response_code_the_server_can_emit_is_in_the_schemas_enumeration() -> None:
    """The first rules code emitted ``ErrorInvalidRule`` / ``ErrorRuleNotFound``: not members of
    ResponseCodeType, so a .NET client could not deserialize the answer."""
    literals = _response_code_literals()
    assert "ErrorItemNotFound" in literals and "ErrorInboxRulesValidationError" in literals
    unknown = {code for code in literals if code not in _response_code_type()}
    # Element / attribute names that happen to start with "Error" are not codes.
    unknown -= {"ErrorCode", "ErrorMessage"}
    assert unknown == set(), f"not in ResponseCodeType: {sorted(unknown)}"


def test_k78_every_response_code_the_server_emits_has_its_own_message_text() -> None:
    codes = _response_code_literals() - {"ErrorCode", "ErrorMessage"}
    assert {code for code in codes if code not in MESSAGE_TEXT} == set()
    assert all(MESSAGE_TEXT[code] for code in codes)


def test_k78_a_code_without_an_entry_still_gets_a_sentence() -> None:
    assert message_text("ErrorFolderCorrupt") == "Folder corrupt."
    assert message_text("ErrorImContactLimitReached") == "Im contact limit reached."
    assert message_text("Nonsense") == "Nonsense."


# --------------------------------------------------------------------------- #
# The cancellation's Sent copy
# --------------------------------------------------------------------------- #


def _subjects(factory: sessionmaker[Session], role: SpecialFolder) -> list[str]:
    with session_scope(factory) as session:
        mailbox_id = _mailbox_id(factory)
        folder = folder_by_role(session, mailbox_id, role)
        assert folder is not None
        return [r.subject for r in session.scalars(select(Item).where(Item.folder_id == folder.id))]


async def _delete_meeting(client: TestClient, disposition: str) -> None:
    c = _alice(client)
    (created,) = await c.create_calendar_meeting(
        "Offsite",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        required=["bob@example.net"],
        send_meeting_invitations="SendOnlyToAll",
    )
    item_id = created.find(f"{_m('Items')}/{_t('CalendarItem')}/{_t('ItemId')}")
    assert item_id is not None
    await c.call(
        f'<m:DeleteItem DeleteType="HardDelete" SendMeetingCancellations="{disposition}">'
        f'<m:ItemIds><t:ItemId Id="{item_id.get("Id")}"/></m:ItemIds></m:DeleteItem>'
    )


async def test_k93_delete_item_send_to_all_and_save_copy_files_the_cancellation(
    ews: Fixture,
) -> None:
    factory, client = ews
    await _delete_meeting(client, "SendToAllAndSaveCopy")
    assert _subjects(factory, SpecialFolder.SENT) == ["Canceled: Offsite"]


async def test_k93_delete_item_send_only_to_all_files_no_copy(ews: Fixture) -> None:
    factory, client = ews
    await _delete_meeting(client, "SendOnlyToAll")
    assert _subjects(factory, SpecialFolder.SENT) == []


def test_k78_the_distinguished_names_without_a_backing_folder_are_exactly_the_unbacked_ones() -> (
    None
):
    """A garbage ``t:FolderId`` is malformed; one of these names as a ``t:DistinguishedFolderId``
    is a valid name with no folder behind it (ErrorFolderNotFound). The synthetic client sends such
    a name as a distinguished reference, which needs the set to be the schema's names that the
    server does not map."""
    schema = (sv.SCHEMA_DIR / "ews" / "MS-OXWSCDATA-types.xsd").read_text(encoding="utf-8")
    body = re.search(
        r'<xs:simpleType name="DistinguishedFolderIdNameType">(.*?)</xs:simpleType>', schema, re.S
    )
    assert body is not None
    names = {n.lower() for n in re.findall(r'value="(\w+)"', body.group(1))}
    assert names - set(DISTINGUISHED_ROLE_BY_NAME) == set(UNBACKED_DISTINGUISHED_NAMES)
