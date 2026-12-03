"""Parity: what the web's write layer stores is what the other front ends store.

For each write the web offers, the same change is made through the REFERENCE client from the same
start -- the Mac's macOS Calendar over EWS (the CreateItem and UpdateItem it really sent, replayed
from ``tests/fixtures``) for plain events and calendars, the iPhone over EAS for one occurrence --
and the stored property bags, folders and rows are compared. Then the web's event is read back
over EAS Sync and EWS (every response is XSD-validated by the suite's hook).

Values the server makes (UID, DtStamp) and the documented intended differences are listed where
they are ignored: the Mac's own extended properties (``ews:xprop:``: travel time, its structured
location, the zone it recorded), the Sensitivity it states ("Normal", the default both protocols
serve for an item without one) and the empty Body it sends.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from datetime import UTC, date, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest_asyncio
from sqlalchemy import select

from apple_clients import iphone_eas, mac_ews
from inprocess_server import Account, InProcessServer
from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.meetings import EXCEPTIONS_KEY
from pyexchangeserver.store import Folder, Item, SpecialFolder, session_scope
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.calendar.calendars import create_calendar
from pyexchangeserver.web.apps.calendar.model import EventInput, calendars_of, event_detail
from pyexchangeserver.web.apps.calendar.repeat import RepeatInput
from pyexchangeserver.web.apps.calendar.writes import (
    create_event,
    delete_event,
    update_event,
)
from scenarios.devices import (
    DEFAULT_ADDRESS,
    IPhone,
    Mac,
    event,
    occurrence_edit,
)

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
LONDON = ZoneInfo("Europe/London")

#: Keys the server makes: never compared.
SERVER_MADE = {"eas:Calendar:UID", "eas:Calendar:DtStamp"}
#: The Mac states these; the web leaves them out and every protocol serves the same default.
MAC_ONLY = {"eas:Calendar:Sensitivity"}


class Parity:
    """One server with the iPhone, the Mac and the web's own write layer on its store."""

    def __init__(self, server: InProcessServer, iphone: IPhone, mac: Mac) -> None:
        self.server, self.iphone, self.mac = server, iphone, mac
        with session_scope(server.factory) as session:
            from pyexchangeserver.store import user_by_address

            user = user_by_address(session, DEFAULT_ADDRESS)
            assert user is not None and user.mailbox is not None
            self.user_id, self.mailbox_id = user.id, user.mailbox.id

    @property
    def calendar(self) -> int:
        with session_scope(self.server.factory) as session:
            return next(
                c.fid for c in calendars_of(session, self.mailbox_id, self.user_id) if c.is_default
            )

    def web_create(self, data: EventInput) -> int:
        from pyexchangeserver.store import Mailbox

        with session_scope(self.server.factory) as session:
            mailbox = session.get(Mailbox, self.mailbox_id)
            assert mailbox is not None
            result = create_event(session, mailbox, data, viewer=LONDON, week_start=1)
            assert result.ok and result.mid is not None
            return result.mid

    def web_edit(self, mid: int, change: dict[str, object], *, instance: str = "") -> None:
        with session_scope(self.server.factory) as session:
            detail = event_detail(session, self.mailbox_id, self.user_id, mid, instance, LONDON)
            assert detail is not None
            form = detail.form
            for name, value in change.items():
                setattr(form, name, value)
            result = update_event(
                session, self.mailbox_id, self.user_id, mid, form, viewer=LONDON, week_start=1
            )
            assert result.ok, result

    def bag(self, subject: str) -> dict[str, str]:
        """The stored form of the one event titled ``subject``: columns and property bag."""
        with session_scope(self.server.factory) as session:
            (item,) = session.scalars(
                select(Item).where(Item.subject == subject, Item.mailbox_id == self.mailbox_id)
            ).all()
            bag = {p.prop_key: p.value_text or "" for p in item.properties}
            bag["subject"] = item.subject
            bag["body"] = item.body or ""
            return bag

    def mid(self, subject: str) -> int:
        with session_scope(self.server.factory) as session:
            return session.scalars(
                select(Item.mid).where(Item.subject == subject, Item.mailbox_id == self.mailbox_id)
            ).one()


