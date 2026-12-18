"""Settings -> Change password (htpy)."""

from __future__ import annotations

from htpy import Element, a, button, div, form, h1, input, label, p

from ....adminops.passwords import MIN_LENGTH
from ...core.security import CSRF_FIELD

CURRENT_WRONG_MESSAGE = "Your current password is not right, or there were too many attempts."
MISMATCH_MESSAGE = "The two new passwords are not the same."


def _field(
    field_id: str, name: str, text: str, autocomplete: str, *, focus: bool = False
) -> Element:
    return div(".field")[
        label(for_=field_id)[text],
        input(
            f"#{field_id}",
            type="password",
            name=name,
            autocomplete=autocomplete,
            required=True,
            autofocus=focus,
        ),
    ]


def password_content(*, csrf_token: str, error: str | None = None) -> Element:
    return div(".settings")[
        h1["Change password"],
        p(".settings-note")[
            "Changing your password signs out other browsers and revokes all app passwords. "
            "You stay signed in here. Your iPhone, Mac and other mail apps will need "
            "new credentials."
        ],
        p(".settings-note")[
            f"At least {MIN_LENGTH} characters, not part of your address, not a common password. "
            "A few random words work well."
        ],
        form(".two-step-form", method="post", action="/settings/password")[
            p(".form-error", role="alert")[error] if error else None,
            input(type="hidden", name=CSRF_FIELD, value=csrf_token),
            _field(
                "pw-current", "current_password", "Current password", "current-password", focus=True
            ),
            _field("pw-new", "new_password", "New password", "new-password"),
            _field("pw-confirm", "confirm_password", "New password again", "new-password"),
            button(".button.button-primary", type="submit")["Change password"],
            a(".signin-back", href="/settings")["Cancel"],
        ],
    ]


def changed_content() -> Element:
    return div(".settings")[
        h1["Password changed"],
        p(".settings-note")[
            "Use the new password for webmail. Other browsers have been signed out. "
            "With two-step sign-in on, create new app passwords in Settings for your iPhone, "
            "Mac and other mail apps. Otherwise, enter your new password in those apps."
        ],
        a(".button", href="/settings")["Back to settings"],
    ]
