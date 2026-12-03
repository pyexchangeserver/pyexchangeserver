"""The confirmation dialog: a centred card with an icon, a bold title, one line of explanation and
full-width stacked buttons (the primary one blue, a destructive one red text, Cancel grey)."""

from __future__ import annotations

from collections.abc import Mapping

from htpy import Element, a, button, div, form, h2, input, p

from ..security import CSRF_FIELD
from .icons import icon


def confirm_dialog(
    *,
    title: str,
    text: str,
    confirm_label: str,
    action: str,
    csrf_token: str,
    cancel_href: str,
    icon_name: str = "triangle-alert",
    danger: bool = False,
    fields: Mapping[str, str] | None = None,
) -> Element:
    """The card, wrapped in a dimmed backdrop. Confirming POSTs ``fields`` (plus the CSRF token) to
    ``action``; Cancel is a link to ``cancel_href`` (``components.js`` also closes the dialog in
    place when it is dismissed, without leaving the page)."""
    confirm_class = ".dialog-button" + (
        ".dialog-button-danger" if danger else ".dialog-button-primary"
    )
    return div(".dialog-backdrop", data_dismissable=True)[
        form(
            ".dialog-card",
            method="post",
            action=action,
            role="alertdialog",
            aria_modal="true",
            aria_labelledby="dialog-title",
            aria_describedby="dialog-text",
        )[
            icon(icon_name, class_="dialog-icon"),
            h2("#dialog-title")[title],
            p("#dialog-text")[text],
            input(type="hidden", name=CSRF_FIELD, value=csrf_token),
            [
                input(type="hidden", name=name, value=value)
                for name, value in (fields or {}).items()
            ],
            div(".dialog-actions")[
                button(confirm_class, type="submit")[confirm_label],
                a(".dialog-button", href=cancel_href, data_dismiss=True)["Cancel"],
            ],
        ]
    ]
