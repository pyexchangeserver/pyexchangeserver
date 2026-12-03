"""The calendar's own edges through the protocols (F10, F11).

F10: a series that runs to 31 Dec 9999, or a window that reaches that day, used to break the
expansion engine with an OverflowError, so the Mac's calendar view, free/busy and the event's own
reads failed. The engine now stops at the calendar's last day. F11 (below) is the guard for what
still cannot be placed at all.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email
from pyexchangeserver.content.recurrence import WEEKLY, Recurrence
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.meetings import EXCEPTIONS_KEY, RECURRENCE_KEY
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    SpecialFolder,
    User,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.calendar.expand import ExpansionCache, expand_window

ALICE = "alice@example.com"
BOB = "bob@example.com"

MONDAYS = Recurrence(type=WEEKLY, interval=1, day_of_week=2)
UNTIL_9999 = Recurrence(type=WEEKLY, interval=1, day_of_week=2, until="99991231T000000Z")

#: Mondays 26 Oct 2026; 2 Nov (the series' second occurrence) is deleted.
DELETED_SECOND = {"20261102T090000Z": {"Deleted": True}}
DELETED_SECOND_ALL_DAY = {"20261102T000000Z": {"Deleted": True}}

NOVEMBER = ("2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z")

Fixture = tuple[sessionmaker[Session], TestClient, TestClient]


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


@pytest_asyncio.fixture
async def servers(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'edges.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
        create_user(session, BOB, "pw", display_name="Bob Builder")
    ews = TestClient(TestServer(build_ews_app(factory)))
    eas = TestClient(TestServer(build_eas_app(factory)))
    await ews.start_server()
    await eas.start_server()
    try:
        yield factory, ews, eas
    finally:
        await ews.close()
        await eas.close()


def _seed(
    factory: sessionmaker[Session],
    subject: str,
    start: str,
    end: str,
    *,
    owner: str = ALICE,
    recurrence: Recurrence | None = None,
    exceptions: dict[str, object] | None = None,
    all_day: bool = False,
    props: dict[str, str] | None = None,
    message_class: str = "IPM.Appointment",
    role: SpecialFolder = SpecialFolder.CALENDAR,
) -> tuple[int, int]:
    """Create an appointment (compact-UTC ``start``/``end``); returns ``(mailbox_id, mid)``."""
    stored = {"eas:Calendar:StartTime": start, "eas:Calendar:EndTime": end}
    if recurrence is not None:
        stored["eas:Calendar:_recurrence"] = recurrence.to_json()
    if exceptions is not None:
        stored["eas:Calendar:_exceptions"] = json.dumps(exceptions)
    if all_day:
        stored["eas:Calendar:AllDayEvent"] = "1"
    stored.update(props or {})
    with session_scope(factory) as store:
        user = store.scalar(select(User).where(User.primary_address == owner))
        assert user is not None and user.mailbox is not None
        folder = folder_by_role(store, user.mailbox.id, role)
        assert folder is not None
        item = create_item(
            store,
            folder=folder,
            message_class=message_class,
            subject=subject,
            date_received=datetime.now(UTC),
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in stored.items()
            ],
        )
        return item.mailbox_id, item.mid


def _ews(client: TestClient, user: str = ALICE) -> EwsClient:
    return EwsClient(client, username=user, password="pw")


async def _view(client: TestClient, start: str, end: str) -> Element:
    """FindItem CalendarView; the first response message."""
    response = await _ews(client).call(
        '<m:FindItem Traversal="Shallow">'
        "<m:ItemShape><t:BaseShape>Default</t:BaseShape></m:ItemShape>"
        f'<m:CalendarView StartDate="{start}" EndDate="{end}"/>'
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="calendar"/></m:ParentFolderIds>'
        "</m:FindItem>"
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('FindItemResponseMessage')}")
    return message


def _code(message: Element) -> str:
    return message.findtext(_m("ResponseCode")) or ""


def _view_starts(message: Element) -> list[str]:
    assert _code(message) == "NoError", _code(message)
    items = message.find(f"{_m('RootFolder')}/{_t('Items')}")
    assert items is not None
    return [row.findtext(_t("Start")) or "" for row in items]


async def _get(
    client: TestClient, *references: str, base: str = "AllProperties", user: str = ALICE
) -> list[Element]:
    response = await _ews(client, user).call(
        f"<m:GetItem><m:ItemShape><t:BaseShape>{base}</t:BaseShape></m:ItemShape>"
        f"<m:ItemIds>{''.join(references)}</m:ItemIds></m:GetItem>"
    )
    return response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")


def _item_ref(mailbox_id: int, mid: int) -> str:
    return f'<t:ItemId Id="{encode_item_id(mailbox_id, mid)}"/>'


def _occurrence_ref(mailbox_id: int, mid: int, index: int) -> str:
    return (
        f'<t:OccurrenceItemId RecurringMasterId="{encode_item_id(mailbox_id, mid)}" '
        f'InstanceIndex="{index}"/>'
    )


async def _availability(client: TestClient, start: str, end: str) -> list[tuple[str, str, str]]:
    (response,) = await _ews(client).get_user_availability(BOB, start=start, end=end)
    inner = response.find(_m("FreeBusyView"))
    assert inner is not None
    rows = inner.findall(f"{_t('CalendarEventArray')}/{_t('CalendarEvent')}")
    return [
        (
            row.findtext(_t("StartTime")) or "",
            row.findtext(_t("EndTime")) or "",
            row.findtext(_t("BusyType")) or "",
        )
        for row in rows
    ]


def _rr(*tags: tuple[str, str | None]) -> WbxmlElement:
    root = WbxmlElement("ResolveRecipients", "ResolveRecipients")
    root.add(WbxmlElement("ResolveRecipients", "To", text=BOB))
    options = root.add(WbxmlElement("ResolveRecipients", "Options"))
    holder = options.add(WbxmlElement("ResolveRecipients", "Availability"))
    for name, value in tags:
        holder.add(WbxmlElement("ResolveRecipients", name, text=value))
    return root


async def _merged_free_busy(client: TestClient, start: str, end: str) -> str:
    """The MergedFreeBusy digits ResolveRecipients answers for bob over the window."""
    response = await EasClient(client, username=ALICE, password="pw").send(
        "ResolveRecipients", _rr(("StartTime", start), ("EndTime", end))
    )
    assert response is not None
    (answer,) = [c for c in response.children if c.tag == "Response"]
    recipient = next(c for c in answer.children if c.tag == "Recipient")
    availability = recipient.find("Availability")
    assert availability is not None
    status = availability.find("Status")
    assert status is not None and status.text == "1"
    digits = availability.find("MergedFreeBusy")
    assert digits is not None and digits.text is not None
    return digits.text


# --------------------------------------------------------------------------- #
# A series to 31 Dec 9999, and a window that reaches it
# --------------------------------------------------------------------------- #

SHAPES: dict[str, tuple[str, str, bool, dict[str, object]]] = {
    "timed": ("20261026T090000Z", "20261026T100000Z", False, DELETED_SECOND),
    "all-day": ("20261026T000000Z", "20261027T000000Z", True, DELETED_SECOND_ALL_DAY),
}


@pytest.fixture(params=list(SHAPES))
def until_9999(request: pytest.FixtureRequest, servers: Fixture) -> tuple[Fixture, tuple[int, int]]:
    """A weekly series with Until 9999-12-31 and its 2nd occurrence deleted, in both mailboxes;
    returns the servers and alice's ``(mailbox_id, mid)`` of it."""
    factory, _ews_client, _eas_client = servers
    start, end, all_day, exceptions = SHAPES[request.param]
    ids = [
        _seed(
            factory,
            "Forever",
            start,
            end,
            owner=owner,
            recurrence=UNTIL_9999,
            exceptions=exceptions,
            all_day=all_day,
        )
        for owner in (ALICE, BOB)
    ]
    return servers, ids[0]


