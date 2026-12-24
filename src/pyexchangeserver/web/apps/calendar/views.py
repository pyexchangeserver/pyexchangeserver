"""Calendar: the htpy pages and components.

The page is one live pane (``#cal-pane``) holding the sidebar, the toolbar, the view (Day, Week or
Month, or a list of search results) and the panel on the right (``#event-panel``: an event's
details, the editor, or "No Event Selected" in the Day view). Placement and colour use only the
classes of ``grid.css`` and ``calendar.css``: no ``style=`` anywhere. Everything is a link or a
plain form, so the page works without JavaScript; ``htmx`` attributes make the same links swap
the pane or the panel in place.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from htpy import (
    Element,
    Node,
    a,
    aside,
    button,
    datalist,
    dd,
    details,
    div,
    dl,
    dt,
    form,
    h1,
    h2,
    header,
    input,
    label,
    li,
    nav,
    option,
    p,
    section,
    select,
    span,
    summary,
    textarea,
    ul,
)

from ...core.components.dialog import confirm_dialog
from ...core.components.icons import icon
from ...core.components.live import NOTHING_TO_CHECK, live_pane
from ...core.components.menu import menu_item, popover_menu
from ...core.components.segmented import Segment, segmented_control
from ...core.components.sheet import SheetSection, settings_sheet
from ...core.components.shell import APPS_BY_SLUG
from ...core.dates import MONTHS, WEEKDAYS, clock_time
from ...core.prefs import week_start_choices
from ...core.render import Page
from ...core.security import CSRF_FIELD
from .layout import Block, blocks_for_day, rows_on_day
from .model import (
    ALERT_CHOICES,
    BUSY_CHOICES,
    PALETTE,
    CalendarInfo,
    EventDetail,
    EventInput,
    EventRow,
    Invitation,
    InviteeInput,
    PageData,
    Suggestion,
    ViewSpec,
    month_first,
    view_days,
)
from .repeat import DAY_NAMES, DAY_SHORT, MONTH_NAMES, RepeatInput
from .urls import (
    calendar_check_url,
    delete_url,
    edit_url,
    event_check_url,
    event_key,
    event_url,
    new_event_url,
    page_url,
    shifted,
)

APP = APPS_BY_SLUG["calendar"]

#: Zones offered in the editor and the settings (an event's own zone is added when it is not here).
COMMON_ZONES = (
    "Europe/London",
    "Europe/Dublin",
    "Europe/Paris",
    "Europe/Berlin",
    "Europe/Madrid",
    "Europe/Rome",
    "Europe/Athens",
    "Europe/Moscow",
    "Africa/Cairo",
    "Africa/Johannesburg",
    "Asia/Dubai",
    "Asia/Kolkata",
    "Asia/Bangkok",
    "Asia/Shanghai",
    "Asia/Tokyo",
    "Asia/Seoul",
    "Australia/Sydney",
    "Pacific/Auckland",
    "America/Sao_Paulo",
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "America/Anchorage",
    "Pacific/Honolulu",
    "UTC",
)


def cls(*names: str | None) -> str:
    """A class list: the names that are not empty."""
    return " ".join(name for name in names if name)


@dataclass(frozen=True, slots=True)
class PageContext:
    """Everything the page views need (the data was read in one snapshot)."""

    spec: ViewSpec
    data: PageData
    zone: ZoneInfo
    clock: str
    week_start: int
    now: datetime
    csrf_token: str
    #: The open panel (the details of an event, the editor ...); ``None``: nothing selected.
    panel: Node = None
    #: The ``event`` key of the selected event, ``""`` for none.
    selected: str = ""
    #: ``"new"`` or ``"edit:<fid>"`` for the sidebar's inline calendar forms, ``""`` for none.
    sidebar_form: str = ""
    #: A message for the calendar forms (a name already taken ...).
    sidebar_error: str = ""
    #: The signed-in person, as the Organizer row names them.
    owner: str = ""

    @property
    def today(self) -> date:
        return self.now.astimezone(self.zone).date()

    @property
    def url(self) -> str:
        return page_url(self.spec.view, self.spec.day, query=self.spec.query, event=self.selected)


# --------------------------------------------------------------------------------------------
# Words and numbers
# --------------------------------------------------------------------------------------------


def day_name(day: date, *, short: bool = True) -> str:
    name = WEEKDAYS[day.weekday()]
    return name[:3] if short else name


def month_day(day: date) -> str:
    return f"{MONTHS[day.month - 1]} {day.day}"


def full_date(day: date) -> str:
    return f"{day_name(day)}, {month_day(day)}, {day.year}"


def hour_label(hour: int, clock: str) -> str:
    """The label of an hour line: ``1 AM`` ... ``Noon`` ... ``11 PM`` (``13:00`` for 24 hours)."""
    if clock == "24":
        return f"{hour:02d}:00"
    if hour == 12:
        return "Noon"
    return f"{hour % 12 or 12} {'AM' if hour < 12 else 'PM'}"


def time_range(start: datetime, end: datetime, zone: ZoneInfo, clock: str) -> str:
    return f"{clock_time(start, zone, clock)} \u2013 {clock_time(end, zone, clock)}"


def when_text(detail: EventDetail | EventRow, zone: ZoneInfo, clock: str) -> str:
    """When an event is, in the viewer's zone (an all-day event in its own dates)."""
    if detail.all_day:
        first, last = detail.first_day, detail.last_day
        if first == last:
            return f"{full_date(first)} \u00b7 All Day"
        return f"{month_day(first)} \u2013 {month_day(last)}, {last.year} \u00b7 All Day"
    first_local = detail.start.astimezone(zone)
    last_local = detail.end.astimezone(zone)
    if first_local.date() == last_local.date():
        span = time_range(detail.start, detail.end, zone, clock)
        return f"{full_date(first_local.date())} \u00b7 {span}"
    return (
        f"{month_day(first_local.date())}, {clock_time(detail.start, zone, clock)} \u2013 "
        f"{month_day(last_local.date())}, {clock_time(detail.end, zone, clock)}"
    )


def alert_text(minutes: int | None) -> str:
    if minutes is None:
        return "None"
    if minutes == 0:
        return "At time of event"
    if minutes % 1440 == 0:
        days = minutes // 1440
        return f"{days} day{'s' if days != 1 else ''} before"
    if minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours} hour{'s' if hours != 1 else ''} before"
    return f"{minutes} minute{'s' if minutes != 1 else ''} before"


def busy_text(busy: int) -> str:
    return dict(BUSY_CHOICES).get(busy, "Busy")


# --------------------------------------------------------------------------------------------
# Links that swap the pane or the panel
# --------------------------------------------------------------------------------------------


def pane_link(href: str, *children: Node, class_: str = "", label: str = "") -> Element:
    """A link that loads the pane in place (and still works as a plain link)."""
    extra = {"aria-label": label} if label else {}
    return a(
        {"class": class_} if class_ else {},
        extra,
        href=href,
        hx_get=href,
        hx_target="#cal-pane",
        hx_swap="outerHTML",
        hx_push_url="true",
    )[children]


