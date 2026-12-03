"""Icons: one SVG sprite (Lucide, ISC) referenced with ``<use>``; no icon is ever inlined."""

from __future__ import annotations

import re

from htpy import Element, svg, use

from ..static import static_url

SPRITE = "vendor/lucide-sprite-1.59.0.svg"

_ICON_NAME = re.compile(r"[a-z0-9-]+")


def icon(name: str, *, class_: str = "") -> Element:
    """An icon of the sprite, decorative (``aria-hidden``): put the label on the control.

    The look (size, stroke) comes from the ``.icon`` rules in ``tokens.css``; the sprite's symbols
    carry no paint of their own.
    """
    if _ICON_NAME.fullmatch(name) is None:
        raise ValueError(f"not an icon name: {name!r}")
    classes = f"icon {class_}".strip()
    return svg(class_=classes, aria_hidden="true", focusable="false")[
        use(href=f"{static_url(SPRITE)}#{name}")
    ]
