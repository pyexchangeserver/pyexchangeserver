"""The page shell: document, top bar, app switcher, user menu, launcher and app shells."""

from __future__ import annotations

import json
from dataclasses import dataclass

from htpy import (
    Element,
    Node,
    a,
    body,
    button,
    details,
    div,
    form,
    h1,
    h2,
    head,
    header,
    html,
    img,
    input,
    li,
    link,
    main,
    meta,
    nav,
    p,
    script,
    span,
    summary,
    title,
    ul,
)

from ..security import CSRF_FIELD
from ..static import static_url
from .icons import icon
from .layout import empty_state, three_pane
from .menu import menu_item, menu_separator, popover_menu


@dataclass(frozen=True, slots=True)
class AppInfo:
    """One of the five apps."""

    slug: str  # the URL segment and the CSS accent class suffix
    title: str
    icon: str  # a symbol of the sprite
    #: Connect the page to the live stream (``/live``). The admin pages do not.
    live: bool = True

    @property
    def href(self) -> str:
        return f"/{self.slug}"

    @property
    def styles(self) -> tuple[str, ...]:
        """The app's own stylesheet: loaded on its pages only."""
        return (f"css/{self.slug}.css",)

    @property
    def scripts(self) -> tuple[str, ...]:
        """The app's own script: loaded on its pages only."""
        return (f"js/{self.slug}.js",)


APPS: tuple[AppInfo, ...] = (
    AppInfo("mail", "Mail", "mail"),
    AppInfo("calendar", "Calendar", "calendar"),
    AppInfo("contacts", "Contacts", "contact"),
    AppInfo("reminders", "Reminders", "list-checks"),
    AppInfo("notes", "Notes", "notebook"),
)

APPS_BY_SLUG = {app.slug: app for app in APPS}

PRODUCT_NAME = "Webmail"

#: The Server-Sent Events stream of live updates (``core/live.py``); every app page connects to it.
LIVE_PATH = "/live"

#: ``<meta name="htmx-config">``. ``includeIndicatorStyles`` off because htmx would
#: inject a ``<style>`` the CSP blocks; no eval, no script tags in swapped content, same-origin
#: requests only; ``historyCacheSize`` 0 so no mail content is kept in ``localStorage`` (Back
#: restores through a full-page request). Responses: swap 2xx/3xx and the 409/422 form
#: answers, nothing for 204, and any other 4xx/5xx is an error that is not swapped (a 401/403
#: carrying ``HX-Redirect`` is followed by htmx before these rules apply).
HTMX_CONFIG: dict[str, object] = {
    "includeIndicatorStyles": False,
    "allowEval": False,
    "allowScriptTags": False,
    "selfRequestsOnly": True,
    "historyCacheSize": 0,
    "responseHandling": [
        {"code": "204", "swap": False},
        {"code": "[23]..", "swap": True},
        {"code": "409|422", "swap": True, "error": False},
        {"code": "[45]..", "swap": False, "error": True},
    ],
}

#: The scripts every page loads, in order (all deferred, so they run in order after parsing).
BASE_SCRIPTS = (
    "vendor/htmx-2.0.11.min.js",
    "vendor/htmx-ext-sse-2.2.4.js",
    "js/app.js",
    "js/components.js",
    "js/live.js",
)

#: The stylesheets every page loads.
BASE_STYLES = ("css/tokens.css", "css/shell.css")


def head_element(
    page_title: str,
    *,
    csrf_token: str | None,
    timezone: str | None = None,
    styles: tuple[str, ...] = (),
    scripts: tuple[str, ...] = (),
) -> Element:
    return head[
        meta(charset="utf-8"),
        meta(name="viewport", content="width=device-width, initial-scale=1"),
        meta(name="color-scheme", content="light dark"),
        meta(name="htmx-config", content=json.dumps(HTMX_CONFIG, separators=(",", ":"))),
        meta(name="csrf-token", content=csrf_token) if csrf_token else None,
        # The user's stored zone; empty until they have one (``app.js`` then posts the browser's).
        meta(name="user-timezone", content=timezone) if timezone is not None else None,
        title[page_title],
        link(rel="icon", href=static_url("mark.svg"), type="image/svg+xml"),
        [link(rel="stylesheet", href=static_url(path)) for path in (*BASE_STYLES, *styles)],
        [script(src=static_url(path), defer=True) for path in (*BASE_SCRIPTS, *scripts)],
    ]


def brand() -> Element:
    return span(".brand")[
        img(src=static_url("mark.svg"), alt="", width="34", height="34"), span[PRODUCT_NAME]
    ]


def dots_grid() -> Element:
    """The compact app switcher on small screens."""
    return span(".dots-grid", aria_hidden="true")[[span for _ in range(9)]]


def app_switcher(current: AppInfo | None) -> Element:
    """The apps popover: one tile per app (a ``<details>``: works without JavaScript)."""
    return details(".menu.switcher")[
        summary(".menu-button", aria_label="Apps")[dots_grid()],
        div(".menu-list.menu-list-end.apps-popover")[
            ul(".apps-grid")[
                [
                    li[
                        a(
                            f".app-tile.app-{app.slug}",
                            {"aria-current": "page"} if app is current else {},
                            href=app.href,
                        )[
                            span(".app-tile-icon")[icon(app.icon)],
                            span[app.title],
                        ]
                    ]
                    for app in APPS
                ]
            ]
        ],
    ]


