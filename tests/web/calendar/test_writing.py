"""Writing events through the Calendar's forms: create, edit, one occurrence, delete, move."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time

import pytest
from sqlalchemy import select

from pyexchangeserver import meetings
from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.meetings import (
    EXCEPTIONS_KEY,
    LOCATION_KEY,
    RECURRENCE_KEY,
    SCALAR_LOCATION_KEY,
)
from pyexchangeserver.store import Item, SpecialFolder, session_scope
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.calendar import routes as calendar_routes
from pyexchangeserver.web.apps.calendar.calendars import create_calendar

from ..harness import WebFactory
from ..helpers import assert_clean_markup, parse
from .support import (
    Account,
    CalendarWeb,
    add_user,
    by_class,
    calendar_web,
    default_fid,
    event_form,
    invite,
    save,
    stored,
    texts,
    timed,
)

NOW = datetime(2026, 10, 20, 11, 25, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calendar_routes, "utc_now", lambda: NOW)
    # "has this meeting already happened?" reads the clock of the meetings module
    monkeypatch.setattr(meetings, "_now", lambda: NOW)


async def start(make_web: WebFactory) -> tuple[CalendarWeb, int]:
    web = await calendar_web(make_web)
    with session_scope(web.harness.factory) as session:
        return web, default_fid(session, web.account)


def mid_of(location: str) -> int:
    """The ``mid`` in the page a save answered with (``...&event=24``)."""
    return int(location.split("event=")[1].split("&")[0].split(":")[0])


async def create(web: CalendarWeb, fid: int, **fields: str) -> int:
    response = await web.post("/calendar/event/new", event_form(fid, **fields))
    assert response.status == 303, await response.text()
    return mid_of(response.headers["Location"])


async def test_a_new_event_is_stored_as_the_phone_and_the_mac_store_it(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    mid = await create(
        web,
        fid,
        title="Dentist",
        location="High Street",
        alert="15",
        busy="1",
        notes="Bring forms\nand card",
    )
    bag = stored(web.harness.factory, web.account, mid)
    london = zone_for_iana("Europe/London", 2026)
    assert london is not None
    assert bag["subject"] == "Dentist"
    assert (bag["eas:Calendar:StartTime"], bag["eas:Calendar:EndTime"]) == (
        "20261020T080000Z",  # 9:00 BST
        "20261020T090000Z",
    )
    assert bag["eas:Calendar:AllDayEvent"] == "0" and bag["eas:Calendar:Timezone"] == london.blob
    assert bag["eas:Calendar:BusyStatus"] == "1" and bag["eas:Calendar:Reminder"] == "15"
    assert bag[SCALAR_LOCATION_KEY] == "High Street"
    assert json.loads(bag[LOCATION_KEY]) == {"DisplayName": "High Street"}
    assert (bag["body"], bag["native_body_type"]) == ("Bring forms\nand card", "1")
    # the server owns the identity of what it stores
    assert bag["eas:Calendar:UID"] and bag["eas:Calendar:DtStamp"]
    assert bag["eas:Calendar:OrganizerEmail"] == "alice@example.invalid"
    assert bag["eas:Calendar:MeetingStatus"] == "0"
    assert RECURRENCE_KEY not in bag and EXCEPTIONS_KEY not in bag


async def test_an_all_day_event_is_stored_as_floating_dates_with_no_zone(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    mid = await create(
        web,
        fid,
        title="Holiday",
        all_day="1",
        start_date="2026-10-22",
        end_date="2026-10-23",
        start_time="",
        end_time="",
    )
    bag = stored(web.harness.factory, web.account, mid)
    assert bag["eas:Calendar:AllDayEvent"] == "1"
    assert (bag["eas:Calendar:StartTime"], bag["eas:Calendar:EndTime"]) == (
        "20261022T000000Z",
        "20261024T000000Z",  # the midnight after the last day
    )
    assert "eas:Calendar:Timezone" not in bag


async def test_a_bad_form_answers_422_with_the_editor_and_writes_nothing(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    response = await web.post(
        "/calendar/event/new",
        event_form(fid, start_date="", end_date="2026-10-19", zone="Mars/Olympus"),
        htmx=True,
    )
    assert response.status == 422
    assert (
        response.headers["HX-Retarget"] == "#event-panel"
        and response.headers["HX-Reswap"] == "outerHTML"
    )
    text = await response.text()
    assert_clean_markup(text)
    page = parse(text)
    assert text.startswith('<div id="event-panel"')
    errors = texts(page, "form-error")
    assert "Enter the start date." in errors and "That time zone is not known." in errors
    # the person's own input is still in the form
    assert page.xpath("//input[@name='end_date']/@value") == ["2026-10-19"]
    with session_scope(web.harness.factory) as session:
        assert (
            session.scalars(select(Item).where(Item.message_class == "IPM.Appointment")).first()
            is None
        )
    plain = await web.post("/calendar/event/new", event_form(fid, calendar="999999"))
    assert plain.status == 422 and "Choose one of your calendars." in await plain.text()


async def test_an_event_that_ends_before_it_starts_is_refused(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    response = await web.post("/calendar/event/new", event_form(fid, end_time="08:00"), htmx=True)
    assert response.status == 422 and "The event ends before it starts." in await response.text()


async def test_the_form_says_which_time_a_clock_change_made_of_it(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    # 29 March 2026 01:30 does not exist in London; it is stored as 01:30Z = 02:30 BST
    skipped = await web.post(
        "/calendar/event/new",
        event_form(
            fid,
            start_date="2026-03-29",
            end_date="2026-03-29",
            start_time="01:30",
            end_time="03:30",
            date="2026-03-29",
        ),
        htmx=True,
    )
    text = await skipped.text()
    assert skipped.status == 200
    assert (
        "1:30 AM does not exist on 29 Mar (the clocks go forward); 2:30 AM was used instead."
        in text
    )
    # 25 October 01:30 happens twice; the first (BST) is used
    twice = await web.post(
        "/calendar/event/new",
        event_form(
            fid,
            start_date="2026-10-25",
            end_date="2026-10-25",
            start_time="01:30",
            end_time="03:00",
            date="2026-10-25",
        ),
        htmx=True,
    )
    assert (
        "1:30 AM happens twice on 25 Oct (the clocks go back); the first one was used."
        in await twice.text()
    )
    with session_scope(web.harness.factory) as session:
        starts = sorted(
            prop.value_text or ""
            for item in session.scalars(select(Item).where(Item.message_class == "IPM.Appointment"))
            for prop in item.properties
            if prop.prop_key == "eas:Calendar:StartTime" and item.subject == "Standup"
        )
    assert starts == ["20260329T013000Z", "20261025T003000Z"]


async def test_saving_by_htmx_answers_the_pane_with_the_event_selected(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    response = await web.post("/calendar/event/new", event_form(fid, title="Lunch"), htmx=True)
    text = await response.text()
    page = parse(text)
    assert response.status == 200 and 'id="cal-pane"' in text and "<html" not in text
    assert texts(page, "cal-panel-title") == ["Lunch"]
    assert [a for a in by_class(page, "cal-event") if "is-selected" in a.get("class", "")]


async def test_an_edit_changes_the_event_and_a_stale_form_is_refused(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    mid = await create(web, fid, title="Standup")
    before = stored(web.harness.factory, web.account, mid)
    form = event_form(
        fid,
        title="Standup (moved)",
        start_time="10:00",
        end_time="11:00",
        location="Room 2",
        alert="60",
        change_number=before["change_number"],
    )
    saved = await web.post(f"/calendar/event/{mid}", form)
    assert saved.status == 303
    after = stored(web.harness.factory, web.account, mid)
    assert (
        after["subject"] == "Standup (moved)"
        and after["eas:Calendar:StartTime"] == "20261020T090000Z"
    )
    assert after["eas:Calendar:Reminder"] == "60" and after[SCALAR_LOCATION_KEY] == "Room 2"
    assert int(after["change_number"]) > int(before["change_number"])
    # the same (now stale) form again: nothing is overwritten, the newest version is shown
    stale = await web.post(f"/calendar/event/{mid}", {**form, "title": "Overwritten"}, htmx=True)
    assert stale.status == 409
    text = await stale.text()
    assert "This event changed somewhere else." in text and "Standup (moved)" in text
    assert stored(web.harness.factory, web.account, mid)["subject"] == "Standup (moved)"


async def test_a_save_that_changes_nothing_does_not_touch_the_event(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    mid = await create(web, fid, title="Standup")
    before = stored(web.harness.factory, web.account, mid)
    await web.post(f"/calendar/event/{mid}", event_form(fid, change_number=before["change_number"]))
    assert stored(web.harness.factory, web.account, mid) == before


async def test_an_event_deleted_elsewhere_answers_404(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    response = await web.post("/calendar/event/999999", event_form(fid))
    assert response.status == 404 and "This event was deleted elsewhere." in await response.text()


async def test_the_editor_for_a_plain_event_and_for_a_series_occurrence(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    plain = await create(web, fid, title="Standup", location="Room 1", alert="30")
    page = await web.page(f"/calendar/event/{plain}/edit")
    assert_clean_markup(await (await web.get(f"/calendar/event/{plain}/edit")).text())
    assert page.xpath("//input[@name='title']/@value") == ["Standup"]
    assert page.xpath("//input[@name='location']/@value") == ["Room 1"]
    assert page.xpath("//input[@name='start_date']/@value") == ["2026-10-20"]
    assert page.xpath("//input[@name='start_time']/@value") == ["09:00"]
    assert page.xpath("//input[@name='end_time']/@value") == ["10:00"]
    assert page.xpath("//select[@name='zone']/option[@selected]/@value") == ["Europe/London"]
    assert page.xpath("//select[@name='alert']/option[@selected]/@value") == ["30"]
    assert page.xpath("//select[@name='repeat']/option[@selected]/@value") == ["never"]
    assert [o.text for o in page.xpath("//select[@name='repeat']/option")] == [
        "Never",
        "Every Day",
        "Every Week",
        "Every Month",
        "Every Year",
        "Custom\u2026",
    ]
    assert page.xpath("//input[@name='all_day'][@role='switch']")
    assert page.xpath("//form[@data-live-editing]")
    assert texts(page, "cal-delete") == ["Delete"] and "Save" in texts(page, "cal-save")
    assert page.xpath("//input[@name='scope'][@type='hidden']/@value") == ["all"]
    assert "Invitees" in texts(page, "cal-invitees")[0]
    series = await create(web, fid, title="Weekly", repeat="weekly", date="2026-10-20")
    page = await web.page(f"/calendar/event/{series}/edit?occ=20261027T090000Z")
    assert page.xpath("//input[@name='start_date']/@value") == ["2026-10-27"]
    assert page.xpath("//input[@name='scope'][@type='radio']/@value") == ["this", "all"]
    assert page.xpath("//select[@name='repeat']/option[@selected]/@value") == ["weekly"]
    assert page.xpath("//input[@name='occ']/@value") == ["20261027T090000Z"]


async def test_a_new_event_opens_on_the_next_hour_of_today_or_nine_on_another_day(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    today = await web.page("/calendar/event/new?date=2026-10-20")
    assert today.xpath("//input[@name='start_time']/@value") == ["13:00"]  # now is 12:25 BST
    assert today.xpath("//input[@name='end_time']/@value") == ["14:00"]
    assert today.xpath("//h2[contains(@class,'cal-panel-title')]/text()") == ["New Event"]
    other = await web.page("/calendar/event/new?date=2026-10-27")
    assert other.xpath("//input[@name='start_time']/@value") == ["09:00"]
    clicked = await web.page("/calendar/event/new?date=2026-10-27&start=14:30")
    assert clicked.xpath("//input[@name='start_time']/@value") == ["14:30"]
    all_day = await web.page("/calendar/event/new?date=2026-10-27&all_day=1")
    assert all_day.xpath("//input[@name='all_day']/@checked") == ["checked"] or all_day.xpath(
        "//input[@name='all_day'][@checked]"
    )
    assert all_day.xpath("//select[@name='zone']/option[@selected]/@value") == ["Europe/London"]


async def test_repeat_rules_are_stored_as_the_shared_pattern(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    mid = await create(
        web, fid, repeat="custom", rep_every="2", rep_unit="week", rep_ends="count", rep_count="6"
    )
    # Mondays and Wednesdays posted as repeated fields
    response = await web.client.post(
        "/calendar/event/new",
        data=[
            *event_form(
                fid,
                repeat="custom",
                rep_every="2",
                rep_unit="week",
                rep_ends="until",
                rep_until="2026-12-31",
            ).items(),
            ("rep_days", "1"),
            ("rep_days", "3"),
        ],
        headers={"Origin": web.harness.config.web_origin or "", "X-CSRF-Token": web.token},
        allow_redirects=False,
    )
    assert response.status == 303
    bag = stored(web.harness.factory, web.account, mid)
    assert json.loads(bag[RECURRENCE_KEY]) == {
        "type": 1,
        "interval": 2,
        "day_of_week": 4,
        "first_day_of_week": 0,
        "occurrences": 6,
    }
    other = stored(web.harness.factory, web.account, mid_of(response.headers["Location"]))
    rule = json.loads(other[RECURRENCE_KEY])
    assert rule["day_of_week"] == 0b0001010 and rule["until"] == "20261231T235959Z"
    monthly = await create(web, fid, repeat="monthly")
    assert json.loads(stored(web.harness.factory, web.account, monthly)[RECURRENCE_KEY]) == {
        "type": 2,
        "interval": 1,
        "day_of_month": 20,
    }
    bad = await web.post(
        "/calendar/event/new",
        event_form(fid, repeat="custom", rep_every="0", rep_unit="week"),
        htmx=True,
    )
    assert bad.status == 422 and "Repeat every 1 to 99." in await bad.text()


async def test_one_occurrence_is_an_exception_and_only_what_changed_is_written(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    mid = await create(web, fid, title="Weekly", repeat="weekly", location="Room 1")
    before = stored(web.harness.factory, web.account, mid)
    form = event_form(
        fid,
        title="Weekly (special)",
        start_time="11:00",
        end_time="12:00",
        scope="this",
        occ="20261027T090000Z",
        start_date="2026-10-27",
        end_date="2026-10-27",
        location="Room 1",
        repeat="weekly",
        change_number=before["change_number"],
    )
    assert (await web.post(f"/calendar/event/{mid}", form)).status == 303
    after = stored(web.harness.factory, web.account, mid)
    assert json.loads(after[EXCEPTIONS_KEY]) == {
        "20261027T090000Z": {
            "Subject": "Weekly (special)",
            "StartTime": "20261027T110000Z",
            "EndTime": "20261027T120000Z",
        }
    }
    # the series itself is as it was
    assert after["subject"] == "Weekly" and after[RECURRENCE_KEY] == before[RECURRENCE_KEY]
    assert after["eas:Calendar:StartTime"] == before["eas:Calendar:StartTime"]
    # a later change of the series' title reaches the other occurrences but not the edited one's own
    again = event_form(
        fid,
        title="Standup series",
        repeat="weekly",
        occ="20261103T090000Z",
        start_date="2026-11-03",
        end_date="2026-11-03",
        change_number=after["change_number"],
    )
    assert (await web.post(f"/calendar/event/{mid}", again)).status == 303
    final = stored(web.harness.factory, web.account, mid)
    assert final["subject"] == "Standup series" and EXCEPTIONS_KEY in final
    assert json.loads(final[EXCEPTIONS_KEY])["20261027T090000Z"]["Subject"] == "Weekly (special)"


async def test_all_events_edited_from_a_later_occurrence_moves_the_series_by_that_many_days(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    mid = await create(
        web, fid, title="Weekly", repeat="weekly", start_date="2026-10-19", end_date="2026-10-19"
    )
    before = stored(web.harness.factory, web.account, mid)
    # opened on the 26th (a Monday), moved to Wednesday 28th at 10:00-11:30
    form = event_form(
        fid,
        title="Weekly",
        repeat="weekly",
        occ="20261026T090000Z",
        start_date="2026-10-28",
        end_date="2026-10-28",
        start_time="10:00",
        end_time="11:30",
        change_number=before["change_number"],
    )
    assert (await web.post(f"/calendar/event/{mid}", form)).status == 303
    after = stored(web.harness.factory, web.account, mid)
    # the first occurrence moved from Monday 19th 09:00 BST to Wednesday 21st 10:00 BST
    assert after["eas:Calendar:StartTime"] == "20261021T090000Z"
    assert after["eas:Calendar:EndTime"] == "20261021T103000Z"
    assert json.loads(after[RECURRENCE_KEY])["day_of_week"] == 1 << 3  # Wednesday now


async def test_editing_the_series_keeps_its_exceptions_unless_the_series_changed(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    mid = await create(
        web, fid, title="Weekly", repeat="weekly", start_date="2026-10-19", end_date="2026-10-19"
    )
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    await web.post(
        f"/calendar/event/{mid}",
        event_form(
            fid,
            title="Special",
            scope="this",
            repeat="weekly",
            occ="20261026T090000Z",
            start_date="2026-10-26",
            end_date="2026-10-26",
            change_number=cn,
        ),
    )
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    # a new end only cuts the series: the edit before the cut stays
    cut = event_form(
        fid,
        title="Weekly",
        repeat="custom",
        rep_every="1",
        rep_unit="week",
        rep_ends="count",
        rep_count="5",
        occ="20261026T090000Z",
        start_date="2026-10-26",
        end_date="2026-10-26",
        change_number=cn,
    )
    assert (await web.post(f"/calendar/event/{mid}", {**cut, "rep_days": "1"})).status == 303
    kept = stored(web.harness.factory, web.account, mid)
    assert "20261026T090000Z" in json.loads(kept[EXCEPTIONS_KEY])
    # a rewritten pattern renames every occurrence: the edits go
    rewritten = event_form(
        fid,
        title="Weekly",
        repeat="daily",
        occ="20261026T090000Z",
        start_date="2026-10-26",
        end_date="2026-10-26",
        change_number=kept["change_number"],
    )
    assert (await web.post(f"/calendar/event/{mid}", rewritten)).status == 303
    assert EXCEPTIONS_KEY not in stored(web.harness.factory, web.account, mid)
    # never: the pattern goes too
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    never = event_form(
        fid,
        title="Once",
        repeat="never",
        occ="20261026T090000Z",
        start_date="2026-10-26",
        end_date="2026-10-26",
        change_number=cn,
    )
    assert (await web.post(f"/calendar/event/{mid}", never)).status == 303
    assert RECURRENCE_KEY not in stored(web.harness.factory, web.account, mid)


async def test_moving_an_event_to_another_calendar_gives_it_a_new_id(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    with session_scope(web.harness.factory) as session:
        made = create_calendar(session, web.account.mailbox_id, web.account.user_id, "Work", "blue")
        assert made.fid is not None
        work = made.fid
    mid = await create(web, fid, title="Standup")
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    response = await web.post(f"/calendar/event/{mid}", event_form(work, change_number=cn))
    assert response.status == 303
    new_mid = mid_of(response.headers["Location"])
    assert new_mid != mid
    assert (await web.get(f"/calendar/event/{mid}")).status == 404
    assert (await web.get(f"/calendar/event/{new_mid}")).status == 200
    page = await web.page(f"/calendar/event/{new_mid}")
    assert "cal-blue" in " ".join(e.get("class", "") for e in by_class(page, "cal-event"))


async def test_deleting_moves_the_event_to_deleted_items_with_a_new_id(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    mid = await create(web, fid, title="Standup")
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    confirm = await web.page(f"/calendar/event/{mid}/delete")
    assert texts(confirm, "cal-panel-title") == ["Delete Event"]
    assert texts(confirm, "dialog-button")[:2] == ["Delete Event", "Cancel"]
    response = await web.post(
        f"/calendar/event/{mid}/delete",
        {"change_number": cn, "scope": "all", "view": "week", "date": "2026-10-20"},
    )
    assert response.status == 303 and "event=" not in response.headers["Location"]
    assert (await web.get(f"/calendar/event/{mid}")).status == 404
    with session_scope(web.harness.factory) as session:
        deleted = folder_by_role(session, web.account.mailbox_id, SpecialFolder.DELETED)
        assert deleted is not None
        titles = [
            i.subject for i in session.scalars(select(Item).where(Item.folder_id == deleted.id))
        ]
    assert titles == ["Standup"]


async def test_deleting_one_occurrence_is_a_deleted_exception_and_all_events_removes_the_series(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    mid = await create(
        web, fid, title="Weekly", repeat="weekly", start_date="2026-10-19", end_date="2026-10-19"
    )
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    page = await web.page(f"/calendar/event/{mid}/delete?occ=20261026T090000Z")
    assert texts(page, "dialog-button")[:3] == [
        "Delete This Event Only",
        "Delete All Events",
        "Cancel",
    ]
    done = await web.post(
        f"/calendar/event/{mid}/delete",
        {
            "change_number": cn,
            "scope": "this",
            "occ": "20261026T090000Z",
            "view": "week",
            "date": "2026-10-26",
        },
    )
    assert done.status == 303
    bag = stored(web.harness.factory, web.account, mid)
    assert json.loads(bag[EXCEPTIONS_KEY]) == {"20261026T090000Z": {"Deleted": True}}
    assert (await web.get(f"/calendar/event/{mid}?occ=20261026T090000Z")).status == 404
    assert (await web.get(f"/calendar/event/{mid}?occ=20261102T090000Z")).status == 200
    stale = await web.post(
        f"/calendar/event/{mid}/delete", {"change_number": cn, "scope": "all"}, htmx=True
    )
    assert stale.status == 409 and (await web.get(f"/calendar/event/{mid}")).status == 200
    gone = await web.post(
        f"/calendar/event/{mid}/delete",
        {
            "change_number": stored(web.harness.factory, web.account, mid)["change_number"],
            "scope": "all",
        },
    )
    assert gone.status == 303 and (await web.get(f"/calendar/event/{mid}")).status == 404


async def test_a_meeting_opens_in_the_editor_and_a_change_asks_before_it_mails(
    make_web: WebFactory,
) -> None:
    """A meeting opens in the editor, but nothing is mailed (or saved)
    until the person has said Send. The full cases are in ``test_meetings.py``."""
    web, fid = await start(make_web)
    bob = add_user(web.harness.factory, "bob@example.invalid", "Bob")
    mine = save(
        web.harness.factory,
        web.account,
        timed("Planning", date(2026, 10, 21), time(14), time(15), fid=fid),
    )
    invite(web.harness.factory, web.account, mine.mid, bob)
    cn = stored(web.harness.factory, web.account, mine.mid)["change_number"]
    page = await web.page(f"/calendar/event/{mine.mid}")
    assert texts(page, "cal-locked") == []
    assert [a for a in page.xpath("//a") if a.text_content().strip() == "Edit"]
    edit = await web.page(f"/calendar/event/{mine.mid}/edit")
    assert edit.xpath("//form[contains(@class,'event-form')]")
    asked = await web.post(
        f"/calendar/event/{mine.mid}",
        event_form(
            fid,
            title="Renamed",
            start_date="2026-10-21",
            end_date="2026-10-21",
            start_time="14:00",
            end_time="15:00",
            change_number=cn,
        ),
        htmx=True,
    )
    assert asked.status == 200 and "Send update to 1 invitee?" in await asked.text()
    assert stored(web.harness.factory, web.account, mine.mid)["subject"] == "Planning"
    deleted = await web.post(
        f"/calendar/event/{mine.mid}/delete", {"change_number": cn, "scope": "all"}, htmx=True
    )
    assert deleted.status == 200 and "Send update to 1 invitee?" in await deleted.text()
    assert (await web.get(f"/calendar/event/{mine.mid}")).status == 200
    # no invitation went out beyond the one made above
    with session_scope(web.harness.factory) as session:
        count = len(
            list(
                session.scalars(
                    select(Item).where(
                        Item.message_class.startswith("IPM.Schedule.Meeting"),
                        Item.mailbox_id == bob.mailbox_id,
                    )
                )
            )
        )
    assert count == 1


def _meeting_requests_in(web: CalendarWeb, who: Account) -> int:
    with session_scope(web.harness.factory) as session:
        return len(
            list(
                session.scalars(
                    select(Item).where(
                        Item.message_class.startswith("IPM.Schedule.Meeting"),
                        Item.mailbox_id == who.mailbox_id,
                    )
                )
            )
        )


async def test_cancel_on_send_update_returns_to_the_editor_with_every_typed_value(
    make_web: WebFactory,
) -> None:
    """The organizer edits a meeting, Save asks "Send update to 1 invitee?"; Cancel must bring the
    editor back with what was typed (it used to close the panel and lose the edit). Nothing is
    written and nothing is mailed; Send afterwards still saves."""
    web, fid = await start(make_web)
    bob = add_user(web.harness.factory, "bob@example.invalid", "Bob")
    mine = save(
        web.harness.factory,
        web.account,
        timed("Planning", date(2026, 10, 21), time(14), time(15), fid=fid),
    )
    invite(web.harness.factory, web.account, mine.mid, bob)
    cn = stored(web.harness.factory, web.account, mine.mid)["change_number"]
    edit = event_form(
        fid,
        title="Renamed",
        location="Room 4",
        notes="typed notes",
        start_date="2026-10-21",
        end_date="2026-10-21",
        start_time="14:00",
        end_time="15:30",
        change_number=cn,
    )
    asked = await web.post(f"/calendar/event/{mine.mid}", edit, htmx=True)
    tree = parse(await asked.text())
    assert asked.status == 200 and texts(tree, "cal-confirm-title") == ["Send update to 1 invitee?"]
    (cancel,) = tree.xpath("//div[contains(@class,'cal-confirm')]//button[@name='cancel_update']")
    assert cancel.text_content() == "Cancel" and cancel.get("type") == "submit"
    assert tree.xpath("//button[@name='send_update'][@value='1']")
    # typing goes on in no field: a second address went into the title, and Enter sent it to Bob
    assert tree.xpath("//*[@autofocus]/@class") == ["cal-confirm"]

    requests_before = _meeting_requests_in(web, bob)
    before = stored(web.harness.factory, web.account, mine.mid)
    back = await web.post(f"/calendar/event/{mine.mid}", {**edit, "cancel_update": "1"}, htmx=True)
    tree = parse(await back.text())
    assert back.status == 200 and back.headers["HX-Retarget"] == "#event-panel"
    assert not tree.xpath("//*[contains(@class,'cal-confirm')]")  # the question is gone
    assert tree.xpath("//*[@autofocus]/@name") == ["title"]
    assert texts(tree, "cal-panel-title") == ["Edit Event"]
    typed = {
        name: tree.xpath(f"//form[contains(@class,'event-form')]//*[@name='{name}']")[0]
        for name in ("title", "location", "start_time", "end_time", "notes")
    }
    assert typed["title"].get("value") == "Renamed"
    assert typed["location"].get("value") == "Room 4"
    assert typed["start_time"].get("value") == "14:00" and typed["end_time"].get("value") == "15:30"
    assert typed["notes"].text_content().strip() == "typed notes"
    assert tree.xpath("//button[contains(@class,'cal-save')]")  # Save and Cancel are back
    assert stored(web.harness.factory, web.account, mine.mid) == before
    assert _meeting_requests_in(web, bob) == requests_before

    sent = await web.post(f"/calendar/event/{mine.mid}", {**edit, "send_update": "1"}, htmx=True)
    assert sent.status in (200, 303)
    assert stored(web.harness.factory, web.account, mine.mid)["subject"] == "Renamed"


async def test_an_attendees_copy_cannot_be_edited_but_can_be_removed(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    bob = add_user(web.harness.factory, "bob@example.invalid", "Bob")
    theirs = save(
        web.harness.factory,
        bob,
        timed("Sync", date(2026, 10, 21), time(14), time(15), fid=_fid(web, bob)),
    )
    invite(web.harness.factory, bob, theirs.mid, web.account)
    page = await web.page("/calendar?view=week&date=2026-10-21")
    (event,) = [a for a in by_class(page, "cal-event") if "Sync" in a.text_content()]
    mine = int((event.get("data-event") or "0").split(":")[0])
    detail = await web.page(f"/calendar/event/{mine}")
    assert "Only the organizer can change this meeting." in texts(detail, "cal-locked")
    cn = stored(web.harness.factory, web.account, mine)["change_number"]
    blocked = await web.post(
        f"/calendar/event/{mine}", event_form(fid, change_number=cn), htmx=True
    )
    assert blocked.status == 422
    removed = await web.post(
        f"/calendar/event/{mine}/delete", {"change_number": cn, "scope": "all"}
    )
    assert removed.status == 303 and (await web.get(f"/calendar/event/{mine}")).status == 404


def _fid(web: CalendarWeb, who) -> int:  # noqa: ANN001
    with session_scope(web.harness.factory) as session:
        return default_fid(session, who)


async def test_a_post_needs_the_origin_and_the_csrf_token(make_web: WebFactory) -> None:
    web, fid = await start(make_web)
    for headers in ({}, {"Origin": "https://evil.example", "X-CSRF-Token": web.token}):
        response = await web.client.post(
            "/calendar/event/new", data=event_form(fid), headers=headers, allow_redirects=False
        )
        assert response.status == 403
    with session_scope(web.harness.factory) as session:
        assert (
            session.scalars(select(Item).where(Item.message_class == "IPM.Appointment")).first()
            is None
        )


async def test_an_event_turned_all_day_loses_its_zone_and_one_turned_timed_gets_one(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    mid = await create(web, fid, title="Flexible")
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    all_day = event_form(
        fid,
        title="Flexible",
        all_day="1",
        start_time="",
        end_time="",
        end_date="2026-10-21",
        change_number=cn,
    )
    assert (await web.post(f"/calendar/event/{mid}", all_day)).status == 303
    bag = stored(web.harness.factory, web.account, mid)
    assert bag["eas:Calendar:AllDayEvent"] == "1" and "eas:Calendar:Timezone" not in bag
    assert (bag["eas:Calendar:StartTime"], bag["eas:Calendar:EndTime"]) == (
        "20261020T000000Z",
        "20261022T000000Z",
    )
    timed_again = event_form(
        fid,
        title="Flexible",
        start_time="13:00",
        end_time="14:00",
        change_number=bag["change_number"],
        zone="America/New_York",
    )
    assert (await web.post(f"/calendar/event/{mid}", timed_again)).status == 303
    bag = stored(web.harness.factory, web.account, mid)
    assert (
        bag["eas:Calendar:AllDayEvent"] == "0"
        and bag["eas:Calendar:StartTime"] == "20261020T170000Z"
    )
    assert bag["eas:Calendar:Timezone"]


async def test_an_all_day_series_edited_from_a_later_day_moves_by_that_many_days(
    make_web: WebFactory,
) -> None:
    web, fid = await start(make_web)
    mid = await create(
        web,
        fid,
        title="Birthday-ish",
        all_day="1",
        start_time="",
        end_time="",
        repeat="weekly",
        start_date="2026-10-19",
        end_date="2026-10-19",
    )
    before = stored(web.harness.factory, web.account, mid)
    assert before["eas:Calendar:StartTime"] == "20261019T000000Z"
    form = event_form(
        fid,
        title="Birthday-ish",
        all_day="1",
        start_time="",
        end_time="",
        repeat="weekly",
        occ="20261026T000000Z",
        start_date="2026-10-28",
        end_date="2026-10-28",
        change_number=before["change_number"],
    )
    assert (await web.post(f"/calendar/event/{mid}", form)).status == 303
    after = stored(web.harness.factory, web.account, mid)
    assert after["eas:Calendar:StartTime"] == "20261021T000000Z"  # two days on
    assert after["eas:Calendar:EndTime"] == "20261022T000000Z"
    assert json.loads(after[RECURRENCE_KEY])["day_of_week"] == 1 << 3
