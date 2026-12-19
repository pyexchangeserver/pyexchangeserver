"""Calendars: create, rename, colour, hide, delete (the default refuses); settings."""

from __future__ import annotations

from datetime import UTC, date, datetime, time

import pytest
from sqlalchemy import select

from pyexchangeserver import meetings
from pyexchangeserver.store import Folder, Item, SpecialFolder, session_scope
from pyexchangeserver.web.apps.calendar import routes as calendar_routes
from pyexchangeserver.web.apps.calendar.model import calendars_of
from pyexchangeserver.web.core.prefs import get_prefs, shared_prefs

from ..harness import WebFactory
from ..helpers import assert_clean_markup, assert_cross_mailbox_404
from .support import (
    CalendarWeb,
    add_user,
    by_class,
    calendar_web,
    default_fid,
    event_form,
    save,
    texts,
    timed,
)

NOW = datetime(2026, 10, 20, 11, 25, tzinfo=UTC)
RETURN = "/calendar?view=week&date=2026-10-20"


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calendar_routes, "utc_now", lambda: NOW)
    # "has this meeting already happened?" reads the clock of the meetings module
    monkeypatch.setattr(meetings, "_now", lambda: NOW)


def calendars(web: CalendarWeb):
    with session_scope(web.harness.factory) as session:
        return calendars_of(session, web.account.mailbox_id, web.account.user_id)


async def add(web: CalendarWeb, name: str, colour: str = "blue") -> int:
    response = await web.post(
        "/calendar/calendars", {"name": name, "colour": colour, "return_to": RETURN}
    )
    assert response.status == 303, await response.text()
    cleaned = " ".join(name.split())
    return next(c.fid for c in calendars(web) if c.name == cleaned)


async def test_a_new_calendar_is_a_folder_with_a_colour(make_web: WebFactory) -> None:
    web = await calendar_web(make_web)
    fid = await add(web, "  Work   stuff ", "purple")
    (home, work) = calendars(web)
    assert (home.name, home.colour, home.is_default) == ("Calendar", "red", True)
    assert (work.fid, work.name, work.colour, work.visible, work.is_default) == (
        fid,
        "Work stuff",
        "purple",
        True,
        False,
    )
    with session_scope(web.harness.factory) as session:
        folder = session.scalar(select(Folder).where(Folder.fid == fid))
        assert folder is not None and folder.folder_class == "IPF.Appointment"
        assert folder.special_role is None
    page = await web.page(RETURN)
    assert texts(page, "cal-row-name") == ["Calendar", "Work stuff"]
    assert "cal-purple" in by_class(page, "cal-check")[1].get("class", "")


async def test_the_sidebar_form_asks_for_a_name_and_one_of_seven_colours(
    make_web: WebFactory,
) -> None:
    web = await calendar_web(make_web)
    page = await web.page(f"{RETURN}&new_calendar=1")
    assert page.xpath("//form[contains(@class,'cal-inline-form')]//input[@name='name']")
    assert page.xpath("//input[@type='radio'][@name='colour']/@value") == [
        "red",
        "orange",
        "yellow",
        "green",
        "blue",
        "purple",
        "brown",
    ]
    assert_clean_markup(await (await web.get(f"{RETURN}&new_calendar=1")).text())


async def test_a_bad_calendar_name_or_colour_is_refused_in_the_form(make_web: WebFactory) -> None:
    web = await calendar_web(make_web)
    for fields, message in [
        ({"name": "  ", "colour": "red"}, "Enter a name for the calendar."),
        ({"name": "x" * 65, "colour": "red"}, "A calendar name is at most 64 characters."),
        ({"name": "Work", "colour": "pink"}, "Choose one of the seven colours."),
        (
            {"name": "calendar", "colour": "red"},
            "A calendar or folder with that name already exists.",
        ),
        ({"name": "INBOX", "colour": "red"}, "A calendar or folder with that name already exists."),
    ]:
        response = await web.post("/calendar/calendars", {**fields, "return_to": RETURN})
        assert response.status == 422, fields
        assert message in await response.text()
    assert len(calendars(web)) == 1


