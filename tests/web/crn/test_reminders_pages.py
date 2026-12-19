"""Reminders pages and gestures (handler tests)."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select

from pyexchangeserver.store import Folder, SpecialFolder, session_scope
from pyexchangeserver.web.apps.reminders import model as m
from pyexchangeserver.web.core.prefs import set_pref

from ..harness import ORIGIN, WebFactory, WebHarness
from ..helpers import (
    assert_clean_markup,
    assert_cross_mailbox_404,
    assert_live_panes_ask_with_since,
    parse,
)
from .web_helpers import box_of, browser_of, uid

LONDON = ZoneInfo("Europe/London")


def _today() -> date:
    return m.today_in(LONDON)


def _make(harness: WebHarness, title: str, **fields) -> m.Reminder:  # noqa: ANN003
    box = box_of(harness)
    saved = box.write(m.create_reminder, LONDON, m.ReminderInput(title=title, **fields))
    assert saved.reminder is not None, saved.errors
    return saved.reminder


def _cn(harness: WebHarness, mid: int) -> str:
    """The change number the tick form of this reminder carries right now."""
    page = box_of(harness).read(lambda s, mb: m.reminders_page(s, mb, uid(harness), LONDON))
    return str(next(r for r in page.reminders if r.mid == mid).change_number)


def _user_in_london(harness: WebHarness) -> None:
    with session_scope(harness.factory) as session:
        set_pref(session, uid(harness), "timezone", "Europe/London")


async def test_the_page_has_smart_lists_with_counts_my_lists_and_add_list(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    _user_in_london(harness)
    today = _today().isoformat()
    _make(harness, "Overdue", due_date=(_today().replace(year=_today().year - 1)).isoformat())
    _make(harness, "Today", due_date=today)
    _make(harness, "Someday")
    box_of(harness).write(lambda s, mb: m.create_list(s, mb, uid(harness), "Shopping", "green"))
    text = await (await harness.client.get("/reminders?list=all")).text()
    assert_clean_markup(text)
    tree = parse(text)
    assert [e.get("id") for e in tree.xpath('//div[contains(@class,"panes")]/*')] == [
        "pane-sidebar",
        "pane-main",
    ]
    smart = tree.xpath('//ul[contains(@class,"smart-lists")]/li/a')
    assert [
        (
            a.xpath("string(span[@class='sidebar-item-label'])"),
            a.xpath("string(span[@class='sidebar-item-count'])"),
        )
        for a in smart
    ] == [
        ("Today", "2"),
        ("Scheduled", "2"),
        ("All", "3"),
        ("Completed", "0"),
    ]
    sidebar = tree.xpath('//nav[@id="pane-sidebar"]')[0].text_content()
    assert "My Lists" in sidebar and "Shopping" in sidebar and "Add List" in sidebar
    assert tree.xpath('//nav[@id="pane-sidebar"]//a[@href="/settings#regional"]')
    assert tree.xpath('//section[@id="pane-main"]//a[@href="#pane-sidebar"]')
    assert tree.xpath('//form[@data-quick-add]//button[@type="submit"]')
    assert tree.xpath('//h2[@class="reminder-section-title"]/text()') == [
        "Overdue",
        "Due today",
        "No due date",
    ]
    assert tree.xpath('//h1[@class="list-title"]/text()') == ["All"]
    titles = [t.text for t in tree.xpath('//span[@class="reminder-title"]')]
    assert titles == ["Overdue", "Today", "Someday"]
    assert tree.xpath('//span[@class="due overdue"]') and tree.xpath('//input[@name="title"]')


async def test_a_list_page_shows_its_colour_and_hides_completed_until_asked(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    box = box_of(harness)
    created = box.write(lambda s, mb: m.create_list(s, mb, uid(harness), "Shopping", "green"))
    milk = _make(harness, "Milk", list_fid=created.fid)
    _make(harness, "Bread", list_fid=created.fid)
    box.write(m.set_completed, LONDON, milk.mid, True)
    browser = await browser_of(harness)
    page = parse(await (await browser.get(f"/reminders?list={created.fid}")).text())
    assert page.xpath('//div[contains(@class,"reminders-live")][contains(@class,"list-green")]')
    assert [t.text for t in page.xpath('//span[@class="reminder-title"]')] == ["Bread"]
    shown = parse(await (await browser.get(f"/reminders?list={created.fid}&completed=1")).text())
    # A refresh replaces both the sidebar and the list. Search must keep its cursor and scope.
    search = shown.xpath('//form[@role="search"][@action="/reminders"]')[0]
    assert search.get("hx-target") == "#reminders-live"
    assert not search.xpath('ancestor::*[@id="reminders-live" or @id="pane-sidebar"]')
    assert search.xpath('.//input[@name="list"]/@value') == [str(created.fid)]
    assert search.xpath('.//input[@name="completed"]/@value') == ["1"]
    assert "Shopping" in shown.xpath('//*[@id="quick-target"]')[0].text_content()
    assert [t.text for t in shown.xpath('//span[@class="reminder-title"]')] == ["Bread", "Milk"]
    assert shown.xpath('//li[contains(@class,"is-done")]')
    done = parse(await (await browser.get("/reminders?list=completed")).text())
    assert [t.text for t in done.xpath('//span[@class="reminder-title"]')] == ["Milk"]
    nothing = await browser.get("/reminders?list=999999")  # an unknown list reads as Today
    assert nothing.status == 200 and "Today" in await nothing.text()


async def test_the_tick_form_carries_the_version_it_was_made_on(make_web: WebFactory) -> None:
    harness = await make_web()
    made = _make(harness, "Bins", due_date=_today().isoformat(), repeat="weekly")
    text = await (await harness.client.get("/reminders?list=all")).text()
    form = parse(text).xpath('//form[contains(@class,"complete-form")]')[0]
    assert form.xpath("string(input[@name='cn']/@value)") == _cn(harness, made.mid)


async def test_a_double_click_on_the_tick_completes_one_occurrence_not_two(
    make_web: WebFactory,
) -> None:
    """The second POST of a double click (htmx queues it) carries the version the form was
    rendered with; it used to complete the NEXT occurrence of a repeating reminder too, silently
    skipping it on the iPhone and the Mac. Now it is refused and the list refreshes."""
    harness = await make_web()
    _user_in_london(harness)
    box = box_of(harness)
    made = _make(harness, "Bins", due_date=_today().isoformat(), repeat="weekly")
    browser = await browser_of(harness)
    form = {"complete": "1", "list": "all", "cn": _cn(harness, made.mid)}
    first = await browser.post(f"/reminders/r/{made.mid}/complete", form, htmx=True)
    second = await browser.post(f"/reminders/r/{made.mid}/complete", form, htmx=True)
    assert first.status == 204
    assert second.status == 409 and second.headers["HX-Trigger"] == "reminders-changed"
    page = box.read(lambda s, mb: m.reminders_page(s, mb, uid(harness), LONDON))
    finished = [r for r in page.reminders if r.complete]
    series = next(r for r in page.reminders if r.mid == made.mid)
    assert len(finished) == 1, f"{len(finished)} occurrences completed by one tick"
    assert series.due is not None and (series.due.day - _today()).days == 7
    # the refreshed form carries the new version, and ticking again is the next occurrence
    third = await browser.post(
        f"/reminders/r/{made.mid}/complete", {**form, "cn": _cn(harness, made.mid)}, htmx=True
    )
    assert third.status == 204


async def test_a_tick_without_a_version_or_on_an_old_one_changes_nothing(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    box = box_of(harness)
    made = _make(harness, "Pay bill", due_date=_today().isoformat())
    browser = await browser_of(harness)
    url = f"/reminders/r/{made.mid}/complete"
    for junk in ({}, {"cn": "junk"}, {"cn": "--5"}, {"cn": "9" * 5000}, {"cn": "1"}):
        answer = await browser.post(url, {"complete": "1", **junk}, htmx=True)
        assert answer.status == 409, junk
    plain = await browser.post(url, {"complete": "1", "list": "all"})  # no script: back to the list
    assert plain.status == 303 and plain.headers["Location"] == "/reminders?list=all"
    page = box.read(lambda s, mb: m.reminders_page(s, mb, uid(harness), LONDON))
    assert not next(r for r in page.reminders if r.mid == made.mid).complete


async def test_quick_add_adds_to_the_open_list_and_today_means_due_today(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    _user_in_london(harness)
    box = box_of(harness)
    created = box.write(lambda s, mb: m.create_list(s, mb, uid(harness), "Shopping", "green"))
    browser = await browser_of(harness)
    added = await browser.post(
        "/reminders/new", {"title": "Eggs", "list": str(created.fid)}, htmx=True
    )
    assert added.status == 204 and added.headers["HX-Trigger"] == "reminders-changed"
    await browser.post("/reminders/new", {"title": "Call Mum", "list": "today"}, htmx=True)
    await browser.post("/reminders/new", {"title": "Someday thing", "list": "all"}, htmx=True)
    plain = await browser.post("/reminders/new", {"title": "Plain", "list": "all"})
    assert plain.status == 303 and plain.headers["Location"] == "/reminders?list=all"
    empty = await browser.post("/reminders/new", {"title": "  ", "list": "all"}, htmx=True)
    assert empty.status == 422
    page = box.read(lambda s, mb: m.reminders_page(s, mb, uid(harness), LONDON))
    by_title = {r.title: r for r in page.reminders}
    assert by_title["Eggs"].fid == created.fid and by_title["Eggs"].due is None
    assert by_title["Call Mum"].due == m.Due(_today())
    assert by_title["Someday thing"].due is None and by_title["Someday thing"].fid != created.fid


async def test_ticking_off_moves_a_repeating_reminder_and_untick_restores(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    _user_in_london(harness)
    box = box_of(harness)
    plain = _make(harness, "Pay bill", due_date=_today().isoformat())
    weekly = _make(harness, "Bins", due_date=_today().isoformat(), repeat="weekly")
    browser = await browser_of(harness)
    done = await browser.post(
        f"/reminders/r/{plain.mid}/complete",
        {"complete": "1", "cn": _cn(harness, plain.mid)},
        htmx=True,
    )
    assert done.status == 204 and done.headers["HX-Trigger"] == "reminders-changed"
    await browser.post(
        f"/reminders/r/{weekly.mid}/complete",
        {"complete": "1", "cn": _cn(harness, weekly.mid)},
        htmx=True,
    )
    page = box.read(lambda s, mb: m.reminders_page(s, mb, uid(harness), LONDON))
    series = next(r for r in page.reminders if r.mid == weekly.mid)
    assert not series.complete and series.due is not None
    assert (series.due.day - _today()).days == 7
    assert sorted(r.title for r in page.reminders if r.complete) == ["Bins", "Pay bill"]
    await browser.post(
        f"/reminders/r/{plain.mid}/complete",
        {"complete": "0", "cn": _cn(harness, plain.mid)},
        htmx=True,
    )
    page = box.read(lambda s, mb: m.reminders_page(s, mb, uid(harness), LONDON))
    assert next(r for r in page.reminders if r.mid == plain.mid).complete is False
    plain_post = await browser.post(
        f"/reminders/r/{plain.mid}/complete",
        {"complete": "1", "list": "all", "cn": _cn(harness, plain.mid)},
    )
    assert plain_post.status == 303 and plain_post.headers["Location"] == "/reminders?list=all"


async def test_the_details_popover_shows_the_reference_fields(make_web: WebFactory) -> None:
    harness = await make_web()
    _user_in_london(harness)
    made = _make(
        harness,
        "Dentist",
        notes="Bring the form.",
        due_date=_today().isoformat(),
        due_time="09:30",
        priority=m.PRIORITY_HIGH,
        repeat="weekly",
    )
    browser = await browser_of(harness)
    fragment = await (
        await browser.get(f"/reminders/r/{made.mid}/edit?list=today", htmx=True)
    ).text()
    assert_clean_markup(fragment)
    tree = parse(fragment)
    assert "<html" not in fragment and tree.xpath('//h2[text()="Details"]')
    assert tree.xpath('//input[@name="title"]')[0].get("value") == "Dentist"
    assert tree.xpath('//textarea[@name="notes"]')[0].text == "Bring the form."
    assert "Remind me on a Day" in fragment
    assert tree.xpath('//input[@name="has_date"]')[0].get("checked") is not None
    assert tree.xpath('//input[@name="due_time"]')[0].get("value") == "09:30"
    assert tree.xpath('//input[@name="has_time"]')[0].get("checked") is not None
    priorities = tree.xpath('//select[@name="priority"]/option')
    assert [(o.get("value"), o.text) for o in priorities] == [
        ("1", "None"),
        ("0", "Low"),
        ("2", "High"),
    ]
    assert tree.xpath('//select[@name="priority"]/option[@selected]')[0].text == "High"
    assert [o.text for o in tree.xpath('//select[@name="list_fid"]/option')] == ["Tasks"]
    assert tree.xpath('//select[@name="repeat"]/option[@selected]')[0].text == "Every Week"
    buttons = [
        b.text_content().strip() for b in tree.xpath('//div[@class="popover-actions"]//button')
    ]
    assert buttons == ["Delete", "Cancel", "Save"]
    # without a due date the date rows start hidden
    bare = _make(harness, "Bare")
    hidden = parse(await (await browser.get(f"/reminders/r/{bare.mid}/edit", htmx=True)).text())
    assert hidden.xpath('//div[@class="date-rows"][@hidden]')


async def test_save_stores_the_form_moves_between_lists_and_reports_what_is_wrong(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    _user_in_london(harness)
    box = box_of(harness)
    other = box.write(lambda s, mb: m.create_list(s, mb, uid(harness), "Shopping", "green"))
    made = _make(harness, "Milk")
    browser = await browser_of(harness)
    form = {
        "cn": str(made.change_number),
        "title": "Oat milk",
        "notes": "Barista",
        "has_date": "1",
        "due_date": _today().isoformat(),
        "has_time": "1",
        "due_time": "08:15",
        "priority": "2",
        "repeat": "daily",
        "list_fid": str(other.fid),
        "list_scope": "all",
    }
    saved = await browser.post(f"/reminders/r/{made.mid}", form, htmx=True)
    assert saved.status == 200 and await saved.text() == ""  # an empty popover: it closes
    assert saved.headers["HX-Trigger"] == "reminders-changed"
    page = box.read(lambda s, mb: m.reminders_page(s, mb, uid(harness), LONDON))
    (reminder,) = page.reminders
    assert (reminder.title, reminder.fid, reminder.priority, reminder.repeat) == (
        "Oat milk",
        other.fid,
        2,
        "daily",
    )
    assert reminder.due == m.Due(_today(), datetime.strptime("08:15", "%H:%M").time())
    stale = await browser.post(f"/reminders/r/{made.mid}", form, htmx=True)  # the old mid is gone
    assert stale.status == 404
    again = {**form, "cn": str(reminder.change_number), "title": ""}
    invalid = await browser.post(f"/reminders/r/{reminder.mid}", again, htmx=True)
    assert invalid.status == 422 and "Enter a title" in await invalid.text()
    conflict = await browser.post(f"/reminders/r/{reminder.mid}", {**form, "cn": "1"}, htmx=True)
    assert conflict.status == 409 and "changed somewhere else" in await conflict.text()
    off = {**form, "cn": str(reminder.change_number), "has_date": "", "repeat": ""}
    cleared = await browser.post(f"/reminders/r/{reminder.mid}", off, htmx=True)
    assert cleared.status == 200
    page = box.read(lambda s, mb: m.reminders_page(s, mb, uid(harness), LONDON))
    assert page.reminders[0].due is None and page.reminders[0].repeat == ""
    plain = await browser.post(
        f"/reminders/r/{reminder.mid}",
        {**off, "cn": str(page.reminders[0].change_number), "title": "Plain save"},
    )
    assert plain.status == 303 and plain.headers["Location"] == "/reminders?list=all"


async def test_delete_asks_first(make_web: WebFactory) -> None:
    harness = await make_web()
    made = _make(harness, "Weekly thing", due_date=_today().isoformat(), repeat="weekly")
    browser = await browser_of(harness)
    dialog = await (await browser.get(f"/reminders/r/{made.mid}/delete", htmx=True)).text()
    assert "Delete Reminder?" in dialog and "every repeat of it" in dialog
    assert (await browser.post(f"/reminders/r/{made.mid}/delete", {"list": "all"})).status == 303
    assert (await browser.post(f"/reminders/r/{made.mid}/delete")).status == 404


async def test_list_management_create_edit_delete_and_the_default_refuses(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    box = box_of(harness)
    browser = await browser_of(harness)
    dialog = parse(await (await browser.get("/reminders/lists/new", htmx=True)).text())
    assert len(dialog.xpath('//input[@name="colour"]')) == 7 and dialog.xpath(
        '//input[@name="name"]'
    )
    created = await browser.post(
        "/reminders/lists", {"name": "Shopping", "colour": "green"}, htmx=True
    )
    page = box.read(lambda s, mb: m.reminders_page(s, mb, uid(harness), LONDON))
    shopping = next(x for x in page.lists if x.name == "Shopping")
    assert created.status == 204  # an htmx post: the page is told to go to the new list
    assert created.headers["HX-Redirect"] == f"/reminders?list={shopping.fid}"
    assert shopping.colour == "green"
    duplicate = await browser.post(
        "/reminders/lists", {"name": "shopping", "colour": "red"}, htmx=True
    )
    assert duplicate.status == 422 and "none of your lists" in await duplicate.text()
    default = page.lists[0]
    # rename and recolour
    assert (
        await browser.post(
            f"/reminders/lists/{shopping.fid}/edit", {"name": "Groceries", "colour": "red"}
        )
    ).status == 303
    page = box.read(lambda s, mb: m.reminders_page(s, mb, uid(harness), LONDON))
    assert [(x.name, x.colour) for x in page.lists][1] == ("Groceries", "red")
    # the default list: no rename, no delete; its colour can change
    refused = await browser.post(
        f"/reminders/lists/{default.fid}/edit", {"name": "Mine", "colour": "blue"}, htmx=True
    )
    assert refused.status == 422 and "keeps its name" in await refused.text()
    edit = parse(
        await (await browser.get(f"/reminders/lists/{default.fid}/edit", htmx=True)).text()
    )
    assert edit.xpath('//input[@name="name"]')[0].get("readonly") is not None
    assert (await browser.get(f"/reminders/lists/{default.fid}/delete", htmx=True)).status == 409
    assert (await browser.post(f"/reminders/lists/{default.fid}/delete")).status == 409
    # delete asks first and says how many reminders go with it
    _make(harness, "Milk", list_fid=shopping.fid)
    asked = await (await browser.get(f"/reminders/lists/{shopping.fid}/delete", htmx=True)).text()
    assert "1 reminder in it will be deleted" in asked
    assert (await browser.post(f"/reminders/lists/{shopping.fid}/delete")).status == 303
    page = box.read(lambda s, mb: m.reminders_page(s, mb, uid(harness), LONDON))
    assert [x.name for x in page.lists] == [default.name] and page.reminders == ()
    assert (await browser.post(f"/reminders/lists/{shopping.fid}/delete")).status == 404


async def test_search_and_the_live_refresh(make_web: WebFactory) -> None:
    harness = await make_web()
    _make(harness, "Call the dentist", notes="about the crown")
    _make(harness, "Buy milk")
    browser = await browser_of(harness)
    found = await browser.get("/reminders/list?list=all&q=crown", htmx=True)
    text = await found.text()
    assert "Call the dentist" in text and "Buy milk" not in text
    assert 'hx-swap-oob="innerHTML:#pane-sidebar"' in text
    assert_live_panes_ask_with_since(text)
    watermark = parse(text).xpath("//*[@data-live-pane]")[0].get("data-watermark")
    assert (
        await browser.get(f"/reminders/list?list=all&since={watermark}", htmx=True)
    ).status == 204
    _make(harness, "New one")
    changed = await browser.get(f"/reminders/list?list=all&since={watermark}", htmx=True)
    assert changed.status == 200 and "New one" in await changed.text()
    none = await (await browser.get("/reminders/list?list=all&q=zzz", htmx=True)).text()
    assert "No results" in none


async def test_another_mailbox_gets_the_same_404_for_every_id_route(make_web: WebFactory) -> None:
    harness = await make_web()
    made = _make(harness, "Private")
    created = box_of(harness).write(
        lambda s, mb: m.create_list(s, mb, uid(harness), "Secret", "red")
    )
    other = harness.add_user("mallory@example.invalid")
    intruder = harness.browser(other)
    token = await harness.csrf_token(intruder)
    headers = {"Origin": ORIGIN, "X-CSRF-Token": token, "HX-Request": "true"}
    for method, path, args in (
        ("GET", "/reminders/r/{}/edit", {"headers": {"HX-Request": "true"}}),
        ("GET", "/reminders/r/{}/delete", {"headers": {"HX-Request": "true"}}),
        ("POST", "/reminders/r/{}", {"headers": headers, "data": {"title": "x", "cn": "1"}}),
        ("POST", "/reminders/r/{}/complete", {"headers": headers, "data": {"complete": "1"}}),
        ("POST", "/reminders/r/{}/delete", {"headers": headers}),
    ):
        await assert_cross_mailbox_404(
            intruder, path.format(made.mid), path.format(10**9), method=method, **args
        )
    for method, path, args in (
        ("GET", "/reminders/lists/{}/edit", {"headers": {"HX-Request": "true"}}),
        ("GET", "/reminders/lists/{}/delete", {"headers": {"HX-Request": "true"}}),
        ("POST", "/reminders/lists/{}/edit", {"headers": headers, "data": {"name": "x"}}),
        ("POST", "/reminders/lists/{}/delete", {"headers": headers}),
    ):
        await assert_cross_mailbox_404(
            intruder, path.format(created.fid), path.format(10**9), method=method, **args
        )
    assert "Private" not in await (await intruder.get("/reminders?list=all")).text()
    assert (
        box_of(harness).read(
            lambda s, mb: len(m.reminders_page(s, mb, uid(harness), LONDON).reminders)
        )
        == 1
    )


#: Digits that are not ASCII: ``str.isdigit()`` is true for each, ``int()`` raises for some.
UNICODE_DIGITS = ("\u00b2", "\u0663", "\uff15", "\u2460")
LONG = "9" * 5000


async def test_junk_scopes_ids_and_numbers_are_not_a_server_error(make_web: WebFactory) -> None:
    """``isdigit()`` is true for '²' and ``int('²')`` raises; ``'--5'`` passed the sign check
    and then ``int()`` raised; a 5000-digit number exceeds Python's integer-string limit."""
    harness = await make_web()
    made = _make(harness, "Bins")
    for digit in UNICODE_DIGITS:
        for path in ("/reminders?list={}", "/reminders/list?list={}&since=1"):
            response = await harness.client.get(path.format(digit))
            assert response.status < 500, f"{path} {digit!r} -> {response.status}"
    for path in (
        "/reminders/r/{}/edit",
        "/reminders/r/{}/delete",
        "/reminders/lists/{}/edit",
        "/reminders/lists/{}/delete",
    ):
        for junk in (*UNICODE_DIGITS, LONG, "-1", "1e3"):
            response = await harness.client.get(path.format(junk), headers={"HX-Request": "true"})
            assert response.status == 404, f"{path} {junk[:8]!r} -> {response.status}"
    browser = await browser_of(harness)
    url = f"/reminders/r/{made.mid}"
    for cn in ("--5", "-", LONG, *UNICODE_DIGITS):
        response = await browser.post(url, {"cn": cn, "title": "Bins"}, htmx=True)
        assert response.status == 409, cn[:8]  # a change number nobody has is a stale form
        for field in ("priority", "list_fid"):
            data = {"cn": str(made.change_number), "title": "Bins", field: cn}
            response = await browser.post(url, data, htmx=True)
            assert response.status < 500, f"{field} {cn[:8]!r}"


