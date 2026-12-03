"""A repeating event with a huge Interval and a small count is a meeting its owner cannot delete
(HTTP 500).

Attacker / precondition (as verified): NOT reachable by mail; the series has to be the account
owner's own. EAS Add and Change keep ``Interval`` and ``Occurrences`` as the device sent them
(``eas/dataclasses/calendar.py`` ``parse_recurrence`` / ``_store_recurrence``: no range check) and
serve them back outside the schema's range. The same overflow is reached by a huge COUNT
(``test_content_organizer_delete_huge_count.py``); here the count is 5 and the INTERVAL is
99,999,999, which is enough: a daily series' last start is then 400 million days away, a weekly
one's 2.8 billion (a span ``timedelta`` will not even build).

Bug: deleting the organizer's meeting asks ``appointments.would_cancel`` -> ``meetings.
meeting_has_ended`` -> ``content.recurrence.last_start_bound``, which raises ``OverflowError``;
``meeting_has_ended`` catches only ``ValueError``/``TypeError``. The iPhone's Sync Delete (protocol
16.x) and the web's delete both end in an HTTP 500, on every retry.

Secure behaviour asserted: a series whose end cannot be placed in the calendar is simply "not
over", and deleting it works from the iPhone and from the web. Every case sends the pattern through
EAS (the parser at function level, then an Add on the wire) and accepts either answer to the Add,
so the file also holds if a later change refuses or clamps such a number at write time; refusing it
there is not the fix for the huge COUNT, whose patterns sit inside the web editor's own limits.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from email import message_from_bytes
from email.policy import default as default_policy
from pathlib import Path
from typing import NamedTuple

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.appointments import would_cancel
from pyexchangeserver.config import Config
from pyexchangeserver.content.recurrence import DAILY, WEEKLY
from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.dataclasses.calendar import parse_recurrence
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.httpguard import HttpAuthGuard
from pyexchangeserver.meetings import RECURRENCE_KEY, meeting_has_ended
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.core.app import create_web_app
from pyexchangeserver.web.core.sessions import CookieNames, create_session

ALICE = "alice@example.invalid"
PASSWORD = "correct horse battery staple"
CAROL = "carol@remote.example"
ORIGIN = "http://127.0.0.1:18444"

#: The interval of this finding, and a count that on its own is nothing.
HUGE_INTERVAL = 99_999_999
SMALL_COUNT = 5

_PT = 0x1F  # the property type of a text value
_NOW = datetime(2026, 7, 1, tzinfo=UTC)

#: Both shapes of the finding: (EAS Type, DayOfWeek or None, id). 8 is Wednesday, the day of the
#: meeting's StartTime; a daily pattern has no day mask.
SERIES = [
    pytest.param(DAILY, None, id="daily"),
    pytest.param(WEEKLY, 8, id="weekly"),
]


def _recurrence_element(kind: int, day_of_week: int | None) -> Element:
    """The ``Recurrence`` element a phone sends: ``HUGE_INTERVAL`` and ``SMALL_COUNT``."""
    recurrence = Element("Calendar", "Recurrence")
    fields = [("Type", str(kind)), ("Interval", str(HUGE_INTERVAL))]
    if day_of_week is not None:
        fields.append(("DayOfWeek", str(day_of_week)))
    fields.append(("Occurrences", str(SMALL_COUNT)))
    for tag, value in fields:
        recurrence.add(Element("Calendar", tag, text=value))
    return recurrence


# --------------------------------------------------------------------------------------------
# The parser's output, on a stored organizer meeting
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "day_of_week"), SERIES)
def test_content4_the_pattern_a_phone_sends_is_a_series_that_is_not_over(
    kind: int, day_of_week: int | None
) -> None:
    """What ``parse_recurrence`` makes of the phone's element is a series the delete check can
    ask about: not over, so the attendees are told -- and asking must not raise."""
    pattern = parse_recurrence(_recurrence_element(kind, day_of_week))
    props = {
        "eas:Calendar:StartTime": "20260715T140000Z",
        "eas:Calendar:EndTime": "20260715T150000Z",
        "eas:Calendar:MeetingStatus": "1",
        RECURRENCE_KEY: pattern.to_json(),
    }
    item = Item(
        message_class="IPM.Appointment",
        properties=[
            ItemProperty(prop_key=k, prop_type=_PT, value_text=v) for k, v in props.items()
        ],
    )
    try:
        ended = meeting_has_ended(item, _NOW)
        cancels = would_cancel(Mailbox(), item, unless_ended=True)
    except OverflowError as exc:
        pytest.fail(
            f"an organizer series (every {pattern.interval}, {pattern.occurrences} times) made the "
            f"delete check raise OverflowError({exc}): meeting_has_ended is not guarded against it"
        )
    assert ended is False
    assert cancels is True  # the attendees are told when in doubt


# --------------------------------------------------------------------------------------------
# The same series, added and then deleted from the iPhone and from the web
# --------------------------------------------------------------------------------------------


class World(NamedTuple):
    factory: sessionmaker[Session]
    eas: TestClient
    web: TestClient
    mailbox_id: int
    calendar_fid: str
    csrf: str


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    """One account served over EAS and over the web (dev config: plain http, session cookie)."""
    url = f"sqlite+pysqlite:///{tmp_path / 'world.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    read_engine = create_read_only_engine(url)
    config = Config(web_port=18444, web_host=("127.0.0.1",), web_origin=ORIGIN, web_dev=True)
    with session_scope(factory) as session:
        user = create_user(session, ALICE, PASSWORD, display_name="Alice Example")
        session.flush()
        assert user.mailbox is not None
        mailbox_id = user.mailbox.id
        calendar = folder_by_role(session, mailbox_id, SpecialFolder.CALENDAR)
        assert calendar is not None
        calendar_fid = str(calendar.fid)
        signed_in = create_session(
            session,
            user_id=user.id,
            password_hash=user.password_hash,
            keep=False,
            user_agent="",
            ip="127.0.0.1",
        )
        assert signed_in is not None
    bus = NotificationBus()
    eas = TestClient(TestServer(build_eas_app(factory, bus=bus)))
    await eas.start_server()
    app = create_web_app(
        factory,
        create_read_session_factory(read_engine),
        bus=bus,
        guard=HttpAuthGuard(),
        rspamd=None,
        config=config,
    )
    names = CookieNames.for_config(config)
    web = TestClient(TestServer(app), cookies={names.session: signed_in.cookie_value})
    await web.start_server()
    try:
        page = await (await web.get("/")).text()
        marker = '<meta name="csrf-token" content="'
        csrf = page.split(marker, 1)[1].split('"', 1)[0]
        yield World(factory, eas, web, mailbox_id, calendar_fid, csrf)
    finally:
        await web.close()
        await eas.close()
        read_engine.dispose()
        engine.dispose()


def _text(element: Element, tag: str) -> str:
    child = element.find(tag)
    assert child is not None and child.text is not None, f"missing <{tag}>"
    return child.text


def _meeting(kind: int, day_of_week: int | None) -> Element:
    """What an iPhone sends for a repeating meeting with a guest."""
    app = Element("AirSync", "ApplicationData")
    for tag, value in (
        ("Subject", "Odd series"),
        ("StartTime", "20260715T140000Z"),
        ("EndTime", "20260715T150000Z"),
        ("AllDayEvent", "0"),
        ("BusyStatus", "2"),
        ("Sensitivity", "0"),
        ("Reminder", "15"),
    ):
        app.add(Element("Calendar", tag, text=value))
    app.add(_recurrence_element(kind, day_of_week))
    guest = app.add(Element("Calendar", "Attendees")).add(Element("Calendar", "Attendee"))
    guest.add(Element("Calendar", "Email", text=CAROL))
    guest.add(Element("Calendar", "Name", text="Carol"))
    guest.add(Element("Calendar", "AttendeeType", text="1"))
    return app


async def _add_meeting(
    world: World, phone: EasClient, kind: int, day_of_week: int | None
) -> tuple[str, str]:
    """The phone adds the meeting; returns the new SyncKey and the item's ServerId, or an empty
    ServerId when the server refused the Add."""
    key = _text(await phone.sync(world.calendar_fid, "0"), "SyncKey")
    try:
        result = await phone.sync_add(
            world.calendar_fid, key, "client-1", _meeting(kind, day_of_week)
        )
    except EasClientError as exc:
        pytest.fail(f"the Add of every {HUGE_INTERVAL} answered HTTP {exc.status}")
    answer = result.find("Responses")
    assert answer is not None
    added = answer.find("Add")
    assert added is not None
    new_key = _text(result, "SyncKey")
    return new_key, _text(added, "ServerId") if _text(added, "Status") == "1" else ""


def _left_in_calendar(world: World) -> list[str]:
    """The subjects of the appointments still in Alice's Calendar folder."""
    with session_scope(world.factory) as session:
        calendar = folder_by_role(session, world.mailbox_id, SpecialFolder.CALENDAR)
        assert calendar is not None
        folder = session.get(Folder, calendar.id)
        assert folder is not None
        return [
            str(item.subject)
            for item in session.scalars(select(Item).where(Item.folder_id == folder.id))
        ]