def panel_link(href: str, *children: Node, class_: str = "", label: str = "") -> Element:
    """A link that loads the right-hand panel in place (and still works as a plain link)."""
    extra = {"aria-label": label} if label else {}
    return a(
        {"class": class_} if class_ else {},
        extra,
        href=href,
        hx_get=href,
        hx_target="#event-panel",
        hx_swap="outerHTML",
    )[children]


# --------------------------------------------------------------------------------------------
# Sidebar
# --------------------------------------------------------------------------------------------


def _check_button(ctx: PageContext, info: CalendarInfo) -> Element:
    return form(
        ".cal-check-form",
        method="post",
        action=f"/calendar/calendars/{info.fid}/visibility",
        hx_post=f"/calendar/calendars/{info.fid}/visibility",
        hx_target="#cal-pane",
        hx_swap="outerHTML",
    )[
        input(type="hidden", name=CSRF_FIELD, value=ctx.csrf_token),
        input(type="hidden", name="visible", value="0" if info.visible else "1"),
        input(type="hidden", name="return_to", value=ctx.url),
        button(
            {"class": cls("cal-check", f"cal-{info.colour}", "is-on" if info.visible else "")},
            type="submit",
            aria_pressed="true" if info.visible else "false",
            aria_label=f"{'Hide' if info.visible else 'Show'} {info.name}",
        )[icon("check", class_="cal-check-mark")],
    ]


def colour_picker(selected: str, *, name: str = "colour") -> Element:
    """The seven colours as radio dots."""
    return div(".cal-colours", role="radiogroup", aria_label="Colour")[
        [
            label({"class": cls("cal-dot-choice", f"cal-{colour}")}, title=colour.title())[
                input(type="radio", name=name, value=colour, checked=colour == selected),
                span(".cal-dot"),
                span(".visually-hidden")[colour.title()],
            ]
            for colour in PALETTE
        ]
    ]


def _calendar_form(ctx: PageContext, info: CalendarInfo | None) -> Element:
    """The inline form under the sidebar title: a new calendar, or the edit of one."""
    action = "/calendar/calendars" if info is None else f"/calendar/calendars/{info.fid}"
    chosen = info.colour if info is not None else PALETTE[len(ctx.data.calendars) % len(PALETTE)]
    return form(
        ".cal-inline-form",
        method="post",
        action=action,
        data_live_editing=True,
        # a new calendar has nothing to go stale; a rename goes stale when the folder changes
        data_live_check=NOTHING_TO_CHECK
        if info is None
        else calendar_check_url(info.fid, info.change_number),
    )[
        input(type="hidden", name=CSRF_FIELD, value=ctx.csrf_token),
        input(type="hidden", name="return_to", value=ctx.url),
        input(
            ".cal-name-input",
            type="text",
            name="name",
            value=info.name if info is not None else "",
            placeholder="Calendar name",
            maxlength="64",
            required=True,
            autofocus=True,
            aria_label="Calendar name",
        ),
        colour_picker(chosen),
        p(".form-error", role="alert")[ctx.sidebar_error] if ctx.sidebar_error else None,
        div(".cal-inline-actions")[
            a(".button", href=ctx.url)["Cancel"],
            button(".button.button-primary", type="submit")["Save" if info else "Add"],
        ],
    ]


def _calendar_row(ctx: PageContext, info: CalendarInfo) -> Element:
    if ctx.sidebar_form == f"edit:{info.fid}":
        return li(".cal-row.cal-row-editing")[_calendar_form(ctx, info)]
    menu = popover_menu(
        icon("ellipsis"),
        [
            menu_item(
                "Edit Calendar",
                icon_name="pencil",
                href=page_url(
                    ctx.spec.view, ctx.spec.day, query=ctx.spec.query, edit_calendar=info.fid
                ),
            ),
            menu_item(
                "Delete Calendar",
                icon_name="circle-minus",
                href=f"/calendar/calendars/{info.fid}/delete",
                danger=True,
            ),
        ],
        label=f"Options for {info.name}",
        class_="cal-row-menu",
        end=True,
    )
    return li({"class": cls("cal-row", "is-hidden" if not info.visible else "")})[
        _check_button(ctx, info),
        span(".cal-row-name")[info.name],
        menu,
    ]


def answer_form(
    mid: int,
    csrf_token: str,
    *,
    instance: str = "",
    repeats: bool = False,
    answered: str = "",
) -> Element:
    """Accept / Maybe / Decline for the invitation or attendee copy ``mid``, with the choice of
    replying to the organizer and a comment for them. A plain form (``303`` back to the page); with
    htmx the page redraws when the ``invitation-answered`` event arrives. ``repeats``: the copy is
    a series, so the answer is for This event (``instance``) or All events."""
    action = f"/calendar/invitations/{mid}/answer"
    return form(
        ".cal-answer-form",
        method="post",
        action=action,
        hx_post=action,
        hx_swap="none",
    )[
        input(type="hidden", name=CSRF_FIELD, value=csrf_token),
        input(type="hidden", name="occ", value=instance) if repeats else None,
        p(".cal-answered.secondary")[f"Your answer: {answered}"] if answered else None,
        input(
            ".cal-answer-comment",
            type="text",
            name="comment",
            placeholder="Add a comment (optional)",
            aria_label="Comment for the organizer",
            maxlength="500",
        ),
        div(".cal-answer-options")[
            select(name="send_reply", aria_label="Reply to the organizer")[
                option(value="1", selected=True)["Reply to organizer"],
                option(value="0")["Don't reply"],
            ],
            select(name="scope", aria_label="Which events")[
                option(value="this", selected=True)["This event"],
                option(value="all")["All events"],
            ]
            if repeats
            else None,
        ],
        div(".cal-answer-buttons")[
            button(".button.button-primary", type="submit", name="response", value="accept")[
                "Accept"
            ],
            button(".button", type="submit", name="response", value="tentative")["Maybe"],
            button(".button.button-danger", type="submit", name="response", value="decline")[
                "Decline"
            ],
        ],
    ]


def _invitation_item(invitation: Invitation, ctx: PageContext) -> Element:
    when = ""
    if invitation.start is not None:
        if invitation.all_day:
            when = f"{full_date(invitation.start.date())} \u00b7 All Day"
        else:
            local = invitation.start.astimezone(ctx.zone)
            at = clock_time(invitation.start, ctx.zone, ctx.clock)
            when = f"{full_date(local.date())} \u00b7 {at}"
    return li(".cal-invitation", data_invitation=str(invitation.mid))[
        span(".cal-invitation-title")[invitation.title],
        span(".cal-invitation-detail.secondary")[
            f"From {invitation.organizer}" if invitation.organizer else None
        ],
        span(".cal-invitation-detail.secondary")[when] if when else None,
        span(".cal-invitation-detail.secondary")[invitation.location]
        if invitation.location
        else None,
        span(".cal-invitation-detail.secondary")["Repeats"] if invitation.repeats else None,
        answer_form(invitation.mid, ctx.csrf_token),
    ]


def _invitations(ctx: PageContext) -> Element:
    count = len(ctx.data.invitations)
    return details(".menu.cal-inbox")[
        summary(".menu-button", aria_label=f"Invitations, {count}")[
            icon("inbox"),
            span(".cal-badge")[str(count)] if count else None,
        ],
        div(".menu-list.cal-invitations")[
            p(".cal-invitations-title")[f"Invitations \u00b7 {count}"],
            ul(".cal-invitation-list")[[_invitation_item(i, ctx) for i in ctx.data.invitations]]
            if count
            else p(".menu-note")["No invitations"],
        ],
    ]


