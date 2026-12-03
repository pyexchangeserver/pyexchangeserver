"""q1-05: FileAsMapping + CompleteName on t:Contact ([MS-OXWSCONT] S01_TC04, 3.1.4.1.2.4).

FileAs is constructed from the name parts when a client states a mapping and no FileAs; the mapping
is stored beside the contact (EWS only) and echoed; CompleteName is a read-side view of the stored
name parts. A contact nobody gave a mapping (every Mac / iPhone one) gains no FileAsMapping and its
FileAs is untouched; EAS output does not change.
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
from pyexchangeserver.ews.fieldmaps import compose_file_as
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from xsd_sequences import in_schema_order

Fixture = tuple[sessionmaker[Session], TestClient]
ALICE = "alice@example.com"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'q1contact.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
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


def _client(http: TestClient) -> EwsClient:
    return EwsClient(http, username=ALICE, password="pw", version="Exchange2013_SP1")


async def _create(http: TestClient, inner: str) -> Element:
    response = await _client(http).call(
        "<m:CreateItem><m:Items><t:Contact>" + inner + "</t:Contact></m:Items></m:CreateItem>"
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    node = message.find(f"{_m('Items')}/*/{_t('ItemId')}")
    assert node is not None
    return await _get(http, node.get("Id") or "")


async def _get(http: TestClient, item_id: str) -> Element:
    response = await _client(http).call(
        "<m:GetItem><m:ItemShape><t:BaseShape>AllProperties</t:BaseShape></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    items = message.find(_m("Items"))
    assert items is not None
    return next(iter(items))


NAME = (
    "<t:GivenName>Ann</t:GivenName><t:MiddleName>Mae</t:MiddleName>"
    "<t:CompanyName>Acme</t:CompanyName><t:Surname>Lee</t:Surname><t:Generation>Jr</t:Generation>"
)


@pytest.mark.parametrize(
    ("mapping", "expected"),
    [
        ("LastCommaFirst", "Lee, Ann Mae"),
        ("FirstSpaceLast", "Ann Mae Lee Jr"),
        ("Company", "Acme"),
        ("LastCommaFirstCompany", "Lee, Ann Mae (Acme)"),
        ("CompanyLastFirst", "Acme (LeeAnn Mae)"),
        ("LastFirst", "LeeAnn Mae"),
        ("LastFirstCompany", "LeeAnn Mae (Acme)"),
        ("CompanyLastCommaFirst", "Acme (Lee, Ann Mae)"),
        ("LastFirstSuffix", "LeeAnn Jr"),
        ("LastSpaceFirstCompany", "Lee Ann Mae (Acme)"),
        ("CompanyLastSpaceFirst", "Acme (Lee Ann Mae)"),
        ("LastSpaceFirst", "Lee Ann Mae"),
    ],
)
async def test_each_mapping_constructs_its_file_as(
    ews: Fixture, mapping: str, expected: str
) -> None:
    _, http = ews
    contact = await _create(
        http,
        f"<t:FileAsMapping>{mapping}</t:FileAsMapping><t:DisplayName>Shown</t:DisplayName>{NAME}",
    )
    assert contact.findtext(_t("FileAsMapping")) == mapping
    assert contact.findtext(_t("FileAs")) == expected
    assert contact.find(_t("CompleteName")) is not None


async def test_mapping_none_keeps_the_stated_file_as(ews: Fixture) -> None:
    _, http = ews
    contact = await _create(
        http, f"<t:FileAs>As Written</t:FileAs><t:FileAsMapping>None</t:FileAsMapping>{NAME}"
    )
    assert contact.findtext(_t("FileAsMapping")) == "None"
    assert contact.findtext(_t("FileAs")) == "As Written"


async def test_a_stated_file_as_beats_a_mapping(ews: Fixture) -> None:
    _, http = ews
    contact = await _create(
        http,
        f"<t:FileAs>Mine</t:FileAs><t:FileAsMapping>Company</t:FileAsMapping>{NAME}",
    )
    assert contact.findtext(_t("FileAs")) == "Mine"


async def test_a_contact_without_a_mapping_gains_none_and_keeps_its_file_as(ews: Fixture) -> None:
    _, http = ews
    contact = await _create(http, f"<t:FileAs>Lee, Ann</t:FileAs>{NAME}")
    assert contact.find(_t("FileAsMapping")) is None
    assert contact.findtext(_t("FileAs")) == "Lee, Ann"


async def test_complete_name_is_the_stored_parts_in_schema_order(ews: Fixture) -> None:
    _, http = ews
    contact = await _create(http, NAME + "<t:Initials>AML</t:Initials>")
    names = [child.tag.rsplit("}", 1)[-1] for child in contact]
    assert names == ["ItemId", *in_schema_order("ContactItemType", names[1:])]
    complete = contact.find(_t("CompleteName"))
    assert complete is not None
    assert [(c.tag.rsplit("}", 1)[-1], c.text) for c in complete] == [
        ("FirstName", "Ann"),
        ("MiddleName", "Mae"),
        ("LastName", "Lee"),
        ("Suffix", "Jr"),
        ("Initials", "AML"),
        ("FullName", "Ann Mae Lee Jr"),
    ]


async def test_an_unknown_mapping_is_an_invalid_value(ews: Fixture) -> None:
    _, http = ews
    response = await _client(http).call(
        "<m:CreateItem><m:Items><t:Contact><t:FileAsMapping>Bogus</t:FileAsMapping>"
        "</t:Contact></m:Items></m:CreateItem>"
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert message.get("ResponseClass") == "Error"


async def test_updating_the_mapping_reconstructs_the_file_as(ews: Fixture) -> None:
    _, http = ews
    contact = await _create(http, NAME + "<t:FileAsMapping>LastCommaFirst</t:FileAsMapping>")
    id_node = contact.find(_t("ItemId"))
    assert id_node is not None
    item_id = id_node.get("Id")
    response = await _client(http).call(
        '<m:UpdateItem ConflictResolution="AlwaysOverwrite"><m:ItemChanges><t:ItemChange>'
        f'<t:ItemId Id="{item_id}"/><t:Updates><t:SetItemField>'
        '<t:FieldURI FieldURI="contacts:FileAsMapping"/><t:Contact>'
        "<t:FileAsMapping>Company</t:FileAsMapping></t:Contact></t:SetItemField></t:Updates>"
        "</t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('UpdateItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    again = await _get(http, item_id or "")
    assert again.findtext(_t("FileAs")) == "Acme"


def test_company_less_mappings_drop_the_parentheses() -> None:
    values = {"eas:Contacts:FirstName": "Ann", "eas:Contacts:LastName": "Lee"}
    assert compose_file_as("LastCommaFirstCompany", values) == "Lee, Ann"
    assert compose_file_as("CompanyLastSpaceFirst", values) == "Lee Ann"
    assert compose_file_as("Company", values) == ""


async def test_a_stated_file_as_survives_a_later_display_name(ews: Fixture) -> None:
    """MS-OXWSCONT S01_TC04 R130: schema order is FileAs, FileAsMapping, DisplayName ...; with
    mapping None the stated FileAs is saved as is, the DisplayName after it must not replace it."""
    _, http = ews
    contact = await _create(
        http,
        "<t:FileAs>First Contact</t:FileAs><t:FileAsMapping>None</t:FileAsMapping>"
        "<t:DisplayName>Shown</t:DisplayName>" + NAME,
    )
    assert contact.findtext(_t("FileAsMapping")) == "None"
    assert contact.findtext(_t("FileAs")) == "First Contact"
    assert contact.findtext(_t("DisplayName")) == "First Contact"  # DisplayName mirrors FileAs
    assert contact.find(_t("CompleteName")) is not None


async def test_the_whole_s01_tc04_case(ews: Fixture) -> None:
    _, http = ews
    mappings = [
        "None", "LastCommaFirst", "FirstSpaceLast", "Company", "LastCommaFirstCompany",
        "CompanyLastFirst", "LastFirst", "LastFirstCompany", "CompanyLastCommaFirst",
        "LastFirstSuffix", "LastSpaceFirstCompany", "CompanyLastSpaceFirst", "LastSpaceFirst",
    ]  # fmt: skip
    got = []
    for mapping in mappings:
        stated = "<t:FileAs>First Contact</t:FileAs>" if mapping == "None" else ""
        got.append(
            await _create(
                http,
                f"{stated}<t:FileAsMapping>{mapping}</t:FileAsMapping>"
                "<t:DisplayName>DN</t:DisplayName><t:GivenName>G</t:GivenName>"
                "<t:MiddleName>M</t:MiddleName><t:Surname>S</t:Surname>"
                "<t:Generation>SR.</t:Generation><t:Companies><t:String>Co</t:String></t:Companies>"
                "<t:CompanyName>Co</t:CompanyName>",
            )
        )
    for mapping, contact in zip(mappings, got, strict=True):
        assert contact.findtext(_t("FileAsMapping")) == mapping
        assert contact.find(_t("CompleteName")) is not None
    assert got[0].findtext(_t("FileAs")) == "First Contact"  # R130
    assert got[3].findtext(_t("FileAs")) == got[3].findtext(_t("CompanyName"))  # R133
