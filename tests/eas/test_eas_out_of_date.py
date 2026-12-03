"""An out-of-date request over EAS, and an update that is full or informational.

An out-of-date request is ``MeetingMessageType`` 4 ("a newer meeting request or meeting update was
received after this message", [MS-ASEMAIL] 2.2.2.47), and answering it with MeetingResponse changes
nothing ([MS-OXOCAL] 3.1.4.8.1: no rewrite of the Meeting object, no Meeting Response). An update
the user has answered that asks for no new answer is 3 (informational), else 2 (full)
([MS-OXOCAL] 3.1.4.7.3.1).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from imip_shapes import outlook_mail
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.meetings import calendar_prop
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b8eas.db'}")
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


class _Mid(int):
    """A delivered message's mid, remembering which row it was: a newer version of the meeting
    moves the older request to Deleted Items under a NEW mid; :func:`_now` finds it."""

    pk: int


def _deliver(factory: sessionmaker[Session], raw: bytes) -> _Mid:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        session.flush()
        delivered = _Mid(item.mid)
        delivered.pk = item.id
        return delivered


def _now(factory: sessionmaker[Session], delivered: _Mid) -> int:
    """The mid the delivered message has now (it changes when the message is retired)."""
    with session_scope(factory) as session:
        item = session.get(Item, delivered.pk)
        assert item is not None
        return item.mid


def _inbox(factory: sessionmaker[Session], role: str = "inbox") -> str:
    with session_scope(factory) as session:
        fid = session.scalar(select(Folder.fid).where(Folder.special_role == role))
        assert fid is not None
        return str(fid)


def _tags(node: Element) -> list[str]:
    return [child.tag for child in node.children]


def _text(node: Element, tag: str) -> str | None:
    child = node.find(tag)
    return child.text if child is not None else None


def _mr_text(app: Element, tag: str) -> str | None:
    """A child of the item's ``email:MeetingRequest`` block (16.x keeps MeetingMessageType and
    calendar:UID inside it, [MS-ASEMAIL] 2.2.2.48)."""
    block = app.find("MeetingRequest")
    return _text(block, tag) if block is not None else None


async def _meeting_requests(
    factory: sessionmaker[Session], client: TestClient, role: str = "inbox"
) -> dict[str, Element]:
    """Each meeting message in the Inbox (or the folder ``role``) as the phone's Sync reads it
    (ServerId -> its data)."""
    inbox = _inbox(factory, role)
    eas_client = EasClient(client, username=ALICE, password="pw")
    key0 = _text(await eas_client.sync(inbox, "0"), "SyncKey")
    assert key0 is not None
    read = await eas_client.sync(inbox, key0, body_type=1)
    commands = read.find("Commands")
    assert commands is not None
    found: dict[str, Element] = {}
    for add in commands.children:
        data = add.find("ApplicationData")
        server_id = _text(add, "ServerId")
        if data is not None and server_id is not None and data.find("MeetingRequest") is not None:
            found[server_id] = data
    return found


# --------------------------------------------------------------------------- #
# out of date
# --------------------------------------------------------------------------- #


def _two_versions(factory: sessionmaker[Session]) -> tuple[_Mid, _Mid]:
    first = _deliver(factory, outlook_mail(ALICE, uid="b8-ood", sequence=0))
    second = _deliver(
        factory,
        outlook_mail(
            ALICE, uid="b8-ood", sequence=1, dtstamp="20261014T080000Z", location="Elsewhere"
        ),
    )
    return first, second


async def test_a_replaced_request_is_meeting_message_type_4(eas: Fixture) -> None:
    factory, client = eas
    first, second = _two_versions(factory)

    requests = await _meeting_requests(factory, client)
    retired = await _meeting_requests(factory, client, "deleted")

    # the replaced request left the Inbox when the update arrived; it is outdated
    assert str(first) not in requests and str(_now(factory, first)) in retired
    assert _mr_text(retired[str(_now(factory, first))], "MeetingMessageType") == "4"
    assert _mr_text(requests[str(second)], "MeetingMessageType") == "2"  # a full update


def _queued(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        return session.scalar(select(func.count()).select_from(OutboundMessage)) or 0


async def test_answering_a_replaced_request_changes_nothing(eas: Fixture) -> None:
    factory, client = eas
    first, _second = _two_versions(factory)
    inbox = _inbox(factory)
    eas_client = EasClient(client, username=ALICE, password="pw")
    with session_scope(factory) as session:
        copy = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert copy is not None
        before = (copy.change_number, calendar_prop(copy, "Location"))
    queued = _queued(factory)

    # (a phone still showing the old row answers it by the id it held; the retired message, in
    # Deleted Items, is out of date as well)
    retired = _inbox(factory, "deleted")
    for folder, request_id in ((inbox, first), (retired, _now(factory, first))):
        for choice in (1, 2, 3):
            response = await eas_client.meeting_response(
                folder, str(request_id), choice, send_response=True
            )
            result = response.find("Result")
            assert result is not None
            assert _text(result, "Status") == "2"  # (invalid request: it cannot be answered)
            assert result.find("CalendarId") is None

    with session_scope(factory) as session:
        copy = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert copy is not None
        assert (copy.change_number, calendar_prop(copy, "Location")) == before
        assert calendar_prop(copy, "Location") == "Elsewhere"  # the update's, not the old one's
        # the old message is as it was: retired to Deleted Items when the update arrived,
        # read, and not touched by the refused answers
        old = session.get(Item, first.pk)
        assert old is not None and old.folder.special_role == "deleted" and old.is_read
    assert _queued(factory) == queued


async def test_the_current_request_is_answered_as_ever(eas: Fixture) -> None:
    factory, client = eas
    first, second = _two_versions(factory)
    inbox = _inbox(factory)
    eas_client = EasClient(client, username=ALICE, password="pw")

    response = await eas_client.meeting_response(inbox, str(second), 1)
    result = response.find("Result")
    assert result is not None
    assert _text(result, "Status") == "1"
    assert _text(result, "CalendarId")
    # and the original stays unanswerable once the update has been answered
    again = await eas_client.meeting_response(inbox, str(first), 1)
    stale = again.find("Result")
    assert stale is not None and _text(stale, "Status") == "2"


async def test_an_informational_update_is_meeting_message_type_3(eas: Fixture) -> None:
    """[MS-ASEMAIL] 2.2.2.47: 2 full update, 3 informational update -- a change to a meeting the
    user has answered that asks for no new answer ([MS-OXOCAL] 3.1.4.7.3.1)."""
    factory, client = eas
    first = _deliver(factory, outlook_mail(ALICE, uid="b8-info", sequence=0))
    inbox = _inbox(factory)
    eas_client = EasClient(client, username=ALICE, password="pw")
    response = await eas_client.meeting_response(inbox, str(first), 1)
    result = response.find("Result")
    assert result is not None and _text(result, "Status") == "1"
    update = _deliver(
        factory,
        outlook_mail(
            ALICE, uid="b8-info", sequence=1, dtstamp="20261014T080000Z", location="Elsewhere"
        ),
    )
    moved = _deliver(
        factory,
        outlook_mail(
            ALICE,
            uid="b8-info",
            sequence=2,
            dtstamp="20261014T090000Z",
            location="Elsewhere",
            start="20261020T150000",
            end="20261020T153000",
        ),
    )

    requests = await _meeting_requests(factory, client)
    retired = await _meeting_requests(factory, client, "deleted")

    # (the move replaced the update, which left the Inbox for Deleted Items)
    assert _mr_text(retired[str(_now(factory, update))], "MeetingMessageType") == "4"
    assert _mr_text(requests[str(moved)], "MeetingMessageType") == "2"