def sidebar(ctx: PageContext) -> Element:
    view, day = ctx.spec.view, ctx.spec.day
    return aside("#cal-sidebar.cal-sidebar", aria_label="Calendars")[
        div(".cal-sidebar-top")[
            h2["Calendar"],
            _invitations(ctx),
            a(".menu-button", href="/calendar/settings", aria_label="Calendar settings")[
                icon("settings")
            ],
            a(
                ".menu-button.cal-mobile",
                href=ctx.url if ctx.sidebar_form else "#cal-pane",
                aria_label="Return to calendar",
            )[icon("x")],
        ],
        form(".cal-search", method="get", action="/calendar", role="search")[
            input(type="hidden", name="view", value=view),
            input(type="hidden", name="date", value=day.isoformat()),
            icon("search"),
            input(
                ".search-field",
                type="search",
                name="q",
                value=ctx.spec.query,
                placeholder="Search events",
                aria_label="Search events",
            ),
        ],
        mini_month(ctx),
        form(".cal-goto", id="goto", method="get", action="/calendar")[
            label(".visually-hidden", for_="goto-date")["Go to date"],
            input(type="hidden", name="view", value=view),
            input(
                "#goto-date",
                type="date",
                name="date",
                value=day.isoformat(),
                aria_label="Go to date",
            ),
            button(".button", type="submit")["Go"],
        ],
        div(".cal-sidebar-heading.sidebar-section-title")[
            h2["Calendars"],
            a(
                ".cal-add-calendar",
                href=page_url(view, day, query=ctx.spec.query, new_calendar=True),
                aria_label="Add Calendar",
            )[icon("plus")],
        ],
        _calendar_form(ctx, None) if ctx.sidebar_form == "new" else None,
        ul(".cal-list")[[_calendar_row(ctx, info) for info in ctx.data.calendars]],
        a(".cal-zone", href="/calendar/settings?section=formats")[
            icon("globe"), span[ctx.zone.key.replace("_", " ")]
        ],
    ]


# --------------------------------------------------------------------------------------------
# Toolbar
# --------------------------------------------------------------------------------------------


def toolbar(ctx: PageContext) -> Element:
    view, day, query = ctx.spec.view, ctx.spec.day, ctx.spec.query
    segments = [
        Segment(
            label.title(),
            label,
            href=page_url(label, day),
            attrs={
                "hx-get": page_url(label, day),
                "hx-target": "#cal-pane",
                "hx-swap": "outerHTML",
                "hx-push-url": "true",
            },
        )
        for label in ("day", "week", "month")
    ]
    return header(".cal-toolbar")[
        a(
            ".cal-mobile.cal-nav-button",
            href="#cal-sidebar",
            aria_label="Show calendars and search",
        )[icon("panel-left")],
        h1(".cal-title")[
            span(".cal-title-month")[MONTH_NAMES[day.month - 1]],
            " ",
            span(".cal-title-year")[str(day.year)],
        ],
        nav(".cal-nav", aria_label="Navigate")[
            pane_link(
                page_url(view, shifted(view, day, -1), query=query),
                icon("chevron-left"),
                class_="cal-nav-button",
                label="Previous",
            ),
            pane_link(
                page_url(view, ctx.today, query=query),
                "Today",
                class_="cal-nav-today",
            ),
            pane_link(
                page_url(view, shifted(view, day, 1), query=query),
                icon("chevron-right"),
                class_="cal-nav-button",
                label="Next",
            ),
        ],
        div(".cal-toolbar-centre")[segmented_control(segments, view, label="Calendar view")],
        panel_link(
            new_event_url(day),
            icon("plus"),
            span["New event"],
            class_="button button-primary cal-add",
            label="New event",
        ),
    ]


# --------------------------------------------------------------------------------------------
# Events in the views
# --------------------------------------------------------------------------------------------


def _event_attrs(ctx: PageContext, row: EventRow) -> dict[str, str | bool]:
    key = event_key(row.mid, row.instance)
    href = page_url(ctx.spec.view, ctx.spec.day, query=ctx.spec.query, event=key)
    panel = event_url(row.mid, instance=row.instance)
    attrs: dict[str, str | bool] = {
        "href": href,
        "hx-get": panel,
        "hx-target": "#event-panel",
        "hx-swap": "outerHTML",
        "data-event": key,
        "data-edit-url": edit_url(row.mid, instance=row.instance),
    }
    if row.movable:
        # What a drag needs: where the event is now (the viewer's wall clock; an all-day event is
        # a date), the version it was read at, and how many people a change would be mailed to.
        first = row.first_day.isoformat() if row.all_day else _wall_text(row.start, ctx.zone)
        last = row.last_day.isoformat() if row.all_day else _wall_text(row.end, ctx.zone)
        attrs |= {
            "data-start": first,
            "data-end": last,
            "data-change": str(row.change_number),
            "data-guests": str(row.guests),
            "data-movable": "1",
        }
    return attrs


def _wall_text(moment: datetime, zone: ZoneInfo) -> str:
    return moment.astimezone(zone).strftime("%Y-%m-%dT%H:%M")


def _event_classes(ctx: PageContext, row: EventRow, *extra: str) -> str:
    return cls(
        "cal-event",
        f"cal-{row.colour}",
        "is-selected" if ctx.selected == event_key(row.mid, row.instance) else "",
        "is-cancelled" if row.cancelled else "",
        "is-tentative" if row.role == "attendee" and row.response in (2, 5) else "",
        *extra,
    )


def _timed_block(ctx: PageContext, block: Block) -> Element:
    row = block.row
    first = block.first_row
    classes = _event_classes(
        ctx, row, f"r-{first}", f"s-{block.span}", f"c-{block.slice}-{block.slices}"
    )
    when = time_range(row.start, row.end, ctx.zone, ctx.clock)
    description = f"{row.title or '(No title)'}, {when}"
    return a(_event_attrs(ctx, row), class_=classes, title=description, aria_label=description)[
        span(".cal-event-title")[row.title or "(No title)"],
        span(".cal-event-time")[when] if block.span >= 3 else None,
        span(".cal-event-where")[row.location] if row.location and block.span >= 5 else None,
        span(".cal-resize", aria_hidden="true") if row.movable else None,
    ]


def _chip(ctx: PageContext, row: EventRow) -> Element:
    return a(_event_attrs(ctx, row), class_=_event_classes(ctx, row, "cal-chip-allday"))[
        span(".cal-event-title")[row.title or "(No title)"]
    ]


NOW_OFFSETS = 15  # the classes ``.now-off-0`` ... ``.now-off-14`` (minutes past the row's start)


def _now_placement(ctx: PageContext) -> str:
    """The time label in the gutter and the line on today's events share a minute slot."""
    local = ctx.now.astimezone(ctx.zone)
    minutes = local.hour * 60 + local.minute
    row, offset = minutes // 15 + 1, minutes % 15
    return cls(f"r-{min(row, 96)}", "s-1", f"now-off-{offset}")


