"""The EWS ImpersonationDenied fault does not XML-escape the attacker-supplied address.

Attacker: (3) another signed-in account. Any authenticated EWS request carrying an
``ExchangeImpersonation``/``ConnectingSID`` header naming an address that does not resolve to a
local mailbox draws ``ImpersonationDeniedError(f"no mailbox for {address!r}")``
(``ews/access.py``); the transport builds its fault with ``build_fault("soap:Sender",
f"ErrorImpersonateUserDenied: {exc}")`` (``ews/transport.py``). ``build_fault`` (``ews/soap.py``)
runs the faultstring through ``xml_clean`` only -- which strips illegal control characters but
does not escape ``& < >`` -- unlike every other response string in the codebase (``xml_text`` /
``xml_attr`` both ``escape()`` first). The address reaches the fault as a literal Python string
because defusedxml already unescaped the wire's XML entities while parsing the *request*; a
``<`` or ``&`` the client sent as ``&lt;``/``&amp;`` in the SOAP header comes out of the parser as
a real ``<``/``&`` character, which this fault then writes back out unescaped.

Impact is confined to the attacker's own response (there is no path to another principal's data),
but it is a real correctness bug, not merely theoretical: the injected text can break the
well-formedness of the server's own fault document.

Secure behaviour asserted: the fault response must be well-formed XML, and the faultstring text
must not let the attacker terminate the ``<faultstring>`` element early. One tiny authenticated
request is all this takes -- no sizing concern.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import ParseError
from xml.etree.ElementTree import fromstring as strict_fromstring

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from pyexchangeserver.ews.soap import NS_SOAP, build_fault, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

_GET_FOLDER = (
    "<m:GetFolder><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape></m:FolderShape>"
    '<m:FolderIds><t:DistinguishedFolderId Id="inbox"/></m:FolderIds></m:GetFolder>'
)


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[TestClient]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "mallory@example.com", "pw")  # the attacker's own account
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()
        engine.dispose()


def _auth() -> dict[str, str]:
    token = base64.b64encode(b"mallory@example.com:pw").decode("ascii")
    return {"Authorization": f"Basic {token}", "Content-Type": "text/xml"}


async def test_impersonation_fault_is_well_formed_xml_for_an_injecting_address(
    ews: TestClient,
) -> None:
    """An ExchangeImpersonation address designed to close </faultstring> early must not do so."""
    # Wire form uses proper XML entities (a well-formed REQUEST); defusedxml decodes them to a
    # literal "nobody</faultstring>@example.com" before ews/access.py ever sees the address.
    body = build_request_envelope(_GET_FOLDER, impersonate="nobody&lt;/faultstring&gt;@example.com")
    response = await ews.post(EWS_PATH, data=body.encode("utf-8"), headers=_auth())
    text = await response.text()

    # ImpersonationDeniedError -> the fault path; just confirms we reached build_fault, not
    # itself the finding.
    assert response.status == 500

    try:
        strict_fromstring(text)
    except ParseError as exc:
        pytest.fail(  # noqa: PT011 - this *is* the assertion; see module docstring
            f"the server's own fault response is not well-formed XML: {exc}\n"
            f"faultstring was built from the unescaped attacker-controlled address; "
            f"response body: {text!r}"
        )


def _fault_text(document: str, tag: str) -> str | None:
    """The text of a ``soap:Fault`` child (``faultcode`` / ``faultstring``) of ``document``."""
    return strict_fromstring(document).findtext(f"{{{NS_SOAP}}}Body/{{{NS_SOAP}}}Fault/{tag}")


@pytest.mark.parametrize(
    "faultstring",
    [
        "ErrorImpersonateUserDenied: no mailbox for 'nobody@example.com'",  # control: plain text
        "a < b & c > d",
        "</faultstring></soap:Fault><injected/>",
        "&lt;looks&amp;escaped&gt;",  # plain text that only looks escaped: it comes back as written
    ],
)
def test_build_fault_writes_both_strings_escaped_exactly_once(faultstring: str) -> None:
    fault = build_fault("soap:Sender", faultstring)
    assert _fault_text(fault, "faultcode") == "soap:Sender"
    assert _fault_text(fault, "faultstring") == faultstring


@pytest.mark.parametrize(
    ("wire_address", "address"),
    [
        ("nobody@example.com", "nobody@example.com"),  # control: an ordinary address
        ("a&amp;b@example.com", "a&b@example.com"),
        ("nobody&lt;/faultstring&gt;@example.com", "nobody</faultstring>@example.com"),
        ("x&amp;lt;@example.com", "x&lt;@example.com"),  # must not be escaped twice
    ],
)
async def test_impersonation_fault_quotes_the_address_as_the_client_wrote_it(
    ews: TestClient, wire_address: str, address: str
) -> None:
    body = build_request_envelope(_GET_FOLDER, impersonate=wire_address)
    response = await ews.post(EWS_PATH, data=body.encode("utf-8"), headers=_auth())
    assert response.status == 500
    assert _fault_text(await response.text(), "faultstring") == (
        f"ErrorImpersonateUserDenied: no mailbox for {address!r}"
    )