def user_menu(
    username: str | None, csrf_token: str | None = None, *, is_admin: bool = False
) -> Element:
    """The account menu: a round avatar; who is signed in, Settings, Admin (admins only) and Sign
    out (a plain POST form, so it works without JavaScript)."""
    initial = username[:1].upper() if username else "?"
    items: list[Node] = []
    if username:
        items += [li(".menu-heading")[span[username]], menu_separator()]
    items.append(menu_item("Settings", icon_name="settings", href="/settings"))
    if username and is_admin:
        items.append(menu_item("Admin", icon_name="shield-check", href="/admin"))
    if username:
        items += [
            menu_separator(),
            li[
                form(".menu-form", method="post", action="/signout")[
                    input(type="hidden", name=CSRF_FIELD, value=csrf_token or ""),
                    button(".menu-item.menu-item-danger.menu-item-button", type="submit")[
                        icon("log-out"), span["Sign out"]
                    ],
                ]
            ],
        ]
    return popover_menu(
        [span(".avatar")[initial], icon("chevron-down", class_="icon-small")],
        items,
        label="Account",
        class_="user-menu",
        end=True,
    )


def top_bar(
    current: AppInfo | None,
    *,
    username: str | None = None,
    csrf_token: str | None = None,
    is_admin: bool = False,
) -> Element:
    return header(".topbar")[
        a(".topbar-home", href="/", aria_label=f"{PRODUCT_NAME} home")[brand()],
        a(".topbar-app", href=current.href)[current.title] if current else None,
        nav(".topbar-nav", aria_label="Apps")[
            [
                a(
                    f".app-link.app-{app.slug}",
                    href=app.href,
                    aria_current="page" if current is app else None,
                )[icon(app.icon), app.title]
                for app in APPS
            ]
        ],
        div(".topbar-spacer"),
        app_switcher(current),
        a(".topbar-settings", href="/settings", aria_label="Settings", title="Settings")[
            icon("settings"), span["Settings"]
        ],
        user_menu(username, csrf_token, is_admin=is_admin),
    ]


def document(
    page_title: str,
    content: Node,
    *,
    beside: Node = None,
    current: AppInfo | None = None,
    csrf_token: str | None = None,
    styles: tuple[str, ...] = (),
    scripts: tuple[str, ...] = (),
    username: str | None = None,
    timezone: str | None = None,
    chrome: bool = True,
    is_admin: bool = False,
) -> Element:
    """A whole page: head, skip link, top bar and ``<main id="main">`` holding ``content``, and
    ``beside`` it what stays when the content is replaced.

    The ``<body>`` carries the app's accent class (``app-mail``...); the launcher has none. An app's
    page also loads the app's own stylesheet and script (``css/<slug>.css``, ``js/<slug>.js``, and
    nobody else's) and connects to the live stream (:data:`LIVE_PATH`, through the htmx SSE
    extension). ``timezone`` is the signed-in user's stored zone (``""`` when none; ``None`` for an
    anonymous page: no ``user-timezone`` meta). ``chrome=False`` leaves the top bar out (the
    sign-in page).
    """
    live = (
        {"hx_ext": "sse", "sse_connect": LIVE_PATH} if current and current.live and chrome else {}
    )
    return html(lang="en")[
        head_element(
            page_title,
            csrf_token=csrf_token,
            timezone=timezone,
            styles=(*(current.styles if current else ()), *styles),
            scripts=(*(current.scripts if current else ()), *scripts),
        ),
        body(class_=f"app-{current.slug}" if current else "app-launcher", **live)[
            a(".skip-link", href="#main")["Skip to content"],
            top_bar(current, username=username, csrf_token=csrf_token, is_admin=is_admin)
            if chrome
            else None,
            main("#main")[content],
            beside,
        ],
    ]


def launcher(address: str = "") -> Element:
    """Home offers the same destinations with and without scripting."""
    return div(".launcher")[
        div(".launcher-banner")[
            img(src=static_url("sky.svg"), alt=""),
            div(".launcher-intro")[h1["Your apps"], p[address]],
        ],
        ul(".tiles")[
            [
                li[
                    a(f".tile.app-{app.slug}", href=app.href)[
                        span(".tile-icon")[icon(app.icon, class_="icon-large")],
                        span(".tile-name")[app.title],
                    ]
                ]
                for app in APPS
            ]
        ],
        h2["Quick actions"],
        nav(".quick-actions", aria_label="Quick actions")[
            a(".app-mail", href="/mail/compose")[
                icon("square-pen"), "Write a message", icon("arrow-up-right")
            ],
            a(".app-calendar", href="/calendar/event/new")[
                icon("calendar-plus"), "Create an event", icon("arrow-up-right")
            ],
            a(".app-contacts", href="/contacts/new")[
                icon("user-plus"), "Add a contact", icon("arrow-up-right")
            ],
        ],
    ]


def app_shell_placeholder(app: AppInfo) -> Element:
    """An app's page until its real UI exists: the three panes, saying it is coming soon."""
    return three_pane(
        sidebar_label=f"{app.title} folders",
        list_label=f"{app.title} list",
        detail_label=f"{app.title} detail",
        sidebar=div(".sidebar-heading")[h1[app.title]],
        list_pane=empty_state(app.icon, f"{app.title} is coming soon"),
        detail=empty_state(app.icon, "Nothing selected"),
    )
