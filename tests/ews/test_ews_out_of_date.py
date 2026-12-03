"""An out-of-date request over EWS, and an update that is full or informational.

[MS-OXOCAL] 3.1.4.8.1: accepting or declining an OUT-OF-DATE meeting request leaves the Meeting
object alone and sends no Meeting Response ([MS-OXWSCDATA] ErrorCalendarMeetingRequestIsOutOfDate).
An update to a meeting the user has answered that asks for no new answer is an InformationalUpdate,
else a FullUpdate ([MS-OXOCAL] 3.1.4.7.3.1, [MS-OXWSMTGS] MeetingRequestTypeType); accepting
sets the busy status the organizer intended (3.1.4.8.1 / .2).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from imip_shapes import google_mail, outlook_mail
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import decode_item_id, encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.meetings import calendar_prop
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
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


class _Id(str):
    """An ItemId as delivered, remembering which row it was: a newer version of the meeting moves
    the older request to Deleted Items under a NEW ItemId, :func:`_now` finds it."""

    pk: int


def _deliver(factory: sessionmaker[Session], raw: bytes, address: str = ALICE) -> _Id:
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        item = deliver(session, mailbox, raw)
        session.flush()
        delivered = _Id(encode_item_id(mailbox.id, item.mid))
        delivered.pk = item.id
        return delivered


def _now(factory: sessionmaker[Session], delivered: _Id) -> str:
    """The ItemId the delivered message has now (it changes when the message is retired)."""
    with session_scope(factory) as session:
        item = session.get(Item, delivered.pk)
        assert item is not None
        return encode_item_id(item.mailbox_id, item.mid)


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
# An out-of-date request
# --------------------------------------------------------------------------- #


def _versions(factory: sessionmaker[Session]) -> tuple[_Id, _Id]:
    """The original request and the update that replaced it, as ItemIds (the original was moved to
    Deleted Items when the update arrived: :func:`_now` is its ItemId there)."""
    first = _deliver(factory, outlook_mail(ALICE, uid="ood-ews", sequence=0))
    second = _deliver(
        factory,
        outlook_mail(
            ALICE, uid="ood-ews", sequence=1, dtstamp="20261014T080000Z", location="Elsewhere"
        ),
    )
    return first, second


def _queued_replies(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        return session.scalar(select(func.count()).select_from(OutboundMessage)) or 0


async def test_an_out_of_date_request_says_so(ews: Fixture) -> None:
    factory, client = ews
    first, second = _versions(factory)

    old = await _get(client, _now(factory, first))
    current = await _get(client, second)

    assert old.findtext(_t("IsOutOfDate")) == "true"
    assert old.findtext(_t("MeetingRequestType")) == "Outdated"
    assert _verbs(old) == MESSAGE_VERBS  # nothing to accept any more
    assert current.findtext(_t("IsOutOfDate")) == "false"
    assert current.findtext(_t("MeetingRequestType")) == "FullUpdate"
    assert _verbs(current) == [*ANSWERS, "ProposeNewTime", *MESSAGE_VERBS]


@pytest.mark.parametrize("verb", ["accept", "tentative", "decline", "propose"])
async def test_answering_an_out_of_date_request_changes_nothing(ews: Fixture, verb: str) -> None:
    factory, client = ews
    first, _second = _versions(factory)
    ews_client = _client(client)
    with session_scope(factory) as session:
        copy = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert copy is not None
        before = (
            copy.change_number,
            calendar_prop(copy, "Location"),
            calendar_prop(copy, "ResponseType"),
        )
    queued = _queued_replies(factory)

    first = _now(factory, first)
    if verb == "propose":
        (answer,) = await ews_client.propose_new_time(
            first, "2026-10-21T10:00:00Z", "2026-10-21T11:00:00Z"
        )
    elif verb == "decline":
        (answer,) = await ews_client.decline_item(first)
    else:
        (answer,) = await ews_client.accept_item(first, tentative=verb == "tentative")

    assert answer.get("ResponseClass") == "Error"
    assert answer.findtext(_m("ResponseCode")) == "ErrorCalendarMeetingRequestIsOutOfDate"
    with session_scope(factory) as session:
        copy = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert copy is not None
        # the calendar copy is exactly as it was: still the update's, still unanswered...
        assert (
            copy.change_number,
            calendar_prop(copy, "Location"),
            calendar_prop(copy, "ResponseType"),
        ) == before
        assert calendar_prop(copy, "Location") == "Elsewhere"
        # ...and the old message is as it was: retired to Deleted Items when the update arrived,
        # read, and not touched by the refused answer
        old = session.scalar(select(Item).where(Item.mid == _mid(first)))
        assert old is not None and old.folder.special_role == "deleted" and old.is_read
    # ...no REPLY / COUNTER went to the organizer
    assert _queued_replies(factory) == queued


def _mid(item_id: str) -> int:
    decoded = decode_item_id(item_id)
    assert decoded is not None
    return decoded[1]


async def test_the_current_request_can_still_be_answered(ews: Fixture) -> None:
    factory, client = ews
    first, second = _versions(factory)

    (answer,) = await _client(client).accept_item(second)

    assert answer.findtext(_m("ResponseCode")) == "NoError"
    # ...and answering the update does not make the original answerable
    (again,) = await _client(client).accept_item(_now(factory, first))
    assert again.findtext(_m("ResponseCode")) == "ErrorCalendarMeetingRequestIsOutOfDate"
    with session_scope(factory) as session:
        copy = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert copy is not None
        assert calendar_prop(copy, "Location") == "Elsewhere"
        assert calendar_prop(copy, "ResponseType") == "3"


async def test_an_out_of_date_one_occurrence_request_is_judged_by_its_occurrence(
    ews: Fixture,
) -> None:
    factory, client = ews
    _deliver(factory, google_mail(ALICE, uid="ood-occ", rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4"))

    def occurrence(sequence: int, stamp: str) -> bytes:
        return google_mail(
            ALICE,
            uid="ood-occ",
            recurrence_id="20261027T110000",
            start="20261027T140000",
            end="20261027T150000",
            sequence=sequence,
            dtstamp=stamp,
        )

    old = _deliver(factory, occurrence(1, "20261013T120000Z"))
    new = _deliver(factory, occurrence(2, "20261013T130000Z"))

    (refused,) = await _client(client).accept_item(_now(factory, old))
    (accepted,) = await _client(client).accept_item(new)

    assert refused.findtext(_m("ResponseCode")) == "ErrorCalendarMeetingRequestIsOutOfDate"
    assert accepted.findtext(_m("ResponseCode")) == "NoError"


async def test_answering_from_the_calendar_copy_is_never_out_of_date(ews: Fixture) -> None:
    factory, client = ews
    _versions(factory)

    (answer,) = await _client(client).accept_item(_copy_id(factory, ALICE))

    assert answer.findtext(_m("ResponseCode")) == "NoError"


async def test_accepting_sets_the_busy_status_the_organizer_intended(ews: Fixture) -> None:
    factory, client = ews
    free = _deliver(factory, google_mail(ALICE, uid="busy-free", transp="TRANSPARENT"))
    tentative_free = _deliver(factory, google_mail(ALICE, uid="busy-free2", transp="TRANSPARENT"))
    busy = _deliver(factory, google_mail(ALICE, uid="busy-busy"))
    tentative = _deliver(factory, google_mail(ALICE, uid="busy-tent"))

    await _client(client).accept_item(free)
    await _client(client).accept_item(tentative_free, tentative=True)
    await _client(client).accept_item(busy)
    await _client(client).accept_item(tentative, tentative=True)

    with session_scope(factory) as session:
        statuses = {
            calendar_prop(a, "UID"): calendar_prop(a, "BusyStatus")
            for a in session.scalars(select(Item).where(Item.message_class == "IPM.Appointment"))
        }
    assert statuses == {
        "busy-free": "0",  # accepted: what the organizer intended -- Free
        "busy-free2": "0",  # tentatively accepted, but Free was intended: it stays Free
        "busy-busy": "2",
        "busy-tent": "1",  # tentatively accepted: Tentative, not Busy
    }


async def test_an_update_to_an_answered_meeting_is_informational_unless_it_moves_it(
    ews: Fixture,
) -> None:
    """MeetingRequestType: FullUpdate -- the attendee has not answered, or the meeting changed
    significantly; InformationalUpdate -- they had accepted it and nothing like that changed."""
    factory, client = ews
    first = _deliver(factory, outlook_mail(ALICE, uid="info-ews", sequence=0))
    unanswered_update = _deliver(
        factory,
        outlook_mail(ALICE, uid="info-ews", sequence=1, dtstamp="20261014T080000Z", location="A"),
    )
    assert (await _get(client, unanswered_update)).findtext(
        _t("MeetingRequestType")
    ) == "FullUpdate"
    (answer,) = await _client(client).accept_item(unanswered_update)
    assert answer.findtext(_m("ResponseCode")) == "NoError"

    informational = _deliver(
        factory,
        outlook_mail(ALICE, uid="info-ews", sequence=2, dtstamp="20261014T090000Z", location="B"),
    )
    note = await _get(client, informational)
    assert note.findtext(_t("MeetingRequestType")) == "InformationalUpdate"
    assert note.findtext(_t("IsOutOfDate")) == "false"

    moved = _deliver(
        factory,
        outlook_mail(
            ALICE,
            uid="info-ews",
            sequence=3,
            dtstamp="20261014T100000Z",
            location="B",
            start="20261020T150000",
            end="20261020T153000",
        ),
    )
    assert (await _get(client, moved)).findtext(_t("MeetingRequestType")) == "FullUpdate"
    # the move replaced the earlier messages: they are out of date now, whatever they were
    for replaced in (informational, first):
        old = await _get(client, _now(factory, replaced))
        assert old.findtext(_t("MeetingRequestType")) == "Outdated"
        assert old.findtext(_t("IsOutOfDate")) == "true"