@pytest_asyncio.fixture
async def parity(tmp_path: Path) -> AsyncIterator[Parity]:
    async with InProcessServer(tmp_path / "server", [Account(DEFAULT_ADDRESS)], web=True) as server:
        iphone = IPhone(iphone_eas(server, DEFAULT_ADDRESS))
        await iphone.bring_up()
        yield Parity(server, iphone, Mac(mac_ews(server, DEFAULT_ADDRESS)))


def macs_fields(subject: str) -> str:
    """The children of the t:CalendarItem the Mac really sent for a timed event in London
    (22 October 2026, 14:00Z-14:30Z = 15:00-15:30 BST, "Room A")."""
    text = (FIXTURES / "exchangesync844-createitem-timed-london.req.xml").read_text("utf-8")
    match = re.search(r"<t:CalendarItem>(.*)</t:CalendarItem>", text)
    assert match is not None
    return match.group(1).replace("pyx C04 original", subject)


def comparable(bag: dict[str, str]) -> dict[str, str]:
    """A stored bag without what the server makes and the Mac alone states (module docstring)."""
    return {
        key: value
        for key, value in bag.items()
        if key not in SERVER_MADE | MAC_ONLY
        and not key.startswith("ews:xprop:")
        and not (key == "body" and value == "")
    }


def web_event(title: str, fid: int, **changes: object) -> EventInput:
    data = EventInput(
        title=title,
        location="Room A",
        calendar_fid=fid,
        start_date=date(2026, 10, 22),
        start_time=time(15, 0),
        end_date=date(2026, 10, 22),
        end_time=time(15, 30),
        zone="Europe/London",
    )
    for name, value in changes.items():
        setattr(data, name, value)
    return data


async def test_a_timed_event_is_stored_as_the_macs_is(parity: Parity) -> None:
    await parity.mac.create("CalendarItem", macs_fields("From the Mac"))
    parity.web_create(web_event("From the web", parity.calendar))
    mac, web = comparable(parity.bag("From the Mac")), comparable(parity.bag("From the web"))
    mac.pop("subject"), web.pop("subject")
    assert web == mac
    assert web["eas:Calendar:StartTime"] == "20261022T140000Z"
    # what the web stores beyond what the Mac does is identity (the server's own) and nothing else
    assert {"eas:Calendar:UID", "eas:Calendar:DtStamp", "eas:Calendar:OrganizerEmail"} <= set(
        parity.bag("From the web")
    )


async def test_a_new_start_and_end_are_stored_as_the_macs_updateitem_stores_them(
    parity: Parity,
) -> None:
    await parity.mac.create("CalendarItem", macs_fields("From the Mac"))
    parity.web_create(web_event("From the web", parity.calendar))
    # the Mac's real UpdateItem: Start 2026-10-21T08:00Z, End 2026-10-21T09:30Z
    macs = await parity.mac.item("calendar", "From the Mac")
    done = await parity.mac.ews.update_item(
        macs.item_id,
        {"calendar:Start": "2026-10-21T08:00:00Z", "calendar:End": "2026-10-21T09:30:00Z"},
    )
    assert done[0].get("ResponseClass") == "Success"
    parity.web_edit(
        parity.mid("From the web"),
        {
            "start_date": date(2026, 10, 21),
            "start_time": time(9, 0),
            "end_date": date(2026, 10, 21),
            "end_time": time(10, 30),
        },
    )
    mac, web = comparable(parity.bag("From the Mac")), comparable(parity.bag("From the web"))
    mac.pop("subject"), web.pop("subject")
    assert web == mac
    assert web["eas:Calendar:StartTime"] == "20261021T080000Z"