def _day_column(ctx: PageContext, day: date) -> Element:
    blocks = blocks_for_day(list(ctx.data.rows), day, ctx.zone)
    is_today = day == ctx.today
    return div(
        {
            "class": cls(
                "cal-col",
                "is-today" if is_today else "",
                "is-weekend" if day.weekday() >= 5 else "",
            )
        },
        data_date=day.isoformat(),
    )[
        div(".cal-grid")[
            [_timed_block(ctx, block) for block in blocks],
            div(class_=cls("cal-now", _now_placement(ctx)), aria_hidden="true")
            if is_today
            else None,
        ]
    ]


#: The minutes either side of a full hour within which the now-line's label sits on the hour label.
NOW_LABEL_REACH = 18


def covered_hour(ctx: PageContext) -> int | None:
    """The hour label the red now-label sits on (the one it is within :data:`NOW_LABEL_REACH`
    minutes of), when today is on the page; ``None`` otherwise."""
    first, after = ctx.spec.days(ctx.week_start)
    if not first <= ctx.today < after or ctx.spec.view == "month":
        return None
    local = ctx.now.astimezone(ctx.zone)
    minutes = local.hour * 60 + local.minute
    nearest = round(minutes / 60)
    if 1 <= nearest <= 23 and abs(minutes - nearest * 60) <= NOW_LABEL_REACH:
        return nearest
    return None


def _hours(ctx: PageContext) -> Element:
    covered = covered_hour(ctx)
    first, after = ctx.spec.days(ctx.week_start)
    return div(".cal-hours", aria_hidden="true")[
        [
            div({"class": cls("cal-hour", "is-covered" if hour == covered else "")})[
                span(".cal-hour-label")[hour_label(hour, ctx.clock) if hour else ""]
            ]
            for hour in range(24)
        ],
        div(".cal-now-track")[
            span(class_=cls("cal-now-label", _now_placement(ctx)))[
                clock_time(ctx.now, ctx.zone, ctx.clock)
            ]
        ]
        if first <= ctx.today < after
        else None,
    ]


def _day_head(ctx: PageContext, day: date) -> Element:
    is_today = day == ctx.today
    return div(
        {
            "class": cls(
                "cal-day-head",
                "is-today" if is_today else "",
                "is-weekend" if day.weekday() >= 5 else "",
            )
        }
    )[
        pane_link(
            page_url("day", day, query=ctx.spec.query),
            span(".cal-day-num")[str(day.day)],
            " ",
            span(".cal-day-name")[day_name(day)],
            class_="cal-day-link",
        )
    ]


def _timed_view(ctx: PageContext, days: list[date]) -> Element:
    columns = f"cols-{len(days)}"
    one_day = len(days) == 1
    return div(
        {"class": cls("cal-view", f"cal-view-{ctx.spec.view}")}, data_new_url="/calendar/event/new"
    )[
        div(".cal-big-date")[
            span(".cal-big-num")[str(days[0].day)],
            span(".cal-big-name")[day_name(days[0], short=False)],
        ]
        if one_day
        else None,
        div({"class": cls("cal-head", columns)})[
            div(".cal-gutter"),
            [_day_head(ctx, day) for day in days] if not one_day else div(".cal-day-head-blank"),
        ],
        div({"class": cls("cal-allday", columns)})[
            div(".cal-gutter")[span(".cal-allday-label")["All Day"]],
            [
                div(".cal-allday-cell", data_date=day.isoformat())[
                    [
                        _chip(ctx, row)
                        for row in rows_on_day(list(ctx.data.rows), day, ctx.zone)
                        if row.all_day
                    ]
                ]
                for day in days
            ],
        ],
        div(".cal-scroll", data_scroll_hour=str(_scroll_hour(ctx)))[
            div({"class": cls("cal-body", columns)})[
                _hours(ctx),
                [_day_column(ctx, day) for day in days],
            ]
        ],
    ]


def _scroll_hour(ctx: PageContext) -> int:
    """The hour the time grid scrolls to: an hour before now, but never before 7 AM."""
    first, after = ctx.spec.days(ctx.week_start)
    if first <= ctx.today < after:
        return max(ctx.now.astimezone(ctx.zone).hour - 1, 7)
    return 7


def _month_chip(ctx: PageContext, row: EventRow) -> Element:
    if row.all_day:
        return li[_chip(ctx, row)]
    return li[
        a(_event_attrs(ctx, row), class_=_event_classes(ctx, row, "cal-line"))[
            span(".cal-line-dot"),
            span(".cal-line-title")[row.title or "(No title)"],
            span(".cal-line-time")[clock_time(row.start, ctx.zone, ctx.clock)],
        ]
    ]


MONTH_CELL_EVENTS = 4


def _month_cell(ctx: PageContext, day: date, month: int) -> Element:
    # All-day and multi-day chips take their own rows at the top, the timed entries follow.
    rows = rows_on_day(list(ctx.data.rows), day, ctx.zone)
    shown = rows[:MONTH_CELL_EVENTS]
    hidden = rows[MONTH_CELL_EVENTS:]
    label_text = f"{day.day} {MONTHS[day.month - 1]}" if day.day == 1 else str(day.day)
    return div(
        {
            "class": cls(
                "cal-cell",
                "is-other-month" if day.month != month else "",
                "is-weekend" if day.weekday() >= 5 else "",
                "is-today" if day == ctx.today else "",
            )
        },
        data_date=day.isoformat(),
    )[
        pane_link(
            page_url("day", day, query=ctx.spec.query),
            label_text,
            class_="cal-cell-num",
            label=f"{day_name(day, short=False)}, {month_day(day)}",
        ),
        ul(".cal-cell-allday")[[_month_chip(ctx, row) for row in shown if row.all_day]]
        if any(row.all_day for row in shown)
        else None,
        ul(".cal-cell-events")[[_month_chip(ctx, row) for row in shown if not row.all_day]],
        pane_link(
            page_url("day", day, query=ctx.spec.query),
            f"{len(hidden)} more",
            class_="cal-more",
        )
        if hidden
        else None,
    ]


def _month_view(ctx: PageContext) -> Element:
    first, after = view_days("month", ctx.spec.day, ctx.week_start)
    days = [first + timedelta(days=n) for n in range((after - first).days)]
    return div(".cal-view.cal-view-month")[
        div(".cal-month-head")[
            [
                span(
                    {"class": cls("cal-month-dayname", "is-sunday" if day.weekday() == 6 else "")}
                )[day_name(day)]
                for day in days[:7]
            ]
        ],
        div(".cal-month-grid")[[_month_cell(ctx, day, ctx.spec.day.month) for day in days]],
    ]


def _results(ctx: PageContext) -> Element:
    results = ctx.data.results or ()
    return div(".cal-view.cal-results")[
        div(".cal-results-head")[
            h2[f"Results for \u201c{ctx.spec.query}\u201d"],
            p(".secondary")[f"{len(results)} event{'s' if len(results) != 1 else ''}"],
            pane_link(page_url(ctx.spec.view, ctx.spec.day), "Clear search", class_="cal-clear"),
        ],
        ul(".cal-result-list")[
            [
                li[
                    a(
                        _event_attrs(ctx, row)
                        | {
                            "href": page_url(
                                "day",
                                row.first_day
                                if row.all_day
                                else row.start.astimezone(ctx.zone).date(),
                                event=event_key(row.mid, row.instance),
                            )
                        },
                        class_=cls("cal-result", f"cal-{row.colour}"),
                    )[
                        span(".cal-result-dot"),
                        span(".cal-result-main")[
                            span(".cal-event-title")[row.title or "(No title)"],
                            span(".secondary")[row.location] if row.location else None,
                        ],
                        span(".cal-result-when.secondary")[when_text(row, ctx.zone, ctx.clock)],
                    ]
                ]
                for row in results
            ]
        ]
        if results
        else p(".cal-no-results")["No events found."],
    ]


