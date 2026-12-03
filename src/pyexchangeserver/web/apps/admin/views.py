"""The admin pages (htpy). Everything that comes from outside (an address, a user agent) is passed
as a child or an attribute value, which htpy escapes; nothing here builds markup from text."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from htpy import Element, Node, a, button, div, form, h1, h2, input, label, li, p, span, time, ul
from htpy import nav as html_nav

from ...core.components.icons import icon
from ...core.components.shell import AppInfo
from ...core.dates import clock_time
from ...core.security import CSRF_FIELD
from .model import AuditLine

APP = AppInfo("admin", "Admin", "shield-check", live=False)

TITLE_ELEVATE = "Admin sign-in - Webmail"
TITLE_CONFIRM = "Confirm - Webmail"

#: One wording for a wrong password, a wrong code and a blocked address: the page never says which.
FAILED_MESSAGE = (
    "That password or code is not right, or there were too many attempts. Try again later."
)
LOCKED_MESSAGE = (
    "There were too many wrong codes for this account. The code step is locked for a while."
)
NO_TWO_STEP_MESSAGE = (
    "Admin needs two-step sign-in, and this account has not set it up. Set it up first, "
    "then come back."
)


def _step_form(
    *,
    action: str,
    csrf_token: str,
    heading: str,
    lead: str,
    button_label: str,
    wanted: str,
    error: str | None = None,
    setup_link: bool = False,
) -> Element:
    fields = (
        None
        if setup_link
        else [
            input(type="hidden", name=CSRF_FIELD, value=csrf_token),
            input(type="hidden", name="next", value=wanted),
            div(".field")[
                label(for_="admin-password")["Password"],
                input(
                    "#admin-password",
                    type="password",
                    name="password",
                    autocomplete="current-password",
                    required=True,
                    autofocus=True,
                ),
            ],
            div(".field")[
                label(for_="admin-code")["Code from your authenticator app, or a recovery code"],
                input(
                    "#admin-code",
                    type="text",
                    name="code",
                    inputmode="numeric",
                    autocomplete="one-time-code",
                    autocapitalize="characters",
                    autocorrect="off",
                    spellcheck="false",
                    required=True,
                ),
            ],
            button(".button.button-primary", type="submit")[button_label],
        ]
    )
    return div(".admin-step")[
        form(".admin-step-card", method="post", action=action)[
            icon("shield-check", class_="icon-large"),
            h1[heading],
            p(".admin-lead")[lead],
            p(".form-error", role="alert")[error] if error else None,
            fields,
            a(".button.button-primary", href="/settings/two-step")["Set up two-step sign-in"]
            if setup_link
            else None,
            a(".admin-step-back", href="/")["Back to the apps"],
        ]
    ]


def elevate_content(
    *, csrf_token: str, wanted: str, error: str | None = None, setup_link: bool = False
) -> Element:
    return _step_form(
        action="/admin/elevate",
        csrf_token=csrf_token,
        heading="Open the admin",
        lead=(
            "Your mailbox password and a fresh code, once more: the admin is guarded "
            "more strictly than your mail."
        ),
        button_label="Open the admin",
        wanted=wanted,
        error=error,
        setup_link=setup_link,
    )


def confirm_content(*, csrf_token: str, wanted: str, error: str | None = None) -> Element:
    return _step_form(
        action="/admin/confirm",
        csrf_token=csrf_token,
        heading="Confirm it is you",
        lead="This changes something. Repeat your password and a fresh code to go on.",
        button_label="Confirm",
        wanted=wanted,
        error=error,
    )


# ---------------------------------------------------------------------------------------------
# The shell: sidebar, panels, dashboard
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Panel:
    """One entry of the sidebar. ``built`` goes true when a bundle fills the panel in."""

    slug: str
    title: str
    icon: str
    path: str
    blurb: str


#: The sidebar, in order. Every panel is listed; one not built yet answers a plain
#: "not built yet" page (routes.py), and a later bundle replaces that handler by listing its slug
#: in ``routes.BUILT``.
PANELS: tuple[Panel, ...] = (
    Panel("dashboard", "Dashboard", "layout-dashboard", "/admin", "How things stand."),
    Panel("users", "Users", "users", "/admin/users", "Accounts, passwords, devices, sharing."),
    Panel("domains", "Domains", "globe", "/admin/domains", "Domains, DNS, DKIM and mail tests."),
    Panel("queue", "Mail queue", "inbox", "/admin/queue", "What is waiting to be delivered."),
    Panel("forwarding", "Forwarding", "send", "/admin/forwarding", "Rules that send mail on."),
    Panel("antispam", "Anti-spam", "shield", "/admin/antispam", "Spam filtering and greylisting."),
    Panel("health", "Health", "activity", "/admin/health", "Checks of the server and its mail."),
    Panel("backups", "Backups", "hard-drive", "/admin/backups", "Backups, alerts and restores."),
    Panel("logs", "Logs", "scroll-text", "/admin/logs", "The server's recent log lines."),
    Panel("settings", "Settings", "settings", "/admin/settings", "Server settings and access."),
    Panel("admins", "Admins", "key-round", "/admin/admins", "Who may use this admin."),
    Panel("audit", "Audit log", "clipboard-list", "/admin/audit", "Everything done here."),
)
PANELS_BY_SLUG = {panel.slug: panel for panel in PANELS}


def nav(active: str) -> Element:
    return html_nav(".admin-nav", aria_label="Admin sections")[
        [
            a(
                ".sidebar-item.admin-nav-item",
                {"aria-current": "page"} if panel.slug == active else {},
                href=panel.path,
            )[icon(panel.icon), span(".sidebar-item-label")[panel.title]]
            for panel in PANELS
        ]
    ]


def session_box(
    *, csrf_token: str, address: str, until: datetime | None, sudo: bool, clock: str, zone: ZoneInfo
) -> Element:
    """Who is in, how long the admin stays open, and a way to leave it."""
    return div(".admin-session")[
        span(".admin-session-who")[address],
        time(
            ".admin-session-left",
            data_admin_until=until.isoformat(timespec="seconds") if until else "",
            datetime=until.isoformat(timespec="seconds") if until else "",
        )[
            f"Open until {clock_time(until, zone, clock)} if you stay active"
            if until
            else "Not open"
        ],
        span(".admin-session-sudo")["Changes unlocked for a few minutes"] if sudo else None,
        form(".admin-leave", method="post", action="/admin/leave")[
            input(type="hidden", name=CSRF_FIELD, value=csrf_token),
            button(".button", type="submit")[icon("log-out"), " Leave the admin"],
        ],
    ]


def shell(*, active: str, content: Node, session: Element) -> Element:
    """The admin's frame: the sidebar (a row of tabs on a phone) beside the page's content."""
    return div(".admin-shell")[
        div(".admin-side")[nav(active), session],
        div(".admin-main")[content],
    ]


def page_head(title: str, lead: str = "") -> Element:
    return div(".admin-head")[h1[title], p(".admin-lead")[lead] if lead else None]


def not_built_content(panel: Panel) -> Element:
    return div(".admin-page")[
        page_head(panel.title, panel.blurb),
        div(".admin-card.admin-empty")[
            icon(panel.icon, class_="icon-large"),
            h2["Not built yet"],
            p["This part of the admin is on its way. Nothing is wrong."],
            a(".button", href="/admin")["Back to the dashboard"],
        ],
    ]


@dataclass(frozen=True)
class LaunchItem:
    """One line of the launch checklist: what to do, where, and whether it is done. ``state`` is
    ``done``, ``todo`` or ``unknown`` (it could not be judged, e.g. the helper is not running)."""

    label: str
    where: str
    href: str
    state: str
    note: str = ""


@dataclass(frozen=True)
class HealthSummary:
    #: ok | warn | bad
    status: str
    #: the titles of what is not fine (plain words from the checks, never from outside)
    problems: tuple[str, ...] = ()
    helper_present: bool = True


_STATE_WORDS = {"done": "Done", "todo": "To do", "unknown": "Not known"}
_HEALTH_WORDS = {
    "ok": "Everything looks fine.",
    "warn": "Something needs a look.",
    "bad": "Something needs attention now.",
}


def health_card(summary: HealthSummary) -> Element:
    return div(".admin-card")[
        h2["Health"],
        p[
            span(
                ".admin-badge.admin-badge-ok"
                if summary.status == "ok"
                else ".admin-badge.admin-badge-warn"
                if summary.status == "warn"
                else ".admin-badge.admin-badge-off"
            )[_HEALTH_WORDS.get(summary.status, "")],
        ],
        ul(".admin-facts")[[li[problem] for problem in summary.problems]]
        if summary.problems
        else None,
        p(".admin-note")["The monitor's results need the helper, which is not running."]
        if not summary.helper_present
        else None,
        a(href="/admin/health")["Open the Health page"],
    ]


def launch_card(items: Sequence[LaunchItem]) -> Element:
    return div(".admin-card")[
        h2["Getting started"],
        p(".admin-note")[
            "The steps of a new server, in order. Each links to the page where it is done."
        ],
        ul(".admin-checklist")[
            [
                li(".admin-check.admin-launch-done" if item.state == "done" else ".admin-check")[
                    icon("circle-check"),
                    span(".admin-check-label")[item.label],
                    a(".admin-check-where", href=item.href)[item.where],
                    span(".admin-badge")[_STATE_WORDS.get(item.state, "")],
                    span(".admin-note")[item.note] if item.note else None,
                ]
                for item in items
            ]
        ],
    ]


def dashboard_content(
    *,
    name: str,
    lines: Sequence[AuditLine],
    clock: str,
    zone: ZoneInfo,
    health: HealthSummary,
    launch: Sequence[LaunchItem],
) -> Element:
    return div(".admin-page")[
        page_head(
            f"Welcome, {name}" if name else "Welcome", "Everything about this server, in one place."
        ),
        div(".admin-grid")[
            health_card(health),
            launch_card(launch),
            div(".admin-card")[
                h2["Recent activity"],
                ul(".admin-activity")[
                    [
                        li(".admin-activity-row")[
                            span(".admin-activity-what")[line.action],
                            span(".admin-activity-who")[line.actor],
                            span(".admin-activity-target")[line.target] if line.target else None,
                            span(".admin-activity-when")[clock_time(line.at, zone, clock)],
                        ]
                        for line in lines
                    ]
                ]
                if lines
                else p(".admin-note")["Nothing has been done here yet."],
                a(href="/admin/audit")["Open the audit log"],
            ],
        ],
    ]
