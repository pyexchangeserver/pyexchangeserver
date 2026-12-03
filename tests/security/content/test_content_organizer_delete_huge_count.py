"""An organizer cannot delete their own repeating meeting when its pattern runs
past the end of the calendar (HTTP 500).

Attacker / precondition (as verified): NOT reachable by mail. A delivered invitation is stored as
the recipient's RECEIVED copy (MeetingStatus 3), never as a meeting they organize, even when its
ORGANIZER names the recipient, so ``would_cancel`` answers before it reads the pattern. The series
has to be the account owner's own: an EAS client can store ``Occurrences`` as large as it likes
(``eas/dataclasses/calendar.py`` ``_store_recurrence`` keeps it as sent), and the web editor and
EWS accept patterns INSIDE their limits that overflow just the same (every 99 months, 999 times;
every 10 years, 800 times), so capping the count at write time would not be the fix.

Bug: deleting the organizer's meeting asks ``appointments.would_cancel`` -> ``meetings.
meeting_has_ended`` -> ``content.recurrence.last_start_bound``, which builds ``start +
timedelta(days=...)`` from count x interval. A pattern whose bound is past year 9999 (about 2.9
million daily or 416 000 weekly occurrences; a billion for any pattern) raises ``OverflowError``,
which ``meeting_has_ended`` does not catch (it catches ``ValueError``/``TypeError``). The iPhone's
Sync Delete (protocol 16.x) and the web's delete both end in an HTTP 500, and the 500 repeats on
every retry: the delete is never applied (the Mac's EWS DeleteItem does not ask, and works).

Secure behaviour asserted: a series nobody can show to be over is simply "not over" (the documented
answer for a pattern it cannot place: "when in doubt, the attendees are told"), and deleting it
works from the iPhone and from the web. The stored state of the EAS and web tests is written
directly after a normal Add, so they also hold if a later fix refuses such a count at Add; the
chain test goes through the wire and accepts either answer to the Add; the last test makes the
meeting through the web editor's own write layer, with values it validates as fine.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, time
from email import message_from_bytes
from email.policy import default as default_policy
from pathlib import Path
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.appointments import would_cancel
from pyexchangeserver.config import Config
from pyexchangeserver.content.recurrence import (
    DAILY,
    MONTHLY,
    MONTHLY_NTH,
    WEEKLY,
    YEARLY,
    YEARLY_NTH,
    Recurrence,
)
from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.httpguard import HttpAuthGuard
from pyexchangeserver.meetings import (
    RECURRENCE_KEY,
    make_meeting,
    meeting_has_ended,
    occurrence_has_ended,
)
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    Recipient,
    RecipientType,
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
from pyexchangeserver.web.apps.calendar.model import EventInput, calendars_of, event_item
from pyexchangeserver.web.apps.calendar.repeat import RepeatInput
from pyexchangeserver.web.apps.calendar.writes import create_event
from pyexchangeserver.web.core.app import create_web_app
from pyexchangeserver.web.core.sessions import CookieNames, create_session

ALICE = "alice@example.invalid"
PASSWORD = "correct horse battery staple"
CAROL = "carol@remote.example"
ORIGIN = "http://127.0.0.1:18444"

#: A billion occurrences: past the end of the calendar for every pattern type.
HUGE = 1_000_000_000

_PT = 0x1F  # the property type of a text value
_NOW = datetime(2026, 7, 1, tzinfo=UTC)


# --------------------------------------------------------------------------------------------
# The contract of the two predicates, on a stored organizer meeting
# --------------------------------------------------------------------------------------------


def _organizer_meeting(recurrence: Recurrence) -> Item:
    """What the store holds for a meeting this mailbox organizes (MeetingStatus 1)."""
    props = {
        "eas:Calendar:StartTime": "20260715T140000Z",
        "eas:Calendar:EndTime": "20260715T150000Z",
        "eas:Calendar:MeetingStatus": "1",
        RECURRENCE_KEY: recurrence.to_json(),
    }
    return Item(
        message_class="IPM.Appointment",
        properties=[
            ItemProperty(prop_key=k, prop_type=_PT, value_text=v) for k, v in props.items()
        ],
    )


@pytest.mark.parametrize(
    ("name", "kind", "every", "count", "extra"),
    [
        ("daily x 10^9", DAILY, 1, HUGE, {}),
        ("weekly x 10^9", WEEKLY, 1, HUGE, {"day_of_week": 2}),
        ("monthly x 10^9", MONTHLY, 1, HUGE, {"day_of_month": 15}),
        ("monthly-nth x 10^9", MONTHLY_NTH, 1, HUGE, {"day_of_week": 2, "week_of_month": 2}),
        ("yearly x 10^9", YEARLY, 1, HUGE, {"day_of_month": 15, "month_of_year": 7}),
        (
            "yearly-nth x 10^9",
            YEARLY_NTH,
            1,
            HUGE,
            {"day_of_week": 2, "week_of_month": 2, "month_of_year": 7},
        ),
        # inside what the web editor and EWS accept (interval <= 99 for months and years, <= 999
        # occurrences)
        ("every 99 months x 999", MONTHLY, 99, 999, {"day_of_month": 15}),
        ("every 99 years x 999", YEARLY, 99, 999, {"day_of_month": 15, "month_of_year": 7}),
        ("every 10 years x 800", YEARLY, 10, 800, {"day_of_month": 15, "month_of_year": 7}),
    ],
    ids=[
        "daily-10e9",
        "weekly-10e9",
        "monthly-10e9",
        "monthly-nth-10e9",
        "yearly-10e9",
        "yearly-nth-10e9",
        "every-99-months-x-999",
        "every-99-years-x-999",
        "every-10-years-x-800",
    ],
)
def test_content2_a_pattern_past_the_calendar_is_a_series_that_is_not_over(
    name: str, kind: int, every: int, count: int, extra: dict[str, Any]
) -> None:
    """Whatever the pattern, a series that runs past year 9999 is not over -- and asking must not
    raise."""
    item = _organizer_meeting(Recurrence(type=kind, interval=every, occurrences=count, **extra))
    try:
        ended = meeting_has_ended(item, _NOW)
        cancels = would_cancel(Mailbox(), item, unless_ended=True)
    except OverflowError as exc:
        pytest.fail(
            f"an organizer series '{name}' made the delete check raise OverflowError({exc}): "
            "meeting_has_ended is not guarded against it"
        )
    assert ended is False
    assert cancels is True  # the attendees are told when in doubt


def test_content2_a_series_ending_on_the_last_day_of_the_calendar_is_not_over() -> None:
    """The meeting's length is added to the bound as well: an ``Until`` on the calendar's last day
    plus the hour the meeting lasts lies past it, so a fix that only kept the bound in range (the
    count's ``timedelta``) would still raise here."""
    item = _organizer_meeting(Recurrence(type=WEEKLY, day_of_week=8, until="99991231T235959Z"))
    try:
        ended = meeting_has_ended(item, _NOW)
        cancels = would_cancel(Mailbox(), item, unless_ended=True)
    except OverflowError as exc:
        pytest.fail(
            "a series with an Until on 9999-12-31 made the delete check raise "
            f"OverflowError({exc}): the meeting's length is added to the bound without a guard"
        )
    assert ended is False
    assert cancels is True


# --------------------------------------------------------------------------------------------
# Controls: a series the calendar can hold is over, or running, exactly as before (these pass
# without the guard too)
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "extra"),
    [
        (DAILY, {}),
        (WEEKLY, {"day_of_week": 8}),
        (MONTHLY, {"day_of_month": 15}),
        (MONTHLY_NTH, {"day_of_week": 8, "week_of_month": 3}),
        (YEARLY, {"day_of_month": 15, "month_of_year": 7}),
        (YEARLY_NTH, {"day_of_week": 8, "week_of_month": 3, "month_of_year": 7}),
    ],
    ids=["daily", "weekly", "monthly", "monthly-nth", "yearly", "yearly-nth"],
)
@pytest.mark.parametrize("ends", ["count", "until", "never"])
def test_content2_control_an_ordinary_series_is_running_or_over_as_before(
    kind: int, extra: dict[str, Any], ends: str
) -> None:
    """Running the day after it starts; over long after its last occurrence (three occurrences,
    or an ``Until`` a week on); never over when nothing ends it."""
    end: dict[str, Any] = {
        "count": {"occurrences": 3},
        "until": {"until": "20260722T140000Z"},
        "never": {},
    }[ends]
    item = _organizer_meeting(Recurrence(type=kind, **extra, **end))
    assert meeting_has_ended(item, datetime(2026, 7, 16, 12, tzinfo=UTC)) is False
    assert meeting_has_ended(item, datetime(2031, 1, 1, tzinfo=UTC)) is (ends != "never")
    if ends == "never":
        assert would_cancel(Mailbox(), item, unless_ended=True) is True


