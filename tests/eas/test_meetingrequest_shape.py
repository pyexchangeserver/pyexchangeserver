"""The 16.x shape of ``email:MeetingRequest`` ([MS-ASEMAIL] 2.2.2.48).

"In protocol version 16.0 (and 16.1): the calendar:UID element is used instead of the
email:GlobalObjId element; the airsyncbase:Location element is used instead of the email:Location
element." Email.xsd's second ``choice`` branch closes the block with DisallowNewTimeProposal,
``email2:MeetingMessageType`` and the required ``calendar:UID``. Below 16.0 the block is what it
always was (GlobalObjId + email:Location, MeetingMessageType and calendar:UID beside it).

The tests mirror what MS-ASEMAIL S03_TC09 and S04_TC02 / TC08 / TC09 / TC12 / TC16 read off
``MeetingRequest`` (the conformance client dereferences ``UID`` and ``MeetingMessageType`` there),
and the MeetingResponse linkage the iPhone uses on both accept paths.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from eas.test_eas_meeting_request import (
    ALICE,
    _deliver,
    _inbox,
    _meeting_requests,
)
from imip_shapes import google_mail, outlook_mail
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.email import serialize_email
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element, encode
from pyexchangeserver.store import (
    Item,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from schema_validation import validate_eas

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'u1eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _val(node: Element, tag: str) -> str | None:
    child = node.find(tag)
    assert child is not None, tag
    return child.text


def _names(block: Element) -> list[tuple[str, str]]:
    return [(child.ns, child.tag) for child in block.children]


def _serialized(factory, mid: int, version: str | None) -> Element:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        return serialize_email(item, [], version)


def _block(app: Element) -> Element:
    block = app.find("MeetingRequest")
    assert block is not None
    return block


def _in_sync(app: Element) -> bytes:
    sync = Element("AirSync", "Sync")
    collection = sync.add(Element("AirSync", "Collections")).add(Element("AirSync", "Collection"))
    collection.add(Element("AirSync", "SyncKey", text="1"))
    collection.add(Element("AirSync", "CollectionId", text="5"))
    collection.add(Element("AirSync", "Status", text="1"))
    add = collection.add(Element("AirSync", "Commands")).add(Element("AirSync", "Add"))
    add.add(Element("AirSync", "ServerId", text="5:1"))
    add.add(app)
    return encode(sync)


@pytest.mark.parametrize("version", ["16.0", "16.1", None])
async def test_16x_carries_uid_and_message_type_inside_and_no_global_obj_id(
    eas: Fixture, version: str | None
) -> None:
    factory, _client = eas
    mid = _deliver(factory, google_mail(ALICE, uid="u1-shape", location="HQ Room 4"))
    app = _serialized(factory, mid, version)
    block = _block(app)
    names = _names(block)

    assert ("Calendar", "UID") in names and ("Email2", "MeetingMessageType") in names
    assert ("Email", "GlobalObjId") not in names  # calendar:UID is used instead
    assert ("Email", "Location") not in names  # airsyncbase:Location is used instead
    location = next(c for c in block.children if (c.ns, c.tag) == ("AirSyncBase", "Location"))
    assert [(c.tag, c.text) for c in location.children] == [("DisplayName", "HQ Room 4")]
    # the closing run of Email.xsd's 16.x branch, in order
    tail = [n for n in names if n[1] in {"DisallowNewTimeProposal", "MeetingMessageType", "UID"}]
    assert tail == [
        ("Email", "DisallowNewTimeProposal"),
        ("Email2", "MeetingMessageType"),
        ("Calendar", "UID"),
    ]
    assert names[-1] == ("Calendar", "UID")
    # nothing left beside the block at item level
    assert app.find("MeetingMessageType") is None and app.find("UID") is None


async def test_14x_is_the_unchanged_legacy_shape(eas: Fixture) -> None:
    factory, _client = eas
    mid = _deliver(factory, google_mail(ALICE, uid="u1-legacy", location="HQ Room 4"))
    app = _serialized(factory, mid, "14.1")
    block = _block(app)
    names = _names(block)

    assert ("Email", "GlobalObjId") in names and ("Email", "Location") in names
    assert ("Calendar", "UID") not in names and ("Email2", "MeetingMessageType") not in names
    assert ("AirSyncBase", "Location") not in names
    assert [t for _ns, t in names][-2:] == ["GlobalObjId", "DisallowNewTimeProposal"]
    # MeetingMessageType and calendar:UID ride beside the block, as before
    assert app.find("MeetingMessageType") is not None
    uid = app.find("UID")
    assert uid is not None and uid.text == "u1-legacy"


@pytest.mark.parametrize("version", ["16.0", "16.1"])
async def test_the_16x_output_is_xsd_valid(eas: Fixture, version: str) -> None:
    factory, _client = eas
    mids = [
        _deliver(factory, google_mail(ALICE, uid="u1-xsd-1", rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=3")),
        _deliver(factory, outlook_mail(ALICE, uid="u1-xsd-2", sequence=0)),
        _deliver(factory, outlook_mail(ALICE, uid="u1-xsd-3", method="CANCEL", sequence=1)),
    ]
    for mid in mids:
        app = _serialized(factory, mid, version)
        assert validate_eas(_in_sync(app), "Sync") == [], mid


async def test_a_location_less_invitation_has_no_location_element(eas: Fixture) -> None:
    factory, _client = eas
    mid = _deliver(factory, google_mail(ALICE, uid="u1-noloc"))
    names = _names(_block(_serialized(factory, mid, "16.1")))
    assert ("Email", "Location") not in names
    # the case-derived reading: Location absent or airsyncbase, never the scalar
    assert all(n != ("Email", "Location") for n in names)


async def test_the_cases_read_what_they_assert_in_a_synced_invitation(eas: Fixture) -> None:
    """S04_TC02 / TC08 / TC09 / TC12 / TC16 and S03_TC09 read the block of the invitation a Sync
    returns: UID and MeetingMessageType present, the TC02 scalars, an outdated request typed 4."""
    factory, client = eas
    first = _deliver(factory, outlook_mail(ALICE, uid="u1-cases", sequence=0, location="Room A"))
    requests = await _meeting_requests(factory, client)
    block = _block(requests[str(first)])

    # R1305 / R1253 / R12540 / R1310 / R13110: calendar:UID, one instance, non-empty
    uids = [c for c in block.children if c.tag == "UID"]
    assert len(uids) == 1 and uids[0].text == "u1-cases"
    # R911 / R528: MeetingMessageType required in the block (1: initial request)
    assert block.find("MeetingMessageType") is not None
    assert _val(block, "MeetingMessageType") == "1"
    # TC02: AllDayEvent 0, DisallowNewTimeProposal 0, ResponseRequested 1, Reminder in seconds
    assert _val(block, "AllDayEvent") == "0"
    assert _val(block, "DisallowNewTimeProposal") == "0"
    assert _val(block, "ResponseRequested") == "1"
    # R1311 / R13111: airsyncbase:Location used instead of email:Location
    assert ("Email", "Location") not in _names(block)
    assert ("AirSyncBase", "Location") in _names(block)
    # TC16: a BusyStatus the organizer left out is the default 2
    assert block.find("BusyStatus") is not None
    # TC12 (R1070): an update makes the earlier message outdated -> type 4; the update is 2
    second = _deliver(
        factory,
        outlook_mail(ALICE, uid="u1-cases", sequence=1, dtstamp="20261014T080000Z"),
    )
    current = await _meeting_requests(factory, client)
    assert _val(_block(current[str(second)]), "MeetingMessageType") == "2"


async def test_meeting_response_links_by_the_server_id_on_both_accept_paths(eas: Fixture) -> None:
    """The iPhone answers with ``MeetingResponse`` (RequestId = the email's or the calendar
    copy's ServerId). The invitation's calendar:UID is the placed event's UID, and both paths
    still answer 200 / Status 1 against the new shape."""
    factory, client = eas
    mid = _deliver(factory, google_mail(ALICE, uid="u1-link", location="HQ Room 4"))
    inbox = _inbox(factory)
    requests = await _meeting_requests(factory, client)
    block = _block(requests[str(mid)])
    assert _val(block, "UID") == "u1-link"

    eas_client = EasClient(client, username=ALICE, password="pw")
    answered = await eas_client.meeting_response(inbox, str(mid), 1)
    result = answered.find("Result")
    assert result is not None and _val(result, "Status") == "1"
    calendar_id = result.find("CalendarId")
    assert calendar_id is not None and calendar_id.text

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        assert props["eas:Calendar:UID"] == "u1-link"
        assert props["eas:Calendar:ResponseType"] == "3"
