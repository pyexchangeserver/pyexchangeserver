"""Menus and popovers: the apps popover, the account menu and every ``...`` menu of the apps.

A popover is a ``<details>`` (it opens without JavaScript; ``components.js`` closes it on an
outside click or Escape). Its rows are ~30 px high with a 16 px line icon in the accent colour on
the left, thin separators between groups, and **destructive items in red at the bottom**.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from htpy import Element, Node, a, button, details, li, span, summary, ul

from .icons import icon

#: Extra attributes of a menu row (``hx-post``, ``hx-vals``, ``data-...``).
Attributes = Mapping[str, str | bool]


def menu_item(
    label: str,
    *,
    icon_name: str | None = None,
    href: str | None = None,
    danger: bool = False,
    current: bool = False,
    attrs: Attributes | None = None,
) -> Element:
    """One row: a link with ``href``, else a button (an htmx or form action goes in ``attrs``)."""
    classes = ".menu-item" + (".menu-item-danger" if danger else "")
    extra: dict[str, str | bool] = dict(attrs or {})
    if current:
        extra["aria-current"] = "page"
    content = [icon(icon_name) if icon_name else None, span[label]]
    if href is not None:
        return li[a(classes, extra, href=href)[content]]
    return li[button(classes + ".menu-item-button", extra, type="button")[content]]


def menu_separator() -> Element:
    return li(".menu-separator", role="separator")


def popover_menu(
    trigger: Node,
    items: Sequence[Node],
    *,
    label: str,
    class_: str = "",
    end: bool = False,
) -> Element:
    """A ``<details>`` popover: ``trigger`` is the summary's content, ``label`` its accessible name.
    ``end`` right-aligns the list under the trigger."""
    classes = f".menu {class_}".rstrip().replace(" ", ".")
    return details(classes)[
        summary(".menu-button", aria_label=label)[trigger],
        ul(".menu-list" + (".menu-list-end" if end else ""))[items],
    ]
