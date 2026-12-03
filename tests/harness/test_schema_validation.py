"""The Layer-1 schema validators themselves (``tests/support/schema_validation.py``).

The central hook that applies them to every EAS/EWS response of the whole suite lives in
``tests/conftest.py``; these tests pin what the validators accept and reject, that the hook is
really installed on apps the suite builds, and that ``known_violations.py`` stays well-formed.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from lxml import etree  # ty: ignore[unresolved-import]  (no stubs; compiled module)
from sqlalchemy.orm import Session, sessionmaker

import pyexchangeserver.eas.transport as eas_transport
import schema_validation as sv
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.codepages import CODE_PAGE_TOKENS
from pyexchangeserver.eas.transport import EAS_PATH, WBXML_CONTENT_TYPE, build_eas_app
from pyexchangeserver.eas.wbxml import Element, encode
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import build_response_envelope
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from schemas.known_violations import KNOWN_VIOLATIONS, KnownViolation

# --------------------------------------------------------------------------- #
# Schema composition
# --------------------------------------------------------------------------- #


def test_both_schema_sets_compile_and_are_cached() -> None:
    assert sv.eas_schema() is sv.eas_schema()
    assert sv.ews_schema() is sv.ews_schema()


def test_every_vendored_xsd_is_part_of_a_set() -> None:
    assert len(list((sv.SCHEMA_DIR / "ews").glob("*.xsd"))) == 55
    assert len(list((sv.SCHEMA_DIR / "eas").glob("*.xsd"))) == 41


# --------------------------------------------------------------------------- #
# EAS
# --------------------------------------------------------------------------- #


def _folder_sync(*extra: Element, status: str = "1") -> Element:
    root = Element("FolderHierarchy", "FolderSync")
    root.add(Element("FolderHierarchy", "Status", text=status))
    root.add(Element("FolderHierarchy", "SyncKey", text="1"))
    changes = root.add(Element("FolderHierarchy", "Changes"))
    changes.add(Element("FolderHierarchy", "Count", text="0"))
    for element in extra:
        changes.add(element)
    return root


def test_eas_valid_response_has_no_violations() -> None:
    assert sv.validate_eas(encode(_folder_sync()), "FolderSync") == []


def test_eas_empty_body_is_valid() -> None:
    assert sv.validate_eas(b"", "SendMail") == []


def test_eas_out_of_order_elements_are_reported_with_a_prefix_free_path() -> None:
    bad = Element("FolderHierarchy", "FolderSync")
    bad.add(Element("FolderHierarchy", "SyncKey", text="1"))  # Status must come first
    bad.add(Element("FolderHierarchy", "Status", text="1"))
    (violation,) = sv.validate_eas(encode(bad), "FolderSync")
    assert violation.proto == "EAS"
    assert violation.context == "FolderSync"
    assert violation.path == "FolderSync/SyncKey"
    assert "not expected" in violation.message


def test_eas_wrong_datatype_is_reported() -> None:
    violations = sv.validate_eas(encode(_folder_sync(status="soon")), "FolderSync")
    assert [v.path for v in violations] == ["FolderSync/Status"]


def test_eas_unknown_token_is_reported() -> None:
    count = next(t for t, name in CODE_PAGE_TOKENS[7].items() if name == "Count")
    wire = encode(_folder_sync())
    assert wire.count(bytes([count | 0x40])) == 1
    # Token 0x3E is not defined on the FolderHierarchy page; the decoder keeps a placeholder node
    # (Tag0x3E) and the schema rejects it, as it would a real client's strict parser.
    violations = sv.validate_eas(wire.replace(bytes([count | 0x40]), bytes([0x7E])), "FolderSync")
    assert any("Tag0x3E" in v.message for v in violations)


def test_eas_response_root_must_match_the_command() -> None:
    violations = sv.validate_eas(encode(_folder_sync()), "Sync")
    assert any("expected AirSync:Sync" in v.message for v in violations)


def test_eas_undecodable_body_is_reported() -> None:
    (violation,) = sv.validate_eas(b"\x03\x01\x6a\x00\x00\x07", "FolderSync")
    assert "not decodable WBXML" in violation.message


def _sync_with_email(*, opaque: bool) -> Element:
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Email", "Subject", text="hi"))
    if opaque:
        app.add(Element("Email2", "ConversationId", data=b"\x01\x02\x03\x04"))
        app.add(Element("Email2", "ConversationIndex", data=b"\x05\x06"))
    else:
        app.add(Element("Email2", "ConversationId", text="AQIDBA=="))
        app.add(Element("Email2", "ConversationIndex", text="BQY="))
    return app


def test_opaque_check_accepts_opaque_conversation_id_and_index() -> None:
    assert sv.check_eas_opaque(_sync_with_email(opaque=True), "Sync") == []


def test_opaque_check_rejects_inline_string_conversation_id_and_index() -> None:
    violations = sv.check_eas_opaque(_sync_with_email(opaque=False), "Sync")
    assert [v.path for v in violations] == [
        "ApplicationData/ConversationId",
        "ApplicationData/ConversationIndex",
    ]
    assert all("OPAQUE" in v.message for v in violations)


def test_opaque_data_in_a_binary_element_becomes_base64_text_for_validation() -> None:
    xml = sv.eas_to_xml(_sync_with_email(opaque=True))
    by_tag = {child.tag.rsplit("}", 1)[-1]: child.text for child in xml}
    assert by_tag["ConversationId"] == "AQIDBA=="
    assert by_tag["ConversationIndex"] == "BQY="


def test_binary_elements_include_the_curated_conversation_fields() -> None:
    assert ("Email2", "ConversationId") in sv.binary_elements()
    assert ("Email2", "ConversationIndex") in sv.binary_elements()


# --------------------------------------------------------------------------- #
# EWS
# --------------------------------------------------------------------------- #

_EMPTY_FOLDER_OK = (
    "<m:EmptyFolderResponse><m:ResponseMessages>"
    '<m:EmptyFolderResponseMessage ResponseClass="Success">'
    "<m:ResponseCode>NoError</m:ResponseCode>"
    "</m:EmptyFolderResponseMessage></m:ResponseMessages></m:EmptyFolderResponse>"
)


def test_ews_valid_envelope_has_no_violations() -> None:
    assert sv.validate_ews(build_response_envelope(_EMPTY_FOLDER_OK)) == []


def test_ews_unexpected_element_is_reported_with_a_prefix_free_path() -> None:
    bad = _EMPTY_FOLDER_OK.replace(
        "</m:EmptyFolderResponseMessage>", "<m:Bogus/></m:EmptyFolderResponseMessage>"
    )
    (violation,) = sv.validate_ews(build_response_envelope(bad))
    assert violation.proto == "EWS"
    assert violation.context == "EmptyFolderResponse"
    assert violation.path == (
        "EmptyFolderResponse/ResponseMessages/EmptyFolderResponseMessage/Bogus"
    )
    assert "m:Bogus" in violation.message


def test_ews_invalid_enum_value_is_reported() -> None:
    bad = _EMPTY_FOLDER_OK.replace("NoError", "NotAResponseCode")
    violations = sv.validate_ews(build_response_envelope(bad))
    assert [v.path.rsplit("/", 1)[-1] for v in violations] == ["ResponseCode"]


def test_ews_server_version_info_header_is_validated_too() -> None:
    envelope = build_response_envelope(_EMPTY_FOLDER_OK).replace(
        "<t:ServerVersionInfo", "<t:ServerVersionInfo Bogus='1'"
    )
    violations = sv.validate_ews(envelope)
    assert [v.context for v in violations] == ["ServerVersionInfo"]


def test_ews_operations_without_an_xsd_are_allowlisted_not_violations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An implemented operation outside the schema set is reported as skipped, not as a violation.
    (It used the Out of Office response as its example; that operation has a schema now -- the
    specification's own, in tests/schemas/ews-spec -- so an imaginary one stands in.)"""
    registered = sv._is_registered
    monkeypatch.setattr(sv, "_is_registered", lambda op: op == "Imaginary" or registered(op))
    monkeypatch.setitem(sv.EWS_OPERATIONS_WITHOUT_SCHEMA, "ImaginaryResponse", "test")
    body = "<m:ImaginaryResponse><m:ResponseMessage/></m:ImaginaryResponse>"
    violations, skipped = sv._validate_ews(build_response_envelope(body))
    assert violations == []
    assert skipped == ["ImaginaryResponse"]


