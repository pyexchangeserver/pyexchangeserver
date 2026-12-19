"""The sign-in page: a plain POST form (it works without JavaScript)."""

from __future__ import annotations

from datetime import datetime

from htpy import Element, a, button, div, form, h1, img, input, label, p, span

from ..security import CSRF_FIELD
from ..static import static_url
from .icons import icon
from .shell import brand

#: What the page says after a failed attempt. One text for every cause (wrong password, unknown
#: or inactive account, a blocked address): it never says which.
FAILURE_MESSAGE = (
    "That address or password is not right, or there were too many attempts. Try again later."
)


CODE_FAILURE_MESSAGE = "That code is not right. Try again."


def _welcome() -> Element:
    return div(".welcome")[img(src=static_url("sky.svg"), alt=""), brand()]


def signin_content(
    *,
    csrf_token: str,
    username: str = "",
    failed: bool = False,
    keep: bool = False,
    notice: str | None = None,
) -> Element:
    return div(".signin")[
        _welcome(),
        form(".signin-card", method="post", action="/signin")[
            h1["Sign in"],
            p(".form-error", role="alert")[FAILURE_MESSAGE] if failed else None,
            p(".form-error", role="alert")[notice] if notice else None,
            input(type="hidden", name=CSRF_FIELD, value=csrf_token),
            div(".field")[
                label(for_="signin-username")["Email address"],
                input(
                    "#signin-username",
                    type="text",
                    name="username",
                    value=username,
                    autocomplete="username",
                    inputmode="email",
                    autocapitalize="none",
                    autocorrect="off",
                    spellcheck="false",
                    required=True,
                    autofocus=not failed or not username,
                ),
            ],
            div(".field")[
                label(for_="signin-password")["Password"],
                span(".password-entry")[
                    input(
                        "#signin-password",
                        type="password",
                        name="password",
                        autocomplete="current-password",
                        required=True,
                        autofocus=failed and bool(username),
                    ),
                    button(
                        ".password-toggle",
                        type="button",
                        hidden=True,
                        aria_label="Show password",
                        aria_controls="signin-password",
                        aria_pressed="false",
                    )[icon("eye"), icon("eye-off")],
                ],
            ],
            label(".check")[
                input(type="checkbox", name="keep", value="1", checked=keep),
                " Keep me signed in",
            ],
            button(".button.button-primary", type="submit")["Sign in"],
        ],
    ]


def code_content(*, csrf_token: str, failed: bool = False) -> Element:
    """The second step: a code from the authenticator app, or a recovery code."""
    return div(".signin")[
        _welcome(),
        form(".signin-card", method="post", action="/signin/code")[
            h1["Two-step sign-in"],
            p["Enter the 6-digit code from your authenticator app, or one of your recovery codes."],
            p(".form-error", role="alert")[CODE_FAILURE_MESSAGE] if failed else None,
            input(type="hidden", name=CSRF_FIELD, value=csrf_token),
            div(".field")[
                label(for_="signin-code")["Code"],
                input(
                    "#signin-code",
                    type="text",
                    name="code",
                    inputmode="numeric",
                    autocomplete="one-time-code",
                    autocapitalize="characters",
                    autocorrect="off",
                    spellcheck="false",
                    required=True,
                    autofocus=True,
                ),
            ],
            button(".button.button-primary", type="submit")["Continue"],
            a(".signin-back", href="/signin")["Start over"],
        ],
    ]


def locked_content(until: datetime) -> Element:
    """Shown instead of the code form while the user's code step is locked."""
    return div(".signin")[
        _welcome(),
        div(".signin-card")[
            h1["Two-step sign-in is locked"],
            p(".form-error", role="alert")[
                "There were too many wrong codes for this account. "
                f"Try again after {until.strftime('%H:%M UTC on %d %b %Y')}."
            ],
            a(".signin-back", href="/signin")["Back to sign in"],
        ],
    ]
