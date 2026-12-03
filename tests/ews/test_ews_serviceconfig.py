"""End-to-end EWS GetServiceConfiguration tests driven by the Layer-2 synthetic client.

Mirrors the GetServerTimeZones read-op block in ``test_ews_meetings.py``: a
minimal in-process aiohttp server, real SOAP envelopes + Basic auth via
``EwsClient.call``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

import schema_validation as sv
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T, build_response_envelope, local_name
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    UserAddress,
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


def _response_messages(operation: Element) -> list[Element]:
    """The ``m:ServiceConfigurationResponseMessageType`` elements under ``m:ResponseMessages``
    ([MS-OXWCONFIG] 3.1.4.1.3.7: that is the element's literal name)."""
    messages = operation.find(_m("ResponseMessages"))
    assert messages is not None, "missing <m:ResponseMessages>"
    found = list(messages)
    assert all(m.tag == _m("ServiceConfigurationResponseMessageType") for m in found), [
        m.tag for m in found
    ]
    return found


def _response_message(operation: Element) -> Element:
    (message,) = _response_messages(operation)
    return message


async def test_get_service_configuration_returns_success(ews: Fixture) -> None:
    """[MS-OXWCONFIG] 4.2: ``ResponseClass`` and ``ResponseCode`` sit on the response element
    itself, and every requested name has its own message."""
    _, client = ews
    operation = await _make_client(client).call(
        "<m:GetServiceConfiguration></m:GetServiceConfiguration>"
    )
    assert operation.tag == _m("GetServiceConfigurationResponse")
    assert operation.get("ResponseClass") == "Success"
    code = operation.find(_m("ResponseCode"))
    assert code is not None and code.text == "NoError"
    message = _response_message(operation)
    assert message.get("ResponseClass") == "Success"
    message_code = message.find(_m("ResponseCode"))
    assert message_code is not None and message_code.text == "NoError"


async def test_mailtips_disabled(ews: Fixture) -> None:
    _, client = ews
    operation = await _make_client(client).call(
        "<m:GetServiceConfiguration></m:GetServiceConfiguration>"
    )
    message = _response_message(operation)
    # The configuration element is a MESSAGES-namespace element; its members are types-namespace.
    mailtips = message.find(_m("MailTipsConfiguration"))
    assert mailtips is not None, "missing <m:MailTipsConfiguration>"
    assert message.find(_t("MailTipsConfiguration")) is None
    enabled = mailtips.find(_t("MailTipsEnabled"))
    assert enabled is not None and enabled.text == "false"


async def test_mailtips_configuration_element_order(ews: Fixture) -> None:
    _, client = ews
    operation = await _make_client(client).call(
        "<m:GetServiceConfiguration></m:GetServiceConfiguration>"
    )
    message = _response_message(operation)
    mailtips = message.find(_m("MailTipsConfiguration"))
    assert mailtips is not None
    tags = [local_name(child.tag) for child in mailtips]
    assert tags == [
        "MailTipsEnabled",
        "MaxRecipientsPerGetMailTipsRequest",
        "MaxMessageSize",
        "LargeAudienceThreshold",
        "ShowExternalRecipientCount",
        "InternalDomains",
        "PolicyTipsEnabled",
        "LargeAudienceCap",
    ]


async def test_only_requested_configuration_echoed(ews: Fixture) -> None:
    _, client = ews
    operation = await _make_client(client).call(
        "<m:GetServiceConfiguration>"
        "<m:RequestedConfiguration>"
        "<m:ConfigurationName>MailTips</m:ConfigurationName>"
        "</m:RequestedConfiguration>"
        "</m:GetServiceConfiguration>"
    )
    message = _response_message(operation)
    assert message.find(_m("MailTipsConfiguration")) is not None
    assert message.find(_m("UnifiedMessagingConfiguration")) is None
    assert message.find(_m("ProtectionRulesConfiguration")) is None


async def test_one_message_per_requested_name_each_holding_its_configuration(
    ews: Fixture,
) -> None:
    _, client = ews
    operation = await _make_client(client).call(
        "<m:GetServiceConfiguration>"
        "<m:RequestedConfiguration>"
        "<m:ConfigurationName>UnifiedMessagingConfiguration</m:ConfigurationName>"
        "<m:ConfigurationName>ProtectionRules</m:ConfigurationName>"
        "<m:ConfigurationName>PolicyNudges</m:ConfigurationName>"
        "</m:RequestedConfiguration>"
        "</m:GetServiceConfiguration>"
    )
    messages = _response_messages(operation)
    assert [
        [local_name(c.tag) for c in m if local_name(c.tag) != "ResponseCode"] for m in messages
    ] == [
        ["UnifiedMessagingConfiguration"],
        ["ProtectionRulesConfiguration"],
        ["PolicyNudgeRulesConfiguration"],
    ]
    unified = messages[0].find(_m("UnifiedMessagingConfiguration"))
    assert unified is not None
    assert unified.findtext(_t("UmEnabled")) == "false"
    protection = messages[1].find(_m("ProtectionRulesConfiguration"))
    assert protection is not None
    assert protection.get("RefreshInterval") == "24"
    assert protection.find(_t("Rules")) is not None


async def test_a_configuration_name_may_be_a_list_in_either_namespace(ews: Fixture) -> None:
    """``t:ServiceConfigurationType`` is an XML list; some clients put the element in ``t:``."""
    _, client = ews
    operation = await _make_client(client).call(
        "<m:GetServiceConfiguration><m:RequestedConfiguration>"
        "<t:ConfigurationName>MailTips ProtectionRules</t:ConfigurationName>"
        "</m:RequestedConfiguration></m:GetServiceConfiguration>"
    )
    messages = _response_messages(operation)
    assert len(messages) == 2
    assert messages[0].find(_m("MailTipsConfiguration")) is not None
    assert messages[1].find(_m("ProtectionRulesConfiguration")) is not None


async def test_an_unknown_name_gets_an_error_message_of_its_own(ews: Fixture) -> None:
    _, client = ews
    operation = await _make_client(client).call(
        "<m:GetServiceConfiguration><m:RequestedConfiguration>"
        "<m:ConfigurationName>MailTips</m:ConfigurationName>"
        "<m:ConfigurationName>Bogus</m:ConfigurationName>"
        "</m:RequestedConfiguration></m:GetServiceConfiguration>"
    )
    good, bad = _response_messages(operation)
    assert good.get("ResponseClass") == "Success"
    assert bad.get("ResponseClass") == "Error"
    assert bad.findtext(_m("ResponseCode")) == "ErrorInvalidRequest"
    assert "Bogus" in (bad.findtext(_m("MessageText")) or "")


async def test_internal_domains_are_the_servers_own(ews: Fixture) -> None:
    """The organisation's domains: every active user's primary and alias domains."""
    factory, client = ews
    with session_scope(factory) as session:
        user = create_user(session, "carol@other.example", "pw")
        session.add(UserAddress(user_id=user.id, address="carol@alias.example"))
    operation = await _make_client(client).call(
        "<m:GetServiceConfiguration></m:GetServiceConfiguration>"
    )
    mailtips = _response_message(operation).find(_m("MailTipsConfiguration"))
    assert mailtips is not None
    domains = [
        (d.get("Name"), d.get("IncludeSubdomains"))
        for d in mailtips.findall(f"{_t('InternalDomains')}/{_t('Domain')}")
    ]
    assert domains == [
        ("alias.example", "false"),
        ("example.com", "false"),
        ("other.example", "false"),
    ]


def test_the_service_configuration_schema_is_in_force() -> None:
    """The [MS-OXWCONFIG] schema (tests/schemas/ews-spec) is part of the Layer-1 set: the first
    version of this answer (no ResponseClass on the response, one GetServiceConfigurationResponse
    Message around t: stanzas) is a violation."""
    first_version = (
        "<m:GetServiceConfigurationResponse><m:ResponseMessages>"
        '<m:GetServiceConfigurationResponseMessage ResponseClass="Success">'
        "<m:ResponseCode>NoError</m:ResponseCode><t:MailTipsConfiguration/>"
        "</m:GetServiceConfigurationResponseMessage></m:ResponseMessages>"
        "</m:GetServiceConfigurationResponse>"
    )
    messages = [v.message for v in sv.validate_ews(build_response_envelope(first_version))]
    assert any("'ResponseClass' is required" in m for m in messages), messages
    assert any("GetServiceConfigurationResponseMessage" in m for m in messages), messages
