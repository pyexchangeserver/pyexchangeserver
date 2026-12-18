"""Settings -> App passwords. Only the page after creation sees a password."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from htpy import Element, Node, a, button, div, form, h1, h2, input, label, p, span

from ....store.app_passwords import MAX_LABEL, MAX_PASSWORDS
from ...core.security import CSRF_FIELD

APP_PASSWORDS_PATH = "/settings/app-passwords"
TWO_STEP_NOTE = (
    "With two-step sign-in on, webmail asks for a code after your password. "
    "Exchange and SMTP apps on your iPhone, Mac and other devices immediately need "
    "an app password. Create one for each device in Settings."
)
type PasswordInfo = tuple[str, str, datetime]


def _confirmation(action: str, csrf_token: str) -> list[Node]:
    return [
        input(type="hidden", name=CSRF_FIELD, value=csrf_token),
        div(".field")[
            label(for_=f"{action}-password")["Webmail password"],
            input(
                id=f"{action}-password",
                name="password",
                type="password",
                autocomplete="current-password",
                required=True,
            ),
        ],
        div(".field")[
            label(for_=f"{action}-code")["New authenticator code or a recovery code"],
            input(
                id=f"{action}-code",
                name="code",
                autocomplete="one-time-code",
                autocorrect="off",
                spellcheck="false",
                required=True,
            ),
        ],
    ]


def passwords_content(
    passwords: Sequence[PasswordInfo], *, csrf_token: str, error: str | None
) -> Element:
    return div(".settings")[
        h1["App passwords"],
        p(".settings-note")[
            "Use a separate app password for each Exchange or SMTP app on your iPhone, Mac "
            "and other devices. Revoke it if you lose the device or stop using the app."
        ],
        p(".settings-note")[
            "If you just used an authenticator code, wait for the next one before continuing."
        ],
        p(".form-error", role="alert")[error] if error else None,
        h2["Create an app password"],
        form(".two-step-form", method="post", action=APP_PASSWORDS_PATH)[
            div(".field")[
                label(for_="app-label")["Device or app name"],
                input("#app-label", name="label", maxlength=MAX_LABEL, required=True),
            ],
            _confirmation("create", csrf_token),
            button(".button.button-primary", type="submit")["Create app password"],
        ]
        if len(passwords) < MAX_PASSWORDS
        else p(".settings-note")[
            f"You have {MAX_PASSWORDS} app passwords. Revoke one before creating another."
        ],
        h2["Your app passwords"],
        form(".two-step-form", method="post", action=f"{APP_PASSWORDS_PATH}/revoke")[
            [
                label(".browser")[
                    span(".browser-info")[
                        span(".browser-name")[name],
                        span(".browser-detail")[f"Created {created:%d %b %Y, %H:%M UTC}"],
                    ],
                    input(type="radio", name="password_id", value=password_id, required=True),
                ]
                for password_id, name, created in passwords
            ],
            _confirmation("revoke", csrf_token),
            button(".button", type="submit")["Revoke selected password"],
        ]
        if passwords
        else p(".settings-note")["None yet."],
        a(".button", href="/settings")["Back to Settings"],
    ]


def issued_content(secret: str) -> Element:
    return div(".settings", hx_history="false")[
        h1["App password created"],
        p(".settings-note")["Copy this password into the app now. It will only be shown once."],
        p(".two-step-secret")[secret],
        a(".button.button-primary", href=APP_PASSWORDS_PATH)["Done"],
    ]