def _queued_methods(world: World) -> list[str]:
    """The iMIP METHOD of every message queued for the relay (the guest is remote), oldest first."""
    with session_scope(world.factory) as session:
        methods = []
        for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)):
            message = message_from_bytes(bytes(row.mime_blob), policy=default_policy)
            part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
            methods.append(str(part.get_param("method")))
        return methods


def _delete_command(server_id: str) -> Element:
    commands = Element("AirSync", "Commands")
    commands.add(Element("AirSync", "Delete")).add(Element("AirSync", "ServerId", text=server_id))
    return commands


@pytest.mark.no_schema_validation  # the interval is far outside the schema's range
@pytest.mark.parametrize(("kind", "day_of_week"), SERIES)
async def test_content4_iphone_sync_delete_of_a_series_with_a_huge_interval_succeeds(
    world: World, kind: int, day_of_week: int | None
) -> None:
    """Alice's iPhone (EAS 16.1) adds the meeting and then deletes it again."""
    phone = EasClient(world.eas, username=ALICE, password=PASSWORD, device_id="Phone")
    key, server_id = await _add_meeting(world, phone, kind, day_of_week)
    if not server_id:
        return  # refused at the door: there is no series to be stuck with
    try:
        await phone.sync(world.calendar_fid, key, commands=_delete_command(server_id), body_type=1)
    except EasClientError as exc:
        pytest.fail(
            f"the server stored a meeting repeating every {HUGE_INTERVAL} and then answered HTTP "
            f"{exc.status} to the Sync Delete of it: the owner can never delete it from the phone"
        )
    assert _left_in_calendar(world) == [], "the series is still in the Calendar folder"
    assert _queued_methods(world) == ["REQUEST", "CANCEL"], "the guest was not told"


