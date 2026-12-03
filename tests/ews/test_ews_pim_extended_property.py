"""t:ExtendedProperty on a new Contact / Task / CalendarItem / PostItem / DistributionList.

The MS-OXWSCORE S0x_TC08 cases push the PathToExtendedFieldType rules
([MS-OXWSXPROP]) through every item type, not only the message: a conflicting URI is
``ErrorInvalidExtendedProperty`` and a valid one is stored and read back through GetItem
AdditionalProperties. A task and an appointment open with ItemType reminder elements, so the
t:ExtendedProperty a GetItem serves must follow those (ItemType order) -- the autouse schema hook
fails the test if it does not.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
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
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'xprop.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


_VALID_URI = (
    '<t:ExtendedFieldURI DistinguishedPropertySetId="PublicStrings" PropertyName="Colour" '
    'PropertyType="String"/>'
)
_CONFLICTING_URIS = (
    '<t:ExtendedFieldURI DistinguishedPropertySetId="PublicStrings" '
    'PropertySetId="00020329-0000-0000-c000-000000000046" PropertyName="X" PropertyType="String"/>',
    '<t:ExtendedFieldURI PropertyTag="0x3004" DistinguishedPropertySetId="PublicStrings" '
    'PropertyType="String"/>',
    '<t:ExtendedFieldURI PropertyName="Orphan" PropertyType="String"/>',
)
_ITEMS = {
    "Contact": "<t:GivenName>Ada</t:GivenName>",
    "Task": "<t:Subject>Water the plants</t:Subject>",
    "CalendarItem": (
        "<t:Subject>Lunch</t:Subject><t:Start>2026-11-02T12:00:00Z</t:Start>"
        "<t:End>2026-11-02T13:00:00Z</t:End>"
    ),
    "PostItem": "<t:Subject>Notice</t:Subject>",
    "DistributionList": "<t:Subject>Team</t:Subject>",
}


def _xprop(field_uri: str, value: str = "red") -> str:
    return f"<t:ExtendedProperty>{field_uri}<t:Value>{value}</t:Value></t:ExtendedProperty>"


@pytest.mark.parametrize("element", sorted(_ITEMS))
async def test_a_conflicting_extended_field_uri_is_refused_on_every_item_type(
    ews: Fixture, element: str
) -> None:
    _factory, client = ews
    ews_client = EwsClient(client, username="alice@example.com", password="pw")
    for field_uri in _CONFLICTING_URIS:
        (message,) = await ews_client.create_pim_item(
            element, f"{_ITEMS[element]}{_xprop(field_uri)}"
        )
        assert message.get("ResponseClass") == "Error"
        code = message.find(_m("ResponseCode"))
        assert code is not None and code.text == "ErrorInvalidExtendedProperty"


@pytest.mark.parametrize("element", sorted(_ITEMS))
async def test_a_valid_extended_property_round_trips_on_every_item_type(
    ews: Fixture, element: str
) -> None:
    _factory, client = ews
    ews_client = EwsClient(client, username="alice@example.com", password="pw")
    (created,) = await ews_client.create_pim_item(element, f"{_ITEMS[element]}{_xprop(_VALID_URI)}")
    assert created.get("ResponseClass") == "Success"
    item_id = created.find(f".//{_t('ItemId')}")
    assert item_id is not None

    response = await ews_client.call(
        "<m:GetItem><m:ItemShape><t:BaseShape>Default</t:BaseShape>"
        f"<t:AdditionalProperties>{_VALID_URI}</t:AdditionalProperties></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id.get("Id")}"/></m:ItemIds></m:GetItem>'
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success"
    held: Element | None = message.find(f".//{_t('ExtendedProperty')}")
    assert held is not None
    value = held.find(_t("Value"))
    assert value is not None and value.text == "red"


async def test_macos_notes_appearance_extended_property_is_stored(ews: Fixture) -> None:
    """The note-appearance row macOS Notes sends (PidLidNoteColor) is stored and read back like
    the extended property of any other item (B16-A4); it was accepted and dropped before."""
    _factory, client = ews
    ews_client = EwsClient(client, username="alice@example.com", password="pw")
    cosmetic = (
        '<t:ExtendedProperty><t:ExtendedFieldURI PropertyId="35584" '
        'PropertySetId="0006200E-0000-0000-c000-000000000046" PropertyType="Integer"/>'
        "<t:Value>3</t:Value></t:ExtendedProperty>"
    )
    (created,) = await ews_client.create_pim_item(
        "Item",
        f"<t:ItemClass>IPM.StickyNote</t:ItemClass><t:Subject>Groceries</t:Subject>{cosmetic}",
    )
    assert created.get("ResponseClass") == "Success"
    item_id = created.find(f".//{_t('ItemId')}")
    assert item_id is not None
    uri = (
        '<t:ExtendedFieldURI PropertyId="35584" '
        'PropertySetId="0006200E-0000-0000-c000-000000000046" PropertyType="Integer"/>'
    )
    response = await ews_client.call(
        "<m:GetItem><m:ItemShape><t:BaseShape>Default</t:BaseShape>"
        f"<t:AdditionalProperties>{uri}</t:AdditionalProperties></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id.get("Id")}"/></m:ItemIds></m:GetItem>'
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    held = message.find(f".//{_t('ExtendedProperty')}")
    assert held is not None
    value = held.find(_t("Value"))
    assert value is not None and value.text == "3"
