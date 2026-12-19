"""Settings -> Forwarded mail (htpy)."""

from __future__ import annotations

from collections.abc import Sequence

from htpy import Element, a, button, div, form, h1, h2, input, label, li, p, ul

from ...core.security import CSRF_FIELD

FORWARDING_PATH = "/settings/forwarding"
NOT_AN_ADDRESS_MESSAGE = "That is not an email address."


def forwarding_section() -> Element:
    """The block on the Settings page."""
    return div(".settings-section")[
        h2["Forwarded mail"],
        p(".settings-note")[
            "Forwarding mail here from Outlook.com or Gmail? Add that address so messages "
            "with a verified original sender domain can reach your Inbox. To send mail "
            "on to another address, use ",
            a(href="/mail/settings/rules")["Mail rules"],
            ".",
        ],
        a(".button", href=FORWARDING_PATH)["Manage forwarded mail"],
    ]


def forwarding_content(
    addresses: Sequence[str],
    *,
    csrf_token: str,
    supported: str,
    limit: int,
    error: str | None = None,
) -> Element:
    return div(".settings")[
        h1["Forwarded mail"],
        p(".settings-note")[
            "Add an account that already forwards messages here. If the provider verified "
            "the original sender’s domain, forwarding alone won’t put those messages in Junk. "
            "Spam filtering still applies."
        ],
        p(".settings-note")[f"You can add up to {limit} addresses from {supported}."],
        h2["Your forwarding accounts"],
        ul(".browser-list")[
            [
                li(".browser")[
                    div(".browser-info")[address],
                    form(".inline-form", method="post", action=f"{FORWARDING_PATH}/remove")[
                        input(type="hidden", name=CSRF_FIELD, value=csrf_token),
                        input(type="hidden", name="address", value=address),
                        button(".button", type="submit")["Remove"],
                    ],
                ]
                for address in addresses
            ]
        ]
        if addresses
        else p(".settings-note")["None yet."],
        form(".two-step-form", method="post", action=FORWARDING_PATH)[
            p(".form-error", role="alert")[error] if error else None,
            input(type="hidden", name=CSRF_FIELD, value=csrf_token),
            div(".field")[
                label(for_="forwarder-address")["Account you forward from"],
                input(
                    "#forwarder-address",
                    type="email",
                    name="address",
                    autocomplete="off",
                    required=True,
                ),
            ],
            button(".button.button-primary", type="submit")["Add"],
            a(".signin-back", href="/settings")["Back to settings"],
        ],
    ]