async def test_a_calendar_view_shows_a_series_that_runs_to_9999(
    until_9999: tuple[Fixture, tuple[int, int]],
) -> None:
    (_factory, ews, _eas), _ids = until_9999
    starts = _view_starts(await _view(ews, *NOVEMBER))
    assert len(starts) == 4  # the 2nd of November is the deleted one
    assert not any(s.startswith("2026-11-02") for s in starts)


async def test_free_busy_sees_a_series_that_runs_to_9999(
    until_9999: tuple[Fixture, tuple[int, int]],
) -> None:
    (_factory, ews, eas), _ids = until_9999
    assert len(await _availability(ews, *NOVEMBER)) == 4
    # ResolveRecipients: 1 Nov .. 8 Nov in half hours; only the 2nd (deleted) falls in it for a
    # timed series, so what is busy is the 2nd Monday's week: 9 Nov is outside; ask 8..11 Nov.
    digits = await _merged_free_busy(eas, "2026-11-08T00:00:00.000Z", "2026-11-11T00:00:00.000Z")
    assert any(d != "0" for d in digits)  # Monday 9 Nov is busy


async def test_the_master_and_its_occurrences_can_be_read(
    until_9999: tuple[Fixture, tuple[int, int]],
) -> None:
    (_factory, ews, _eas), (mailbox_id, mid) = until_9999
    (master,) = await _get(ews, _item_ref(mailbox_id, mid))
    assert _code(master) == "NoError"
    # index 2 is the deleted occurrence (it keeps its index); index 3 is live
    (deleted,) = await _get(ews, _occurrence_ref(mailbox_id, mid, 2))
    assert _code(deleted) == "ErrorCalendarOccurrenceIsDeletedFromRecurrence"
    (live,) = await _get(ews, _occurrence_ref(mailbox_id, mid, 3))
    assert _code(live) == "NoError"


