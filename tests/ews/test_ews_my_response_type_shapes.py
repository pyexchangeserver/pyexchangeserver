"""``calendar:MyResponseType`` has ONE source on every response-shape path (m4 reconcile).

The attendee's answer (``NoResponseReceived`` until answered, then Accept / Tentative / Decline;
Organizer on your own meeting; omitted for a personal appointment) was built twice after the m4
branches met: once on the Default / AllProperties path and once as a shape-only builder for an
``IdOnly`` request, and the two disagreed where the stored data was thin (a personal appointment
with a stale ``ResponseType`` read ``Accept`` when asked by FieldURI). There is now one builder, and
this matrix pins it on GetItem, FindItem and SyncFolderItems x IdOnly+requested / Default /
AllProperties: the same value, exactly once, in the schema sequence of ``t:CalendarItemType``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

from ews.test_ews_item_properties import _event
from ews.test_ews_item_shapes_ops import _deliver, _invite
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
from xsd_sequences import in_schema_order

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"
MINE = "calendar:MyResponseType"

#: subject -> (stored properties, what ``t:MyResponseType`` must say; None: the element is absent)
CASES: dict[str, tuple[dict[str, str], str | None]] = {
    "Unanswered": ({"eas:Calendar:MeetingStatus": "3"}, "NoResponseReceived"),
    "Accepted": ({"eas:Calendar:MeetingStatus": "3", "eas:Calendar:ResponseType": "3"}, "Accept"),
    "Tentative": (
        {"eas:Calendar:MeetingStatus": "3", "eas:Calendar:ResponseType": "2"},
        "Tentative",
    ),
    "Declined": ({"eas:Calendar:MeetingStatus": "3", "eas:Calendar:ResponseType": "4"}, "Decline"),
    "Organized": ({"eas:Calendar:MeetingStatus": "1"}, "Organizer"),
    # A personal appointment is nobody's meeting: whatever ResponseType the bag holds is not an
    # answer, and the element is simply left out (a fallback that read the bag said "Accept").
    "Personal": ({"eas:Calendar:MeetingStatus": "0", "eas:Calendar:ResponseType": "3"}, None),
    "Plain": ({}, None),
}

#: (BaseShape, FieldURIs asked for) -- the shape forms a client sends for the element.
SHAPES = {
    "idonly": ("IdOnly", ("item:Subject", MINE)),
    "idonly-alone": ("IdOnly", (MINE,)),
    "default": ("Default", ()),
    "all": ("AllProperties", ()),
    "default-plus": ("Default", (MINE,)),
    "all-plus": ("AllProperties", (MINE,)),
}


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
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


def _names(node: Element) -> list[str]:
    return [child.tag.rsplit("}", 1)[-1] for child in node]


def _shape(base: str, uris: tuple[str, ...]) -> str:
    asked = "".join(f'<t:FieldURI FieldURI="{name}"/>' for name in uris)
    extra = f"<t:AdditionalProperties>{asked}</t:AdditionalProperties>" if uris else ""
    return f"<m:ItemShape><t:BaseShape>{base}</t:BaseShape>{extra}</m:ItemShape>"


async def _by_get_item(
    client: TestClient, ids: dict[str, str], shape: str, *, element: str = "CalendarItem"
) -> dict[str, Element]:
    found: dict[str, Element] = {}
    for subject, item_id in ids.items():
        response = await EwsClient(client, username=ALICE, password="pw").call(
            f'<m:GetItem>{shape}<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
        )
        item = response.find(f".//{_m('Items')}/{_t(element)}")
        assert item is not None, subject
        found[subject] = item
    return found


async def _by_find_item(client: TestClient, ids: dict[str, str], shape: str) -> dict[str, Element]:
    response = await EwsClient(client, username=ALICE, password="pw").call(
        f'<m:FindItem Traversal="Shallow">{shape}<m:ParentFolderIds>'
        '<t:DistinguishedFolderId Id="calendar"/></m:ParentFolderIds></m:FindItem>'
    )
    return _by_id(response.findall(f".//{_t('Items')}/{_t('CalendarItem')}"), ids)


async def _by_sync(client: TestClient, ids: dict[str, str], shape: str) -> dict[str, Element]:
    response = await EwsClient(client, username=ALICE, password="pw").call(
        f"<m:SyncFolderItems>{shape}<m:SyncFolderId>"
        '<t:DistinguishedFolderId Id="calendar"/></m:SyncFolderId>'
        "<m:MaxChangesReturned>50</m:MaxChangesReturned></m:SyncFolderItems>"
    )
    return _by_id(response.findall(f".//{_t('Create')}/{_t('CalendarItem')}"), ids)


def _by_id(nodes: list[Element], ids: dict[str, str]) -> dict[str, Element]:
    """The returned items keyed by the subject whose ItemId they carry."""
    found: dict[str, Element] = {}
    for node in nodes:
        item_id = node.find(_t("ItemId"))
        assert item_id is not None
        found[next(s for s, i in ids.items() if i == item_id.get("Id"))] = node
    return found


OPERATIONS = {"GetItem": _by_get_item, "FindItem": _by_find_item, "SyncFolderItems": _by_sync}


@pytest.mark.parametrize("shape_name", SHAPES)
@pytest.mark.parametrize("operation", OPERATIONS)
async def test_my_response_type_is_the_same_once_and_in_order_on_every_path(
    ews: Fixture, operation: str, shape_name: str
) -> None:
    factory, client = ews
    ids = {subject: _event(factory, subject, props=props) for subject, (props, _) in CASES.items()}
    base, uris = SHAPES[shape_name]

    found = await OPERATIONS[operation](client, ids, _shape(base, uris))

    assert sorted(found) == sorted(CASES)
    for subject, (_, expected) in CASES.items():
        names = _names(found[subject])
        where = f"{operation}/{shape_name}/{subject}"
        assert names.count("MyResponseType") == (0 if expected is None else 1), where
        assert names == in_schema_order("CalendarItemType", names), where
        assert found[subject].findtext(_t("MyResponseType")) == expected, where
        if base == "IdOnly":
            wanted = ["ItemId", *(["Subject"] if "item:Subject" in uris else [])]
            assert names == [*wanted, *([] if expected is None else ["MyResponseType"])], where


@pytest.mark.parametrize(
    ("base", "uris"),
    [
        ("IdOnly", ("meeting:HasBeenProcessed", "meeting:ResponseType", MINE)),
        ("Default", ("meeting:HasBeenProcessed", "meeting:ResponseType", MINE)),
        ("AllProperties", ("meeting:HasBeenProcessed", "meeting:ResponseType", MINE)),
        ("AllProperties", ()),
    ],
)
async def test_a_meeting_requests_answer_is_its_calendar_copys_on_every_shape(
    ews: Fixture, base: str, uris: tuple[str, ...]
) -> None:
    factory, client = ews
    request_id = _deliver(factory, _invite())
    (accepted,) = await EwsClient(client, username=ALICE, password="pw").accept_item(
        request_id, tentative=True
    )
    assert accepted.findtext(_m("ResponseCode")) == "NoError"
    copy_node = accepted.find(f".//{_t('ItemId')}")
    assert copy_node is not None
    copy_id = copy_node.get("Id") or ""

    (request,) = (
        await _by_get_item(
            client, {"request": request_id}, _shape(base, uris), element="MeetingRequest"
        )
    ).values()
    copy = (await _by_get_item(client, {"copy": copy_id}, _shape("IdOnly", (MINE,))))["copy"]

    names = _names(request)
    assert names == in_schema_order("MeetingRequestMessageType", names)
    assert names.count("MyResponseType") == 1
    assert request.findtext(_t("MyResponseType")) == copy.findtext(_t("MyResponseType"))
    assert copy.findtext(_t("MyResponseType")) == "Tentative"
    if "meeting:ResponseType" in uris:
        assert names.count("ResponseType") == 1 and names.count("HasBeenProcessed") == 1
        assert request.findtext(_t("ResponseType")) == "Tentative"
        assert request.findtext(_t("HasBeenProcessed")) == "true"
