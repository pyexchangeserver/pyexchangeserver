"""The meetings next to a meeting (``ConflictingMeetingCount`` and friends), and the organizer.

[MS-OXWSMTGS] 2.2.4.6 / 2.2.4.17: a CalendarItem and a MeetingRequest carry the number of calendar
items that conflict with the meeting (overlap its time) and the number adjacent to it (end when it
starts or start when it ends) -- ``ConflictingMeetingCount`` / ``AdjacentMeetingCount`` -- and, when
asked for by name (or with AllProperties), the items themselves (``ConflictingMeetings`` /
``AdjacentMeetings``). The meeting's own calendar copy, a cancelled item and one shown as Free are
not neighbours.

Every appointment names its organizer: a personal one is the mailbox owner's.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from imip_shapes import google_mail
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews import serializers
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    set_delegate,
    set_folder_permission,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from xsd_sequences import in_schema_order

Fixture = tuple[sessionmaker[Session], TestClient]

ALICE = "alice@example.com"
BOB = "bob@example.com"
ASST = "asst@example.com"

#: The meeting: Google's invite below is 11:00-11:30 Europe/London on 2026-10-20 (BST)
START, END = "2026-10-20T10:00:00Z", "2026-10-20T10:30:00Z"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b8near.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
        create_user(session, BOB, "pw", display_name="Bob Builder")
        create_user(session, ASST, "pw", display_name="Asst Delegate")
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


def _client(client: TestClient) -> EwsClient:
    return EwsClient(client, username=ALICE, password="pw")


async def _create(
    client: TestClient, subject: str, start: str, end: str, *, before: str = "", after: str = ""
) -> str:
    """A personal appointment (``before`` goes before Start, ``after`` after End: schema order)."""
    response = await _client(client).call(
        '<m:CreateItem SendMeetingInvitations="SendToNone"><m:Items><t:CalendarItem>'
        f"<t:Subject>{escape(subject)}</t:Subject>{before}"
        f"<t:Start>{start}</t:Start><t:End>{end}</t:End>{after}"
        "</t:CalendarItem></m:Items></m:CreateItem>"
    )
    node = response.find(f".//{_t('CalendarItem')}/{_t('ItemId')}")
    assert node is not None
    return node.get("Id") or ""


def _invite(factory: sessionmaker[Session], **calendar: Any) -> str:
    raw = google_mail(ALICE, uid="b8-near", summary="The meeting", **calendar)
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        return encode_item_id(mailbox.id, item.mid)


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
    response = await _client(client).call(
        f"<m:GetItem><m:ItemShape><t:BaseShape>{base}</t:BaseShape>{extra}</m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    items = message.find(_m("Items"))
    assert items is not None
    return next(iter(items))


def _listed(item: Element, tag: str) -> list[str | None]:
    node = item.find(_t(tag))
    assert node is not None, f"no {tag}"
    return [entry.findtext(_t("Subject")) for entry in node]


async def _neighbourhood(client: TestClient) -> None:
    """Around 10:00-10:30: one that overlaps, two that touch, two that do not come near."""
    await _create(client, "Overlapping", "2026-10-20T10:15:00Z", "2026-10-20T10:45:00Z")
    await _create(client, "Right after", "2026-10-20T10:30:00Z", "2026-10-20T11:00:00Z")
    await _create(client, "Right before", "2026-10-20T09:30:00Z", "2026-10-20T10:00:00Z")
    await _create(client, "Later", "2026-10-20T12:00:00Z", "2026-10-20T13:00:00Z")
    await _create(client, "Yesterday", "2026-10-19T10:00:00Z", "2026-10-19T10:30:00Z")


async def test_a_request_counts_the_calendar_items_that_conflict_and_touch(ews: Fixture) -> None:
    factory, client = ews
    await _neighbourhood(client)
    request = await _get(client, _invite(factory))

    assert request.findtext(_t("ConflictingMeetingCount")) == "1"
    assert request.findtext(_t("AdjacentMeetingCount")) == "2"
    # AllProperties lists them too, soonest first
    assert _listed(request, "ConflictingMeetings") == ["Overlapping"]
    assert _listed(request, "AdjacentMeetings") == ["Right before", "Right after"]
    names = _names(request)
    assert names == in_schema_order("MeetingRequestMessageType", names)


async def test_the_default_shape_has_the_counts_but_not_the_items(ews: Fixture) -> None:
    factory, client = ews
    await _neighbourhood(client)

    request = await _get(client, _invite(factory), "Default")

    assert request.findtext(_t("ConflictingMeetingCount")) == "1"
    assert request.find(_t("ConflictingMeetings")) is None
    assert request.find(_t("AdjacentMeetings")) is None


async def test_an_idonly_request_gets_what_it_names(ews: Fixture) -> None:
    factory, client = ews
    await _neighbourhood(client)
    request_id = _invite(factory)

    counts = await _get(
        client,
        request_id,
        "IdOnly",
        "calendar:ConflictingMeetingCount",
        "calendar:AdjacentMeetingCount",
    )
    lists = await _get(client, request_id, "IdOnly", "calendar:AdjacentMeetings")

    assert _names(counts) == ["ItemId", "ConflictingMeetingCount", "AdjacentMeetingCount"]
    assert _names(lists) == ["ItemId", "AdjacentMeetings"]
    assert len(lists.findall(f"{_t('AdjacentMeetings')}/{_t('CalendarItem')}")) == 2


async def test_the_listed_items_say_what_and_when(ews: Fixture) -> None:
    factory, client = ews
    await _neighbourhood(client)

    request = await _get(client, _invite(factory))
    (overlapping,) = request.findall(f"{_t('ConflictingMeetings')}/{_t('CalendarItem')}")

    assert overlapping.findtext(_t("Subject")) == "Overlapping"
    assert overlapping.findtext(_t("Start")) == "2026-10-20T10:15:00Z"
    assert overlapping.findtext(_t("End")) == "2026-10-20T10:45:00Z"
    names = _names(overlapping)
    assert names == in_schema_order("CalendarItemType", names)
    # (and it is not itself a meeting with neighbours: no lists inside a list)
    assert overlapping.find(_t("ConflictingMeetings")) is None


async def test_the_attendees_calendar_copy_counts_the_same_neighbours(ews: Fixture) -> None:
    factory, client = ews
    await _neighbourhood(client)
    request_id = _invite(factory)
    await _client(client).accept_item(request_id)
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        copy = session.scalar(
            select(Item)
            .join(ItemProperty)
            .where(Item.folder_id == calendar.id, ItemProperty.value_text == "b8-near")
        )
        assert copy is not None
        copy_id = encode_item_id(copy.mailbox_id, copy.mid)

    item = await _get(client, copy_id)

    # (the meeting itself, its own request's copy, is not its own neighbour)
    assert item.findtext(_t("ConflictingMeetingCount")) == "1"
    assert item.findtext(_t("AdjacentMeetingCount")) == "2"
    assert _listed(item, "ConflictingMeetings") == ["Overlapping"]


async def test_a_calendar_item_with_neighbours_of_none_says_zero(ews: Fixture) -> None:
    factory, client = ews
    alone = await _create(client, "Alone", START, END)

    item = await _get(client, alone)

    assert item.findtext(_t("ConflictingMeetingCount")) == "0"
    assert item.findtext(_t("AdjacentMeetingCount")) == "0"
    assert item.find(_t("ConflictingMeetings")) is None  # (an array cannot be empty)


async def test_free_and_cancelled_items_are_not_neighbours(ews: Fixture) -> None:
    factory, client = ews
    await _create(
        client,
        "Free all day",
        "2026-10-20T00:00:00Z",
        "2026-10-21T00:00:00Z",
        after="<t:LegacyFreeBusyStatus>Free</t:LegacyFreeBusyStatus>",
    )
    await _create(
        client,
        "Busy",
        "2026-10-20T10:00:00Z",
        "2026-10-20T10:30:00Z",
        after="<t:LegacyFreeBusyStatus>Busy</t:LegacyFreeBusyStatus>",
    )
    request = await _get(client, _invite(factory))

    assert _listed(request, "ConflictingMeetings") == ["Busy"]
    assert request.findtext(_t("ConflictingMeetingCount")) == "1"


async def test_a_series_occurrence_is_a_neighbour_one_by_one(ews: Fixture) -> None:
    factory, client = ews
    recurrence = (
        "<t:Recurrence><t:DailyRecurrence><t:Interval>1</t:Interval></t:DailyRecurrence>"
        "<t:NumberedRecurrence><t:StartDate>2026-10-19Z</t:StartDate>"
        "<t:NumberOfOccurrences>3</t:NumberOfOccurrences></t:NumberedRecurrence></t:Recurrence>"
    )
    await _client(client).create_calendar_meeting(
        "Daily stand-up",
        "2026-10-19T10:00:00Z",
        "2026-10-19T10:30:00Z",
        recurrence_xml=recurrence,
        send_meeting_invitations="SendToNone",
    )
    request = await _get(client, _invite(factory))

    # three daily stand-ups at 10:00-10:30; only the one on the 20th overlaps the meeting
    assert request.findtext(_t("ConflictingMeetingCount")) == "1"
    (standup,) = request.findall(f"{_t('ConflictingMeetings')}/{_t('CalendarItem')}")
    assert standup.findtext(_t("Start")) == "2026-10-20T10:00:00Z"


PRIVATE = "<t:Sensitivity>Private</t:Sensitivity>"


async def test_the_owner_sees_a_private_neighbour_in_full(ews: Fixture) -> None:
    """Exchange shows the mailbox owner their own private items; a private neighbour is masked
    only for a viewer who may not see private details."""
    factory, client = ews
    await _create(client, "Therapy", "2026-10-20T10:00:00Z", "2026-10-20T10:30:00Z", before=PRIVATE)

    request = await _get(client, _invite(factory))

    assert request.findtext(_t("ConflictingMeetingCount")) == "1"
    assert _listed(request, "ConflictingMeetings") == ["Therapy"]


async def _delegate_view(
    factory: sessionmaker[Session], client: TestClient, *, view_private: bool | None
) -> Element:
    """The boss's public 'Planning' as ``asst`` reads it with FindItem AllProperties through the
    folder ACL (Reviewer), a private 'Therapy' overlapping it. ``view_private``: None -- a pure
    folder grant, True / False -- a delegate grant with / without ViewPrivateItems."""
    await _create(client, "Planning", "2026-10-20T10:00:00Z", "2026-10-20T10:30:00Z")
    await _create(client, "Therapy", "2026-10-20T10:00:00Z", "2026-10-20T10:30:00Z", before=PRIVATE)
    with session_scope(factory) as store:
        boss = user_by_address(store, ALICE)
        asst = user_by_address(store, ASST)
        assert boss is not None and boss.mailbox is not None and asst is not None
        calendar = folder_by_role(store, boss.mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        set_folder_permission(store, calendar, "Reviewer", ASST)
        if view_private is not None:
            set_delegate(store, boss.mailbox, asst, view_private_items=view_private)
    response = await EwsClient(client, username=ASST, password="pw").call(
        '<m:FindItem Traversal="Shallow"><m:ItemShape><t:BaseShape>AllProperties</t:BaseShape>'
        '</m:ItemShape><m:ParentFolderIds><t:DistinguishedFolderId Id="calendar"><t:Mailbox>'
        f"<t:EmailAddress>{ALICE}</t:EmailAddress></t:Mailbox></t:DistinguishedFolderId>"
        "</m:ParentFolderIds></m:FindItem>"
    )
    # (the folder's own items: a listed neighbour is a CalendarItem inside another's
    # ConflictingMeetings, and FindItem lists the newest first)
    listed = response.find(f".//{_m('RootFolder')}/{_t('Items')}")
    assert listed is not None
    for item in listed.findall(_t("CalendarItem")):
        if item.findtext(_t("Subject")) == "Planning":
            return item
    raise AssertionError("the public meeting was not listed")


async def test_a_delegate_with_view_private_items_sees_a_private_neighbour(ews: Fixture) -> None:
    factory, client = ews

    planning = await _delegate_view(factory, client, view_private=True)

    assert planning.findtext(_t("ConflictingMeetingCount")) == "1"
    assert _listed(planning, "ConflictingMeetings") == ["Therapy"]


@pytest.mark.parametrize("grant", [False, None])
async def test_a_delegate_without_view_private_items_gets_it_masked(
    ews: Fixture, grant: bool | None
) -> None:
    """Without ViewPrivateItems -- on the delegate grant, or with no delegate grant at all (the
    folder ACL alone confers no private visibility) -- a private neighbour is masked, as GetItem
    and FindItem mask the item itself. It is still counted."""
    factory, client = ews

    planning = await _delegate_view(factory, client, view_private=grant)

    assert planning.findtext(_t("ConflictingMeetingCount")) == "1"
    assert _listed(planning, "ConflictingMeetings") == ["Private Appointment"]
    (masked,) = planning.findall(f"{_t('ConflictingMeetings')}/{_t('CalendarItem')}")
    assert masked.find(_t("Start")) is None  # the stub: no times, no place


async def test_a_calendar_too_large_to_scan_says_no_counts(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory, client = ews
    await _neighbourhood(client)
    monkeypatch.setattr(serializers, "_MAX_NEIGHBOUR_SCAN", 3)

    request = await _get(client, _invite(factory))

    assert request.find(_t("ConflictingMeetingCount")) is None
    assert request.find(_t("AdjacentMeetingCount")) is None


async def test_a_cancelled_meeting_is_not_a_neighbour(ews: Fixture) -> None:
    factory, client = ews
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        # another invitation at the same time, which its organizer then cancels
        deliver(session, mailbox, google_mail(ALICE, uid="b8-other", summary="Other meeting"))
        deliver(
            session,
            mailbox,
            google_mail(
                ALICE, uid="b8-other", summary="Other meeting", method="CANCEL", sequence=1
            ),
        )
    request = await _get(client, _invite(factory))

    assert request.findtext(_t("ConflictingMeetingCount")) == "0"
    assert request.find(_t("ConflictingMeetings")) is None


# --------------------------------------------------------------------------- #
# The organizer of an appointment nobody else organizes
# --------------------------------------------------------------------------- #


def _legacy_appointment(factory: sessionmaker[Session], *, received: bool) -> str:
    """An appointment stored with no organizer (as before the server stamped one)."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        props = {
            "eas:Calendar:UID": "legacy-1",
            "eas:Calendar:StartTime": "20261021T090000Z",
            "eas:Calendar:EndTime": "20261021T100000Z",
            "eas:Calendar:MeetingStatus": "3" if received else "0",
        }
        item = create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="Old appointment",
            properties=[
                ItemProperty(prop_key=k, prop_type=0x1F, value_text=v) for k, v in props.items()
            ],
        )
        session.flush()
        return encode_item_id(mailbox.id, item.mid)


async def test_an_appointment_with_no_stored_organizer_is_the_owners(ews: Fixture) -> None:
    factory, client = ews

    item = await _get(client, _legacy_appointment(factory, received=False))

    assert item.findtext(f"{_t('Organizer')}/{_t('Mailbox')}/{_t('Name')}") == "Alice Example"
    assert item.findtext(f"{_t('Organizer')}/{_t('Mailbox')}/{_t('EmailAddress')}") == ALICE
    assert item.findtext(_t("IsOrganizer")) == "true"


async def test_a_received_meeting_with_no_organizer_names_nobody(ews: Fixture) -> None:
    factory, client = ews

    item = await _get(client, _legacy_appointment(factory, received=True))

    assert item.find(_t("Organizer")) is None
