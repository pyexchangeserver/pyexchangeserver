"""What a server-side test cannot see in a browser: an htmx target that is not on the page
(``htmx:targetError``), a fragment swapped into a page that lacks its anchor, a ``#fragment`` link
to nothing, and words run together because htpy writes no whitespace between elements.

Every Calendar page and fragment is rendered; every ``hx-target`` / ``hx-select`` /
``hx-swap-oob`` / ``href="#..."`` (and the ``HX-Retarget`` header) must name an id of the page
(for a fragment: of the page it is swapped into, plus its own).
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time

import pytest
from lxml import html as lxml_html

from pyexchangeserver import meetings
from pyexchangeserver.store import session_scope
from pyexchangeserver.web.apps.calendar import routes as calendar_routes
from pyexchangeserver.web.apps.calendar.repeat import RepeatInput

from ..harness import WebFactory
from ..helpers import parse
from .support import (
    CalendarWeb,
    add_user,
    all_day,
    calendar_web,
    default_fid,
    event_form,
    invite,
    save,
    timed,
)

NOW = datetime(2026, 10, 20, 11, 25, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calendar_routes, "utc_now", lambda: NOW)
    # "has this meeting already happened?" reads the clock of the meetings module
    monkeypatch.setattr(meetings, "_now", lambda: NOW)


def ids_of(root: lxml_html.HtmlElement) -> set[str]:
    return {str(value) for value in root.xpath("//@id")}


def selector_ids(selector: str) -> list[str]:
    """The ``#id`` parts of an htmx selector (``this``, ``closest ...`` and the like name no id)."""
    if selector.strip() in {"this", "body", "document", "window"}:
        return []
    return re.findall(r"#([A-Za-z][\w:-]*)", selector)


def references(root: lxml_html.HtmlElement) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for element in root.iter():
        if not isinstance(element.tag, str):
            continue
        for name in ("hx-target", "hx-select", "hx-select-oob", "hx-swap-oob", "hx-indicator"):
            value = element.get(name)
            if value:
                found += [(name, wanted) for wanted in selector_ids(value)]
        href = element.get("href", "")
        if element.tag == "a" and href.startswith("#") and len(href) > 1:
            found.append(("href", href[1:]))
        for_ = element.get("for")
        if for_:
            found.append(("for", for_))
        for name in ("aria-labelledby", "aria-describedby", "aria-controls"):
            for value in (element.get(name) or "").split():
                found.append((name, value))
    return found


def assert_targets_exist(markup: str, *, page_ids: set[str], where: str) -> None:
    root = parse(markup)
    available = page_ids | ids_of(root)
    missing = [(name, wanted) for name, wanted in references(root) if wanted not in available]
    assert not missing, f"{where}: names ids that are not on the page: {missing}"


#: Containers whose children are laid out by CSS (flex or grid), not as running text: two inline
#: elements side by side there need no space between them.
LAID_OUT_BY_CSS = {
    "cal-event",
    "cal-line",
    "cal-chip-allday",
    "cal-day-link",
    "cal-result",
    "cal-result-main",
    "cal-invitation",
    "cal-row",
    "cal-panel-head",
    "cal-mini-day",
    "cal-mini-head",
    "cal-mini-grid",
    "cal-month-head",
    "cal-hour",
    "cal-facts",
    "cal-invitee-list",
    "cal-weekday",
    "segment",
    "cal-check",
    "menu-button",
    "menu-item",
    "cal-allday-cell",
    "cal-gutter",
    "cal-big-date",
    "cal-field",
    "cal-scope-choice",
    "cal-dot-choice",
    "switch",
    "cal-results-head",
    "cal-nav",
    "cal-toolbar",
    "cal-toolbar-right",
    "cal-sidebar-top",
    "cal-sidebar-heading",
    "cal-panel-calendar",
    "cal-cell",
    "cal-no-event",
    "dialog-card",
    "cal-answer",
    "cal-inline-actions",
    "cal-invitee-row",
    "cal-invitee-add",
    "cal-answer-options",
    "cal-answer-buttons",
    "cal-toast",
    "cal-panel-actions",
}
#: The shared shell's flex containers (top bar, segmented control, settings sheet), the event grid.
LAID_OUT_BY_CSS |= {"topbar", "topbar-nav", "segmented", "cal-grid", "sheet-nav", "sheet-links"}
INLINE = {"span", "a", "b", "strong", "em", "i", "small"}


def run_together(markup: str) -> list[str]:
    """Pairs of neighbouring inline elements with text on both sides and no whitespace between
    them, inside running text (a container laid out by CSS is exempt)."""
    root = parse(markup)
    found: list[str] = []
    for parent in root.iter():
        if not isinstance(parent.tag, str):
            continue
        classes = set((parent.get("class") or "").split())
        if classes & LAID_OUT_BY_CSS:
            continue
        children = [c for c in parent if isinstance(c.tag, str)]
        for left, right in zip(children, children[1:], strict=False):
            if left.tag in INLINE and right.tag in INLINE:
                glued = not (left.tail or "")
                if glued and left.text_content().strip() and right.text_content().strip():
                    found.append(
                        f"<{parent.tag} class={parent.get('class')!r}>: "
                        f"{left.text_content().strip()!r}+{right.text_content().strip()!r}"
                    )
    return found