def test_ews_unregistered_operation_response_is_checked_as_a_stand_in() -> None:
    """An in-contract-but-unregistered operation draws a typed error whose root is whatever the
    client called. It used to be skipped (no XSD names it); it is now validated against a
    stand-in of the same shape, so a malformed one is a violation."""
    ok = (
        "<m:NoSuchOperationResponse><m:ResponseMessages>"
        '<m:NoSuchOperationResponseMessage ResponseClass="Error">'
        "<m:MessageText>x</m:MessageText><m:ResponseCode>ErrorInvalidRequest</m:ResponseCode>"
        "<m:DescriptiveLinkKey>0</m:DescriptiveLinkKey>"
        "</m:NoSuchOperationResponseMessage></m:ResponseMessages></m:NoSuchOperationResponse>"
    )
    assert sv._validate_ews(build_response_envelope(ok)) == ([], [])
    empty = "<m:NoSuchOperationResponse><m:ResponseMessages/></m:NoSuchOperationResponse>"
    violations, skipped = sv._validate_ews(build_response_envelope(empty))
    assert skipped == []
    assert violations, "a batch answer with no message inside is not valid"


def test_ews_registered_operation_with_an_unknown_root_is_a_violation() -> None:
    body = "<m:GetFolderResponsee><m:ResponseMessages/></m:GetFolderResponsee>"  # a typo'd root
    (violation,) = sv.validate_ews(build_response_envelope(body))
    assert "No matching global declaration" in violation.message