async def test_the_iphone_and_the_mac_read_a_web_event_as_they_read_the_macs(
    parity: Parity,
) -> None:
    await parity.mac.create("CalendarItem", macs_fields("From the Mac"))
    parity.web_create(web_event("From the web", parity.calendar, alert=15, busy=2))
    seen = {item.subject: item for item in (await parity.iphone.sync("Calendar")).added}
    mac_item, web_item = seen["From the Mac"], seen["From the web"]
    for tag in (
        "StartTime",
        "EndTime",
        "AllDayEvent",
        "BusyStatus",
        "Sensitivity",
        "Timezone",
        "MeetingStatus",
    ):
        assert web_item.get(tag) == mac_item.get(tag), tag
    assert web_item.get("DisplayName") == mac_item.get("DisplayName") == "Room A"
    assert web_item.get("Reminder") == "15" and web_item.get("OrganizerEmail") == DEFAULT_ADDRESS
    # the Mac lists both with the same start, end and location
    mac_view = {i.subject: i for i in await parity.mac.items("calendar")}
    for field in ("Start", "End", "Location", "IsAllDayEvent", "LegacyFreeBusyStatus"):
        assert mac_view["From the web"].fields.get(field) == mac_view["From the Mac"].fields.get(
            field
        ), field
    assert mac_view["From the web"].fields["Start"] == "2026-10-22T14:00:00Z"


async def test_an_all_day_event_has_the_same_dates_as_the_macs(parity: Parity) -> None:
    text = (FIXTURES / "exchangesync844-createitem-allday-london.req.xml").read_text("utf-8")
    fields = re.search(r"<t:CalendarItem>(.*)</t:CalendarItem>", text)
    assert fields is not None
    await parity.mac.create(
        "CalendarItem", fields.group(1).replace("pyx AD1 all-day 22 Oct", "Mac all-day")
    )
    parity.web_create(
        EventInput(
            title="Web all-day",
            calendar_fid=parity.calendar,
            all_day=True,
            start_date=date(2026, 10, 22),
            end_date=date(2026, 10, 22),
        )
    )
    mac, web = parity.bag("Mac all-day"), parity.bag("Web all-day")
    for key in ("eas:Calendar:StartTime", "eas:Calendar:EndTime", "eas:Calendar:AllDayEvent"):
        assert web[key] == mac[key], key
    # intended difference: the Mac names the zone it made the date in; the web names none
    assert "eas:Calendar:Timezone" in mac and "eas:Calendar:Timezone" not in web
    seen = {item.subject: item for item in (await parity.iphone.sync("Calendar")).added}
    for tag in ("StartTime", "EndTime", "AllDayEvent", "Timezone"):
        assert seen["Web all-day"].get(tag) == seen["Mac all-day"].get(tag), tag
    assert seen["Web all-day"].get("StartTime") == "20261022T000000Z"


async def test_a_weekly_series_has_the_pattern_the_mac_stores(parity: Parity) -> None:
    mac_fields = macs_fields("Mac weekly").replace(
        "</t:EndTimeZone>",
        "</t:EndTimeZone>",
    )
    recurrence = (
        "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
        "<t:DaysOfWeek>Thursday</t:DaysOfWeek><t:FirstDayOfWeek>Monday</t:FirstDayOfWeek>"
        "</t:WeeklyRecurrence><t:NoEndRecurrence><t:StartDate>2026-10-22Z</t:StartDate>"
        "</t:NoEndRecurrence></t:Recurrence>"
    )
    # CalendarItemType order: Location < Recurrence < StartTimeZone
    mac_fields = mac_fields.replace("<t:StartTimeZone", f"{recurrence}<t:StartTimeZone")
    await parity.mac.create("CalendarItem", mac_fields)
    parity.web_create(web_event("Web weekly", parity.calendar, repeat=RepeatInput(kind="weekly")))
    mac, web = comparable(parity.bag("Mac weekly")), comparable(parity.bag("Web weekly"))
    assert json.loads(web["eas:Calendar:_recurrence"]) == json.loads(
        mac["eas:Calendar:_recurrence"]
    )
    seen = {item.subject: item for item in (await parity.iphone.sync("Calendar")).added}
    assert seen["Web weekly"].get("DayOfWeek") == seen["Mac weekly"].get("DayOfWeek") == "16"