def test_content2_control_a_counted_series_is_over_a_meeting_after_its_bound() -> None:
    """Three Wednesdays from 15 July: the bound on the last start is four weeks on (12 August
    14:00Z) and the meeting lasts an hour, so it is over after 15:00:00 and not before."""
    item = _organizer_meeting(Recurrence(type=WEEKLY, day_of_week=8, occurrences=3))
    assert meeting_has_ended(item, datetime(2026, 8, 12, 15, 0, 0, tzinfo=UTC)) is False
    assert meeting_has_ended(item, datetime(2026, 8, 12, 15, 0, 1, tzinfo=UTC)) is True


@pytest.mark.parametrize(
    "stored",
    ['{"type":', "[1, 2]", '{"type": 1, "bogus": 2}', '{"type": 1, "occurrences": "many"}'],
    ids=["not-json", "not-an-object", "unknown-field", "count-not-a-number"],
)
def test_content2_control_a_pattern_that_does_not_read_is_not_over(stored: str) -> None:
    """Still the documented answer for a stored pattern nobody can read: the attendees are told."""
    item = _organizer_meeting(Recurrence(type=WEEKLY, day_of_week=8, occurrences=3))
    pattern = next(p for p in item.properties if p.prop_key == RECURRENCE_KEY)
    pattern.value_text = stored
    assert meeting_has_ended(item, datetime(2031, 1, 1, tzinfo=UTC)) is False


