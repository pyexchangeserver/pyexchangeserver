"""The admin pages (htpy). Everything that comes from outside (an address, a user agent) is passed
as a child or an attribute value, which htpy escapes; nothing here builds markup from text."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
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
    p,
    progress,
    span,
    time,
    ul,
)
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
            div(".admin-step-back")[
                a(href="/")["Back to the apps"],
                a(href="/settings")["Personal settings"],
            ],
        ]
    ]


def elevate_content(
    *, csrf_token: str, wanted: str, error: str | None = None, setup_link: bool = False
) -> Element:
    return _step_form(
        action="/admin/elevate",
        csrf_token=csrf_token,
        heading="Server administration",
        lead=(
            "Enter your mailbox password and a fresh code to manage this server "
            "and all its accounts."
        ),
        button_label="Continue to Admin",
        wanted=wanted,
        error=error,
        setup_link=setup_link,
    )


def confirm_content(*, csrf_token: str, wanted: str, error: str | None = None) -> Element:
    return _step_form(
        action="/admin/confirm",
        csrf_token=csrf_token,
        heading="Confirm it is you",
        lead="Enter your password and a fresh code to authorize changes to this server.",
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
    groups = {
        "dashboard": "Server",
        "queue": "Mail flow",
        "health": "Operations",
        "settings": "Administration",
    }
    return html_nav("#admin-sections.admin-nav", aria_label="Admin sections")[
        [
            [
                span(".admin-nav-heading")[groups[panel.slug]] if panel.slug in groups else None,
                a(
                    ".sidebar-item.admin-nav-item",
                    {"aria-current": "page"} if panel.slug == active else {},
                    href=panel.path,
                )[
                    icon(panel.icon),
                    span(".sidebar-item-label")[
                        "Server settings" if panel.slug == "settings" else panel.title
                    ],
                ],
            ]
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
        )[f"If idle, closes at {clock_time(until, zone, clock)}" if until else "Not open"],
        span(".admin-session-sudo")["Changes unlocked briefly"] if sudo else None,
        form(".admin-leave", method="post", action="/admin/leave")[
            input(type="hidden", name=CSRF_FIELD, value=csrf_token),
            button(".button", type="submit")[icon("log-out"), " Leave the admin"],
        ],
    ]


def shell(*, active: str, content: Node, session: Element) -> Element:
    """The section list is collapsible on small screens, visible by default without JS."""
    return div(".admin-shell")[
        div(".admin-side")[
            button(".admin-nav-toggle", type="button", aria_controls="admin-sections")[
                icon("menu"),
                "Admin",
                icon("chevron-right"),
                PANELS_BY_SLUG[active].title,
            ],
            nav(active),
            session,
        ],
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
    "ok": "Available checks passed",
    "warn": "Review warnings",
    "bad": "Server needs attention",
}


def health_card(summary: HealthSummary) -> Element:
    return div(".admin-card")[
        h2[icon("activity"), "Health"],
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
        p(".admin-note")["Monitor results are unavailable without the helper service."]
        if not summary.helper_present
        else None,
        a(href="/admin/health")["View health checks"],
    ]


def launch_card(items: Sequence[LaunchItem]) -> Element:
    done = sum(item.state == "done" for item in items)
    return div(".admin-card.admin-launch")[
        div(".admin-launch-title")[
            h2["Getting started"],
            span(".admin-note")[f"{done} of {len(items)} done"],
        ],
        progress(".admin-progress", max=len(items), value=done, aria_label="Server setup"),
        p(".admin-note")[
            "Check the DNS records for your domain before you publish MX and start receiving mail."
        ]
        if done < len(items)
        else p(".admin-note")["All setup checks are complete."],
        ul(".admin-checklist")[
            [
                li(".admin-check.admin-launch-done" if item.state == "done" else ".admin-check")[
                    icon("circle-check" if item.state == "done" else "circle"),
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
            f"Welcome, {name}" if name else "Welcome",
            "Manage your mail server, domains and accounts.",
        ),
        div(".admin-actions")[
            a(".button.button-primary", href="/admin/users/new")[icon("user-plus"), "New account"],
            a(".button", href="/admin/domains")[icon("globe"), "Manage domains"],
            a(".button", href="/settings/app-passwords")[icon("smartphone"), "Connect my devices"],
        ],
        div(".admin-dashboard")[
            health_card(health),
            launch_card(launch),
            div(".admin-card.admin-recent")[
                h2[icon("clock"), "Recent activity"],
                ul(".admin-activity")[
                    [
                        li(".admin-activity-row")[
                            span(".admin-activity-what")[line.action],
                            span(".admin-activity-who")[line.actor],
                            span(".admin-activity-target")[line.target]
                            if line.target and line.target != line.actor
                            else None,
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
