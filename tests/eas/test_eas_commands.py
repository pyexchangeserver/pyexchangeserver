"""Provision, policy-key enforcement, and Settings command tests via the Layer-2 client."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import EAS_PATH, WBXML_CONTENT_TYPE, build_eas_app
from pyexchangeserver.eas.wbxml import Element, decode, encode
from pyexchangeserver.store import (
    Device,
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
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _child(element: Element, *tags: str) -> Element:
    """Navigate a chain of child tags, asserting each exists."""
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    return node


def _text(element: Element, tag: str) -> str:
    value = _child(element, tag).text
    assert value is not None, f"<{tag}> has no text"
    return value


async def test_options_advertises_all_registered_commands(eas: Fixture) -> None:
    _factory, client = eas
    headers = await _client(client).options()
    commands = headers["MS-ASProtocolCommands"]
    for expected in ("FolderSync", "Provision", "Settings"):
        assert expected in commands


async def test_provision_initial_returns_permissive_policy(eas: Fixture) -> None:
    _factory, client = eas
    response = await _client(client).provision_initial()
    assert _text(response, "Status") == "1"
    policy = _child(response, "Policies", "Policy")
    assert _text(policy, "PolicyType") == "MS-EAS-Provisioning-WBXML"
    assert _text(policy, "Status") == "1"
    assert _text(policy, "PolicyKey")
    doc = _child(policy, "Data", "EASProvisionDoc")
    # The load-bearing setting: no device password forced.
    assert _text(doc, "DevicePasswordEnabled") == "0"


async def test_provision_ack_returns_permanent_key_without_data(eas: Fixture) -> None:
    _factory, client = eas
    eas_client = _client(client)
    initial = await eas_client.provision_initial()
    temp_key = _text(_child(initial, "Policies", "Policy"), "PolicyKey")

    ack = await eas_client.provision_ack(temp_key)
    policy = _child(ack, "Policies", "Policy")
    assert _text(policy, "PolicyKey")
    assert policy.find("Data") is None  # no policy doc on the acknowledgement


async def test_provision_without_policy_type_returns_status_2(eas: Fixture) -> None:
    _factory, client = eas
    # Initial Provision whose Policy lacks PolicyType -> global Status 2 and
    # nothing else ([MS-ASPROV] 3.1.5.1; MS-ASCMD S12_TC02).
    request = Element("Provision", "Provision")
    request.add(Element("Provision", "Policies")).add(Element("Provision", "Policy"))
    response = await _client(client).send("Provision", request)
    assert response is not None
    assert _text(response, "Status") == "2"
    assert response.find("Policies") is None


async def test_provision_initial_without_device_information_returns_165(eas: Fixture) -> None:
    """S21_TC03 mirror ([MS-ASCMD] R4954): an initial Provision request whose
    Policy is well-formed but that lacks settings:DeviceInformation draws root
    Status 165 — and nothing else."""
    _factory, client = eas
    request = Element("Provision", "Provision")
    policy = request.add(Element("Provision", "Policies")).add(Element("Provision", "Policy"))
    policy.add(Element("Provision", "PolicyType", text="MS-EAS-Provisioning-WBXML"))
    response = await _client(client).send("Provision", request)
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "165"


async def test_provision_ack_status_4_returns_145(eas: Fixture) -> None:
    """S21_TC14 mirror ([MS-ASCMD] R4917): acknowledging the policy with Status
    4 ("device is externally managed") draws root Status 145 — and nothing
    else. The acknowledgement itself needs no DeviceInformation."""
    _factory, client = eas
    eas_client = _client(client)
    initial = await eas_client.provision_initial()
    temp_key = _text(_child(initial, "Policies", "Policy"), "PolicyKey")

    request = Element("Provision", "Provision")
    policy = request.add(Element("Provision", "Policies")).add(Element("Provision", "Policy"))
    policy.add(Element("Provision", "PolicyType", text="MS-EAS-Provisioning-WBXML"))
    policy.add(Element("Provision", "PolicyKey", text=temp_key))
    policy.add(Element("Provision", "Status", text="4"))
    response = await eas_client.send("Provision", request)
    assert response is not None
    assert [c.tag for c in response.children] == ["Status"]
    assert _text(response, "Status") == "145"


# --------------------------------------------------------------------------- #
# Policy-key enforcement (S12_TC03 / R4912) — narrow rule: absent/zero always
# passes (we never demand provisioning); a presented non-zero key we did not
# issue draws the common Status 144; Provision itself is exempt.
# --------------------------------------------------------------------------- #


async def _provisioned(client: TestClient) -> tuple[EasClient, str]:
    """Run the two-phase Provision handshake; return (client, final policy key)."""
    eas_client = _client(client)
    initial = await eas_client.provision_initial()
    temp_key = _text(_child(initial, "Policies", "Policy"), "PolicyKey")
    ack = await eas_client.provision_ack(temp_key)
    return eas_client, _text(_child(ack, "Policies", "Policy"), "PolicyKey")


async def test_folder_sync_with_stale_policy_key_returns_status_144(eas: Fixture) -> None:
    """S12_TC03 mirror: FolderSync presenting a stale key -> command Status 144."""
    _factory, client = eas
    eas_client, final_key = await _provisioned(client)
    eas_client.policy_key = int(final_key[0])  # the suite's Substring(0, 1) stale key
    response = await eas_client.folder_sync("0")
    assert (response.ns, response.tag) == ("FolderHierarchy", "FolderSync")
    assert _text(response, "Status") == "144"
    assert response.find("SyncKey") is None
    assert response.find("Changes") is None


async def test_absent_or_zero_policy_key_is_always_accepted(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, _final_key = await _provisioned(client)
    # Clients that never present a key keep working even after keys were issued.
    for presented in (None, 0):
        eas_client.policy_key = presented
        assert _text(await eas_client.folder_sync("0"), "Status") == "1"


async def test_device_presenting_its_issued_policy_key_passes(eas: Fixture) -> None:
    _factory, client = eas
    eas_client, final_key = await _provisioned(client)
    eas_client.policy_key = int(final_key)
    assert _text(await eas_client.folder_sync("0"), "Status") == "1"


async def test_unprovisioned_device_with_nonzero_policy_key_gets_144(eas: Fixture) -> None:
    # No key was ever issued (e.g. a server-side reset): any concrete key is
    # stale, and 144 is the re-provision signal.
    _factory, client = eas
    eas_client = _client(client)
    eas_client.policy_key = 12345
    assert _text(await eas_client.folder_sync("0"), "Status") == "144"


async def test_provision_is_exempt_from_policy_key_enforcement(eas: Fixture) -> None:
    """Recovery from a stale key happens through Provision ([MS-ASPROV] 3.1.5.1)."""
    _factory, client = eas
    eas_client, final_key = await _provisioned(client)
    eas_client.policy_key = int(final_key) + 1  # stale on every following request
    redo = await eas_client.provision_initial()
    assert _text(redo, "Status") == "1"
    temp_key = _text(_child(redo, "Policies", "Policy"), "PolicyKey")
    ack = await eas_client.provision_ack(temp_key)
    # The re-issued key unblocks ordinary commands again.
    eas_client.policy_key = int(_text(_child(ack, "Policies", "Policy"), "PolicyKey"))
    assert _text(await eas_client.folder_sync("0"), "Status") == "1"


async def test_stale_policy_key_error_uses_the_commands_namespace(eas: Fixture) -> None:
    # The check sits at dispatch level: every command answers 144 in its own
    # root shape, not just FolderSync.
    _factory, client = eas
    eas_client = _client(client)
    eas_client.policy_key = 4242
    response = await eas_client.send("Sync", Element("AirSync", "Sync"))
    assert response is not None
    assert (response.ns, response.tag) == ("AirSync", "Sync")
    assert _text(response, "Status") == "144"


async def test_ping_with_stale_policy_key_returns_144(eas: Fixture) -> None:
    _factory, client = eas
    eas_client = _client(client)
    eas_client.policy_key = 4242
    response = await eas_client.ping(("1", "Email"), heartbeat=1)
    assert (response.ns, response.tag) == ("Ping", "Ping")
    assert _text(response, "Status") == "144"


async def test_policy_key_header_on_plain_query(eas: Fixture) -> None:
    """The X-MS-PolicyKey header (plain-query clients, [MS-ASHTTP] 2.2.1.1.2.6)
    is honored the same way as the base64 query's policy-key field."""
    _factory, client = eas
    _eas_client, _final_key = await _provisioned(client)
    request = Element("FolderHierarchy", "FolderSync")
    request.add(Element("FolderHierarchy", "SyncKey", text="0"))
    url = f"{EAS_PATH}?Cmd=FolderSync&User=alice&DeviceId=TestDevice1&DeviceType=TestClient"
    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    for header_value, expected in (("98765", "144"), ("0", "1")):
        resp = await client.post(
            url,
            data=encode(request),
            headers={
                "Authorization": f"Basic {token}",
                "Content-Type": WBXML_CONTENT_TYPE,
                "X-MS-PolicyKey": header_value,
            },
        )
        assert resp.status == 200
        tree = decode(await resp.read())
        assert _text(tree, "Status") == expected


