"""t:MeetingRequest children follow the MeetingRequestMessageType XSD sequence.

``IsResponseRequested`` is a ``MessageType`` element ([MS-OXWSMSG]); the server used to emit it
again after ``Location`` (inside the MeetingRequest-specific tail), which Microsoft's
``MeetingRequestMessageType`` forbids -- the schema-validation hook carried that as a known
violation. The element now sits in its MessageType slot (after ``IsRead``), carrying the
organizer's actual request for a response.

The expected order is READ FROM the vendored XSDs rather than restated here, so the test fails
if the serializer drifts from Microsoft's schema in either direction.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from lxml import etree  # ty: ignore[unresolved-import]  (no stubs; compiled module)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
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

SCHEMAS = Path(__file__).parents[1] / "schemas" / "ews"
XS = "{http://www.w3.org/2001/XMLSchema}"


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


def _own_sequence(schema_file: str, type_name: str) -> list[str]:
    """The element names a complexType adds, in declaration order (extension sequence only)."""
    tree = etree.parse(str(SCHEMAS / schema_file))
    (node,) = tree.xpath(f"//xs:complexType[@name='{type_name}']", namespaces={"xs": XS[1:-1]})
    return [
        element.get("name") or element.get("ref", "")
        for element in node.iter(f"{XS}element")
        if element.getparent().tag == f"{XS}sequence"
    ]


def _meeting_request_order() -> list[str]:
    """ItemType, then MessageType, then MeetingMessageType, then MeetingRequestMessageType."""
    return (
        _own_sequence("MS-OXWSCORE-types.xsd", "ItemType")
        + _own_sequence("MS-OXWSMSG-types.xsd", "MessageType")
        + _own_sequence("MS-OXWSMTGS-types.xsd", "MeetingMessageType")
        + _own_sequence("MS-OXWSMTGS-types.xsd", "MeetingRequestMessageType")
    )


def _invite(uid: str, *, response_requested: bool | None = None, recurring: bool = False) -> bytes:
    organizer = Party(email="carol@remote.example", name="Carol")
    alice = Party(email="alice@example.com", name="Alice")
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary="Design review",
        organizer=organizer,
        attendees=[alice],
        location="Zoom",
        rrule="FREQ=WEEKLY;BYDAY=MO" if recurring else None,
    )
    if response_requested is not None:
        flag = "TRUE" if response_requested else "FALSE"
        vcalendar = vcalendar.replace(
            "END:VEVENT", f"X-MICROSOFT-ISRESPONSEREQUESTED:{flag}\r\nEND:VEVENT"
        )
    return build_meeting_email(
        organizer=organizer, attendees=[alice], subject="Design review", vcalendar=vcalendar
    )


def _deliver(factory: sessionmaker[Session], raw: bytes) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        return encode_item_id(mailbox.id, item.mid)


async def _meeting_request(ews: Fixture, raw: bytes) -> Element:
    factory, client = ews
    item_id = _deliver(factory, raw)
    (message,) = await EwsClient(client, username="alice@example.com", password="pw").get_item(
        item_id
    )
    assert message.get("ResponseClass") == "Success"
    items = message.find(f"{{{NS_M}}}Items")
    assert items is not None
    item = next(iter(items))
    assert item.tag == f"{{{NS_T}}}MeetingRequest"
    return item


def _local_names(item: Element) -> list[str]:
    return [child.tag.rsplit("}", 1)[-1] for child in item]


@pytest.mark.parametrize("recurring", [False, True])
async def test_meeting_request_children_follow_the_xsd_sequence(
    ews: Fixture, recurring: bool
) -> None:
    item = await _meeting_request(ews, _invite("order-1", recurring=recurring))
    emitted = _local_names(item)
    expected = _meeting_request_order()

    unknown = [name for name in emitted if name not in expected]
    assert not unknown, f"elements outside the MeetingRequestMessageType sequence: {unknown}"
    positions = [expected.index(name) for name in emitted]
    assert positions == sorted(positions), f"out of schema order: {emitted}"
    assert len(set(emitted)) == len(emitted)  # and nothing is emitted twice

    # The case the old serializer got wrong: IsResponseRequested is a MessageType element,
    # so it follows IsRead and precedes every MeetingRequest-specific child.
    assert emitted.count("IsResponseRequested") == 1
    assert emitted.index("IsRead") < emitted.index("IsResponseRequested")
    assert emitted.index("IsResponseRequested") < emitted.index("MeetingRequestType")
    assert emitted.index("IsResponseRequested") < emitted.index("Location")


async def test_is_response_requested_carries_the_organizers_request(ews: Fixture) -> None:
    asked = await _meeting_request(ews, _invite("rr-yes"))
    assert asked.findtext(f"{{{NS_T}}}IsResponseRequested") == "true"  # RSVP=TRUE, the default
    unasked = await _meeting_request(ews, _invite("rr-no", response_requested=False))
    assert unasked.findtext(f"{{{NS_T}}}IsResponseRequested") == "false"