# --------------------------------------------------------------------------------------------
# Date navigator
# --------------------------------------------------------------------------------------------


def mini_month(ctx: PageContext) -> Element:
    day = ctx.spec.day
    first, after = view_days("month", day, ctx.week_start)
    days = [first + timedelta(days=n) for n in range((after - first).days)]
    view = ctx.spec.view
    week_start, week_end = ctx.spec.days(ctx.week_start)
    previous = shifted("month", month_first(day), -1)
    following = shifted("month", month_first(day), 1)
    return div(".cal-mini")[
        div(".cal-mini-head")[
            span(".cal-mini-title")[
                span(".cal-title-month")[MONTH_NAMES[day.month - 1]],
                " ",
                span(".cal-title-year")[str(day.year)],
            ],
            pane_link(
                page_url(view, previous),
                icon("chevron-left"),
                class_="cal-nav-button",
                label="Previous month",
            ),
            pane_link(
                page_url(view, following),
                icon("chevron-right"),
                class_="cal-nav-button",
                label="Next month",
            ),
        ],
        div(".cal-mini-grid")[
            [span(".cal-mini-dayname")[day_name(d)[0]] for d in days[:7]],
            [
                pane_link(
                    page_url("week" if view == "week" else "day", d),
                    span(".cal-mini-num")[str(d.day)],
                    span(".cal-mini-dot") if d in ctx.data.dots else None,
                    label=f"{day_name(d, short=False)}, {month_day(d)}",
                    class_=cls(
                        "cal-mini-day",
                        "in-week" if view == "week" and week_start <= d < week_end else "",
                        "is-other-month" if d.month != day.month else "",
                        "is-today" if d == ctx.today else "",
                        "is-current" if d == day else "",
                    ),
                )
                for d in days
            ],
        ],
    ]


# --------------------------------------------------------------------------------------------
# The panel: details, editor, deleting
# --------------------------------------------------------------------------------------------


def empty_panel() -> Element:
    return div("#event-panel.cal-panel.is-empty")[p(".cal-no-event")["No Event Selected"],]


def _panel(*children: Node, class_: str = "") -> Element:
    return div({"id": "event-panel", "class": cls("cal-panel", "is-open", class_)})[children]


def _row(icon_name: str, label_text: str, value: Node) -> list[Node]:
    return [dt[icon(icon_name), span(".visually-hidden")[label_text]], dd[value]]


#: An attendee's own answer (``EventDetail.response``) in words.
RESPONSE_WORDS = {2: "Maybe", 3: "Accepted", 4: "Declined", 5: "No answer yet"}


@dataclass(frozen=True, slots=True)
class Confirm:
    """ "Send update to N invitees?": what would be mailed and to how many."""

    invitees: int
    #: ``invite``, ``update`` or ``cancel``.
    kind: str

    @property
    def question(self) -> str:
        return f"Send update to {self.invitees} invitee{'' if self.invitees == 1 else 's'}?"

    @property
    def explanation(self) -> str:
        return {
            "invite": "They will get an invitation.",
            "cancel": "They will be told the meeting is cancelled.",
        }.get(self.kind, "They will get the changes.")


def details_panel(
    detail: EventDetail,
    ctx: PageContext,
    *,
    notes: Sequence[str] = (),
    notice: str = "",
) -> Element:
    """An event (or one occurrence) in the right-hand panel."""
    closing = page_url(ctx.spec.view, ctx.spec.day, query=ctx.spec.query)
    other_zone = ""
    if detail.zone_name and not detail.all_day and detail.zone_name != ctx.zone.key:
        try:
            own = ZoneInfo(detail.zone_name)
            other_zone = (
                f"{detail.zone_name}: {time_range(detail.start, detail.end, own, ctx.clock)}"
            )
        except (KeyError, ValueError, OSError):
            other_zone = ""
    return _panel(
        div(".cal-panel-head")[
            h2(".cal-panel-title")[detail.title or "(No title)"],
            a(".cal-panel-close", href=closing, aria_label="Close")[icon("x")],
        ],
        p(".cal-notice", role="status")[notice] if notice else None,
        [p(".cal-notice", role="status")[note] for note in notes],
        p(".cal-panel-calendar")[
            span({"class": cls("cal-dot-inline", f"cal-{detail.colour}")}),
            detail.calendar_name,
        ],
        dl(".cal-facts")[
            _row("clock", "When", when_text(detail, ctx.zone, ctx.clock)),
            _row("globe", "Time zone", other_zone) if other_zone else None,
            _row("map-pin", "Location", detail.location) if detail.location else None,
            _row("repeat", "Repeat", detail.repeat_text) if detail.repeats else None,
            _row("bell", "Alert", alert_text(detail.alert)) if detail.alert is not None else None,
            _row("calendar-days", "Show as", busy_text(detail.busy)) if detail.busy != 2 else None,
            _row("user-check", "Organizer", detail.organizer) if detail.organizer else None,
            _row(
                "users",
                "Invitees",
                ul(".cal-invitee-list")[
                    [
                        li[
                            span[invitee.name],
                            span(".cal-answer.secondary")[invitee.answer],
                        ]
                        for invitee in detail.invitees
                    ]
                ],
            )
            if detail.invitees
            else None,
            _row("pencil", "Notes", p(".cal-notes")[detail.notes]) if detail.notes else None,
        ],
        p(".cal-locked.secondary")[detail.locked] if detail.locked else None,
        answer_form(
            detail.mid,
            ctx.csrf_token,
            instance=detail.instance,
            repeats=detail.repeats,
            answered=RESPONSE_WORDS.get(detail.response or 5, ""),
        )
        if detail.role == "attendee" and not detail.cancelled
        else None,
        div(".cal-panel-actions")[
            panel_link(
                edit_url(detail.mid, instance=detail.instance),
                "Edit",
                class_="button",
            )
            if not detail.locked
            else None,
            panel_link(
                delete_url(detail.mid, instance=detail.instance),
                "Delete",
                class_="button button-danger",
            )
            if not detail.locked or detail.role == "attendee" or detail.beyond
            else None,
        ],
    )


def message_panel(text: str, ctx: PageContext, *, title: str = "") -> Element:
    """A panel that only says something (the event was deleted elsewhere ...)."""
    return _panel(
        div(".cal-panel-head")[
            h2(".cal-panel-title")[title or "Event"],
            a(
                ".cal-panel-close",
                href=page_url(ctx.spec.view, ctx.spec.day, query=ctx.spec.query),
                aria_label="Close",
            )[icon("x")],
        ],
        p(".cal-notice", role="alert")[text],
    )


def _field_error(errors: dict[str, str], name: str) -> Node:
    return p(".form-error", role="alert")[errors[name]] if name in errors else None