async def test_a_calendar_is_created_like_the_macs(parity: Parity) -> None:
    messages = await parity.mac.ews.create_folder("msgfolderroot", "Mac cal", "IPF.Appointment")
    assert messages[0].get("ResponseClass") == "Success"
    with session_scope(parity.server.factory) as session:
        made = create_calendar(session, parity.mailbox_id, parity.user_id, "Web cal", "blue")
        assert made.fid is not None
    with session_scope(parity.server.factory) as session:
        rows = {
            f.display_name: f
            for f in session.scalars(select(Folder).where(Folder.display_name.like("% cal")))
        }
        assert set(rows) == {"Mac cal", "Web cal"}
        mac, web = rows["Mac cal"], rows["Web cal"]
        assert (web.folder_class, web.parent_fid, web.special_role, web.mailbox_id) == (
            mac.folder_class,
            mac.parent_fid,
            mac.special_role,
            mac.mailbox_id,
        )
    # the phone sees a calendar folder (type 13) for each
    await parity.iphone.refresh_folders()
    assert {"Mac cal", "Web cal"} <= set(parity.iphone.folders)
    parity.web_create(web_event("In the web calendar", made.fid))
    messages = await parity.mac.ews.find_item(
        await parity.mac.folder("Web cal"), shape="AllProperties"
    )
    assert "In the web calendar" in "".join(
        element.text or "" for message in messages for element in message.iter()
    )


async def test_one_occurrence_is_stored_as_the_iphone_stores_it(parity: Parity) -> None:
    def weekly(title: str) -> Element:
        data = event(title, "20261019T090000Z", "20261019T100000Z", uid=f"uid-{title}")
        holder = data.add(Element("Calendar", "Recurrence"))
        for tag, value in (("Type", "1"), ("Interval", "1"), ("DayOfWeek", "2")):
            holder.add(Element("Calendar", tag, text=value))
        return data

    phone_id = await parity.iphone.add("Calendar", weekly("Phone series"))
    parity.web_create(
        web_event(
            "Web series",
            parity.calendar,
            start_date=date(2026, 10, 19),
            start_time=time(9, 0),
            end_date=date(2026, 10, 19),
            end_time=time(10, 0),
            zone="UTC",
            repeat=RepeatInput(kind="weekly"),
            location="",
        )
    )
    # the same edit of the occurrence of 26 October: a new title and a later start
    await parity.iphone.change(
        "Calendar",
        phone_id,
        occurrence_edit(
            "2026-10-26T09:00:00.000Z",
            Subject="Special",
            StartTime="20261026T110000Z",
            EndTime="20261026T120000Z",
        ),
    )
    parity.web_edit(
        parity.mid("Web series"),
        {
            "title": "Special",
            "scope": "this",
            "start_time": time(11, 0),
            "end_time": time(12, 0),
            "occurrence": "20261026T090000Z",
        },
        instance="20261026T090000Z",
    )
    phone = json.loads(parity.bag("Phone series")[EXCEPTIONS_KEY])
    web = json.loads(parity.bag("Web series")[EXCEPTIONS_KEY])
    assert (
        web
        == phone
        == {
            "20261026T090000Z": {
                "Subject": "Special",
                "StartTime": "20261026T110000Z",
                "EndTime": "20261026T120000Z",
            }
        }
    )
    # one occurrence deleted: the phone's Delete with an InstanceId, the web's "This event"
    await parity.iphone.delete("Calendar", phone_id, instance_id="2026-11-02T09:00:00.000Z")
    series_mid = parity.mid("Web series")
    with session_scope(parity.server.factory) as session:
        detail = event_detail(
            session,
            parity.mailbox_id,
            parity.user_id,
            series_mid,
            "20261102T090000Z",
            LONDON,
        )
        assert detail is not None
        assert delete_event(
            session,
            parity.mailbox_id,
            parity.user_id,
            series_mid,
            change_number=detail.change_number,
            scope="this",
            occurrence="20261102T090000Z",
            viewer=LONDON,
        ).ok
    phone = json.loads(parity.bag("Phone series")[EXCEPTIONS_KEY])
    web = json.loads(parity.bag("Web series")[EXCEPTIONS_KEY])
    assert web["20261102T090000Z"] == phone["20261102T090000Z"] == {"Deleted": True}
    # and the phone reads the web's series with the same exceptions
    again = {item.subject: item for item in (await parity.iphone.resync("Calendar")).added}
    web_series = again["Web series"]
    assert web_series.deleted_occurrences() == again["Phone series"].deleted_occurrences()
    assert web_series.exception("2026-10-26T09:00:00.000Z") is not None