async def test_rename_and_recolour(make_web: WebFactory) -> None:
    web = await calendar_web(make_web)
    fid = await add(web, "Work", "blue")
    done = await web.post(
        f"/calendar/calendars/{fid}", {"name": "Office", "colour": "green", "return_to": RETURN}
    )
    assert done.status == 303
    work = calendars(web)[1]
    assert (work.name, work.colour) == ("Office", "green")
    dup = await web.post(
        f"/calendar/calendars/{fid}", {"name": "Calendar", "colour": "green", "return_to": RETURN}
    )
    assert dup.status == 422 and calendars(web)[1].name == "Office"
    edit_form = await web.page(f"{RETURN}&edit_calendar={fid}")
    assert edit_form.xpath("//input[@name='name']/@value") == ["Office"]
    assert edit_form.xpath("//input[@type='radio'][@checked]/@value") == ["green"]
    # the default calendar may be renamed (Exchange knows it by role, not by name)
    default = calendars(web)[0].fid
    assert (
        await web.post(
            f"/calendar/calendars/{default}", {"name": "Home", "colour": "red", "return_to": RETURN}
        )
    ).status == 303
    assert calendars(web)[0].name == "Home"


async def test_showing_and_hiding_a_calendar(make_web: WebFactory) -> None:
    web = await calendar_web(make_web)
    fid = await add(web, "Work", "blue")
    with session_scope(web.harness.factory) as session:
        home = default_fid(session, web.account)
    save(
        web.harness.factory,
        web.account,
        timed("Home thing", date(2026, 10, 20), time(9), time(10), fid=home),
    )
    save(
        web.harness.factory,
        web.account,
        timed("Work thing", date(2026, 10, 20), time(11), time(12), fid=fid),
    )
    page = await web.page(RETURN)
    assert sorted(texts(page, "cal-event-title")) == ["Home thing", "Work thing"]
    hide = await web.post(
        f"/calendar/calendars/{fid}/visibility", {"visible": "0", "return_to": RETURN}
    )
    assert hide.status == 303
    page = await web.page(RETURN)
    assert texts(page, "cal-event-title") == ["Home thing"]
    assert [b.get("aria-pressed") for b in by_class(page, "cal-check")] == ["true", "false"]
    shown = await web.post(
        f"/calendar/calendars/{fid}/visibility", {"visible": "1", "return_to": RETURN}, htmx=True
    )
    text = await shown.text()
    assert shown.status == 200 and 'id="cal-pane"' in text and "Work thing" in text
    with session_scope(web.harness.factory) as session:
        stored = get_prefs(session, web.account.user_id, "calendar.")
    assert stored[f"calendar.colour.{fid}"] == "blue" and stored[f"calendar.visible.{fid}"] == "1"


async def test_deleting_a_calendar_deletes_its_events_and_the_default_refuses(
    make_web: WebFactory,
) -> None:
    web = await calendar_web(make_web)
    fid = await add(web, "Work", "blue")
    save(
        web.harness.factory,
        web.account,
        timed("Work thing", date(2026, 10, 20), time(11), time(12), fid=fid),
    )
    ask = await web.page(f"/calendar/calendars/{fid}/delete")
    assert texts(ask, "dialog-card")[0].startswith("Delete “Work”?This also deletes its 1 event.")
    done = await web.post(f"/calendar/calendars/{fid}/delete", {"return_to": RETURN})
    assert done.status == 303
    assert [c.name for c in calendars(web)] == ["Calendar"]
    with session_scope(web.harness.factory) as session:
        assert session.scalars(select(Item).where(Item.subject == "Work thing")).first() is None
        assert not [
            k for k in get_prefs(session, web.account.user_id, "calendar.") if str(fid) in k
        ]
    default = calendars(web)[0].fid
    sorry = await web.get(f"/calendar/calendars/{default}/delete")
    assert "Can’t Delete This Calendar" in await sorry.text()
    refused = await web.post(f"/calendar/calendars/{default}/delete", {"return_to": RETURN})
    assert (
        refused.status == 409 and "The default calendar cannot be deleted." in await refused.text()
    )
    assert [c.name for c in calendars(web)] == ["Calendar"]


async def test_another_mailboxs_calendar_is_a_plain_404(make_web: WebFactory) -> None:
    web = await calendar_web(make_web)
    bob = add_user(web.harness.factory, "bob@example.invalid", "Bob")
    for n in range(4):
        with session_scope(web.harness.factory) as session:
            from pyexchangeserver.web.apps.calendar.calendars import create_calendar

            made = create_calendar(session, bob.mailbox_id, bob.user_id, f"Bob {n}", "red")
            assert made.fid is not None
            foreign = made.fid
    headers = {"Origin": web.harness.config.web_origin or "", "X-CSRF-Token": web.token}
    await assert_cross_mailbox_404(
        web.client, f"/calendar/calendars/{foreign}/delete", "/calendar/calendars/999999/delete"
    )
    for path in ("", "/visibility", "/delete"):
        await assert_cross_mailbox_404(
            web.client,
            f"/calendar/calendars/{foreign}{path}",
            f"/calendar/calendars/999999{path}",
            method="POST",
            headers=headers,
            data={"name": "x", "colour": "red", "visible": "0", "return_to": RETURN},
        )
    assert len(calendars(web)) == 1
    with session_scope(web.harness.factory) as session:
        assert len(calendars_of(session, bob.mailbox_id, bob.user_id)) == 5