async def seeded(make_web: WebFactory) -> tuple[CalendarWeb, int, int]:
    web = await calendar_web(make_web)
    with session_scope(web.harness.factory) as session:
        fid = default_fid(session, web.account)
    factory, account = web.harness.factory, web.account
    save(
        factory,
        account,
        timed(
            "Standup",
            date(2026, 10, 20),
            time(9),
            time(10),
            fid=fid,
            location="Room 1",
            notes="Agenda",
        ),
    )
    save(factory, account, all_day("Holiday", date(2026, 10, 22), date(2026, 10, 23), fid=fid))
    series = save(
        factory,
        account,
        timed(
            "Weekly",
            date(2026, 10, 19),
            time(9),
            time(10),
            fid=fid,
            repeat=RepeatInput(kind="weekly"),
        ),
    )
    bob = add_user(factory, "bob@example.invalid", "Bob")
    with session_scope(factory) as session:
        bob_fid = default_fid(session, bob)
    meeting = save(factory, bob, timed("Sync", date(2026, 10, 21), time(14), time(15), fid=bob_fid))
    invite(factory, bob, meeting.mid, account)
    mine = save(
        factory, account, timed("Planning", date(2026, 10, 21), time(10), time(11), fid=fid)
    )
    other = add_user(factory, "carol@example.invalid", "Carol")
    invite(factory, account, mine.mid, other)
    return web, fid, series.mid


PAGES = [
    "/calendar",
    "/calendar?view=day&date=2026-10-20",
    "/calendar?view=week&date=2026-10-20",
    "/calendar?view=month&date=2026-10-20",
    "/calendar?view=week&date=2026-10-20&q=stand",
    "/calendar?view=week&date=2026-10-20&q=zzz",
    "/calendar?view=week&date=2026-10-20&new_calendar=1",
    "/calendar/event/new?date=2026-10-27",
    "/calendar/settings",
    "/calendar/settings?section=formats",
    "/calendar/settings?section=events",
]


async def test_every_target_names_an_element_of_the_page(make_web: WebFactory) -> None:
    web, fid, series = await seeded(make_web)
    base = ids_of(await web.page("/calendar"))
    day_base = ids_of(await web.page("/calendar?view=day&date=2026-10-20"))
    assert {"cal-pane", "event-panel", "cal-sidebar", "cal-aside", "goto"} <= base
    paths = [
        *PAGES,
        f"/calendar?view=week&date=2026-10-20&edit_calendar={fid}",
        f"/calendar/calendars/{fid}/delete",
        f"/calendar/event/{series}/edit?occ=20261026T090000Z",
        f"/calendar/event/{series}/delete?occ=20261026T090000Z",
        f"/calendar/event/{series}?occ=20261026T090000Z",
    ]
    # every event of the week, opened (details, editor, delete) as the page offers it
    week = await web.page("/calendar?view=week&date=2026-10-18")
    for link in week.xpath("//a[@data-event]"):
        paths += [link.get("href", ""), link.get("hx-get", ""), link.get("data-edit-url", "")]
    for path in dict.fromkeys(p for p in paths if p):
        response = await web.get(path)
        assert response.status == 200, path
        assert_targets_exist(await response.text(), page_ids=base, where=path)
        # the same, as the fragment htmx swaps into the page it was asked from
        fragment = await web.get(
            path, htmx=True, **{"HX-Current-URL": "http://x/calendar?view=day&date=2026-10-20"}
        )
        assert fragment.status == 200, path
        assert_targets_exist(await fragment.text(), page_ids=day_base, where=f"{path} (htmx)")


async def test_no_form_is_nested_in_another_form(make_web: WebFactory) -> None:
    """A browser drops a ``<form>`` inside another one (the inner ``</form>`` closes the outer),
    where lxml keeps it: every page and panel is checked for the shape a browser would break,
    with an invitation to answer, an attendee's copy, a meeting and every inline form open."""
    web, fid, series = await seeded(make_web)
    paths = [
        *PAGES,
        f"/calendar?view=week&date=2026-10-20&edit_calendar={fid}",
        f"/calendar/calendars/{fid}/delete",
        f"/calendar/event/{series}/edit?occ=20261026T090000Z",
        f"/calendar/event/{series}/delete?occ=20261026T090000Z",
        f"/calendar/event/{series}?occ=20261026T090000Z",
    ]
    week = await web.page("/calendar?view=week&date=2026-10-18")
    for link in week.xpath("//a[@data-event]"):
        paths += [link.get("hx-get", ""), link.get("data-edit-url", "")]
        paths.append((link.get("hx-get", "") or "") + "/delete")
    for path in dict.fromkeys(p for p in paths if p):
        for htmx in (False, True):
            response = await web.get(path, htmx=htmx)
            assert response.status in (200, 404), (path, response.status)
            nested = parse(await response.text()).xpath("//form//form")
            assert not nested, f"{path} (htmx={htmx}) nests a form in a form"


