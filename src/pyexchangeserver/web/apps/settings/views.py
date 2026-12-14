"""The Settings pages (htpy)."""

from __future__ import annotations

from collections.abc import Sequence

from htpy import Element, a, button, div, form, h1, h2, input, li, p, span, ul

from ...core.security import CSRF_FIELD
from ...core.twostep import TwoStepStatus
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
    return div(".settings-section")[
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
            "A code from an authenticator app, asked for after your password when you sign in "
            "on the web. It is "
            + ("on." if status.enabled else "off.")
            + " Your iPhone and Mac keep signing in with your password."
        ],
        a(".button", href="/settings/two-step")["Manage" if status.enabled else "Set up"],
    ]


def password_section() -> Element:
    return div(".settings-section")[
        h2["Password"],
        p(".settings-note")[
            "The password you sign in with here, and in your phone and mail apps. "
            "Changing it signs the other browsers out."
        ],
        a(".button", href="/settings/password")["Change password"],
    ]


def settings_content(
    browsers: Sequence[Browser], csrf_token: str, two_step: TwoStepStatus | None = None
) -> Element:
    return div(".settings")[
        h1["Settings"],
        password_section(),
        two_step_section(two_step) if two_step is not None else None,
        forwarding_section(),
        browsers_section(browsers, csrf_token),
    ]
