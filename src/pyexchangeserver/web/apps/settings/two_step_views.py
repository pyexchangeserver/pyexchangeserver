"""Settings -> Two-step sign-in (htpy): setup with a QR code, the recovery codes, turning it off."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from htpy import Element, a, button, div, form, h1, h2, input, label, li, ol, p, strong
from markupsafe import Markup

from ...core import totp
from ...core.security import CSRF_FIELD
from ...core.twostep import TwoStepStatus
from .app_password_views import APP_PASSWORDS_PATH, TWO_STEP_NOTE

WRONG_CODE_MESSAGE = "That code is not right. Check the code in your app and try again."
ENROL_CODE_NOTE = (
    "This is an admin account, so setting up two-step sign-in needs a one-time code. An "
    "administrator, or whoever runs this server, can give you one: on the server, "
    "pyexchange-admin admin-enrol-code <your address>. It works once, for an hour."
)
ENROL_CODE_MESSAGE = (
    "The one-time code is not right, or has run out. Ask for a new one and try again."
)
DISABLE_FAILED_MESSAGE = "The password or the code is not right."


def disable_locked_message() -> str:
    return "Too many wrong codes. Two-step sign-in cannot be changed for a while; try again later."


def _when(moment: datetime) -> str:
    return moment.strftime("%d %b %Y")


def _code_field(field_id: str) -> Element:
    return div(".field")[
        label(for_=field_id)["Code"],
        input(
            f"#{field_id}",
            type="text",
            name="code",
            inputmode="numeric",
            autocomplete="one-time-code",
            autocapitalize="characters",
            autocorrect="off",
            spellcheck="false",
            required=True,
        ),
    ]


def _enrol_field() -> Element:
    return div(".field")[
        label(for_="setup-enrol")["One-time code from an administrator"],
        input(
            "#setup-enrol",
            type="text",
            name="enrol_code",
            autocomplete="off",
            autocapitalize="characters",
            autocorrect="off",
            spellcheck="false",
            required=True,
        ),
    ]


def setup_content(
    *,
    csrf_token: str,
    secret: str,
    account: str,
    issuer: str,
    failed: bool,
    required: bool,
    enrol_required: bool = False,
    enrol_failed: bool = False,
) -> Element:
    """Two-step is off: the QR code, the secret as text, and the form that confirms a code."""
    svg = totp.qr_svg(totp.provisioning_uri(secret, account, issuer))
    return div(".settings")[
        h1["Two-step sign-in"],
        p(".settings-note")[TWO_STEP_NOTE],
        p(".form-error", role="alert")["Two-step sign-in is required. Set it up to continue."]
        if required
        else None,
        h2["1. Add this account to an authenticator app"],
        p[
            "Scan the QR code with an authenticator app "
            "(Passwords, Google Authenticator, 1Password …)."
        ],
        div(".two-step-qr", role="img", aria_label="QR code for the authenticator app")[
            Markup(svg)
        ],
        p["Or enter this secret in the app by hand:"],
        p(".two-step-secret")[totp.group_secret(secret)],
        h2["2. Enter the code the app shows"],
        form(".two-step-form", method="post", action="/settings/two-step/enable")[
            input(type="hidden", name=CSRF_FIELD, value=csrf_token),
            input(type="hidden", name="secret", value=secret),
            p(".settings-note")[ENROL_CODE_NOTE] if enrol_required else None,
            p(".form-error", role="alert")[ENROL_CODE_MESSAGE] if enrol_failed else None,
            _enrol_field() if enrol_required else None,
            p(".form-error", role="alert")[WRONG_CODE_MESSAGE] if failed else None,
            _code_field("setup-code"),
            button(".button.button-primary", type="submit")["Turn on two-step sign-in"],
        ],
    ]


def recovery_codes_content(codes: Sequence[str]) -> Element:
    """Shown once, right after setup."""
    return div(".settings")[
        h1["Two-step sign-in is on"],
        h2["Save your recovery codes"],
        p(".settings-note")[
            "If you lose your phone, each of these codes signs you in once instead of an "
            "app code. ",
            strong["They are shown only now."],
            " Keep them somewhere safe.",
        ],
        ol(".recovery-codes")[[li[code] for code in codes]],
        p(".settings-note")[TWO_STEP_NOTE],
        a(".button.button-primary", href=APP_PASSWORDS_PATH)["Create an app password"],
        a(".button", href="/settings")["Done"],
    ]


def enabled_content(
    *,
    csrf_token: str,
    status: TwoStepStatus,
    required: bool,
    error: str | None = None,
) -> Element:
    """Two-step is on: how many recovery codes are left, and the form that turns it off."""
    return div(".settings")[
        h1["Two-step sign-in"],
        p(".settings-note")[TWO_STEP_NOTE],
        a(".button", href=APP_PASSWORDS_PATH)["App passwords"],
        p[
            "Two-step sign-in is on"
            + (f" since {_when(status.enabled_at)}" if status.enabled_at else "")
            + f". Recovery codes left: {status.recovery_codes_left}."
        ],
        p(".settings-note")["Two-step sign-in is required here, so it cannot be turned off."]
        if required
        else form(".two-step-form", method="post", action="/settings/two-step/disable")[
            h2["Turn off two-step sign-in"],
            p(".settings-note")[
                "Turning this off revokes all app passwords. Switch your mail apps back to "
                "your account password. To confirm, enter your password and a current code."
            ],
            input(type="hidden", name=CSRF_FIELD, value=csrf_token),
            p(".form-error", role="alert")[error] if error else None,
            div(".field")[
                label(for_="disable-password")["Password"],
                input(
                    "#disable-password",
                    type="password",
                    name="password",
                    autocomplete="current-password",
                    required=True,
                ),
            ],
            _code_field("disable-code"),
            button(".button", type="submit")["Turn off"],
        ],
        a(".button", href="/settings")["Back to Settings"],
    ]