async def test_a_calendar_view_ending_on_the_last_day_of_the_calendar(servers: Fixture) -> None:
    factory, ews, _eas = servers
    _seed(factory, "Weekly", "20261026T090000Z", "20261026T100000Z", recurrence=MONDAYS)
    starts = _view_starts(await _view(ews, "9999-12-01T00:00:00Z", "9999-12-31T12:00:00Z"))
    expected = [
        f"9999-12-{day:02d}T09:00:00Z" for day in range(1, 32) if date(9999, 12, day).weekday() == 0
    ]
    assert expected and starts == expected


async def test_the_web_draws_a_series_that_runs_to_9999() -> None:
    for all_day, start, end, exceptions in (
        (False, "20261026T090000Z", "20261026T100000Z", DELETED_SECOND),
        (True, "20261026T000000Z", "20261027T000000Z", DELETED_SECOND_ALL_DAY),
    ):
        item = Item(id=1, mid=1, subject="Forever")
        pairs = [
            (RECURRENCE_KEY, UNTIL_9999.to_json()),
            (EXCEPTIONS_KEY, json.dumps(exceptions)),
            ("eas:Calendar:StartTime", start),
            ("eas:Calendar:EndTime", end),
        ]
        if all_day:
            pairs.append(("eas:Calendar:AllDayEvent", "1"))
        item.properties = [
            ItemProperty(prop_key=key, prop_type=0x1F, value_text=value) for key, value in pairs
        ]
        window = (datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC))
        result = expand_window(
            [item],
            window,
            (date(2026, 11, 1), date(2026, 12, 1)),
            cache=ExpansionCache(),
        )
        assert result.skipped == []
        assert len(result.placed) == 4


def test_a_window_at_the_first_day_of_the_calendar_expands() -> None:
    """``window_start - duration`` is before the calendar's first instant: no lower bound."""
    from pyexchangeserver.content.recurrence import DAILY, expand

    found = expand(
        datetime(1, 1, 1, 9, tzinfo=UTC),
        datetime(1, 1, 2, 9, tzinfo=UTC),
        Recurrence(type=DAILY, interval=1),
        None,
        datetime(1, 1, 1, tzinfo=UTC),
        datetime(1, 1, 4, tzinfo=UTC),
    )
    assert [o.start.day for o in found] == [1, 2, 3]


def test_a_weekly_series_that_starts_in_the_calendars_first_week_is_walked() -> None:
    """Its first week begins before the calendar does; the series still has its occurrences."""
    from pyexchangeserver.content.recurrence import bounding_occurrences, is_occurrence_start

    first = datetime(1, 1, 1, 9, tzinfo=UTC)  # a Monday
    assert bounding_occurrences(first, MONDAYS, None)[0] == first
    assert is_occurrence_start(first, MONDAYS, None, first)
    assert not is_occurrence_start(first, MONDAYS, None, first + timedelta(days=1))


# --------------------------------------------------------------------------- #
# What still cannot be placed is left out, never an error
# --------------------------------------------------------------------------- #

#: An invitation anyone can send: one yearly series from year 1 to year 9999.
YEAR_1_TO_9999 = [
    "DTSTART:00010101T000000Z",
    "DTEND:99991231T230000Z",
    "RRULE:FREQ=YEARLY",
]
ORDINARY = ["DTSTART:20261110T130000Z", "DTEND:20261110T140000Z"]


def _request_mail(address: str, uid: str, subject: str, lines: list[str]) -> bytes:
    text = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"SUMMARY:{subject}",
            "ORGANIZER;CN=Mallory:mailto:mallory@remote.example",
            f"ATTENDEE;CN=Victim;RSVP=TRUE:mailto:{address}",
            "DTSTAMP:20261001T000000Z",
            *lines,
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )
    return build_meeting_email(
        organizer=Party(email="mallory@remote.example", name="Mallory"),
        attendees=[Party(email=address, name="Victim")],
        subject=subject,
        vcalendar=text,
    )


def _deliver_request(
    factory: sessionmaker[Session], owner: str, subject: str, lines: list[str]
) -> dict[str, tuple[int, int]]:
    """Deliver an iMIP REQUEST to ``owner``; returns ``{"invitation": ids, "copy": ids}`` as
    ``(mailbox_id, mid)`` -- the message in the Inbox and the tentative copy delivery placed."""
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == owner))
        assert user is not None and user.mailbox is not None
        deliver(session, user.mailbox, _request_mail(owner, f"uid-{subject}", subject, lines))
        found: dict[str, tuple[int, int]] = {}
        for item in session.scalars(
            select(Item).where(Item.mailbox_id == user.mailbox.id, Item.subject == subject)
        ):
            kind = "copy" if item.message_class.startswith("IPM.Appointment") else "invitation"
            found[kind] = (item.mailbox_id, item.mid)
    assert set(found) == {"invitation", "copy"}, found
    return found