def _zone_options(selected: str, viewer: str) -> list[Element]:
    names = list(COMMON_ZONES)
    for extra in (selected, viewer):
        if extra and extra not in names:
            names.insert(0, extra)
    return [option(value=name, selected=name == selected)[name.replace("_", " ")] for name in names]


def _alert_options(selected: int | None) -> list[Element]:
    values: list[int | None] = [None, *ALERT_CHOICES]
    if selected is not None and selected not in values:
        values.append(selected)
        values.sort(key=lambda v: -1 if v is None else v)
    return [
        option(value="none" if v is None else str(v), selected=v == selected)[alert_text(v)]
        for v in values
    ]


def _repeat_block(repeat: RepeatInput, description: str, week_start: int) -> Element:
    days = repeat.days or ()
    ordered = [(week_start + i) % 7 for i in range(7)]
    kinds = [
        ("never", "Never"),
        ("daily", "Every Day"),
        ("weekly", "Every Week"),
        ("monthly", "Every Month"),
        ("yearly", "Every Year"),
        ("custom", "Custom\u2026"),
    ]
    if repeat.kind == "keep":
        kinds.insert(0, ("keep", description))
    return div(".repeat-block")[
        div(".cal-field")[
            label(for_="ev-repeat")["Repeat"],
            select("#ev-repeat", name="repeat")[
                [option(value=v, selected=v == repeat.kind)[text] for v, text in kinds]
            ],
        ],
        div(".repeat-custom")[
            div(".cal-field.cal-field-inline")[
                label(for_="ev-every")["Every"],
                input(
                    "#ev-every",
                    type="number",
                    name="rep_every",
                    min="1",
                    max="999",
                    value=str(repeat.every),
                ),
                select(name="rep_unit", aria_label="Unit")[
                    [
                        option(value=u, selected=u == repeat.unit)[
                            u.title() + ("s" if repeat.every != 1 else "")
                        ]
                        for u in ("day", "week", "month", "year")
                    ]
                ],
            ],
            div(".cal-field.repeat-weekdays", role="group", aria_label="On days")[
                [
                    label(".cal-weekday")[
                        input(type="checkbox", name="rep_days", value=str(d), checked=d in days),
                        span[DAY_SHORT[d]],
                    ]
                    for d in ordered
                ]
            ],
            div(".cal-field.repeat-monthmode")[
                label(for_="ev-monthmode")["Repeat by"],
                select("#ev-monthmode", name="rep_month_mode")[
                    option(value="date", selected=repeat.month_mode == "date")["Day of the month"],
                    option(value="nth", selected=repeat.month_mode == "nth")[
                        "Weekday (second Tuesday)"
                    ],
                ],
            ],
            div(".cal-field.cal-field-inline")[
                label(for_="ev-ends")["Ends"],
                select("#ev-ends", name="rep_ends")[
                    option(value="never", selected=repeat.ends == "never")["Never"],
                    option(value="until", selected=repeat.ends == "until")["On date"],
                    option(value="count", selected=repeat.ends == "count")["After"],
                ],
                input(
                    type="date",
                    name="rep_until",
                    class_="rep-until",
                    value=repeat.until.isoformat() if repeat.until else "",
                    aria_label="Last day",
                ),
                input(
                    type="number",
                    name="rep_count",
                    class_="rep-count",
                    min="1",
                    max="999",
                    value=str(repeat.count),
                    aria_label="Times",
                ),
            ],
        ],
    ]


def _confirm_block(confirm: Confirm) -> Element:
    """The question that stands between Save and the mail: Send mails; Cancel posts the form back
    (``cancel_update``) and the editor comes again with every typed value, nothing written. It takes
    the focus, so that what is typed on without a look at it goes into no field."""
    return div(".cal-confirm", role="alert", tabindex="-1", autofocus=True)[
        p(".cal-confirm-title")[confirm.question],
        p(".secondary")[confirm.explanation],
        div(".dialog-actions")[
            button(
                ".dialog-button.dialog-button-primary", type="submit", name="send_update", value="1"
            )["Send"],
            button(
                ".dialog-button",
                type="submit",
                name="cancel_update",
                value="1",
                formnovalidate=True,
                data_cancel=True,
            )["Cancel"],
        ],
    ]


def _invitees_field(
    invitees: Sequence[InviteeInput],
    organizer: str,
    answers: Mapping[str, str],
    suggestions: Sequence[Suggestion],
    errors: dict[str, str],
) -> Element:
    """The Invitees row: the organizer, each invitee as a chip with their answer (uncheck to take
    them off), an address field with suggestions as you type, and Done."""
    return div(".cal-field.cal-invitees", data_invitees=True)[
        label(for_="ev-invitee-add")["Invitees"],
        div(".cal-invitees-body")[
            p(".cal-organizer.secondary")[f"Organizer: {organizer}"] if organizer else None,
            ul(".cal-invitee-chips")[
                [
                    li(".cal-invitee-chip")[
                        label(".cal-invitee-row")[
                            input(
                                type="checkbox",
                                name="invitee",
                                value=person.text,
                                checked=True,
                            ),
                            span(".cal-invitee-name")[person.label],
                            span(".cal-answer.secondary")[answers[person.email.lower()]]
                            if person.email.lower() in answers
                            else None,
                        ]
                    ]
                    for person in invitees
                ]
            ],
            div(".cal-invitee-add")[
                input(
                    "#ev-invitee-add",
                    type="text",
                    name="invitee_add",
                    placeholder="Add invitees",
                    autocomplete="off",
                    list="ev-invitee-suggestions",
                    hx_get="/calendar/invitees",
                    hx_trigger="input changed delay:250ms",
                    hx_target="#ev-invitee-suggestions",
                    hx_swap="innerHTML",
                ),
                button(".button.cal-invitee-done", type="button", data_invitee_done=True)["Done"],
                datalist("#ev-invitee-suggestions")[invitee_options(suggestions)],
            ],
            p(".form-error", role="alert")[errors["invitees"]] if "invitees" in errors else None,
        ],
    ]


def invitee_options(suggestions: Sequence[Suggestion]) -> list[Element]:
    """The ``<option>``s of the address suggestions (the value is what the field takes)."""
    return [option(value=suggestion.text)[suggestion.email] for suggestion in suggestions]


