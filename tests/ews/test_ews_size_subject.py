"""t:Size of an item that has no MIME, the Subject of a contact and the name of a list.

A contact, task, appointment or note has no MIME to measure, so its t:Size was 0 on every
response (``item:Size`` is "the size of an item, in bytes", [MS-OXWSCORE] 2.2.4.24). A contact's
Subject is its name ([MS-OXOCNTC] 2.2.1.11.1) and a personal distribution list's is its
DisplayName (2.2.2.4.1); a contact created with only name parts, or a list created with only a
DisplayName, had an empty one -- the list had no name at all.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]
ALICE = "alice@example.com"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'size.db'}")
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


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


async def _create(client: TestClient, element: str, fields: str) -> str:
    (created,) = await EwsClient(client, username=ALICE, password="pw").create_pim_item(
        element, fields
    )
    assert created.get("ResponseClass") == "Success", created.findtext(_m("ResponseCode"))
    node = created.find(f".//{_t('ItemId')}")
    assert node is not None
    return node.get("Id") or ""


async def _get(
    client: TestClient, item_id: str, base: str = "AllProperties", *uris: str
) -> Element:
    extra = (
        "<t:AdditionalProperties>"
        + "".join(f'<t:FieldURI FieldURI="{uri}"/>' for uri in uris)
        + "</t:AdditionalProperties>"
        if uris
        else ""
    )
    response = await EwsClient(client, username=ALICE, password="pw").call(
        f"<m:GetItem><m:ItemShape><t:BaseShape>{base}</t:BaseShape>{extra}</m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    items = message.find(_m("Items"))
    assert items is not None
    return next(iter(items))


# --------------------------------------------------------------------------- #
# Size
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("element", "small", "large"),
    [
        (
            "Contact",
            "<t:GivenName>Ann</t:GivenName>",
            "<t:GivenName>Ann</t:GivenName><t:Surname>Lee</t:Surname>"
            "<t:CompanyName>Initech International</t:CompanyName>",
        ),
        (
            "Task",
            "<t:Subject>x</t:Subject>",
            '<t:Subject>x</t:Subject><t:Body BodyType="Text">' + "y" * 500 + "</t:Body>",
        ),
        (
            "CalendarItem",
            "<t:Subject>x</t:Subject><t:Start>2026-10-20T10:00:00Z</t:Start><t:End>2026-10-20T11:00:00Z</t:End>",
            "<t:Subject>x</t:Subject><t:Start>2026-10-20T10:00:00Z</t:Start><t:End>2026-10-20T11:00:00Z</t:End><t:Location>"
            + "Room " * 40
            + "</t:Location>",
        ),
    ],
)
async def test_an_item_without_mime_has_a_size_that_follows_its_content(
    ews: Fixture, element: str, small: str, large: str
) -> None:
    _factory, client = ews
    little = await _create(client, element, small)
    big = await _create(client, element, large)

    size_small = int((await _get(client, little)).findtext(_t("Size")) or "0")
    size_large = int((await _get(client, big)).findtext(_t("Size")) or "0")

    assert 0 < size_small < size_large
    asked = await _get(client, big, "IdOnly", "item:Size")
    assert asked.findtext(_t("Size")) == str(size_large)  # the same figure, however it is asked


async def test_the_size_of_a_message_is_still_its_mime(ews: Fixture) -> None:
    factory, client = ews
    message = EmailMessage()
    message["From"] = "bob@example.net"
    message["To"] = ALICE
    message["Subject"] = "Hello"
    message["Message-ID"] = "<one@example.net>"
    message.set_content("Hi there")
    raw = message.as_bytes()
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        item_id = encode_item_id(mailbox.id, item.mid)

    got = await _get(client, item_id)

    assert int(got.findtext(_t("Size")) or "0") == len(raw)


# --------------------------------------------------------------------------- #
# Subject
# --------------------------------------------------------------------------- #


async def test_a_contact_without_a_subject_is_named_by_its_name(ews: Fixture) -> None:
    _factory, client = ews
    item_id = await _create(
        client, "Contact", "<t:GivenName>Ann</t:GivenName><t:Surname>Lee</t:Surname>"
    )

    full = await _get(client, item_id)
    asked = await _get(client, item_id, "IdOnly", "item:Subject")

    assert full.findtext(_t("Subject")) == "Ann Lee"
    assert asked.findtext(_t("Subject")) == "Ann Lee"
    assert full.findtext(_t("DisplayName")) == "Ann Lee"


async def test_a_company_alone_names_a_contact_and_a_stored_subject_wins(ews: Fixture) -> None:
    _factory, client = ews
    company = await _create(client, "Contact", "<t:CompanyName>Initech</t:CompanyName>")
    chosen = await _create(
        client,
        "Contact",
        "<t:Subject>Chosen</t:Subject><t:GivenName>Ann</t:GivenName><t:Surname>Lee</t:Surname>",
    )

    assert (await _get(client, company)).findtext(_t("Subject")) == "Initech"
    assert (await _get(client, chosen)).findtext(_t("Subject")) == "Chosen"


async def test_a_task_or_event_without_a_subject_keeps_none(ews: Fixture) -> None:
    _factory, client = ews
    task = await _create(client, "Task", '<t:Body BodyType="Text">no title</t:Body>')

    assert (await _get(client, task)).findtext(_t("Subject")) == ""


# --------------------------------------------------------------------------- #
# A personal distribution list is named by its DisplayName
# --------------------------------------------------------------------------- #

_MEMBERS = (
    "<t:Members><t:Member><t:Mailbox><t:Name>Bob</t:Name>"
    "<t:EmailAddress>bob@corp.example</t:EmailAddress></t:Mailbox></t:Member></t:Members>"
)


async def test_a_list_created_with_a_display_name_has_that_name(ews: Fixture) -> None:
    _factory, client = ews
    item_id = await _create(
        client, "DistributionList", f"<t:DisplayName>Rocket Crew</t:DisplayName>{_MEMBERS}"
    )

    got = await _get(client, item_id)

    assert got.findtext(_t("Subject")) == "Rocket Crew"
    assert got.findtext(_t("DisplayName")) == "Rocket Crew"
    assert [c.tag.rsplit("}", 1)[-1] for c in got][-2:] == ["DisplayName", "Members"]
    found = await EwsClient(client, username=ALICE, password="pw").resolve_names("rocket")
    assert found[0].find(f".//{_t('MailboxType')}") is not None


async def test_a_list_named_by_its_subject_reads_the_same_way(ews: Fixture) -> None:
    """What the macOS Contacts group does: its name rides in the Subject."""
    _factory, client = ews
    item_id = await _create(client, "DistributionList", f"<t:Subject>Family</t:Subject>{_MEMBERS}")

    got = await _get(client, item_id)

    assert got.findtext(_t("Subject")) == "Family"
    assert got.findtext(_t("DisplayName")) == "Family"


async def test_when_both_are_sent_the_subject_is_the_name(ews: Fixture) -> None:
    _factory, client = ews
    item_id = await _create(
        client,
        "DistributionList",
        f"<t:Subject>Family</t:Subject><t:DisplayName>Other</t:DisplayName>{_MEMBERS}",
    )

    assert (await _get(client, item_id)).findtext(_t("DisplayName")) == "Family"


async def test_a_list_with_no_name_says_none(ews: Fixture) -> None:
    _factory, client = ews
    item_id = await _create(client, "DistributionList", _MEMBERS)

    got = await _get(client, item_id)

    assert got.find(_t("DisplayName")) is None
    assert got.find(_t("Members")) is not None