@pytest.fixture
def hostile(servers: Fixture) -> tuple[Fixture, dict[str, tuple[int, int]]]:
    """The year 1 -> 9999 invitation (and its copy) in alice's and bob's mailboxes, plus one
    ordinary meeting and one ordinary appointment in alice's; returns alice's hostile ids."""
    factory, _ews_client, _eas_client = servers
    ids = _deliver_request(factory, ALICE, "Hostile", YEAR_1_TO_9999)
    _deliver_request(factory, BOB, "Hostile", YEAR_1_TO_9999)
    _seed(factory, "Lunch", "20261110T120000Z", "20261110T130000Z")
    _seed(factory, "Lunch", "20261110T120000Z", "20261110T130000Z", owner=BOB)
    return servers, ids


@pytest.mark.parametrize("base", ["Default", "AllProperties"])
async def test_reading_the_invitation_and_its_calendar_copy_answers(
    hostile: tuple[Fixture, dict[str, tuple[int, int]]], base: str
) -> None:
    (_factory, ews, _eas), ids = hostile
    for kind in ("invitation", "copy"):
        (message,) = await _get(ews, _item_ref(*ids[kind]), base=base)
        assert message.get("ResponseClass") == "Success", (kind, _code(message))


@pytest.mark.parametrize("base", ["Default", "AllProperties"])
async def test_another_meeting_in_the_mailbox_reads_normally(
    servers: Fixture, hostile: tuple[Fixture, dict[str, tuple[int, int]]], base: str
) -> None:
    (factory, ews, _eas), _ids = hostile
    other = _deliver_request(factory, ALICE, "Ordinary", ORDINARY)
    for kind in ("invitation", "copy"):
        (message,) = await _get(ews, _item_ref(*other[kind]), base=base)
        assert message.get("ResponseClass") == "Success", (kind, _code(message))


async def test_the_calendar_view_leaves_the_unplaceable_event_out(
    hostile: tuple[Fixture, dict[str, tuple[int, int]]], caplog: pytest.LogCaptureFixture
) -> None:
    (_factory, ews, _eas), ids = hostile
    with caplog.at_level(logging.WARNING):
        starts = _view_starts(await _view(ews, *NOVEMBER))
    assert starts == ["2026-11-10T12:00:00Z"]  # Lunch; the invitation's copy is left out
    assert any("cannot place" in record.getMessage() for record in caplog.records)


async def test_free_busy_leaves_the_unplaceable_event_out(
    hostile: tuple[Fixture, dict[str, tuple[int, int]]],
) -> None:
    (_factory, ews, eas), _ids = hostile
    assert await _availability(ews, *NOVEMBER) == [
        ("2026-11-10T12:00:00Z", "2026-11-10T13:00:00Z", "Busy")
    ]
    digits = await _merged_free_busy(eas, "2026-11-10T11:00:00.000Z", "2026-11-10T14:00:00.000Z")
    assert [i for i, d in enumerate(digits) if d != "0"] == [2, 3]  # Lunch 12:00-13:00


async def test_the_unplaceable_series_can_be_addressed_without_an_error(
    hostile: tuple[Fixture, dict[str, tuple[int, int]]],
) -> None:
    (_factory, ews, _eas), ids = hostile
    mailbox_id, mid = ids["copy"]
    (by_index,) = await _get(ews, _occurrence_ref(mailbox_id, mid, 2))
    assert _code(by_index) == "ErrorCalendarOccurrenceIndexIsOutOfRecurrenceRange"
    (by_id,) = await _get(ews, _item_ref(mailbox_id, mid))
    assert by_id.get("ResponseClass") == "Success"


def _edge_names() -> list[str]:
    from web.calendar.test_calendar_edges import EDGES

    return list(EDGES)


@pytest.mark.parametrize("name", _edge_names())
async def test_every_web_edge_row_reads_over_ews(servers: Fixture, name: str) -> None:
    from web.calendar.test_calendar_edges import EDGES

    factory, ews, _eas = servers
    ids = _deliver_request(factory, ALICE, "Edge", EDGES[name])
    _seed(factory, "Lunch", "20261110T120000Z", "20261110T130000Z")
    assert "2026-11-10T12:00:00Z" in _view_starts(await _view(ews, *NOVEMBER))
    for kind in ("invitation", "copy"):
        for base in ("Default", "AllProperties"):
            (message,) = await _get(ews, _item_ref(*ids[kind]), base=base)
            assert message.get("ResponseClass") == "Success", (name, kind, base, _code(message))
