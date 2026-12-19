"""Reminders lists, quick entry and details.

Keep search and quick entry outside both live regions so refreshes can replace the sidebar
counts and reminder rows without disturbing a draft or moving the cursor.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from itertools import groupby
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from htpy import (
    Element,
    Node,
    a,
    button,
    div,
    form,
    h1,
    h2,
    input,
    label,
    li,
    nav,
    option,
    p,
    section,
    select,
    span,
    textarea,
    ul,
)

from ...core.components.dialog import confirm_dialog
from ...core.components.icons import icon
from ...core.components.layout import empty_state
from ...core.components.live import live_pane
from ...core.components.menu import menu_item, menu_separator, popover_menu
from ...core.components.shell import APPS_BY_SLUG
from ...core.dates import MONTHS, WEEKDAYS, clock_time, short_date
from ...core.render import Page
from ...core.security import CSRF_FIELD
from ...core.textinput import parse_uint
from .model import (
    COLOURS,
    PRIORITIES,
    PRIORITY_MARKS,
    REPEAT_CUSTOM,
    REPEAT_NONE,
    REPEATS,
    SMART_LISTS,
    Due,
    Reminder,
    ReminderInput,
    ReminderList,
    RemindersPage,
    in_smart_list,
    sorted_done,
    sorted_open,
)

APP = APPS_BY_SLUG["reminders"]
TITLE = "Reminders - Webmail"
SMART_SLUGS = {slug for slug, _title in SMART_LISTS}
SMART_TITLES = dict(SMART_LISTS)
SMART_ICONS = {
    "today": ("calendar", "smart-blue"),
    "scheduled": ("calendar-days", "smart-red"),
    "all": ("inbox", "smart-purple"),
    "completed": ("circle-check", "smart-green"),
}
_DAY_ONLY = time(0, 0)


@dataclass(frozen=True, slots=True)
class Scope:
    """The list that is open (a smart list slug, or a list's ``fid``), the search, and whether a
    list page also shows what is done; carried in every URL of the page."""

    list: str = "today"
    query: str = ""
    completed: bool = False

    @property
    def fid(self) -> int | None:
        return parse_uint(self.list)

    def qs(self, **extra: str) -> str:
        params: dict[str, str] = {"list": self.list}
        if self.query:
            params["q"] = self.query
        if self.completed:
            params["completed"] = "1"
        params.update({k: v for k, v in extra.items() if v != ""})
        return "?" + urlencode(params)

    def page_url(self) -> str:
        return "/reminders" + self.qs()

    def list_url(self) -> str:
        return "/reminders/list" + self.qs()


def due_text(due: Due, today: date, zone: ZoneInfo, clock: str = "12") -> str:
    """Today, Tomorrow, Yesterday, a weekday within the week, else the date; plus the time."""
    days = (due.day - today).days
    if days == 0:
        text = "Today"
    elif days == 1:
        text = "Tomorrow"
    elif days == -1:
        text = "Yesterday"
    elif 1 < days <= 6:
        text = WEEKDAYS[due.day.weekday()]
    else:
        moment = datetime.combine(due.day, _DAY_ONLY, tzinfo=zone)
        text = short_date(moment, zone)
    if due.at is not None:
        moment = datetime.combine(due.day, due.at, tzinfo=zone)
        text += f", {clock_time(moment, zone, clock)}"
    return text


def long_due(due: date) -> str:
    return f"{MONTHS[due.month - 1]} {due.day}, {due.year}"


# ---- the sidebar --------------------------------------------------------------------------------


def _round_icon(name: str, colour_class: str) -> Element:
    return span(f".list-icon.{colour_class}")[icon(name)]


def sidebar(page: RemindersPage, scope: Scope, csrf: str) -> Element:
    counts = page.counts()
    smart = [
        li[
            a(
                ".sidebar-item",
                {"aria-current": "true"} if scope.list == slug else {},
                href=Scope(slug).page_url(),
            )[
                _round_icon(*SMART_ICONS[slug]),
                span(".sidebar-item-label")[title],
                span(".sidebar-item-count")[str(counts[slug])],
            ]
        ]
        for slug, title in SMART_LISTS
    ]
    custom = []
    for reminder_list in page.lists:
        current = scope.fid == reminder_list.fid
        items: list[Node] = [
            menu_item(
                "Edit List",
                icon_name="pencil",
                attrs={
                    "hx-get": f"/reminders/lists/{reminder_list.fid}/edit",
                    "hx-target": "#dialog-slot",
                },
            )
        ]
        if not reminder_list.is_default:
            items += [
                menu_separator(),
                menu_item(
                    "Delete List",
                    icon_name="trash",
                    danger=True,
                    attrs={
                        "hx-get": f"/reminders/lists/{reminder_list.fid}/delete",
                        "hx-target": "#dialog-slot",
                    },
                ),
            ]
        custom.append(
            li(".sidebar-row")[
                a(
                    ".sidebar-item",
                    {"aria-current": "true"} if current else {},
                    href=Scope(str(reminder_list.fid)).page_url(),
                )[
                    _round_icon("list", f"list-{reminder_list.colour}"),
                    span(".sidebar-item-label")[reminder_list.name],
                    span(".sidebar-item-count")[str(reminder_list.open_count)],
                ],
                popover_menu(
                    icon("ellipsis"),
                    items,
                    label=f"Actions for {reminder_list.name}",
                    class_="row-menu",
                ),
            ]
        )
    return div(".reminders-sidebar")[
        div(".sidebar-heading")[
            h2["Reminders"],
            a(".lists-mobile", href="#pane-main")["Done"],
        ],
        ul(".sidebar-list.smart-lists")[smart],
        h2(".sidebar-section-title")["My Lists"],
        ul(".sidebar-list")[custom],
        button(
            ".add-list",
            type="button",
            hx_get="/reminders/lists/new",
            hx_target="#dialog-slot",
        )[icon("list-plus"), span["Add List"]],
        a(".reminders-settings", href="/settings#regional")[
            icon("clock"), span["Date & time settings"]
        ],
    ]


# ---- the list page -----------------------------------------------------------------------------


def _toolbar(scope: Scope) -> Element:
    """Search within exactly the selected list, including its Show Completed setting."""
    return div(".reminders-toolbar")[
        a(".lists-mobile", href="#pane-sidebar")[icon("chevron-left"), "Lists"],
        form(
            ".reminder-search",
            method="get",
            action="/reminders",
            role="search",
            hx_get="/reminders/list",
            hx_trigger="input delay:250ms, submit",
            hx_target="#reminders-live",
            hx_swap="outerHTML",
            hx_sync="this:replace",
            hx_push_url="false",
        )[
            icon("search"),
            input(
                "#reminders-search.search-field",
                type="search",
                name="q",
                value=scope.query,
                placeholder="Search this list",
                aria_label="Search reminders",
                autocomplete="off",
                maxlength="100",
            ),
            input(type="hidden", name="list", value=scope.list),
            input(type="hidden", name="completed", value="1") if scope.completed else None,
        ],
        button(
            ".button.button-primary.add-reminder",
            type="button",
            aria_label="New Reminder",
            data_focus_quick_add=True,
        )[icon("plus"), span["New Reminder"]],
    ]


def _row(
    reminder: Reminder,
    page: RemindersPage,
    scope: Scope,
    lists: dict[int, ReminderList],
    csrf: str,
    zone: ZoneInfo,
    clock: str,
) -> Element:
    overdue = reminder.overdue(page.today)
    meta: list[Node] = []
    if reminder.due is not None:
        meta.append(
            span(".due" + (".overdue" if overdue else ""))[
                due_text(reminder.due, page.today, zone, clock)
            ]
        )
    if reminder.repeat:
        meta.append(span(".repeat-mark", title="Repeats")[icon("repeat", class_="icon-small")])
    if scope.fid is None and reminder.fid in lists:
        group = lists[reminder.fid]
        meta.append(span(".list-name")[span(f".list-dot.list-{group.colour}"), group.name])
    mark = PRIORITY_MARKS.get(reminder.priority)
    return li(
        ".reminder-row" + (".is-done" if reminder.complete else ""), data_mid=str(reminder.mid)
    )[
        form(
            ".complete-form",
            method="post",
            action=f"/reminders/r/{reminder.mid}/complete",
            hx_post=f"/reminders/r/{reminder.mid}/complete",
            hx_swap="none",
            hx_disabled_elt="find button",
        )[
            input(type="hidden", name=CSRF_FIELD, value=csrf),
            # the version this tick is made on: a second tick of a double click, or a tick in a
            # stale tab, is refused (it would complete the next occurrence of a repeating one)
            input(type="hidden", name="cn", value=str(reminder.change_number)),
            input(type="hidden", name="complete", value="0" if reminder.complete else "1"),
            input(type="hidden", name="list", value=scope.list),
            button(
                ".check",
                type="submit",
                aria_label="Mark as not completed" if reminder.complete else "Mark as completed",
                aria_pressed="true" if reminder.complete else "false",
            )[icon("check", class_="icon-small")],
        ],
        div(".reminder-body")[
            div(".reminder-line")[
                span(".priority-mark")[mark] if mark else None,
                span(".reminder-title")[reminder.title],
            ],
            p(".reminder-notes")[reminder.notes.split("\n", 1)[0][:140]]
            if reminder.notes
            else None,
            div(".reminder-meta")[meta] if meta else None,
        ],
        button(
            ".info-button",
            type="button",
            aria_label=f"Details of {reminder.title}",
            aria_haspopup="dialog",
            title="Edit reminder",
            hx_get=f"/reminders/r/{reminder.mid}/edit" + scope.qs(),
            hx_target="#reminder-popover",
        )[icon("pencil")],
    ]


def visible_reminders(page: RemindersPage, scope: Scope) -> list[Reminder]:
    """The rows of the open list (and the search), in the order the page shows them."""
    if scope.list in SMART_SLUGS:
        rows = in_smart_list(page, scope.list)
    else:
        mine = [r for r in page.reminders if r.fid == scope.fid]
        rows = sorted_open([r for r in mine if not r.complete])
        if scope.completed:
            rows += sorted_done([r for r in mine if r.complete])
    needle = scope.query.casefold()
    if needle:
        rows = [r for r in rows if needle in r.title.casefold() or needle in r.notes.casefold()]
    return rows


def _group(reminder: Reminder, today: date) -> str:
    """Turn the already sorted due dates into headings without reordering the rows."""
    if reminder.complete:
        return "Completed"
    if reminder.due is None:
        return "No due date"
    if reminder.overdue(today):
        return "Overdue"
    return "Due today" if reminder.due.day == today else "Upcoming"


def list_page(
    page: RemindersPage, scope: Scope, csrf: str, zone: ZoneInfo, clock: str = "12"
) -> Element:
    """The title and list actions, then the reminders grouped by due date."""
    current = next((x for x in page.lists if x.fid == scope.fid), None)
    title = current.name if current is not None else SMART_TITLES.get(scope.list, "Reminders")
    rows = visible_reminders(page, scope)
    lists = {x.fid: x for x in page.lists}
    colour = (
        f"list-{current.colour}" if current else SMART_ICONS.get(scope.list, SMART_ICONS["all"])[1]
    )
    menu: Node = None
    if current is not None:
        items: list[Node] = [
            menu_item(
                "Edit List",
                icon_name="pencil",
                attrs={
                    "hx-get": f"/reminders/lists/{current.fid}/edit",
                    "hx-target": "#dialog-slot",
                },
            ),
        ]
        if not current.is_default:
            items += [
                menu_separator(),
                menu_item(
                    "Delete List",
                    icon_name="trash",
                    danger=True,
                    attrs={
                        "hx-get": f"/reminders/lists/{current.fid}/delete",
                        "hx-target": "#dialog-slot",
                    },
                ),
            ]
        menu = popover_menu(
            icon("ellipsis"), items, label="List actions", class_="page-menu", end=True
        )
    body: Node
    if rows:
        groups = groupby(rows, key=lambda r: _group(r, page.today))
        body = [
            section(".reminder-section")[
                h2(".reminder-section-title")[heading] if scope.list != "completed" else None,
                ul(".reminder-list")[
                    [_row(r, page, scope, lists, csrf, zone, clock) for r in items]
                ],
            ]
            for heading, items in groups
        ]
    elif scope.query:
        body = empty_state("search", "No results", "Try another word or choose a different list.")
    elif scope.list == "completed":
        body = empty_state(
            "circle-check", "Nothing completed yet", "Check off a reminder to see it here."
        )
    else:
        body = empty_state(
            "circle-check-big",
            "All caught up" if scope.list == "today" else "No reminders yet",
            "Add a reminder below or choose another list.",
        )
    return live_pane(
        "reminders-live",
        url=scope.list_url(),
        watermark=page.watermark,
        class_=f"reminders-live {colour}",
        content=[
            div(".page-head")[
                div(".list-name-count")[
                    h1(".list-title")[title],
                    span(".list-count")[str(len(rows))],
                ],
                div(".page-head-end")[
                    a(
                        ".toggle-completed",
                        href=Scope(scope.list, scope.query, not scope.completed).page_url(),
                    )["Hide Completed" if scope.completed else "Show Completed"]
                    if current
                    else None,
                    span(".today-date")[long_due(page.today)] if scope.list == "today" else None,
                    menu,
                ],
            ],
            body,
        ],
    )


def quick_add(page: RemindersPage, scope: Scope, csrf: str) -> Element:
    """The line at the bottom: a title and Enter. In a list it adds there; in Today and Scheduled
    the reminder is due today; elsewhere it goes to the default list."""
    target = next(
        (x.name for x in page.lists if x.fid == scope.fid or (scope.fid is None and x.is_default)),
        "Reminders",
    )
    due = " · Today" if scope.list in ("today", "scheduled") else ""
    return form(
        ".quick-add",
        method="post",
        action="/reminders/new",
        hx_post="/reminders/new",
        hx_swap="none",
        data_quick_add=True,
        hx_disabled_elt="find button",
    )[
        input(type="hidden", name=CSRF_FIELD, value=csrf),
        input(type="hidden", name="list", value=scope.list),
        div(".quick-entry")[
            icon("circle-plus", class_="quick-add-icon"),
            input(
                ".quick-add-input",
                type="text",
                name="title",
                placeholder="Add a reminder",
                aria_label="New Reminder",
                aria_describedby="quick-target",
                autocomplete="off",
                maxlength="256",
                required=True,
            ),
            button(".button.button-primary", type="submit")["Add"],
        ],
        div(".quick-info")[
            span("#quick-target", title=target)[icon("list"), span[target], due],
            span("#quick-status", role="status"),
        ],
    ]


def reminders_content(
    page: RemindersPage, scope: Scope, csrf: str, zone: ZoneInfo, clock: str
) -> Node:
    return [
        # A delete confirmation sits above Details. The shared keyboard handler focuses
        # the first dialog, so the confirmation must also come first in the document.
        div("#dialog-slot"),
        div(".panes.panes-two")[
            nav("#pane-sidebar.pane.pane-sidebar", aria_label="Lists")[sidebar(page, scope, csrf)],
            section("#pane-main.pane.pane-main", aria_label="Reminders")[
                _toolbar(scope),
                div(".main-scroll")[list_page(page, scope, csrf, zone, clock)],
                quick_add(page, scope, csrf),
                div("#reminder-popover.reminder-popover-slot"),
            ],
        ],
    ]


def reminders_page(
    page: RemindersPage, scope: Scope, csrf: str, zone: ZoneInfo, clock: str = "12"
) -> Page:
    return Page(title=TITLE, content=reminders_content(page, scope, csrf, zone, clock), app=APP)


# ---- the Details popover -----------------------------------------------------------------------


def details_form(
    data: ReminderInput,
    lists: tuple[ReminderList, ...],
    *,
    mid: int,
    change_number: int,
    scope: Scope,
    csrf: str,
    errors: dict[str, str],
    banner: str = "",
) -> Element:
    """The Details popover: title, notes, "Remind me on a Day" with a date and a time, priority,
    list, repeat, Save and Cancel (and Delete)."""
    has_date = bool(data.due_date)
    has_time = bool(data.due_time)
    repeat_options = [(REPEAT_NONE, "Never"), *REPEATS]
    if data.repeat == REPEAT_CUSTOM:
        repeat_options.append((REPEAT_CUSTOM, "Custom (kept as it is)"))
    action = f"/reminders/r/{mid}"
    return div(
        ".reminder-popover-card",
        data_dismissable=True,
        role="dialog",
        aria_modal="true",
        aria_label="Details",
    )[
        form(
            "#reminder-form.reminder-form",
            method="post",
            action=action,
            hx_post=action,
            hx_target="#reminder-popover",
            data_live_editing=True,
        )[
            input(type="hidden", name=CSRF_FIELD, value=csrf),
            input(type="hidden", name="cn", value=str(change_number)),
            input(type="hidden", name="list_scope", value=scope.list),
            div(".popover-title")[
                h2["Details"],
                button(
                    ".close-reminder",
                    type="button",
                    aria_label="Close details",
                    data_dismiss=True,
                    data_popover_close=True,
                )[icon("x")],
            ],
            div(".changed-elsewhere.form-banner", role="alert")[
                icon("refresh-cw", class_="icon-small"),
                span[banner],
                button(
                    ".button",
                    type="button",
                    hx_get=f"/reminders/r/{mid}/edit" + scope.qs(),
                    hx_target="#reminder-popover",
                )["Reload"],
            ]
            if banner
            else None,
            label(for_="reminder-title")["Title"],
            input(
                "#reminder-title.edit-input",
                {"aria-invalid": "true"} if "title" in errors else {},
                type="text",
                name="title",
                value=data.title,
                placeholder="Title",
                aria_label="Title",
                autofocus=True,
                required=True,
                maxlength="256",
            ),
            p(".form-error")[errors["title"]] if "title" in errors else None,
            label(for_="reminder-notes")["Notes"],
            textarea(
                "#reminder-notes.edit-input.edit-notes",
                name="notes",
                rows="3",
                placeholder="Notes",
                aria_label="Notes",
            )[data.notes],
            label(".switch-row")[
                span["Remind me on a Day"],
                input(
                    ".switch",
                    type="checkbox",
                    name="has_date",
                    value="1",
                    checked=has_date,
                    data_toggle="reminder-date",
                ),
            ],
            div(
                ".date-rows",
                {"hidden": True} if not has_date else {},
                data_toggle_target="reminder-date",
            )[
                input(
                    ".edit-input",
                    {"aria-invalid": "true"} if "due_date" in errors else {},
                    type="date",
                    name="due_date",
                    value=data.due_date,
                    aria_label="Date",
                ),
                p(".form-error")[errors["due_date"]] if "due_date" in errors else None,
                label(".switch-row")[
                    span["Time"],
                    input(
                        ".switch",
                        type="checkbox",
                        name="has_time",
                        value="1",
                        checked=has_time,
                        data_toggle="reminder-time",
                    ),
                ],
                input(
                    ".edit-input",
                    {"hidden": True} if not has_time else {},
                    {"aria-invalid": "true"} if "due_time" in errors else {},
                    type="time",
                    name="due_time",
                    value=data.due_time,
                    aria_label="Time",
                    data_toggle_target="reminder-time",
                ),
                p(".form-error")[errors["due_time"]] if "due_time" in errors else None,
            ],
            div(".field-row")[
                label(for_="priority")["Priority"],
                select("#priority.edit-select", name="priority")[
                    [
                        option(value=str(value), selected=value == data.priority)[text]
                        for value, text in PRIORITIES
                    ]
                ],
            ],
            div(".field-row")[
                label(for_="list_fid")["List"],
                select("#list_fid.edit-select", name="list_fid")[
                    [
                        option(value=str(x.fid), selected=x.fid == data.list_fid)[x.name]
                        for x in lists
                    ]
                ],
            ],
            div(".field-row")[
                label(for_="repeat")["Repeat"],
                select("#repeat.edit-select", name="repeat")[
                    [
                        option(value=value, selected=value == data.repeat)[text]
                        for value, text in repeat_options
                    ]
                ],
            ],
            p(".form-error")[errors["repeat"]] if "repeat" in errors else None,
            p(".form-error")[errors["priority"]] if "priority" in errors else None,
            div(".popover-actions")[
                button(
                    ".text-button.text-danger",
                    type="button",
                    hx_get=f"/reminders/r/{mid}/delete" + scope.qs(),
                    hx_target="#dialog-slot",
                )["Delete"],
                div(".popover-buttons")[
                    button(".button", type="button", data_dismiss=True, data_popover_close=True)[
                        "Cancel"
                    ],
                    button(".button.button-primary", type="submit")["Save"],
                ],
            ],
        ]
    ]


# ---- dialogs -----------------------------------------------------------------------------------


def list_dialog(
    *,
    title: str,
    action: str,
    csrf: str,
    name: str,
    colour: str,
    confirm: str,
    error: str = "",
    name_locked: bool = False,
) -> Element:
    """New list / edit list: a name and one of the seven colours."""
    return div(".dialog-backdrop", data_dismissable=True)[
        form(
            ".dialog-card.prompt-card",
            method="post",
            action=action,
            hx_post=action,
            hx_target="#dialog-slot",
            role="dialog",
            aria_modal="true",
            aria_labelledby="dialog-title",
        )[
            h2("#dialog-title")[title],
            input(type="hidden", name=CSRF_FIELD, value=csrf),
            input(
                ".edit-input",
                {"readonly": True} if name_locked else {},
                type="text",
                name="name",
                value=name,
                placeholder="List name",
                aria_label="List name",
                maxlength="100",
                required=True,
            ),
            p(".edit-note")["The default list keeps its name."] if name_locked else None,
            div(".swatches", role="radiogroup", aria_label="Colour")[
                [
                    label(f".swatch.list-{c}")[
                        input(
                            type="radio",
                            name="colour",
                            value=c,
                            checked=c == colour,
                            aria_label=c.title(),
                        ),
                        span(".swatch-dot"),
                    ]
                    for c in COLOURS
                ]
            ],
            p(".form-error")[error] if error else None,
            div(".dialog-actions")[
                button(".dialog-button.dialog-button-primary", type="submit")[confirm],
                a(".dialog-button", href="/reminders", data_dismiss=True)["Cancel"],
            ],
        ]
    ]


def delete_reminder_dialog(reminder: Reminder, scope: Scope, csrf: str) -> Element:
    series = " and every repeat of it" if reminder.repeat else ""
    return confirm_dialog(
        title="Delete Reminder?",
        text=f"\u201c{reminder.title}\u201d{series} is deleted on the iPhone and the Mac too.",
        confirm_label="Delete Reminder",
        action=f"/reminders/r/{reminder.mid}/delete",
        csrf_token=csrf,
        cancel_href=scope.page_url(),
        icon_name="trash",
        danger=True,
        fields={"list": scope.list},
    )


def delete_list_dialog(
    reminder_list: ReminderList,
    count: int,
    csrf: str,
    inner_lists: int = 0,
    inner_reminders: int = 0,
) -> Element:
    """The question before deleting a list. A delete takes the lists inside the list (a Mac may
    nest them) and everything in those too, so the text counts them: ``inner_lists`` /
    ``inner_reminders``."""
    text = (
        f"{count} reminder{'' if count == 1 else 's'} in it will be deleted"
        " on the iPhone and the Mac too."
        if count
        else "The list goes away on the iPhone and the Mac too."
    )
    if inner_lists:
        text += (
            f" The {inner_lists} list{'' if inner_lists == 1 else 's'} inside it"
            f" {'goes' if inner_lists == 1 else 'go'} with it, with"
            f" {inner_reminders} reminder{'' if inner_reminders == 1 else 's'}."
        )
    return confirm_dialog(
        title=f"Delete {reminder_list.name}?",
        text=text,
        confirm_label="Delete List",
        action=f"/reminders/lists/{reminder_list.fid}/delete",
        csrf_token=csrf,
        cancel_href=Scope(str(reminder_list.fid)).page_url(),
        icon_name="trash",
        danger=True,
    )
