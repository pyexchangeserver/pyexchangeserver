"""ExpandDL ([MS-OXWSRSLNM] §3.1.4.2) end-to-end tests.

Builds on the ``DistributionList``/``t:Members`` storage
(``DLIST_MEMBERS_KEY`` — see ``tests/ews/test_ews_core_widen.py``): a client
creates an ``IPM.DistList`` item carrying stored members, then ExpandDL
expands it by ``t:ItemId`` (the primary path a client uses on a stored
group). Driven by the Layer-2 synthetic EwsClient over an in-process aiohttp
server, mirroring the fixture/helper idioms of ``test_ews_core_widen.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import quoteattr

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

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


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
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


def _make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _response_code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _single_item(message: Element) -> Element:
    items = message.find(_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    return item


def _item_id(item: Element) -> str:
    node = item.find(_t("ItemId"))
    assert node is not None, "missing <t:ItemId>"
    opaque = node.get("Id")
    assert opaque
    return opaque


def _member_xml(name: str, email: str) -> str:
    return (
        "<t:Member><t:Mailbox>"
        f"<t:Name>{name}</t:Name><t:EmailAddress>{email}</t:EmailAddress>"
        "</t:Mailbox></t:Member>"
    )


async def _create_dist_list(ews_client: EwsClient, members_xml: str = "") -> str:
    """Create an IPM.DistList item (via the create path) and return its ItemId."""
    fields = "<t:Subject>Team</t:Subject>" + (
        f"<t:Members>{members_xml}</t:Members>" if members_xml else ""
    )
    (created,) = await ews_client.create_pim_item("DistributionList", fields)
    assert created.get("ResponseClass") == "Success"
    return _item_id(_single_item(created))


async def test_expand_dl_returns_stored_members_in_order(ews: Fixture) -> None:
    """ExpandDL by a stored DL's ItemId echoes each stored {Name,
    EmailAddress} row back as a t:Mailbox, in stored order — two members, both
    returned in the create order."""
    _factory, client = ews
    ews_client = _make_client(client)
    members_xml = _member_xml("Bob", "bob@corp.example") + _member_xml("Dave", "dave@corp.example")
    item_id = await _create_dist_list(ews_client, members_xml)

    (message,) = await ews_client.expand_dl(item_id=item_id)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    expansion = message.find(_m("DLExpansion"))
    assert expansion is not None
    assert expansion.get("TotalItemsInView") == "2"
    assert expansion.get("IncludesLastItemInRange") == "true"
    mailboxes = expansion.findall(_t("Mailbox"))
    want = [("Bob", "bob@corp.example"), ("Dave", "dave@corp.example")]
    assert len(mailboxes) == len(want)
    for mailbox, (name, email) in zip(mailboxes, want, strict=True):
        name_el = mailbox.find(_t("Name"))
        email_el = mailbox.find(_t("EmailAddress"))
        routing_el = mailbox.find(_t("RoutingType"))
        type_el = mailbox.find(_t("MailboxType"))
        assert name_el is not None and name_el.text == name
        assert email_el is not None and email_el.text == email
        assert routing_el is not None and routing_el.text == "SMTP"
        assert type_el is not None and type_el.text == "Mailbox"


async def test_expand_dl_memberless_dist_list_returns_empty_success(ews: Fixture) -> None:
    """A resolved but memberless DistList answers Success with an empty
    m:DLExpansion (TotalItemsInView="0") — a real, empty group is not the
    same as an unresolvable target, so this must NOT be an error."""
    _factory, client = ews
    ews_client = _make_client(client)
    item_id = await _create_dist_list(ews_client)

    (message,) = await ews_client.expand_dl(item_id=item_id)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    expansion = message.find(_m("DLExpansion"))
    assert expansion is not None
    assert expansion.get("TotalItemsInView") == "0"
    assert list(expansion) == []


async def test_expand_dl_unknown_item_id_returns_ruled_error(ews: Fixture) -> None:
    """RULED (this item): an unknown/foreign ItemId gets the same "nothing to
    expand" answer as an ItemId-less request — ResponseClass="Error"/
    ErrorNameResolutionNoResults (mirrors ResolveNames's own no-hits shape,
    the established "nothing found" answer in this codebase) — never a bare
    fault, and never a Success."""
    _factory, client = ews
    ews_client = _make_client(client)
    with session_scope(_factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        mailbox_id = mailbox.id
    # A well-formed ItemId (real wire shape) naming a mid nothing was ever
    # stored under — indistinguishable, by design, from a foreign-mailbox id.
    bogus_item_id = encode_item_id(mailbox_id, 999_999)

    (message,) = await ews_client.expand_dl(item_id=bogus_item_id)
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorNameResolutionNoResults"
    assert message.find(_m("DLExpansion")) is None


async def test_expand_dl_no_mailbox_target_returns_ruled_error(ews: Fixture) -> None:
    """No m:ItemId at all (an empty/absent m:Mailbox) is the same "nothing to
    expand" case — the FENCE bars resolving an EmailAddress-only request
    against a GAL/directory, so it falls into the identical ruled answer."""
    _factory, client = ews
    ews_client = _make_client(client)

    (message,) = await ews_client.expand_dl()
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorNameResolutionNoResults"


async def test_expand_dl_response_is_response_messages_wrapped(ews: Fixture) -> None:
    """The full response-envelope shape: m:ExpandDLResponse/m:ResponseMessages/
    m:ExpandDLResponseMessage ResponseClass="Success" — the ordinary
    ResponseMessages batch wrapper (unlike e.g. GetInboxRules's bare
    ResponseMessageType-on-the-root-element shape)."""
    _factory, client = ews
    ews_client = _make_client(client)
    item_id = await _create_dist_list(ews_client)

    response = await ews_client.call(
        f"<m:ExpandDL><m:Mailbox><t:ItemId Id={quoteattr(item_id)}/></m:Mailbox></m:ExpandDL>"
    )
    assert response.tag == _m("ExpandDLResponse")
    response_messages = response.find(_m("ResponseMessages"))
    assert response_messages is not None
    message = response_messages.find(_m("ExpandDLResponseMessage"))
    assert message is not None
    assert message.get("ResponseClass") == "Success"