def edit_panel(
    ctx: PageContext,
    data: EventInput,
    *,
    mid: int | None,
    errors: dict[str, str] | None = None,
    description: str = "",
    repeats: bool = False,
    organizer: str = "",
    answers: Mapping[str, str] | None = None,
    suggestions: Sequence[Suggestion] = (),
    confirm: Confirm | None = None,
) -> Element:
    """The Edit Event panel (new when ``mid`` is ``None``): title, location, calendar, All Day,
    Starts / Ends, time zone, Repeat, one alert, Show as, Invitees, notes; Delete, Cancel, Save.
    ``confirm`` turns the buttons into "Send update to N invitees?" (Send / Cancel)."""
    errors = errors or {}
    action = "/calendar/event/new" if mid is None else f"/calendar/event/{mid}"
    closing = page_url(ctx.spec.view, ctx.spec.day, query=ctx.spec.query, event=ctx.selected)
    current = next((c for c in ctx.data.calendars if c.fid == data.calendar_fid), None)
    return _panel(
        form(
            ".event-form",
            method="post",
            action=action,
            hx_post=action,
            hx_target="#cal-pane",
            hx_swap="outerHTML",
            data_live_editing=True,
            # the event (a series' master, for an occurrence) as the form was built from it
            data_live_check=NOTHING_TO_CHECK
            if mid is None
            else event_check_url(mid, data.change_number),
            novalidate=True,
        )[
            input(type="hidden", name=CSRF_FIELD, value=ctx.csrf_token),
            input(type="hidden", name="view", value=ctx.spec.view),
            input(type="hidden", name="date", value=ctx.spec.day.isoformat()),
            input(type="hidden", name="change_number", value=str(data.change_number)),
            input(type="hidden", name="occ", value=data.occurrence),
            div(".cal-panel-head")[
                h2(".cal-panel-title")["Edit Event" if mid is not None else "New Event"],
                a(".cal-panel-close", href=closing, aria_label="Close")[icon("x")],
            ],
            p(".form-error", role="alert")["Check the highlighted fields."] if errors else None,
            _confirm_block(confirm) if confirm is not None else None,
            div(".cal-field")[
                input(
                    ".cal-title-input",
                    type="text",
                    name="title",
                    value=data.title,
                    placeholder="Event title",
                    aria_label="Title",
                    autofocus=confirm is None,
                ),
                _field_error(errors, "title"),
            ],
            div(".cal-field")[
                input(
                    type="text",
                    name="location",
                    value=data.location,
                    placeholder="Location or video call",
                    aria_label="Location",
                ),
                _field_error(errors, "location"),
            ],
            div(".cal-field.cal-field-calendar")[
                label(for_="ev-calendar")["Calendar"],
                span({"class": cls("cal-dot-inline", f"cal-{current.colour}" if current else "")}),
                select("#ev-calendar", name="calendar")[
                    [
                        option(value=str(c.fid), selected=c.fid == data.calendar_fid)[c.name]
                        for c in ctx.data.calendars
                    ]
                ],
                _field_error(errors, "calendar"),
            ],
            div(".cal-field.cal-field-switch")[
                label(for_="ev-allday")["All Day"],
                label(".switch")[
                    input(
                        "#ev-allday",
                        type="checkbox",
                        name="all_day",
                        value="1",
                        role="switch",
                        checked=data.all_day,
                    ),
                    span(".switch-track"),
                ],
                _field_error(errors, "all_day"),
            ],
            div(".cal-field.cal-field-when")[
                label(for_="ev-start-date")["Starts"],
                input(
                    "#ev-start-date",
                    type="date",
                    name="start_date",
                    value=data.start_date.isoformat() if data.start_date else "",
                ),
                input(
                    ".time-field",
                    type="time",
                    name="start_time",
                    value=data.start_time.strftime("%H:%M") if data.start_time else "",
                    aria_label="Start time",
                ),
                _field_error(errors, "start_date"),
                _field_error(errors, "start_time"),
            ],
            div(".cal-field.cal-field-when")[
                label(for_="ev-end-date")["Ends"],
                input(
                    "#ev-end-date",
                    type="date",
                    name="end_date",
                    value=data.end_date.isoformat() if data.end_date else "",
                ),
                input(
                    ".time-field",
                    type="time",
                    name="end_time",
                    value=data.end_time.strftime("%H:%M") if data.end_time else "",
                    aria_label="End time",
                ),
                _field_error(errors, "end_date"),
                _field_error(errors, "end_time"),
            ],
            div(".cal-field.time-field")[
                label(for_="ev-zone")["Time Zone"],
                select("#ev-zone", name="zone")[
                    _zone_options(data.zone, ctx.zone.key),
                    option(value="other")["Other\u2026"],
                ],
                input(
                    ".zone-other",
                    type="text",
                    name="zone_other",
                    placeholder="e.g. America/Toronto",
                    aria_label="Other time zone",
                ),
                _field_error(errors, "zone"),
            ],
            _repeat_block(data.repeat, description, ctx.week_start),
            _field_error(errors, "repeat"),
            _field_error(errors, "rep_every"),
            _field_error(errors, "rep_until"),
            _field_error(errors, "rep_count"),
            div(".cal-field")[
                label(for_="ev-alert")["Alert"],
                select("#ev-alert", name="alert")[_alert_options(data.alert)],
            ],
            div(".cal-field")[
                label(for_="ev-busy")["Show as"],
                select("#ev-busy", name="busy")[
                    [
                        option(value=str(v), selected=v == data.busy)[text]
                        for v, text in BUSY_CHOICES
                    ]
                ],
            ],
            _invitees_field(data.invitees, organizer, answers or {}, suggestions, errors),
            div(".cal-field")[
                textarea(name="notes", rows="4", placeholder="Notes", aria_label="Notes")[
                    data.notes
                ],
                _field_error(errors, "notes"),
            ],
            [
                div(".cal-field.cal-scope")[
                    label(".cal-scope-choice")[
                        input(
                            type="radio",
                            name="scope",
                            value="this",
                            checked=data.scope == "this",
                        ),
                        span["This event"],
                    ],
                    label(".cal-scope-choice")[
                        input(
                            type="radio",
                            name="scope",
                            value="all",
                            checked=data.scope != "this",
                        ),
                        span["All events"],
                    ],
                ],
                p(".cal-scope-note.secondary")[
                    "This event changes only this occurrence: its title, location, time, alert, "
                    "Show as and notes. All Day, Time Zone, Calendar, Repeat and Invitees belong "
                    "to All events."
                ],
            ]
            if repeats
            else input(type="hidden", name="scope", value="all"),
            div(".cal-panel-actions.cal-editor-actions")[
                panel_link(
                    delete_url(mid, instance=data.occurrence),
                    "Delete",
                    class_="button button-danger cal-delete",
                )
                if mid is not None
                else None,
                a(".button", href=closing, data_cancel=True)["Cancel"] if confirm is None else None,
                button(".button.button-primary.cal-save", type="submit")["Save"]
                if confirm is None
                else None,
            ],
        ]
    )


def delete_panel(detail: EventDetail, ctx: PageContext) -> Element:
    """Delete: a series asks This event or All events (only "All events" when the panel names no
    occurrence: "This event" needs one); a single event asks to confirm. A meeting
    with invitees asks "Send update to N invitees?" -- its buttons are the Send."""
    action = f"/calendar/event/{detail.mid}/delete"
    prompt = Confirm(detail.guests, "cancel") if detail.guests else None

    def choice(scope: str, text: str, *, danger: bool = True) -> Element:
        return form(
            ".cal-delete-form",
            method="post",
            action=action,
            hx_post=action,
            hx_target="#cal-pane",
            hx_swap="outerHTML",
        )[
            input(type="hidden", name=CSRF_FIELD, value=ctx.csrf_token),
            input(type="hidden", name="view", value=ctx.spec.view),
            input(type="hidden", name="date", value=ctx.spec.day.isoformat()),
            input(type="hidden", name="change_number", value=str(detail.change_number)),
            input(type="hidden", name="occ", value=detail.instance),
            input(type="hidden", name="scope", value=scope),
            input(type="hidden", name="send_update", value="1") if prompt else None,
            button(
                {"class": cls("dialog-button", "dialog-button-danger" if danger else "")},
                type="submit",
            )[text],
        ]

    closing = page_url(
        ctx.spec.view,
        ctx.spec.day,
        query=ctx.spec.query,
        event=event_key(detail.mid, detail.instance),
    )
    return _panel(
        div(".cal-panel-head")[h2(".cal-panel-title")["Delete Event"],],
        p(".secondary")[detail.title or "(No title)"],
        div(".cal-confirm", role="alert")[
            p(".cal-confirm-title")[prompt.question], p(".secondary")[prompt.explanation]
        ]
        if prompt
        else None,
        div(".dialog-actions")[
            choice(
                "this", "Send and Delete This Event Only" if prompt else "Delete This Event Only"
            )
            if detail.repeats and detail.instance
            else None,
            choice(
                "all",
                ("Send and Delete All Events" if detail.repeats else "Send and Delete Event")
                if prompt
                else ("Delete All Events" if detail.repeats else "Delete Event"),
            ),
            a(".dialog-button", href=closing, data_cancel=True)["Cancel"],
        ],
        class_="cal-panel-delete",
    )