async def test_settings_device_information_is_stored(eas: Fixture) -> None:
    factory, client = eas
    device_info = Element("Settings", "DeviceInformation")
    set_node = device_info.add(Element("Settings", "Set"))
    set_node.add(Element("Settings", "Model", text="iPhone15,2"))
    set_node.add(Element("Settings", "OS", text="iOS 18.0"))
    response = await _client(client).settings(device_info)

    assert _text(response, "Status") == "1"
    di = response.find("DeviceInformation")
    assert di is not None and _text(di, "Status") == "1"

    with session_scope(factory) as session:  # type: ignore[arg-type]
        device = session.scalar(select(Device))
        assert device is not None and device.device_info is not None
        stored = json.loads(device.device_info)
        assert stored["Model"] == "iPhone15,2"
        assert stored["OS"] == "iOS 18.0"


async def test_settings_user_information_returns_primary_address(eas: Fixture) -> None:
    """UserInformation Get shape per SettingsResponse.xsd (MSASCMD_S16_TC04):
    PrimarySmtpAddress lives INSIDE EmailAddresses, after the SMTPAddress
    entries, and Exchange never returns AccountId / AccountName /
    UserDisplayName / SendDisabled ([MS-ASCMD] R5898/R5901/R5915/R5905)."""
    _factory, client = eas
    user_info = Element("Settings", "UserInformation")
    user_info.add(Element("Settings", "Get"))
    response = await _client(client).settings(user_info)
    accounts = _child(response, "UserInformation", "Get", "Accounts")
    assert len(accounts.children) == 1  # R733: exactly one account
    account = _child(accounts, "Account")
    assert {c.tag for c in account.children} == {"EmailAddresses"}
    addresses = _child(account, "EmailAddresses")
    assert _text(addresses, "SMTPAddress") == "alice@example.com"
    assert _text(addresses, "PrimarySmtpAddress") == "alice@example.com"  # R3679
    # XSD sequence: SMTPAddress* then PrimarySmtpAddress last.
    assert addresses.children[-1].tag == "PrimarySmtpAddress"


async def test_settings_rights_management_information_returns_template_get(eas: Fixture) -> None:
    """RightsManagementInformation Get must carry Get > rm:RightsManagementTemplates
    — a Status-only ack is schema-invalid (MSASCMD_S16_TC14 / [MS-ASCMD] R3863)."""
    _factory, client = eas
    rmi = Element("Settings", "RightsManagementInformation")
    rmi.add(Element("Settings", "Get"))
    response = await _client(client).settings(rmi)
    result = _child(response, "RightsManagementInformation")
    assert _text(result, "Status") == "1"
    templates = _child(result, "Get", "RightsManagementTemplates")
    assert templates.children == []  # no IRM: an empty template list


async def test_settings_oof_get_defaults_disabled(eas: Fixture) -> None:
    _factory, client = eas
    oof = Element("Settings", "Oof")
    oof.add(Element("Settings", "Get"))
    response = await _client(client).settings(oof)
    assert _text(_child(response, "Oof", "Get"), "OofState") == "0"