async def test_a_deleted_event_goes_where_the_phones_and_the_macs_go(parity: Parity) -> None:
    await parity.mac.create("CalendarItem", macs_fields("Mac gone"))
    mid = parity.web_create(web_event("Web gone", parity.calendar))
    macs = await parity.mac.item("calendar", "Mac gone")
    await parity.mac.delete(macs, permanently=False)
    with session_scope(parity.server.factory) as session:
        detail = event_detail(session, parity.mailbox_id, parity.user_id, mid, "", LONDON)
        assert detail is not None
        assert delete_event(
            session,
            parity.mailbox_id,
            parity.user_id,
            mid,
            change_number=detail.change_number,
            scope="all",
            occurrence="",
            viewer=LONDON,
        ).ok
    with session_scope(parity.server.factory) as session:
        deleted = folder_by_role(session, parity.mailbox_id, SpecialFolder.DELETED)
        assert deleted is not None
        rows = {
            i.subject: i for i in session.scalars(select(Item).where(Item.folder_id == deleted.id))
        }
        assert set(rows) == {"Mac gone", "Web gone"}
        # same stored values in the trash (a move changes the id, not the content)
        mac_bag = {p.prop_key: p.value_text for p in rows["Mac gone"].properties}
        web_bag = {p.prop_key: p.value_text for p in rows["Web gone"].properties}
        for key in ("eas:Calendar:StartTime", "eas:Calendar:EndTime", "eas:Calendar:Timezone"):
            assert web_bag[key] == mac_bag[key]
    assert zone_for_iana("Europe/London", 2026) is not None and UTC is not None


async def test_an_event_saved_in_the_browser_reaches_the_phone_and_the_mac(parity: Parity) -> None:
    """The whole way: sign in, post the editor's form, then read it as the other devices do."""
    server = parity.server
    assert server.web_origin is not None
    browser = server.web_http()
    form = await (await browser.get("/signin")).text()
    token = re.search(r'name="csrf_token" value="([0-9a-f]+)"', form)
    assert token
    account = server.account(DEFAULT_ADDRESS)
    signed_in = await browser.post(
        "/signin",
        data={
            "csrf_token": token.group(1),
            "username": account.address,
            "password": account.password,
        },
        headers={"Origin": server.web_origin},
        allow_redirects=False,
    )
    assert signed_in.status == 303
    page = await (await browser.get("/calendar")).text()
    csrf = re.search(r'<meta name="csrf-token" content="([0-9a-f]+)">', page)
    assert csrf
    response = await browser.post(
        "/calendar/event/new",
        data={
            "title": "Booked in the browser",
            "location": "Room 9",
            "calendar": str(parity.calendar),
            "start_date": "2026-10-26",
            "start_time": "09:00",
            "end_date": "2026-10-26",
            "end_time": "10:00",
            "zone": "Europe/London",
            "repeat": "weekly",
            "alert": "30",
            "busy": "2",
            "view": "week",
            "date": "2026-10-26",
        },
        headers={"Origin": server.web_origin, "X-CSRF-Token": csrf.group(1)},
        allow_redirects=False,
    )
    assert response.status == 303
    (phone,) = [
        i
        for i in (await parity.iphone.sync("Calendar")).added
        if i.subject == "Booked in the browser"
    ]
    assert (phone.get("StartTime"), phone.get("EndTime"), phone.get("Reminder")) == (
        "20261026T090000Z",
        "20261026T100000Z",
        "30",
    )
    assert phone.get("DisplayName") == "Room 9" and phone.get("Type") == "1"  # weekly
    mac = await parity.mac.item("calendar", "Booked in the browser")
    assert mac.fields.get("Location") == "Room 9"