def test_every_allowlisted_operation_is_registered_and_really_has_no_schema() -> None:
    """Keeps the allowlist honest: a registered op, and no global element in the XSD set."""
    for name in sv.EWS_OPERATIONS_WITHOUT_SCHEMA:
        assert sv._is_registered(name.removesuffix("Response")), name
        root = etree.fromstring(f'<m:{name} xmlns:m="{sv._EWS_MESSAGES}"/>'.encode())
        assert not sv.ews_schema().validate(root)
        assert "No matching global declaration" in str(sv.ews_schema().error_log.last_error)


def test_ews_fault_and_garbage_are_reported() -> None:
    assert sv.validate_ews(b"<not-closed>")[0].message.startswith("response is not well-formed")
    assert "not a SOAP Envelope" in sv.validate_ews(b"<a/>")[0].message


# --------------------------------------------------------------------------- #
# known_violations.py
# --------------------------------------------------------------------------- #


def test_known_violations_are_well_formed() -> None:
    for known in KNOWN_VIOLATIONS:
        assert known.proto in {"EAS", "EWS"}, known
        assert known.reason.strip(), f"{known} needs a reason"
        assert known.fix.strip(), f"{known} must say what server change removes it"
        for pattern in (known.context, known.path, known.message):
            re.compile(pattern)


def test_known_violation_matching_is_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = KnownViolation(
        proto="EAS",
        context="Sync",
        path=r"Sync/.*/IsResponseRequested",
        reason="test",
        fix="test",
        message="not expected",
    )
    monkeypatch.setattr(sv, "KNOWN_VIOLATIONS", (entry,))
    hit = sv.Violation("EAS", "Sync", "Sync/A/B/IsResponseRequested", "Element is not expected")
    assert sv.match_known(hit) is entry
    for miss in (
        sv.Violation("EWS", "Sync", "Sync/A/IsResponseRequested", "not expected"),
        sv.Violation("EAS", "Search", "Sync/A/IsResponseRequested", "not expected"),
        sv.Violation("EAS", "Sync", "Sync/A/Other", "not expected"),
        sv.Violation("EAS", "Sync", "Sync/A/IsResponseRequested", "invalid value"),
    ):
        assert sv.match_known(miss) is None


# --------------------------------------------------------------------------- #
# The central hook (installed by tests/conftest.py on every app the suite builds)
# --------------------------------------------------------------------------- #

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def servers(tmp_path: Path) -> AsyncIterator[tuple[TestClient, TestClient]]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'hook.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    eas = TestClient(TestServer(build_eas_app(factory)))
    ews = TestClient(TestServer(build_ews_app(factory)))
    await eas.start_server()
    await ews.start_server()
    try:
        yield eas, ews
    finally:
        await eas.close()
        await ews.close()


async def test_hook_validates_real_eas_and_ews_responses(
    servers: tuple[TestClient, TestClient],
) -> None:
    eas, ews = servers
    before = dict(sv.HOOK.validated)
    await EasClient(eas, username="alice@example.com", password="pw").folder_sync()
    await EwsClient(ews, username="alice@example.com", password="pw").get_folder("inbox")
    assert sv.HOOK.validated["EAS"] == before.get("EAS", 0) + 1
    assert sv.HOOK.validated["EWS"] == before.get("EWS", 0) + 1
    assert sv.HOOK.pending == []


async def _serve_invalid_eas() -> AsyncIterator[TestClient]:
    """An EAS-path app (with the suite's hook installed) answering with a schema-invalid body."""

    async def handler(_request: web.Request) -> web.Response:
        bad = Element("FolderHierarchy", "FolderSync")
        bad.add(Element("FolderHierarchy", "SyncKey", text="1"))
        bad.add(Element("FolderHierarchy", "Status", text="1"))
        return web.Response(body=encode(bad), content_type=WBXML_CONTENT_TYPE)

    app = web.Application()
    eas_transport.install_access_log(app)  # the conftest-patched name: adds the hook
    app.router.add_route("POST", EAS_PATH, handler)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


async def _post_folder_sync(client: TestClient) -> None:
    response = await client.post(
        EAS_PATH + "?Cmd=FolderSync&User=a&DeviceId=d&DeviceType=t", data=b""
    )
    assert response.status == 200


async def test_hook_records_a_violation_in_a_served_response() -> None:
    sv.HOOK.begin_test()
    async for client in _serve_invalid_eas():
        await _post_folder_sync(client)
    (violation,) = sv.HOOK.end_test()  # drained here, so the autouse fixture sees a clean test
    assert violation.path == "FolderSync/SyncKey"


@pytest.mark.no_schema_validation
async def test_marker_opts_a_test_out_of_the_failure() -> None:
    async for client in _serve_invalid_eas():
        await _post_folder_sync(client)
    assert sv.HOOK.pending  # still recorded; the autouse fixture must not fail this test