def delete_calendar_dialog(
    info: CalendarInfo, events: int, ctx: PageContext, *, error: str = ""
) -> Element:
    """The confirmation for deleting a calendar (the default one only says it cannot be)."""
    cancel = page_url(ctx.spec.view, ctx.spec.day)
    if info.is_default:
        return confirm_dialog(
            title="Can\u2019t Delete This Calendar",
            text=error or "The default calendar cannot be deleted.",
            confirm_label="OK",
            action=cancel,
            csrf_token=ctx.csrf_token,
            cancel_href=cancel,
        )
    return confirm_dialog(
        title=f"Delete \u201c{info.name}\u201d?",
        text=error
        or (
            f"This also deletes its {events} event{'s' if events != 1 else ''}."
            if events
            else "This calendar has no events."
        ),
        confirm_label="Delete Calendar",
        action=f"/calendar/calendars/{info.fid}/delete",
        csrf_token=ctx.csrf_token,
        cancel_href=cancel,
        danger=True,
        fields={"return_to": cancel},
    )


# --------------------------------------------------------------------------------------------
# The page
# --------------------------------------------------------------------------------------------


def _view_body(ctx: PageContext) -> Element:
    if ctx.data.results is not None:
        return _results(ctx)
    if ctx.spec.view == "month":
        return _month_view(ctx)
    first, after = ctx.spec.days(ctx.week_start)
    days = [first + timedelta(days=n) for n in range((after - first).days)]
    return _timed_view(ctx, days)


#: The most skipped events the notice names.
SKIPPED_NAMED = 5


def _skipped_notice(ctx: PageContext) -> Node:
    """Repeating events the page could not draw (too long to expand, or past the calendar's
    years), named and linked, so they can still be opened and deleted."""
    skipped = ctx.data.skipped
    if not skipped:
        return None
    named = skipped[:SKIPPED_NAMED]
    more = len(skipped) - len(named)
    links: list[Node] = []
    for index, event in enumerate(named):
        if index:
            links.append(", ")
        links.append(
            panel_link(event_url(event.mid), event.title or "(No title)", class_="cal-skipped-link")
        )
    return p(".cal-notice.cal-skipped", role="status")[
        "Not shown in this view, the repeat takes too long to work out: ",
        links,
        f" and {more} more" if more else None,
    ]


def calendar_pane(ctx: PageContext) -> Element:
    """The live pane: everything of the page that follows the data."""
    panel = ctx.panel if ctx.panel is not None else empty_panel()
    return live_pane(
        "cal-pane",
        url=ctx.url,
        watermark=ctx.data.watermark,
        class_=cls("cal-app", f"view-{ctx.spec.view}"),
        content=[
            sidebar(ctx),
            div(".cal-main")[
                toolbar(ctx), _skipped_notice(ctx), section(".cal-view-wrap")[_view_body(ctx)]
            ],
            aside("#cal-aside.cal-aside", aria_label="Event details")[panel],
        ],
    )


def calendar_page(ctx: PageContext, *, overlay: Node = None) -> Page:
    return Page(
        title=f"{MONTH_NAMES[ctx.spec.day.month - 1]} {ctx.spec.day.year} - Calendar - Webmail",
        content=[calendar_pane(ctx), overlay],
        app=APP,
        styles=("css/grid.css",),
    )


# --------------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------------

SETTINGS_SECTIONS = (
    SheetSection(
        "appearance", "Week start", "/calendar/settings?section=appearance", "calendar", "red"
    ),
    SheetSection("formats", "Time", "/calendar/settings?section=formats", "globe", "blue"),
    SheetSection("events", "Events", "/calendar/settings?section=events", "bell", "orange"),
)


def settings_content(
    section_key: str,
    *,
    week_start: int,
    clock: str,
    timezone: str,
    calendars: Sequence[CalendarInfo],
    default_calendar: int,
    default_alert: int | None,
    csrf_token: str,
    error: str = "",
) -> Element:
    """The form of one section of the Calendar settings sheet."""
    action = "/calendar/settings"
    if section_key == "formats":
        zones = list(COMMON_ZONES)
        if timezone and timezone not in zones:
            zones.insert(0, timezone)
        fields: list[Node] = [
            div(".field")[
                label(for_="set-clock")["Time format"],
                select("#set-clock", name="clock")[
                    option(value="12", selected=clock == "12")["12-hour (2:30 PM)"],
                    option(value="24", selected=clock == "24")["24-hour (14:30)"],
                ],
            ],
            div(".field")[
                label(for_="set-zone")["Time zone"],
                select("#set-zone", name="timezone")[
                    [option(value=z, selected=z == timezone)[z.replace("_", " ")] for z in zones]
                ],
            ],
        ]
    elif section_key == "events":
        fields = [
            div(".field")[
                label(for_="set-calendar")["Default calendar"],
                select("#set-calendar", name="default_calendar")[
                    [
                        option(value=str(c.fid), selected=c.fid == default_calendar)[c.name]
                        for c in calendars
                    ]
                ],
            ],
            div(".field")[
                label(for_="set-alert")["Default alert"],
                select("#set-alert", name="default_alert")[_alert_options(default_alert)],
            ],
        ]
    else:
        fields = [
            div(".field")[
                label(for_="set-week")["Start week on"],
                select("#set-week", name="week_start")[
                    [
                        option(value=str(d), selected=d == week_start)[DAY_NAMES[d]]
                        for d in week_start_choices(week_start)
                    ]
                ],
            ],
        ]
    return form(".cal-settings-form", method="post", action=action)[
        input(type="hidden", name=CSRF_FIELD, value=csrf_token),
        input(type="hidden", name="section", value=section_key),
        p(".cal-settings-intro")[
            "These preferences apply across webmail. Manage them together in ",
            a(href="/settings#regional")["Date and time"],
            ".",
        ]
        if section_key != "events"
        else p(".cal-settings-intro")["Use these defaults for new events you create on the web."],
        p(".form-error", role="alert")[error] if error else None,
        fields,
        button(".button.button-primary", type="submit")["Save"],
    ]


def settings_overlay(section_key: str, content: Node, *, close_href: str) -> Element:
    return settings_sheet(
        "Calendar settings", SETTINGS_SECTIONS, section_key, content, close_href=close_href
    )