async def test_a_new_event_can_go_to_another_calendar(make_web: WebFactory) -> None:
    web = await calendar_web(make_web)
    fid = await add(web, "Work", "blue")
    created = await web.post("/calendar/event/new", event_form(fid, title="At work"))
    assert created.status == 303
    page = await web.page(RETURN)
    (event,) = by_class(page, "cal-event")
    assert "cal-blue" in event.get("class", "")


async def test_settings_change_the_week_the_clock_and_the_zone(make_web: WebFactory) -> None:
    web = await calendar_web(make_web)
    page = await web.page("/calendar/settings")
    assert [
        a.text_content().strip()
        for a in page.xpath(
            "//nav[contains(@class,'sheet-nav')]//a[contains(@class,'sheet-section')]"
        )
    ] == [
        "Week start",
        "Time",
        "Events",
    ]
    assert page.xpath("//select[@name='week_start']/option[@selected]/@value") == ["0"]
    assert page.xpath('//a[@href="/settings#regional"]')
    formats = await web.page("/calendar/settings?section=formats")
    assert formats.xpath('//a[@href="/settings#regional"]')
    assert formats.xpath('//select[@name="clock"]/option/text()') == [
        "12-hour (2:30 PM)",
        "24-hour (14:30)",
    ]
    assert (
        await web.post("/calendar/settings", {"section": "appearance", "week_start": "1"})
    ).status == 303
    assert (
        await web.post(
            "/calendar/settings", {"section": "formats", "clock": "24", "timezone": "Asia/Tokyo"}
        )
    ).status == 303
    with session_scope(web.harness.factory) as session:
        prefs = shared_prefs(session, web.account.user_id)
    assert (prefs.week_start, prefs.clock, prefs.timezone) == (1, "24", "Asia/Tokyo")
    page = await web.page("/calendar?view=week&date=2026-10-20")
    assert texts(page, "cal-day-head")[0] == "19 Mon"
    assert texts(page, "cal-hour-label")[13] == "13:00"
    bad = await web.post(
        "/calendar/settings", {"section": "formats", "clock": "24", "timezone": "Mars/Olympus"}
    )
    assert bad.status == 422 and "That time zone is not known." in await bad.text()
    bad = await web.post("/calendar/settings", {"section": "appearance", "week_start": "3"})
    assert bad.status == 422


async def test_the_default_calendar_and_alert_are_used_for_new_events(make_web: WebFactory) -> None:
    web = await calendar_web(make_web)
    fid = await add(web, "Work", "blue")
    done = await web.post(
        "/calendar/settings",
        {"section": "events", "default_calendar": str(fid), "default_alert": "30"},
    )
    assert done.status == 303
    page = await web.page("/calendar/event/new?date=2026-10-27")
    assert page.xpath("//select[@name='calendar']/option[@selected]/@value") == [str(fid)]
    assert page.xpath("//select[@name='alert']/option[@selected]/@value") == ["30"]
    wrong = await web.post(
        "/calendar/settings",
        {"section": "events", "default_calendar": "999999", "default_alert": "none"},
    )
    assert wrong.status == 422


async def test_a_calendar_holding_a_built_in_folder_is_refused_and_a_plain_one_still_goes(
    make_web: WebFactory,
) -> None:
    """Deleting a calendar took a built-in folder (here Drafts) below it with it."""
    web = await calendar_web(make_web)
    holder = await add(web, "Holder", "blue")
    plain = await add(web, "Plain", "red")
    with session_scope(web.harness.factory) as session:
        drafts = session.scalar(select(Folder).where(Folder.special_role == SpecialFolder.DRAFTS))
        assert drafts is not None
        drafts.parent_fid = holder
    refused = await web.post(f"/calendar/calendars/{holder}/delete", {"return_to": RETURN})
    assert refused.status == 409
    assert "This folder holds a folder that cannot be deleted." in await refused.text()
    with session_scope(web.harness.factory) as session:
        assert session.scalar(select(Folder).where(Folder.fid == holder)) is not None
        drafts = session.scalar(select(Folder).where(Folder.special_role == SpecialFolder.DRAFTS))
        assert drafts is not None and drafts.parent_fid == holder
    assert {c.fid for c in calendars(web)} >= {holder, plain}
    done = await web.post(f"/calendar/calendars/{plain}/delete", {"return_to": RETURN})
    assert done.status == 303
    assert plain not in {c.fid for c in calendars(web)}
