"""The segmented control (Day / Week / Month): a grey track with a white (dark: grey) pill."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from htpy import Element, a, button, div


@dataclass(frozen=True, slots=True)
class Segment:
    """One option. With ``href`` it is a link (works without JavaScript; add ``hx-get`` and the
    like in ``attrs``); without, a button the app wires up itself."""

    label: str
    value: str
    href: str | None = None
    attrs: Mapping[str, str | bool] = field(default_factory=dict)


def segmented_control(segments: Sequence[Segment], selected: str, *, label: str) -> Element:
    """``selected`` is the ``value`` of the current segment (``aria-current`` on a link,
    ``aria-pressed`` on a button)."""
    options = []
    for segment in segments:
        is_selected = segment.value == selected
        if segment.href is not None:
            options.append(
                a(
                    ".segment",
                    dict(segment.attrs),
                    {"aria-current": "true"} if is_selected else {},
                    href=segment.href,
                )[segment.label]
            )
        else:
            options.append(
                button(
                    ".segment",
                    dict(segment.attrs),
                    type="button",
                    aria_pressed="true" if is_selected else "false",
                )[segment.label]
            )
    return div(".segmented", role="group", aria_label=label)[options]