@pytest.mark.no_schema_validation
@pytest.mark.parametrize(("kind", "day_of_week"), SERIES)
async def test_content4_web_delete_of_a_series_with_a_huge_interval_succeeds(
    world: World, kind: int, day_of_week: int | None
) -> None:
    """The phone adds the meeting; Alice deletes it from the web (and tells her guest, as asked)."""
    phone = EasClient(world.eas, username=ALICE, password=PASSWORD, device_id="Phone")
    _key, server_id = await _add_meeting(world, phone, kind, day_of_week)
    if not server_id:
        return
    with session_scope(world.factory) as session:
        item = session.scalar(select(Item).where(Item.mailbox_id == world.mailbox_id))
        assert item is not None
        mid, change_number = item.mid, item.change_number
    response = await world.web.post(
        f"/calendar/event/{mid}/delete",
        data={"change_number": str(change_number), "scope": "all", "send_update": "1"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": world.csrf, "HX-Request": "true"},
        allow_redirects=False,
    )
    assert response.status == 200, (
        f"deleting Alice's own meeting (every {HUGE_INTERVAL}, {SMALL_COUNT} times) from the web "
        f"answered HTTP {response.status}"
    )
    assert _left_in_calendar(world) == [], "the series is still in the Calendar folder"
    assert _queued_methods(world) == ["REQUEST", "CANCEL"], "the guest was not told"
