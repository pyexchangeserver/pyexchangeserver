"""The drag's endpoints, called without a browser: move, resize and create-by-drag are plain POSTs
answered in JSON (``200`` saved, ``428`` would mail invitees and was not confirmed, ``409`` the
event changed, ``404`` gone, ``422`` refused)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from pyexchangeserver import meetings
from pyexchangeserver.meetings import EXCEPTIONS_KEY
from pyexchangeserver.store import Item, SpecialFolder, session_scope
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.calendar import routes as calendar_routes
from pyexchangeserver.web.apps.calendar.repeat import RepeatInput

from ..harness import WebFactory
from ..helpers import assert_clean_markup
from .imip import delivered
from .support import (
    Account,
    CalendarWeb,
    add_user,
    all_day,
    by_class,
    calendar_web,
    default_fid,
    invite,
    save,
    stored,
    timed,
)

NOW = datetime(2026, 10, 20, 11, 25, tzinfo=UTC)
AUCKLAND = ZoneInfo("Pacific/Auckland")


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calendar_routes, "utc_now", lambda: NOW)
    # "has this meeting already happened?" reads the clock of the meetings module
    monkeypatch.setattr(meetings, "_now", lambda: NOW)


async def start(make_web: WebFactory, zone: str = "Europe/London") -> tuple[CalendarWeb, int]:
    web = await calendar_web(make_web, zone=zone)
    with session_scope(web.harness.factory) as session:
        return web, default_fid(session, web.account)


def times_of(web: CalendarWeb, mid: int) -> tuple[str, str]:
    bag = stored(web.harness.factory, web.account, mid)
    return bag["eas:Calendar:StartTime"], bag["eas:Calendar:EndTime"]


async def post_json(web: CalendarWeb, path: str, fields: dict[str, str]):  # noqa: ANN201
    response = await web.post(path, fields, Accept="application/json")
    json_body = response.content_type == "application/json"
    return response.status, (await response.json() if json_body else {})


async def move(web: CalendarWeb, mid: int, day: str, at: str, **fields: str):  # noqa: ANN201
    cn = (
        fields.pop("change_number", None)
        or stored(web.harness.factory, web.account, mid)["change_number"]
    )
    return await post_json(
        web,
        f"/calendar/event/{mid}/move",
        {"start_date": day, "start_time": at, "change_number": cn, **fields},
    )


async def test_a_move_changes_the_start_and_keeps_the_length(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        timed("Review", date(2026, 10, 20), time(9), time(10, 30), fid=fid),
    )
    status, body = await move(web, made.mid, "2026-10-22", "14:15")
    assert status == 200 and body["status"] == "saved"
    assert times_of(web, made.mid) == ("20261022T131500Z", "20261022T144500Z")  # BST: 14:15-15:45
    assert body["mid"] == made.mid and body["key"] == str(made.mid)
    assert body["change"] == int(
        stored(web.harness.factory, web.account, made.mid)["change_number"]
    )


async def test_a_move_across_the_clock_change_keeps_the_wall_time_and_the_length(
    make_web: WebFactory,
) -> None:
    """9:00-11:00 on Sunday 25 October is GMT (the clocks went back that night); dropped on Saturday
    the 24th it is BST: the instants shift by an hour, the two hours stay two hours."""
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        timed("Review", date(2026, 10, 26), time(9), time(11), fid=fid),
    )
    assert times_of(web, made.mid) == ("20261026T090000Z", "20261026T110000Z")
    assert (await move(web, made.mid, "2026-10-24", "09:00"))[0] == 200
    assert times_of(web, made.mid) == ("20261024T080000Z", "20261024T100000Z")
    # and forward over the spring change: 27 March 2027 (GMT) -> Monday 29th (BST)
    spring = save(
        web.harness.factory,
        web.account,
        timed("Spring", date(2027, 3, 27), time(23), time(23, 59), fid=fid),
    )
    assert (await move(web, spring.mid, "2027-03-29", "09:00"))[0] == 200
    assert times_of(web, spring.mid) == ("20270329T080000Z", "20270329T085900Z")


async def test_an_event_of_a_long_night_keeps_its_elapsed_length_over_the_change(
    make_web: WebFactory,
) -> None:
    """A 22:00-07:00 event on the night the clocks go back is ten hours long; moved to a night
    without a change it is still ten hours (nine on the wall)."""
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        EventInputOvernight(fid),
    )
    assert times_of(web, made.mid) == ("20261024T210000Z", "20261025T070000Z")  # 10 h
    assert (await move(web, made.mid, "2026-11-03", "22:00"))[0] == 200
    start_text, end_text = times_of(web, made.mid)
    assert (start_text, end_text) == ("20261103T220000Z", "20261104T080000Z")  # still 10 h


def EventInputOvernight(fid: int):  # noqa: N802, ANN201
    from pyexchangeserver.web.apps.calendar.model import EventInput

    return EventInput(
        title="Night",
        calendar_fid=fid,
        start_date=date(2026, 10, 24),
        start_time=time(22),
        end_date=date(2026, 10, 25),
        end_time=time(7),
        zone="Europe/London",
    )


async def test_a_move_reads_the_drop_in_the_viewers_zone(make_web: WebFactory) -> None:
    """The grid shows the viewer's clock: dropping on Auckland 10:00 is that instant, wherever the
    event was made. The event keeps its own zone (London)."""
    web, fid = await start(make_web, zone="Pacific/Auckland")
    made = save(
        web.harness.factory,
        web.account,
        timed("London call", date(2026, 10, 21), time(9), time(10), fid=fid),
    )
    assert (await move(web, made.mid, "2026-10-22", "10:00"))[0] == 200
    # 10:00 NZDT (UTC+13) on 22 October is 21:00Z the day before
    assert times_of(web, made.mid) == ("20261021T210000Z", "20261021T220000Z")
    bag = stored(web.harness.factory, web.account, made.mid)
    from pyexchangeserver.content.calzone import zone_for_iana

    london = zone_for_iana("Europe/London", 2026)
    assert london is not None and bag["eas:Calendar:Timezone"] == london.blob


async def test_a_resize_moves_only_the_end_and_is_at_least_one_row(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        timed("Review", date(2026, 10, 20), time(9), time(10), fid=fid),
    )
    cn = stored(web.harness.factory, web.account, made.mid)["change_number"]
    status, body = await post_json(
        web,
        f"/calendar/event/{made.mid}/resize",
        {"end_date": "2026-10-20", "end_time": "11:45", "change_number": cn},
    )
    assert status == 200 and body["status"] == "saved"
    assert times_of(web, made.mid) == ("20261020T080000Z", "20261020T104500Z")
    # dragged above the start: it stays a quarter hour long
    cn = stored(web.harness.factory, web.account, made.mid)["change_number"]
    assert (
        await post_json(
            web,
            f"/calendar/event/{made.mid}/resize",
            {"end_date": "2026-10-20", "end_time": "08:00", "change_number": cn},
        )
    )[0] == 200
    assert times_of(web, made.mid) == ("20261020T080000Z", "20261020T081500Z")


async def test_an_all_day_event_moves_by_days_and_cannot_be_resized(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        all_day("Conference", date(2026, 10, 27), date(2026, 10, 29), fid=fid),
    )
    assert (await move(web, made.mid, "2026-10-30", ""))[0] == 200
    assert times_of(web, made.mid) == ("20261030T000000Z", "20261102T000000Z")  # 30 Oct - 1 Nov
    cn = stored(web.harness.factory, web.account, made.mid)["change_number"]
    status, body = await post_json(
        web,
        f"/calendar/event/{made.mid}/resize",
        {"end_date": "2026-11-05", "end_time": "00:00", "change_number": cn},
    )
    assert status == 422 and "cannot be resized" in body["message"]


async def test_one_occurrence_of_a_series_moves_alone(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        timed(
            "Weekly",
            date(2026, 10, 19),
            time(9),
            time(10),
            fid=fid,
            repeat=RepeatInput(kind="weekly"),
        ),
    )
    instance = "20261026T090000Z"  # 26 October 9:00 London = GMT: the clocks went back on the 25th
    before = times_of(web, made.mid)
    status, body = await move(web, made.mid, "2026-10-27", "11:00", occ=instance)
    assert status == 200 and body["key"] == f"{made.mid}:{instance}"
    bag = stored(web.harness.factory, web.account, made.mid)
    exceptions = json.loads(bag[EXCEPTIONS_KEY])
    (entry,) = exceptions.values()
    assert entry["StartTime"].startswith("20261027T") and entry["EndTime"].startswith("20261027T")
    assert times_of(web, made.mid) == before  # the series itself did not move


async def test_the_conflict_check_stops_a_drag_of_a_stale_event(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        timed("Review", date(2026, 10, 20), time(9), time(10), fid=fid),
    )
    status, body = await move(web, made.mid, "2026-10-21", "09:00", change_number="1")
    assert status == 409 and body["status"] == "conflict"
    assert times_of(web, made.mid) == ("20261020T080000Z", "20261020T090000Z")  # not moved


async def test_a_bad_request_a_missing_event_and_another_mailboxs_event(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        timed("Review", date(2026, 10, 20), time(9), time(10), fid=fid),
    )
    assert (await post_json(web, f"/calendar/event/{made.mid}/move", {"change_number": "1"}))[
        0
    ] == 422
    assert (
        await post_json(
            web,
            f"/calendar/event/{made.mid}/resize",
            {"end_date": "nonsense", "end_time": "10:00", "change_number": "1"},
        )
    )[0] == 422
    assert (await move(web, 999999, "2026-10-21", "09:00", change_number="1"))[0] == 404
    bob = add_user(web.harness.factory, "bob@example.invalid", "Bob")
    with session_scope(web.harness.factory) as session:
        bob_fid = default_fid(session, bob)
    for n in range(6):
        theirs = save(
            web.harness.factory,
            bob,
            timed(f"Bob {n}", date(2026, 10, 20), time(9), time(10), fid=bob_fid),
        )
    status, _ = await move(web, theirs.mid, "2026-10-21", "09:00", change_number="1")
    assert status == 404
    # a bad occurrence id is a plain 404, like every other panel
    assert (await move(web, made.mid, "2026-10-21", "09:00", occ="garbage"))[0] == 404


async def test_the_endpoints_need_the_csrf_token(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        timed("Review", date(2026, 10, 20), time(9), time(10), fid=fid),
    )
    for path, data in (
        (f"/calendar/event/{made.mid}/move", {"start_date": "2026-10-21", "start_time": "09:00"}),
        (f"/calendar/event/{made.mid}/resize", {"end_date": "2026-10-20", "end_time": "11:00"}),
        ("/calendar/event/new", {"start_date": "2026-10-21"}),
    ):
        response = await web.client.post(
            path,
            data=data,
            headers={"Origin": "http://127.0.0.1:18444", "Accept": "application/json"},
            allow_redirects=False,
        )
        assert response.status in (400, 403), path
    assert times_of(web, made.mid) == ("20261020T080000Z", "20261020T090000Z")


async def test_an_attendees_copy_cannot_be_dragged(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    bob = add_user(web.harness.factory, "bob@example.invalid", "Bob")
    with session_scope(web.harness.factory) as session:
        bob_fid = default_fid(session, bob)
    theirs = save(
        web.harness.factory,
        bob,
        timed("Bob's", date(2031, 3, 4), time(14), time(15), fid=bob_fid),
    )
    invite(web.harness.factory, bob, theirs.mid, web.account)
    with session_scope(web.harness.factory) as session:
        copy = session.scalar(
            select(Item).where(
                Item.mailbox_id == web.account.mailbox_id, Item.message_class == "IPM.Appointment"
            )
        )
        assert copy is not None
        mid = copy.mid
    status, body = await move(web, mid, "2031-03-05", "14:00")
    assert status == 422 and "organizer" in body["message"]
    page = await web.page("/calendar?view=week&date=2031-03-04")
    (block,) = by_class(page, "cal-event")
    assert block.get("data-movable") is None and not block.xpath(".//*[@class='cal-resize']")


# --------------------------------------------------------------------------------------------
# A meeting: the question first, and nothing mailed by a drag nobody confirmed
# --------------------------------------------------------------------------------------------


async def meeting(web: CalendarWeb, fid: int) -> tuple[int, Account]:
    bob = add_user(web.harness.factory, "bob@example.invalid", "Bob")
    made = save(
        web.harness.factory,
        web.account,
        timed("Planning", date(2031, 3, 4), time(9), time(10), fid=fid),
    )
    invite(web.harness.factory, web.account, made.mid, bob)
    return made.mid, bob


async def test_dragging_a_meeting_mails_nobody_until_the_update_is_confirmed(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    mid, bob = await meeting(web, fid)
    sent = len(delivered(web.harness.factory, bob))
    before = times_of(web, mid)
    status, body = await move(web, mid, "2031-03-05", "09:00")
    assert status == 428 and body == {"status": "confirm", "invitees": 1, "kind": "update"}
    assert times_of(web, mid) == before and len(delivered(web.harness.factory, bob)) == sent
    status, body = await move(web, mid, "2031-03-05", "09:00", send_update="1")
    assert status == 200
    assert times_of(web, mid) == ("20310305T090000Z", "20310305T100000Z")
    mails = delivered(web.harness.factory, bob)
    assert [(m.method, m.sequence) for m in mails] == [("REQUEST", 0), ("REQUEST", 1)]


async def test_resizing_a_meeting_asks_too(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    mid, bob = await meeting(web, fid)
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    fields = {"end_date": "2031-03-04", "end_time": "11:00", "change_number": cn}
    status, body = await post_json(web, f"/calendar/event/{mid}/resize", fields)
    assert status == 428 and body["invitees"] == 1
    assert (await post_json(web, f"/calendar/event/{mid}/resize", {**fields, "send_update": "1"}))[
        0
    ] == 200
    assert times_of(web, mid) == ("20310304T090000Z", "20310304T110000Z")


# --------------------------------------------------------------------------------------------
# Create by drag, and its Undo
# --------------------------------------------------------------------------------------------


async def test_a_drag_on_empty_time_creates_an_event_with_the_defaults(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    status, body = await post_json(
        web,
        "/calendar/event/new",
        {
            "title": "",
            "start_date": "2026-10-21",
            "start_time": "13:30",
            "end_date": "2026-10-21",
            "end_time": "14:45",
        },
    )
    assert status == 200 and body["status"] == "saved" and body["key"] == str(body["mid"])
    bag = stored(web.harness.factory, web.account, body["mid"])
    assert bag["subject"] == "New Event"
    assert (bag["eas:Calendar:StartTime"], bag["eas:Calendar:EndTime"]) == (
        "20261021T123000Z",
        "20261021T134500Z",
    )
    with session_scope(web.harness.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == body["mid"]))
        assert item is not None
        assert item.folder.special_role == SpecialFolder.CALENDAR.value  # the default calendar
    # the editor for it opens on the page that follows
    page = await web.page(f"/calendar?view=week&date=2026-10-21&event={body['key']}&edit=1")
    assert page.xpath("//form[contains(@class,'event-form')]//input[@name='title']")


async def test_undo_of_a_created_event_deletes_it_again(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    _, body = await post_json(
        web,
        "/calendar/event/new",
        {
            "start_date": "2026-10-21",
            "start_time": "13:30",
            "end_date": "2026-10-21",
            "end_time": "14:00",
        },
    )
    status, answer = await post_json(
        web,
        f"/calendar/event/{body['mid']}/delete",
        {"change_number": str(body["change"]), "scope": "all", "occ": ""},
    )
    assert status == 200 and answer["status"] == "saved"
    assert (await web.get(f"/calendar/event/{body['mid']}")).status == 404
    with session_scope(web.harness.factory) as session:
        trash = folder_by_role(session, web.account.mailbox_id, SpecialFolder.DELETED)
        assert trash is not None
        assert session.scalars(select(Item).where(Item.folder_id == trash.id)).all()


async def test_the_undo_of_a_move_is_the_move_back(make_web: WebFactory) -> None:
    """What the page does for Undo: POST the original place with the version the save answered."""
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        timed("Review", date(2026, 10, 20), time(9), time(10), fid=fid),
    )
    original = times_of(web, made.mid)
    _, moved = await move(web, made.mid, "2026-10-23", "15:00")
    status, _ = await move(web, made.mid, "2026-10-20", "09:00", change_number=str(moved["change"]))
    assert status == 200 and times_of(web, made.mid) == original


# --------------------------------------------------------------------------------------------
# What the page gives the script
# --------------------------------------------------------------------------------------------


async def test_event_blocks_carry_what_a_drag_needs(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        timed("Review", date(2026, 10, 20), time(9), time(10, 30), fid=fid),
    )
    chip = save(
        web.harness.factory,
        web.account,
        all_day("Holiday", date(2026, 10, 22), date(2026, 10, 23), fid=fid),
    )
    text = await (await web.get("/calendar?view=week&date=2026-10-20")).text()
    assert_clean_markup(text)
    page = await web.page("/calendar?view=week&date=2026-10-20")
    (block,) = page.xpath(f"//a[contains(@class,'cal-event')][@data-event='{made.mid}']")
    cn = stored(web.harness.factory, web.account, made.mid)["change_number"]
    assert (
        block.get("data-start") == "2026-10-20T09:00"
        and block.get("data-end") == "2026-10-20T10:30"
    )
    assert block.get("data-change") == cn and block.get("data-guests") == "0"
    assert block.get("data-movable") == "1" and block.xpath("./span[@class='cal-resize']")
    holiday = page.xpath(f"//a[@data-event='{chip.mid}']")[0]  # one chip for each day it covers
    assert (holiday.get("data-start"), holiday.get("data-end")) == ("2026-10-22", "2026-10-23")
    assert not holiday.xpath(".//*[@class='cal-resize']")


async def test_a_meetings_block_says_how_many_people_a_change_would_reach(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    mid, _bob = await meeting(web, fid)
    page = await web.page("/calendar?view=week&date=2031-03-04")
    (block,) = page.xpath(f"//a[@data-event='{mid}']")
    assert block.get("data-guests") == "1"


async def test_a_move_keeps_the_elapsed_length_when_the_end_lands_in_the_repeated_hour(
    make_web: WebFactory,
) -> None:
    """Two hours dropped at 00:30 BST on 25 October end at 01:30 GMT, the SECOND 01:30 of the
    night (the clocks go back at 02:00 BST): the wall time 01:30 alone would read as the first."""
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        timed("Two", date(2026, 10, 20), time(9), time(11), fid=fid),
    )
    cn = stored(web.harness.factory, web.account, made.mid)["change_number"]
    status, _body = await post_json(
        web,
        f"/calendar/event/{made.mid}/move",
        {"start_date": "2026-10-25", "start_time": "00:30", "change_number": cn},
    )
    assert status == 200
    assert times_of(web, made.mid) == ("20261024T233000Z", "20261025T013000Z")


async def test_a_resize_into_the_repeated_hour_ends_where_it_was_dropped(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        timed("Late", date(2026, 10, 25), time(0), time(1), fid=fid),
    )
    cn = stored(web.harness.factory, web.account, made.mid)["change_number"]
    # dropped at 01:30: the first 01:30 (BST, 00:30Z), as the grid draws the repeated hour once
    status, _body = await post_json(
        web,
        f"/calendar/event/{made.mid}/resize",
        {"end_date": "2026-10-25", "end_time": "01:30", "change_number": cn},
    )
    assert status == 200
    assert times_of(web, made.mid) == ("20261024T230000Z", "20261025T003000Z")


async def test_moving_one_occurrence_to_end_in_the_repeated_hour_keeps_its_length(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    made = save(
        web.harness.factory,
        web.account,
        timed(
            "Two weekly",
            date(2026, 10, 18),
            time(9),
            time(11),
            fid=fid,
            repeat=RepeatInput(kind="weekly"),
        ),
    )
    cn = stored(web.harness.factory, web.account, made.mid)["change_number"]
    status, _body = await post_json(
        web,
        f"/calendar/event/{made.mid}/move",
        {
            "occ": "20261025T090000Z",  # 9:00 GMT on the 25th
            "start_date": "2026-10-25",
            "start_time": "00:30",
            "change_number": cn,
        },
    )
    assert status == 200
    entry = json.loads(stored(web.harness.factory, web.account, made.mid)[EXCEPTIONS_KEY])[
        "20261025T090000Z"
    ]
    assert (entry["StartTime"], entry["EndTime"]) == ("20261024T233000Z", "20261025T013000Z")