async def test_the_targets_of_error_answers_are_on_the_page_too(make_web: WebFactory) -> None:
    web, fid, series = await seeded(make_web)
    base = ids_of(await web.page("/calendar"))
    invalid = await web.post("/calendar/event/new", event_form(fid, start_date=""), htmx=True)
    stale = await web.post(
        f"/calendar/event/{series}", event_form(fid, change_number="1"), htmx=True
    )
    for response in (invalid, stale):
        assert response.status in (409, 422)
        retarget = response.headers.get("HX-Retarget", "")
        assert retarget and all(wanted in base for wanted in selector_ids(retarget)), retarget
        assert_targets_exist(await response.text(), page_ids=base, where="an error answer")
    saved = await web.post("/calendar/event/new", event_form(fid, title="Fresh"), htmx=True)
    assert_targets_exist(await saved.text(), page_ids=base, where="a saved event")
    toggled = await web.post(
        f"/calendar/calendars/{fid}/visibility",
        {"visible": "1", "return_to": "/calendar?view=week&date=2026-10-20"},
        htmx=True,
    )
    assert_targets_exist(await toggled.text(), page_ids=base, where="a toggled calendar")


async def test_the_questions_and_the_invitee_pieces_name_elements_of_the_page(
    make_web: WebFactory,
) -> None:
    """ "Send update to N invitees?" in the editor and in the delete panel, the editor of a
    meeting with its invitee field, the suggestions and the answer forms."""
    web, fid, _series = await seeded(make_web)
    base = ids_of(await web.page("/calendar"))
    week = await web.page("/calendar?view=week&date=2026-10-18")
    (planning,) = week.xpath("//a[@data-event][.//*[text()='Planning']]")
    mid = planning.get("data-event")
    cn = planning.get("data-change")
    editor = await web.get(f"/calendar/event/{mid}/edit", htmx=True)
    assert_targets_exist(await editor.text(), page_ids=base, where="the editor of a meeting")
    asked = await web.post(
        f"/calendar/event/{mid}",
        [
            *event_form(fid, title="Renamed", change_number=cn).items(),
            ("invitee", "carol@example.invalid"),
        ],
        htmx=True,
    )
    text = await asked.text()
    assert "Send update to 1 invitee?" in text
    assert asked.headers["HX-Retarget"] in {f"#{wanted}" for wanted in base}
    assert_targets_exist(text, page_ids=base, where="the question in the editor")
    delete = await web.post(
        f"/calendar/event/{mid}/delete", {"change_number": cn, "scope": "all"}, htmx=True
    )
    assert "Send update to 1 invitee?" in await delete.text()
    delete = await web.get(f"/calendar/event/{mid}/delete", htmx=True)
    assert_targets_exist(await delete.text(), page_ids=base, where="the delete question")
    assert run_together(await (await web.get(f"/calendar/event/{mid}/edit")).text()) == []
    assert run_together(await delete.text()) == []
    suggestions = await web.get("/calendar/invitees?invitee_add=bo", htmx=True)
    assert suggestions.status == 200 and "<option" in await suggestions.text()


async def test_no_two_words_of_running_text_run_together(make_web: WebFactory) -> None:
    web, fid, series = await seeded(make_web)
    paths = [
        *PAGES,
        f"/calendar/event/{series}?occ=20261026T090000Z",
        f"/calendar/event/{series}/edit?occ=20261026T090000Z",
        f"/calendar/event/{series}/delete?occ=20261026T090000Z",
        f"/calendar/calendars/{fid}/delete",
    ]
    glued: dict[str, list[str]] = {}
    for path in paths:
        found = run_together(await (await web.get(path)).text())
        if found:
            glued[path] = found
    assert not glued, glued


def test_the_checks_themselves_catch_what_they_are_for() -> None:
    assert run_together("<p><span>First</span><b>Last</b></p>") == [
        "<p class=None>: 'First'+'Last'"
    ]
    assert run_together("<p><span>First</span> <b>Last</b></p>") == []
    assert run_together('<div class="cal-event"><span>a</span><span>b</span></div>') == []
    root = parse('<div><a href="#nowhere">x</a><div hx-target="#missing"></div></div>')
    assert references(root) == [("href", "nowhere"), ("hx-target", "missing")]
    with pytest.raises(AssertionError, match="missing"):
        assert_targets_exist(
            '<div hx-target="#missing"></div>', page_ids={"cal-pane"}, where="a sample"
        )