async def test_the_list_delete_dialog_counts_the_lists_inside_it_too(make_web: WebFactory) -> None:
    """The dialog counted only the list's own reminders, but the delete takes the subtree."""
    from .test_reminders_model import _nested_list

    harness = await make_web()
    box = box_of(harness)
    work = box.write(lambda s, mb: m.create_list(s, mb, uid(harness), "Work", "red"))
    inner = _nested_list(box, work.fid, "Inner")
    _make(harness, "a", list_fid=work.fid)
    _make(harness, "b", list_fid=inner)
    _make(harness, "c", list_fid=inner)
    browser = await browser_of(harness)
    ask = await (await browser.get(f"/reminders/lists/{work.fid}/delete", htmx=True)).text()
    assert "1 reminder in it will be deleted" in ask
    assert "The 1 list inside it goes with it, with 2 reminders." in ask
    plain = await (await browser.get(f"/reminders/lists/{inner}/delete", htmx=True)).text()
    assert "2 reminders in it will be deleted" in plain and "inside it" not in plain


async def test_a_list_holding_a_built_in_folder_is_refused_and_a_plain_one_still_goes(
    make_web: WebFactory,
) -> None:
    """Deleting a reminders list took a built-in folder (here Drafts) below it with it."""
    harness = await make_web()
    box = box_of(harness)
    holder = box.write(lambda s, mb: m.create_list(s, mb, uid(harness), "Holder", "red"))
    plain = box.write(lambda s, mb: m.create_list(s, mb, uid(harness), "Plain", "blue"))
    _make(harness, "kept", list_fid=holder.fid)
    with session_scope(harness.factory) as session:
        drafts = session.scalar(select(Folder).where(Folder.special_role == SpecialFolder.DRAFTS))
        assert drafts is not None
        drafts.parent_fid = holder.fid
    browser = await browser_of(harness)
    refused = await browser.post(f"/reminders/lists/{holder.fid}/delete")
    assert refused.status == 409
    assert "This folder holds a folder that cannot be deleted." in await refused.text()
    with session_scope(harness.factory) as session:
        assert session.scalar(select(Folder).where(Folder.fid == holder.fid)) is not None
        drafts = session.scalar(select(Folder).where(Folder.special_role == SpecialFolder.DRAFTS))
        assert drafts is not None and drafts.parent_fid == holder.fid
    page = box.read(lambda s, mb: m.reminders_page(s, mb, uid(harness), LONDON))
    assert any(r.title == "kept" for r in page.reminders)
    assert (await browser.post(f"/reminders/lists/{plain.fid}/delete")).status == 303
