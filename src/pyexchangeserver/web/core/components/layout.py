"""The sidebar / list / detail layout every app uses (iCloud.com's three panes)."""

from __future__ import annotations

from htpy import Element, Node, div, h2, nav, p, section

from .icons import icon


def three_pane(
    *,
    sidebar: Node,
    list_pane: Node,
    detail: Node,
    sidebar_label: str,
    list_label: str,
    detail_label: str,
) -> Element:
    """Three panes side by side on a wide screen, one column on a phone.

    Each pane is a labelled landmark so a screen reader can jump between them. The ids
    (``pane-list``, ``pane-detail``) are the ``hx-target``s the apps swap into.
    """
    return div(".panes")[
        nav("#pane-sidebar.pane.pane-sidebar", aria_label=sidebar_label)[sidebar],
        section("#pane-list.pane.pane-list", aria_label=list_label)[list_pane],
        section("#pane-detail.pane.pane-detail", aria_label=detail_label)[detail],
    ]


def empty_state(icon_name: str, title: str, text: str = "") -> Element:
    """A centred placeholder for a pane with nothing to show."""
    return div(".empty-state")[
        icon(icon_name, class_="empty-state-icon"),
        h2[title],
        p[text] if text else None,
    ]