# --------------------------------------------------------------------------------------------
# The same series deleted from the iPhone and from the web
# --------------------------------------------------------------------------------------------


class World(NamedTuple):
    factory: sessionmaker[Session]
    eas: TestClient
    web: TestClient
    user_id: int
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
        user_id, mailbox_id = user.id, user.mailbox.id
        calendar = folder_by_role(session, mailbox_id, SpecialFolder.CALENDAR)
        assert calendar is not None
        calendar_fid = str(calendar.fid)
        signed_in = create_session(
            session,
            user_id=user_id,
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
        yield World(factory, eas, web, user_id, mailbox_id, calendar_fid, csrf)
    finally:
        await web.close()
        await eas.close()
        read_engine.dispose()
        engine.dispose()


def _text(element: Element, tag: str) -> str:
    child = element.find(tag)
    assert child is not None and child.text is not None, f"missing <{tag}>"
    return child.text


def _meeting(occurrences: int) -> Element:
    """What an iPhone sends for a weekly meeting with a guest."""
    app = Element("AirSync", "ApplicationData")
    for tag, value in (
        ("Subject", "Weekly sync"),
        ("StartTime", "20260715T140000Z"),
        ("EndTime", "20260715T150000Z"),
        ("AllDayEvent", "0"),
        ("BusyStatus", "2"),
        ("Sensitivity", "0"),
        ("Reminder", "15"),
    ):
        app.add(Element("Calendar", tag, text=value))
    recurrence = app.add(Element("Calendar", "Recurrence"))
    for tag, value in (
        ("Type", "1"),
        ("Interval", "1"),
        ("DayOfWeek", "8"),
        ("Occurrences", str(occurrences)),
    ):
        recurrence.add(Element("Calendar", tag, text=value))
    guest = app.add(Element("Calendar", "Attendees")).add(Element("Calendar", "Attendee"))
    guest.add(Element("Calendar", "Email", text=CAROL))
    guest.add(Element("Calendar", "Name", text="Carol"))
    guest.add(Element("Calendar", "AttendeeType", text="1"))
    return app


async def _add_meeting(world: World, phone: EasClient, occurrences: int) -> tuple[str, str]:
    """The phone adds the meeting; returns the new SyncKey and the item's ServerId, or an empty
    ServerId when the server refused the Add."""
    key = _text(await phone.sync(world.calendar_fid, "0"), "SyncKey")
    result = await phone.sync_add(world.calendar_fid, key, "client-1", _meeting(occurrences))
    answer = result.find("Responses")
    assert answer is not None
    added = answer.find("Add")
    assert added is not None
    new_key = _text(result, "SyncKey")
    return new_key, _text(added, "ServerId") if _text(added, "Status") == "1" else ""


def _store_huge_count(world: World) -> int:
    """Rewrite the stored pattern to ``HUGE`` occurrences, as an Add that kept the count would
    have stored it. Returns the item's change number."""
    with session_scope(world.factory) as session:
        item = session.scalar(
            select(Item).where(
                Item.mailbox_id == world.mailbox_id, Item.message_class == "IPM.Appointment"
            )
        )
        assert item is not None
        stored = next(p for p in item.properties if p.prop_key == RECURRENCE_KEY)
        assert stored.value_text is not None
        pattern = Recurrence.from_json(stored.value_text)
        pattern.occurrences = HUGE
        stored.value_text = pattern.to_json()
        return item.change_number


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


def _delete_command(server_id: str) -> Element:
    commands = Element("AirSync", "Commands")
    commands.add(Element("AirSync", "Delete")).add(Element("AirSync", "ServerId", text=server_id))
    return commands


@pytest.mark.no_schema_validation  # the stored count is far outside the schema's range
async def test_content2_iphone_sync_delete_of_a_series_with_a_huge_count_succeeds(
    world: World,
) -> None:
    """Alice's iPhone (EAS 16.1) deletes her own weekly meeting whose COUNT is 10^9."""
    phone = EasClient(world.eas, username=ALICE, password=PASSWORD, device_id="Phone")
    key, server_id = await _add_meeting(world, phone, occurrences=10)
    assert server_id, "the Add of an ordinary meeting was refused"
    _store_huge_count(world)
    try:
        await phone.sync(world.calendar_fid, key, commands=_delete_command(server_id), body_type=1)
    except EasClientError as exc:
        pytest.fail(
            f"Sync Delete of Alice's own meeting (COUNT {HUGE}) answered HTTP {exc.status}: "
            "the delete is not applied and every retry fails the same way"
        )
    assert _left_in_calendar(world) == [], "the series is still in the Calendar folder"


@pytest.mark.no_schema_validation
async def test_content2_web_delete_of_a_series_with_a_huge_count_succeeds(world: World) -> None:
    """Alice deletes the same meeting from the web (and tells her guest, as asked)."""
    phone = EasClient(world.eas, username=ALICE, password=PASSWORD, device_id="Phone")
    _key, server_id = await _add_meeting(world, phone, occurrences=10)
    assert server_id, "the Add of an ordinary meeting was refused"
    change_number = _store_huge_count(world)
    with session_scope(world.factory) as session:
        mid = session.scalar(select(Item.mid).where(Item.mailbox_id == world.mailbox_id))
    headers = {"Origin": ORIGIN, "X-CSRF-Token": world.csrf, "HX-Request": "true"}
    response = await world.web.post(
        f"/calendar/event/{mid}/delete",
        data={"change_number": str(change_number), "scope": "all", "send_update": "1"},
        headers=headers,
        allow_redirects=False,
    )
    assert response.status == 200, (
        f"deleting Alice's own meeting (COUNT {HUGE}) from the web answered HTTP {response.status}"
    )
    assert _left_in_calendar(world) == [], "the series is still in the Calendar folder"


@pytest.mark.no_schema_validation
async def test_content2_a_huge_count_sent_by_the_phone_cannot_make_a_meeting_nobody_can_delete(
    world: World,
) -> None:
    """The chain as it runs today: the phone ADDS the meeting with Occurrences=10^9, then deletes
    it. Either the Add is refused (nothing is stored) or the delete works."""
    phone = EasClient(world.eas, username=ALICE, password=PASSWORD, device_id="Phone")
    try:
        key, server_id = await _add_meeting(world, phone, occurrences=HUGE)
    except EasClientError as exc:
        pytest.fail(f"the Add with Occurrences={HUGE} answered HTTP {exc.status}")
    if not server_id:
        return  # refused at the door: there is no series to be stuck with
    try:
        await phone.sync(world.calendar_fid, key, commands=_delete_command(server_id), body_type=1)
    except EasClientError as exc:
        pytest.fail(
            f"the server stored a meeting with Occurrences={HUGE} and then answered HTTP "
            f"{exc.status} to the Sync Delete of it: the owner can never delete it from the phone"
        )
    assert _left_in_calendar(world) == []


@pytest.mark.no_schema_validation
async def test_content2_web_delete_of_a_meeting_made_inside_the_editors_limits_succeeds(
    world: World,
) -> None:
    """No stored-state trick and nothing hostile: Alice makes "every 99 months, 999 times" with
    the web editor's own write layer (both numbers are inside the limits it validates) and asks
    a guest along; deleting it from the web must not be a 500."""
    with session_scope(world.factory) as session:
        mailbox = session.get(Mailbox, world.mailbox_id)
        assert mailbox is not None
        default = next(
            c for c in calendars_of(session, world.mailbox_id, world.user_id) if c.is_default
        )
        form = EventInput(
            title="Very long series",
            calendar_fid=default.fid,
            start_date=date(2026, 10, 26),
            start_time=time(9),
            end_date=date(2026, 10, 26),
            end_time=time(10),
            zone="Europe/London",
            repeat=RepeatInput(kind="custom", every=99, unit="month", ends="count", count=999),
            busy=2,
        )
        made = create_event(session, mailbox, form, viewer=ZoneInfo("Europe/London"), week_start=0)
        assert made.ok and made.mid is not None, made
        item = event_item(session, world.mailbox_id, made.mid)
        assert item is not None
        item.recipients.append(
            Recipient(
                recipient_type=RecipientType.TO,
                email_address=CAROL,
                display_name="Carol",
                attendee_type=1,
            )
        )
        session.flush()
        make_meeting(session, mailbox, item)
        session.flush()
        mid, change_number = made.mid, item.change_number
    response = await world.web.post(
        f"/calendar/event/{mid}/delete",
        data={"change_number": str(change_number), "scope": "all", "send_update": "1"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": world.csrf, "HX-Request": "true"},
        allow_redirects=False,
    )
    assert response.status == 200, (
        "deleting Alice's own meeting (every 99 months, 999 times: inside the editor's limits) "
        f"from the web answered HTTP {response.status}"
    )
    assert _left_in_calendar(world) == [], "the series is still in the Calendar folder"


# --------------------------------------------------------------------------------------------
# One occurrence at the calendar's edge (found beside the huge count: the same HTTP 500, another
# sum) --------------------------------------------------------------------------------------------
#
# Deleting ONE occurrence (EAS 16.x Sync Delete with an InstanceId) asks
# ``meetings.occurrence_has_ended``, which moves the occurrence's start on by the series' length
# (``meetings._shift``). The InstanceId is the phone's text and the server does not check it
# against the pattern, so one on the last day of the calendar sends that sum past year 9999:
# ``OverflowError``, HTTP 500, for the account owner's own request.


@pytest.mark.parametrize(
    ("instance_id", "entry"),
    [
        ("99991231T235959Z", None),
        ("99991231T233000Z", None),
        ("20260722T140000Z", {"StartTime": "99991231T235959Z"}),
    ],
    ids=["last-second", "half-an-hour-before-it", "moved-there-by-an-edit"],
)
def test_content2_an_occurrence_at_the_calendars_edge_is_not_over(
    instance_id: str, entry: dict[str, object] | None
) -> None:
    """Its end (the start plus the series' hour) lies past year 9999: the occurrence is not over,
    and asking must not raise."""
    item = _organizer_meeting(Recurrence(type=WEEKLY, day_of_week=8))
    try:
        ended = occurrence_has_ended(item, instance_id, entry, _NOW)
    except OverflowError as exc:
        pytest.fail(
            f"asking whether the occurrence {instance_id} is over raised OverflowError({exc}): "
            "meetings._shift adds the series' length to a start on the calendar's last day"
        )
    assert ended is False


def test_content2_control_an_ordinary_occurrence_is_over_or_not_as_before() -> None:
    """Every occurrence runs 14:00-15:00Z. At 14:30Z on 22 July last week's is over; the running
    one and next week's are not; the end is the start plus the series' hour, to the second; one an
    edit moved is judged where it now is. The neighbours of the calendar's edge keep their
    answers too: year 1 is long over, and an hour that still fits is simply not over."""
    item = _organizer_meeting(Recurrence(type=WEEKLY, day_of_week=8))
    now = datetime(2026, 7, 22, 14, 30, tzinfo=UTC)
    assert occurrence_has_ended(item, "20260715T140000Z", None, now) is True
    assert occurrence_has_ended(item, "20260722T140000Z", None, now) is False
    assert occurrence_has_ended(item, "20260729T140000Z", None, now) is False
    at_the_end = datetime(2026, 7, 22, 15, 0, 0, tzinfo=UTC)
    assert occurrence_has_ended(item, "20260722T140000Z", None, at_the_end) is False
    assert (
        occurrence_has_ended(item, "20260722T140000Z", None, at_the_end.replace(second=1)) is True
    )
    moved = {"StartTime": "20260729T150000Z", "EndTime": "20260729T160000Z"}
    assert occurrence_has_ended(item, "20260722T140000Z", moved, now) is False
    assert occurrence_has_ended(item, "00010101T000000Z", None, now) is True
    assert occurrence_has_ended(item, "99991231T225959Z", None, now) is False


def _queued(world: World) -> list[tuple[str, str]]:
    """``(METHOD, VCALENDAR)`` of every message queued for the relay (the guest is remote),
    oldest first, with the VCALENDAR's folded lines joined."""
    with session_scope(world.factory) as session:
        queued = []
        for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)):
            message = message_from_bytes(bytes(row.mime_blob), policy=default_policy)
            part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
            queued.append(
                (str(part.get_param("method")), re.sub(r"\r?\n[ \t]", "", part.get_content()))
            )
        return queued


