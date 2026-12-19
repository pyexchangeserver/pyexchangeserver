"""Shared app settings with a link back to the account directory.

Section links work without JavaScript. The close link returns to the current app. On small
screens the controls sit above the form so the whole width is available for editing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from htpy import Element, Node, a, div, h2, nav, span

from .icons import icon

#: ``tint-<name>`` classes of ``shell.css``: the colour of a section's icon chip.
TINTS = ("blue", "red", "orange", "green", "purple", "grey")


@dataclass(frozen=True, slots=True)
class SheetSection:
    key: str
    title: str
    href: str
    icon_name: str
    tint: str = "blue"


def settings_sheet(
    title: str,
    sections: Sequence[SheetSection],
    current: str,
    content: Node,
    *,
    close_href: str,
) -> Element:
    """The modal: ``current`` is the key of the open section, ``content`` its form."""
    return div(".sheet-backdrop")[
        div(".sheet", role="dialog", aria_modal="true", aria_labelledby="sheet-title")[
            nav(".sheet-nav", aria_label=f"{title} sections")[
                div(".sheet-heading")[
                    a(".sheet-account", href="/settings#apps")[icon("arrow-left"), "All settings"],
                    a(".sheet-close", href=close_href, aria_label="Close")[icon("x")],
                ],
                span(".sheet-label")[title],
                div(".sheet-links")[
                    [
                        a(
                            ".sheet-section",
                            {"aria-current": "page"} if section.key == current else {},
                            href=section.href,
                        )[
                            _chip(section),
                            section.title,
                        ]
                        for section in sections
                    ]
                ],
            ],
            div(".sheet-content")[h2("#sheet-title")[_current_title(sections, current)], content],
        ]
    ]


def _chip(section: SheetSection) -> Element:
    tint = section.tint if section.tint in TINTS else "blue"
    return span(f".sheet-section-icon.tint-{tint}")[icon(section.icon_name)]


def _current_title(sections: Sequence[SheetSection], current: str) -> str:
    for section in sections:
        if section.key == current:
            return section.title
    return ""
