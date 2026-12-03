"""What an item can be answered with (``t:ResponseObjects``).

``t:ResponseObjects`` lists the response objects an item offers. The server offers what it can do
to the item, by what it is and who the mailbox's owner is to it: an invitation can be accepted,
tentatively accepted, declined (and a new time proposed if the organizer allows it), the organizer's
own sent meeting can be cancelled, a received cancellation removed, and any message replied to or
forwarded.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from imip_shapes import outlook_mail
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    set_delegate,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"
BOB = "bob@example.com"
ASSISTANT = "asst@example.com"

MESSAGE_VERBS = ["ReplyToItem", "ReplyAllToItem", "ForwardItem"]
ANSWERS = ["AcceptItem", "TentativelyAcceptItem", "DeclineItem"]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b8verbs.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
        create_user(session, BOB, "pw", display_name="Bob Builder")
        create_user(session, ASSISTANT, "pw", display_name="Asst Delegate")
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


def _client(client: TestClient, address: str = ALICE) -> EwsClient:
    return EwsClient(client, username=address, password="pw")


def _mailbox(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _deliver(factory: sessionmaker[Session], raw: bytes, address: str = ALICE) -> str:
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        item = deliver(session, mailbox, raw)
        return encode_item_id(mailbox.id, item.mid)


async def _get(client: TestClient, item_id: str, address: str = ALICE) -> Element:
    (message,) = await _client(client, address).get_item(item_id)
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    items = message.find(_m("Items"))
    assert items is not None
    return next(iter(items))


def _verbs(item: Element) -> list[str]:
    node = item.find(_t("ResponseObjects"))
    return [child.tag.rsplit("}", 1)[-1] for child in node] if node is not None else []


async def _find(client: TestClient, address: str, folder: str, kind: str) -> str:
    (found,) = await _client(client, address).find_item(folder)
    node = found.find(f".//{_t(kind)}/{_t('ItemId')}")
    assert node is not None, f"no {kind} in {address}'s {folder}"
    return node.get("Id") or ""


def _copy_id(factory: sessionmaker[Session], address: str) -> str:
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        copy = session.scalar(select(Item).where(Item.folder_id == calendar.id))
        assert copy is not None
        return encode_item_id(mailbox.id, copy.mid)


# --------------------------------------------------------------------------- #
# A calendar item
# --------------------------------------------------------------------------- #


async def test_a_personal_appointment_offers_nothing(ews: Fixture) -> None:
    factory, client = ews
    await _client(client).create_calendar_meeting(
        "Dentist",
        "2026-10-21T09:00:00Z",
        "2026-10-21T10:00:00Z",
        send_meeting_invitations="SendToNone",
    )

    item = await _get(client, _copy_id(factory, ALICE))

    assert item.find(_t("ResponseObjects")) is None


async def test_the_organizers_sent_meeting_can_be_cancelled(ews: Fixture) -> None:
    factory, client = ews
    await _client(client).create_calendar_meeting(
        "Planning", "2026-10-22T09:00:00Z", "2026-10-22T10:00:00Z", required=[BOB]
    )

    item = await _get(client, _copy_id(factory, ALICE))

    assert _verbs(item) == ["CancelCalendarItem"]


async def test_a_meeting_not_sent_yet_cannot_be_cancelled(ews: Fixture) -> None:
    factory, client = ews
    await _client(client).create_calendar_meeting(
        "Draft plan",
        "2026-10-22T09:00:00Z",
        "2026-10-22T10:00:00Z",
        required=[BOB],
        send_meeting_invitations="SendToNone",
    )

    item = await _get(client, _copy_id(factory, ALICE))

    assert item.findtext(_t("MeetingRequestWasSent")) == "false"
    assert item.find(_t("ResponseObjects")) is None


async def test_an_attendees_copy_can_be_answered_until_it_is_cancelled(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, outlook_mail(ALICE, uid="verbs-1"))
    copy = _copy_id(factory, ALICE)

    assert _verbs(await _get(client, copy)) == ANSWERS

    _deliver(factory, outlook_mail(ALICE, uid="verbs-1", method="CANCEL", sequence=1))
    cancelled = await _get(client, copy)
    assert cancelled.findtext(_t("IsCancelled")) == "true"
    assert cancelled.find(_t("ResponseObjects")) is None


async def test_an_occurrence_of_the_organizers_series_offers_nothing(ews: Fixture) -> None:
    factory, client = ews
    recurrence = (
        "<t:Recurrence><t:DailyRecurrence><t:Interval>1</t:Interval></t:DailyRecurrence>"
        "<t:NumberedRecurrence><t:StartDate>2026-10-22Z</t:StartDate>"
        "<t:NumberOfOccurrences>3</t:NumberOfOccurrences></t:NumberedRecurrence></t:Recurrence>"
    )
    await _client(client).create_calendar_meeting(
        "Daily",
        "2026-10-22T09:00:00Z",
        "2026-10-22T10:00:00Z",
        required=[BOB],
        recurrence_xml=recurrence,
    )
    master = await _get(client, _copy_id(factory, ALICE))
    occurrence_id = master.find(f"{_t('FirstOccurrence')}/{_t('ItemId')}")
    assert occurrence_id is not None

    assert _verbs(master) == ["CancelCalendarItem"]
    assert _verbs(await _get(client, occurrence_id.get("Id") or "")) == []


# --------------------------------------------------------------------------- #
# The meeting messages
# --------------------------------------------------------------------------- #


async def test_a_received_request_offers_the_answers_and_the_message_verbs(ews: Fixture) -> None:
    factory, client = ews
    item = await _get(client, _deliver(factory, outlook_mail(ALICE, uid="verbs-2")))

    assert _verbs(item) == [*ANSWERS, "ProposeNewTime", *MESSAGE_VERBS]


async def test_a_request_that_forbids_counter_proposals_does_not_offer_one(ews: Fixture) -> None:
    factory, client = ews
    raw = outlook_mail(ALICE, uid="verbs-3")
    raw = raw.replace(b"X-MICROSOFT-DISALLOW-COUNTER:FALSE", b"X-MICROSOFT-DISALLOW-COUNTER:TRUE")

    item = await _get(client, _deliver(factory, raw))

    assert _verbs(item) == [*ANSWERS, *MESSAGE_VERBS]


async def test_the_organizers_sent_copy_of_a_request_is_only_a_message(ews: Fixture) -> None:
    factory, client = ews
    await _client(client).create_calendar_meeting(
        "Planning", "2026-10-22T09:00:00Z", "2026-10-22T10:00:00Z", required=[BOB]
    )
    sent = await _get(client, await _find(client, ALICE, "sentitems", "MeetingRequest"))

    # (the organizer is not asked to answer their own meeting; a sent message is not "unread")
    assert _verbs(sent) == MESSAGE_VERBS
    assert sent.findtext(_t("IsOrganizer")) == "true"


async def test_a_received_cancellation_offers_remove_item(ews: Fixture) -> None:
    factory, client = ews
    _deliver(factory, outlook_mail(ALICE, uid="verbs-4"))
    cancel = await _get(
        client, _deliver(factory, outlook_mail(ALICE, uid="verbs-4", method="CANCEL", sequence=1))
    )

    assert _verbs(cancel) == ["RemoveItem", *MESSAGE_VERBS]


async def test_the_organizers_sent_cancellation_does_not_offer_remove_item(ews: Fixture) -> None:
    factory, client = ews
    organizer = _client(client)
    await organizer.create_calendar_meeting(
        "Planning", "2026-10-22T09:00:00Z", "2026-10-22T10:00:00Z", required=[BOB]
    )
    meeting = _copy_id(factory, ALICE)
    await organizer.cancel_calendar_item(meeting)

    sent = await _get(client, await _find(client, ALICE, "sentitems", "MeetingCancellation"))

    assert _verbs(sent) == MESSAGE_VERBS


async def test_a_meeting_response_is_only_a_message(ews: Fixture) -> None:
    factory, client = ews
    await _client(client).create_calendar_meeting(
        "Planning", "2026-10-22T09:00:00Z", "2026-10-22T10:00:00Z", required=[BOB]
    )
    await _client(client, BOB).accept_item(await _find(client, BOB, "inbox", "MeetingRequest"))

    response = await _get(client, await _find(client, ALICE, "inbox", "MeetingResponse"))

    assert _verbs(response) == MESSAGE_VERBS


async def test_a_delegates_copy_is_marked_delegated_and_cannot_be_answered(ews: Fixture) -> None:
    factory, client = ews
    with session_scope(factory) as session:
        owner = user_by_address(session, ALICE)
        delegate = user_by_address(session, ASSISTANT)
        assert owner is not None and owner.mailbox is not None and delegate is not None
        owner.mailbox.deliver_meeting_requests = "DelegatesAndMe"
        set_delegate(session, owner.mailbox, delegate, receive_copies_of_meeting_messages=True)
    own_id = _deliver(factory, outlook_mail(ALICE, uid="verbs-5"))
    copy_id = await _find(client, ASSISTANT, "inbox", "MeetingRequest")

    own = await _get(client, own_id)
    informational = await _get(client, copy_id, ASSISTANT)

    assert own.findtext(_t("IsDelegated")) == "false"
    assert informational.findtext(_t("IsDelegated")) == "true"
    assert _verbs(own) == [*ANSWERS, "ProposeNewTime", *MESSAGE_VERBS]
    assert _verbs(informational) == MESSAGE_VERBS