def _delete_occurrence_command(server_id: str, instance_id: str) -> Element:
    commands = Element("AirSync", "Commands")
    delete = commands.add(Element("AirSync", "Delete"))
    delete.add(Element("AirSync", "ServerId", text=server_id))
    delete.add(Element("AirSyncBase", "InstanceId", text=instance_id))
    return commands


@pytest.mark.parametrize(
    ("instance_id", "methods"),
    [
        ("99991231T235959Z", ["REQUEST", "CANCEL"]),
        ("20990107T140000Z", ["REQUEST", "CANCEL"]),
        ("20260722T140000Z", ["REQUEST"]),
    ],
    ids=["calendar-edge", "future-control", "past-control"],
)
async def test_content2_iphone_sync_delete_of_one_occurrence_tells_the_guest_unless_it_is_over(
    world: World, instance_id: str, methods: list[str]
) -> None:
    """Alice's iPhone (EAS 16.1) deletes ONE occurrence of her weekly meeting with a guest. An
    occurrence that is not over costs the guest a CANCEL for it (a RECURRENCE-ID message); one
    that is over is deleted quietly; the series stays either way. The ids are the phone's text,
    unchecked against the pattern: the last second of the calendar is as good as any."""
    phone = EasClient(world.eas, username=ALICE, password=PASSWORD, device_id="Phone")
    key, server_id = await _add_meeting(world, phone, occurrences=10)
    assert server_id, "the Add of an ordinary meeting was refused"
    try:
        await phone.sync(
            world.calendar_fid,
            key,
            commands=_delete_occurrence_command(server_id, instance_id),
            body_type=1,
        )
    except EasClientError as exc:
        pytest.fail(
            f"Sync Delete of the occurrence {instance_id} of Alice's own meeting answered HTTP "
            f"{exc.status}: the occurrence is not deleted and every retry fails the same way"
        )
    assert _left_in_calendar(world) == ["Weekly sync"], "the series itself must stay"
    queued = _queued(world)
    assert [method for method, _ical in queued] == methods
    if methods[-1] == "CANCEL":
        assert f"RECURRENCE-ID:{instance_id}" in queued[-1][1], queued[-1][1]
