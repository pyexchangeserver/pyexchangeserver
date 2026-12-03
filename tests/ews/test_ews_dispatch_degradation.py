"""Tests for the graceful-degradation typed-error dispatcher.

An in-contract-but-unregistered EWS op ("in-contract" per SERVER_VERSION_INFO /
DEFAULT_REQUEST_VERSION="Exchange2013_SP1") gets a typed ``ErrorInvalidRequest``
ResponseMessage at HTTP 200 instead of the bare ``soap:Client`` HTTP-500 fault,
to stop matrix-client (macOS-EWS / Outlook-for-Mac) retry loops. This module
covers the two concrete matrix-client triggers (FindPeople, GetPersona) and the sibling error
paths (malformed body -> 400, bad auth -> 401) that must NOT be swept into the typed-200 path.

FindPeople/GetPersona have no separate handler: both are, and remain, unregistered ops that
fall through this same catch-all. The PersonaType/real-persona-search build is a permanent
decline.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.soap import build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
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


def _auth_header() -> dict[str, str]:
    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    return {"Authorization": f"Basic {token}", "Content-Type": "text/xml"}


def _assert_typed_error_shape(body: bytes, op_name: str) -> None:
    """Assert the FULL ``typed_error_response`` (soap.py) wire shape for an
    in-contract-but-unregistered op named ``op_name``: a name-echoing
    ``m:<op_name>Response`` wrapper, ``ResponseClass="Error"``, ``MessageText``
    emitted BEFORE ``ResponseCode`` (per the ``ResponseMessageType`` element
    sequence — the ordering ``response_message`` cannot produce), the typed
    ``ErrorInvalidRequest`` code, and the always-stamped ``ServerVersionInfo``.

    This only pins the shared shape common to BOTH the batch and non-batch
    envelopes (name echo, ResponseClass, element order, ServerVersionInfo) —
    it deliberately does not assert presence/absence of ``m:ResponseMessages``,
    since that differs between the two families (see
    ``_assert_batch_error_shape`` / ``_assert_non_batch_error_shape`` below).
    """
    assert f"<m:{op_name}Response".encode() in body
    assert b'ResponseClass="Error"' in body
    message_text_tag = b"<m:MessageText>"
    response_code_tag = b"<m:ResponseCode>ErrorInvalidRequest</m:ResponseCode>"
    assert message_text_tag in body
    assert response_code_tag in body
    assert body.index(message_text_tag) < body.index(response_code_tag), (
        "MessageText must precede ResponseCode per ResponseMessageType element order"
    )
    assert op_name.encode() in body  # echoed in MessageText
    assert b"<t:ServerVersionInfo" in body


def _assert_batch_error_shape(body: bytes, op_name: str) -> None:
    """Assert the BATCH envelope shape (fix #14 baseline, unchanged): the
    message is wrapped in an ``m:ResponseMessages`` collection and the
    per-item element is named generically ``m:<op_name>ResponseMessage``."""
    assert b"<m:ResponseMessages>" in body
    assert f"<m:{op_name}ResponseMessage ".encode() in body


async def test_in_contract_unimplemented_op_returns_typed_error(ews: Fixture) -> None:
    """ConvertId (a real Exchange2013_SP1-schema element with no registered
    handler) gets a typed 200, not a 500 fault.

    Uses ConvertId, not ExpandDL: ExpandDL was this test's original exemplar,
    but it now has a real registered handler over the DistList
    Members store, so it no longer falls through this catch-all —
    see tests/ews/test_ews_expanddl.py for its real behavior."""
    _factory, client = ews
    response = await client.post(
        EWS_PATH,
        data=build_request_envelope("<m:ConvertId/>").encode("utf-8"),
        headers=_auth_header(),
    )
    assert response.status == 200
    body = await response.read()
    assert b"<m:ConvertIdResponse" in body
    assert b'ResponseClass="Error"' in body
    assert b"<m:ResponseCode>ErrorInvalidRequest</m:ResponseCode>" in body
    assert b"ConvertId" in body  # echoed in MessageText
    assert b"<t:ServerVersionInfo" in body
    # fix #14 pin: a batch op (everything except FindPeople/GetPersona) keeps
    # the m:ResponseMessages collection wrapper and the generic
    # m:<op_name>ResponseMessage element name — unchanged by that fix.
    _assert_batch_error_shape(body, "ConvertId")


async def test_findpeople_returns_typed_error(ews: Fixture) -> None:
    """FindPeople is one of the two concrete matrix-client (macOS Contacts)
    retry-loop triggers the dispatcher was built to mitigate. This pins the case with the FULL
    typed_error_response shape (no separate handler; it rides the dispatcher, see module
    docstring)."""
    _factory, client = ews
    response = await client.post(
        EWS_PATH,
        data=build_request_envelope("<m:FindPeople/>").encode("utf-8"),
        headers=_auth_header(),
    )
    assert response.status == 200
    body = await response.read()
    _assert_typed_error_shape(body, "FindPeople")
    # fix #14: FindPeople is a NON-batch [MS-OXWSPERS] §3.1.4.1.3.3 op — the
    # response element IS the ResponseMessageType itself (ResponseClass lives
    # directly on m:FindPeopleResponse), so there must be no m:ResponseMessages
    # collection wrapper and no separate m:FindPeopleResponseMessage child.
    assert b"<m:ResponseMessages>" not in body
    assert b"<m:FindPeopleResponseMessage" not in body
    assert b'<m:FindPeopleResponse ResponseClass="Error">' in body


async def test_getpersona_returns_typed_error(ews: Fixture) -> None:
    """GetPersona is the second concrete matrix-client trigger this module pins
    (sibling of FindPeople above) — like FindPeople it is, and remains, unregistered and falls
    through the dispatcher catch-all; the real PersonaType/persona-search build is a permanent
    decline."""
    _factory, client = ews
    response = await client.post(
        EWS_PATH,
        data=build_request_envelope("<m:GetPersona/>").encode("utf-8"),
        headers=_auth_header(),
    )
    assert response.status == 200
    body = await response.read()
    _assert_typed_error_shape(body, "GetPersona")
    # GetPersona is NON-batch ([MS-OXWSPERS] §3.1.4.2): its answer is the type-named
    # m:GetPersonaResponseMessage ITSELF as the Body child (the WSDL output part is
    # tns:GetPersonaResponseMessage; there is no m:GetPersonaResponse element), not the generic
    # m:ResponseMessage name or an m:ResponseMessages collection (it used to be nested in a
    # m:GetPersonaResponse, which no schema declares).
    assert b"<m:ResponseMessages>" not in body
    assert b"<m:GetPersonaResponse>" not in body
    assert b'<m:GetPersonaResponseMessage ResponseClass="Error">' in body


async def test_malformed_body_still_returns_400(ews: Fixture) -> None:
    """An unparseable body stays a plain HTTP 400 — never swept into the
    typed-200 unknown-operation path."""
    _factory, client = ews
    response = await client.post(
        EWS_PATH,
        data=b"<not-an-envelope",
        headers=_auth_header(),
    )
    assert response.status == 400


async def test_unauthenticated_op_still_returns_401(ews: Fixture) -> None:
    """Missing/bad credentials stay a plain HTTP 401 — never swept into the
    typed-200 unknown-operation path, even for an op with no handler."""
    _factory, client = ews
    response = await client.post(
        EWS_PATH,
        data=build_request_envelope("<m:ConvertId/>").encode("utf-8"),
        headers={"Content-Type": "text/xml"},
    )
    assert response.status == 401
