"""UpdateDelegate keeps the flags the request leaves out.

``t:DelegateUserType`` makes ReceiveCopiesOfMeetingMessages and ViewPrivateItems optional, and an
update that names only a folder permission level is the ordinary partial update. It used to read
"element absent" as false, so changing a delegate's Calendar level silently revoked
ViewPrivateItems (the delegate lost sight of private items) and meeting-message copies. Also:
GetDelegate honours IncludePermissions="false" and leaves out DeliverMeetingRequests for NoForward.
Every response is validated against the vendored [MS-OXWSDLGM] schema by the suite hook.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element, fromstring

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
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
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'deleg.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "boss@example.com", "pw")
        create_user(session, "dave@example.com", "pw")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


async def _post(client: TestClient, body_xml: str) -> Element:
    token = base64.b64encode(b"boss@example.com:pw").decode()
    response = await client.post(
        EWS_PATH,
        data=build_request_envelope(body_xml).encode(),
        headers={"Content-Type": "text/xml", "Authorization": f"Basic {token}"},
    )
    assert response.status == 200
    return fromstring(await response.read())


def _user(extra: str = "") -> str:
    return (
        "<t:DelegateUser><t:UserId><t:PrimarySmtpAddress>dave@example.com"
        f"</t:PrimarySmtpAddress></t:UserId>{extra}</t:DelegateUser>"
    )


def _delegates(op: str, user_xml: str, deliver: str = "") -> str:
    return (
        f"<m:{op}><m:Mailbox><t:EmailAddress>boss@example.com</t:EmailAddress></m:Mailbox>"
        f"<m:DelegateUsers>{user_xml}</m:DelegateUsers>{deliver}</m:{op}>"
    )


def _calendar_level(level: str) -> str:
    return (
        "<t:DelegatePermissions>"
        f"<t:CalendarFolderPermissionLevel>{level}</t:CalendarFolderPermissionLevel>"
        "</t:DelegatePermissions>"
    )


async def _flags(client: TestClient) -> tuple[str, str]:
    root = await _post(
        client,
        '<m:GetDelegate IncludePermissions="true"><m:Mailbox><t:EmailAddress>boss@example.com'
        "</t:EmailAddress></m:Mailbox></m:GetDelegate>",
    )
    user = root.find(f".//{_m('DelegateUser')}")
    assert user is not None
    return (
        user.findtext(_t("ReceiveCopiesOfMeetingMessages")) or "",
        user.findtext(_t("ViewPrivateItems")) or "",
    )


async def test_a_partial_update_keeps_the_flags_it_does_not_name(ews: Fixture) -> None:
    _factory, client = ews
    await _post(
        client,
        _delegates(
            "AddDelegate",
            _user(
                _calendar_level("Reviewer")
                + "<t:ReceiveCopiesOfMeetingMessages>true</t:ReceiveCopiesOfMeetingMessages>"
                "<t:ViewPrivateItems>true</t:ViewPrivateItems>"
            ),
        ),
    )
    assert await _flags(client) == ("true", "true")

    await _post(client, _delegates("UpdateDelegate", _user(_calendar_level("Editor"))))

    assert await _flags(client) == ("true", "true")  # both survive
    root = await _post(
        client,
        '<m:GetDelegate IncludePermissions="true"><m:Mailbox><t:EmailAddress>boss@example.com'
        "</t:EmailAddress></m:Mailbox></m:GetDelegate>",
    )
    assert root.findtext(f".//{_t('CalendarFolderPermissionLevel')}") == "Editor"


async def test_an_update_names_one_flag_and_the_other_stays(ews: Fixture) -> None:
    _factory, client = ews
    await _post(
        client,
        _delegates(
            "AddDelegate",
            _user(
                "<t:ReceiveCopiesOfMeetingMessages>true</t:ReceiveCopiesOfMeetingMessages>"
                "<t:ViewPrivateItems>true</t:ViewPrivateItems>"
            ),
        ),
    )
    await _post(
        client,
        _delegates("UpdateDelegate", _user("<t:ViewPrivateItems>false</t:ViewPrivateItems>")),
    )
    assert await _flags(client) == ("true", "false")
    await _post(
        client,
        _delegates(
            "UpdateDelegate",
            _user("<t:ReceiveCopiesOfMeetingMessages>false</t:ReceiveCopiesOfMeetingMessages>"),
        ),
    )
    assert await _flags(client) == ("false", "false")


async def test_a_flag_set_to_one_is_true(ews: Fixture) -> None:
    """xs:boolean allows 1 and 0 as well as true and false."""
    _factory, client = ews
    await _post(
        client, _delegates("AddDelegate", _user("<t:ViewPrivateItems>1</t:ViewPrivateItems>"))
    )
    assert await _flags(client) == ("false", "true")


async def test_add_delegate_takes_an_omitted_flag_as_false(ews: Fixture) -> None:
    _factory, client = ews
    await _post(client, _delegates("AddDelegate", _user(_calendar_level("Reviewer"))))
    assert await _flags(client) == ("false", "false")


async def test_get_delegate_without_permissions_when_not_asked_for(ews: Fixture) -> None:
    _factory, client = ews
    await _post(client, _delegates("AddDelegate", _user(_calendar_level("Editor"))))
    root = await _post(
        client,
        '<m:GetDelegate IncludePermissions="false"><m:Mailbox><t:EmailAddress>boss@example.com'
        "</t:EmailAddress></m:Mailbox></m:GetDelegate>",
    )
    user = root.find(f".//{_m('DelegateUser')}")
    assert user is not None
    assert user.find(_t("DelegatePermissions")) is None
    assert user.find(_t("ViewPrivateItems")) is not None  # the flags still come with it


async def test_get_delegate_leaves_out_deliver_meeting_requests_for_no_forward(
    ews: Fixture,
) -> None:
    """[MS-OXWSDLGM] 3.1.4.2.3.1, product note 2: Exchange omits the element for NoForward."""
    _factory, client = ews
    await _post(
        client,
        _delegates(
            "AddDelegate",
            _user(),
            "<m:DeliverMeetingRequests>NoForward</m:DeliverMeetingRequests>",
        ),
    )
    root = await _post(
        client,
        '<m:GetDelegate IncludePermissions="true"><m:Mailbox><t:EmailAddress>boss@example.com'
        "</t:EmailAddress></m:Mailbox></m:GetDelegate>",
    )
    assert root.find(f".//{_m('DeliverMeetingRequests')}") is None
    with_scope = await _post(
        client,
        _delegates(
            "UpdateDelegate",
            _user(),
            "<m:DeliverMeetingRequests>DelegatesAndMe</m:DeliverMeetingRequests>",
        ),
    )
    assert with_scope.find(f".//{_m('UpdateDelegateResponse')}") is not None
    got = await _post(
        client,
        '<m:GetDelegate IncludePermissions="true"><m:Mailbox><t:EmailAddress>boss@example.com'
        "</t:EmailAddress></m:Mailbox></m:GetDelegate>",
    )
    assert got.findtext(f".//{_m('DeliverMeetingRequests')}") == "DelegatesAndMe"


async def test_a_refusal_carries_its_message_text(ews: Fixture) -> None:
    _factory, client = ews
    root = await _post(
        client,
        _delegates(
            "AddDelegate",
            "<t:DelegateUser><t:UserId><t:PrimarySmtpAddress>ghost@example.com"
            "</t:PrimarySmtpAddress></t:UserId></t:DelegateUser>",
        ),
    )
    message = root.find(f".//{_m('DelegateUserResponseMessageType')}")
    assert message is not None and message.get("ResponseClass") == "Error"
    assert message.findtext(_m("ResponseCode")) == "ErrorDelegateNoUser"
    assert message.findtext(_m("MessageText"))
