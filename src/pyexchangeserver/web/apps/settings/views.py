"""The Settings pages (htpy)."""

from __future__ import annotations

from collections.abc import Sequence
from functools import cache
from zoneinfo import available_timezones

from htpy import (
    Element,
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
    select,
    span,
    strong,
    ul,
)

from ...core.components.icons import icon
from ...core.components.shell import APPS_BY_SLUG
from ...core.prefs import SharedPrefs, week_start_choices
from ...core.security import CSRF_FIELD
from ...core.twostep import TwoStepStatus
from .app_password_views import APP_PASSWORDS_PATH, TWO_STEP_NOTE
from .forwarding_views import forwarding_section
from .model import Browser


def _when(browser: Browser) -> str:
    return browser.last_seen_at.strftime("%d %b %Y, %H:%M UTC")


def _sign_out_form(
    action: str, csrf_token: str, label: str, *, session: str | None = None
) -> Element:
    return form(".inline-form", method="post", action=action)[
        input(type="hidden", name=CSRF_FIELD, value=csrf_token),
        input(type="hidden", name="session", value=session) if session else None,
        button(".button", type="submit")[label],
    ]


def browsers_section(browsers: Sequence[Browser], csrf_token: str) -> Element:
    others = [b for b in browsers if not b.current]
    return div("#browsers.settings-section")[
        h2["Signed-in browsers"],
        p(".settings-note")[
            "Where this account is signed in on the web. "
            "Signing a browser out ends its session at once."
        ],
        ul(".browser-list")[
            [
                li(".browser", {"aria-current": "true"} if b.current else {})[
                    div(".browser-info")[
                        span(".browser-name")[b.description],
                        span(".browser-badge")["This browser"] if b.current else None,
                        span(".browser-detail")[
                            f"{b.ip or 'unknown address'} · last active {_when(b)}"
                            + (" · kept signed in" if b.keep else "")
                        ],
                    ],
                    None
                    if b.current
                    else _sign_out_form(
                        "/settings/browsers/signout", csrf_token, "Sign out", session=b.id_hash
                    ),
                ]
                for b in browsers
            ]
        ],
        _sign_out_form(
            "/settings/browsers/signout-others", csrf_token, "Sign out all other browsers"
        )
        if others
        else None,
    ]


def two_step_section(status: TwoStepStatus) -> Element:
    return div(".settings-section")[
        h2["Two-step sign-in"],
        p(".settings-note")[
            strong["It is on. " if status.enabled else "It is off. "], TWO_STEP_NOTE
        ],
        a(".button", href="/settings/two-step")["Manage" if status.enabled else "Set up"],
        a(".button", href=APP_PASSWORDS_PATH)["App passwords"] if status.enabled else None,
    ]


def password_section() -> Element:
    return div(".settings-section")[
        h2["Password"],
        p(".settings-note")[
            "Changing your webmail password signs out other browsers and revokes all app passwords."
        ],
        a(".button", href="/settings/password")["Change password"],
    ]


@cache
def _zones() -> tuple[str, ...]:
    return tuple(sorted(available_timezones()))


def _regional(prefs: SharedPrefs, csrf_token: str, error: str, saved: bool) -> Element:
    current = prefs.zone.key
    days = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
    return div("#regional.settings-section")[
        h2["Date and time"],
        p(".settings-note")[
            "These choices follow you across web apps and browsers. "
            "Your phone and Mac keep their own display settings."
        ],
        p(".form-error", role="alert", tabindex="-1", autofocus=True)[error] if error else None,
        p(".settings-saved", role="status")[icon("check"), "Date and time saved"]
        if saved
        else None,
        form(".regional-form", method="post", action="/settings/regional#regional")[
            input(type="hidden", name=CSRF_FIELD, value=csrf_token),
            div(".field")[
                label(for_="account-zone")["Time zone"],
                select("#account-zone", name="timezone")[
                    [
                        option(value=zone, selected=zone == current)[zone.replace("_", " ")]
                        for zone in _zones()
                    ]
                ],
            ],
            div(".field")[
                label(for_="account-clock")["Clock"],
                select("#account-clock", name="clock")[
                    option(value="12", selected=prefs.clock == "12")["12-hour (2:30 PM)"],
                    option(value="24", selected=prefs.clock == "24")["24-hour (14:30)"],
                ],
            ],
            div(".field")[
                label(for_="account-week")["Week starts on"],
                select("#account-week", name="week_start")[
                    [
                        option(value=str(i), selected=prefs.week_start == i)[days[i]]
                        for i in week_start_choices(prefs.week_start)
                    ]
                ],
            ],
            button(".button.button-primary", type="submit")["Save date and time"],
        ],
    ]


def _app_link(slug: str, href: str, description: str) -> Element:
    app = APPS_BY_SLUG[slug]
    return a(f".app-setting.app-{slug}", href=href)[
        span(".app-tile-icon")[icon(app.icon)],
        span[strong[app.title], span[description]],
        icon("chevron-right"),
    ]


def _apps() -> Element:
    return div("#apps.settings-section")[
        h2["App settings"],
        p(".settings-note")["Choose an app to change how it works for you."],
        _app_link(
            "mail",
            "/mail/settings/viewing",
            "Reading, remote images, signatures, auto-replies and rules",
        ),
        _app_link(
            "calendar", "/calendar/settings?section=events", "Default calendar and event alerts"
        ),
        _app_link("contacts", "/contacts/settings", "Name order and sorting"),
        _app_link("reminders", "/reminders", "Manage lists and colours in Reminders"),
        _app_link("notes", "/notes", "Manage folders in Notes"),
        forwarding_section(),
    ]


def settings_content(
    browsers: Sequence[Browser],
    csrf_token: str,
    two_step: TwoStepStatus,
    *,
    prefs: SharedPrefs,
    address: str,
    is_admin: bool,
    error: str,
    saved: bool,
) -> Element:
    return div(".settings.settings-index")[
        nav(".settings-nav", aria_label="Settings")[
            h1["Settings"],
            p[address],
            strong["Your account"],
            a(href="#regional")[icon("globe"), "Date and time"],
            a(href="#security")[icon("shield"), "Sign-in and security"],
            a(href="#browsers")[icon("monitor"), "Signed-in browsers"],
            strong["Individual apps"],
            a(href="#apps")[icon("layout-grid"), "App settings"],
            [
                strong["This server"],
                a(href="/admin")[icon("shield-check"), "Admin", icon("arrow-up-right")],
            ]
            if is_admin
            else None,
        ],
        div(".settings-stack")[
            _regional(prefs, csrf_token, error, saved),
            div("#security.settings-section")[
                h2["Sign-in and security"], password_section(), two_step_section(two_step)
            ],
            browsers_section(browsers, csrf_token),
            _apps(),
        ],
    ]
