"""EAS data-type formatting ([MS-ASDTYPE])."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import overload

from ...content import timefmt
from ...content.textconv import html_to_text


@overload
def parse_int(text: str | None) -> int | None: ...
@overload
def parse_int(text: str | None, default: int) -> int: ...
@overload
def parse_int(text: str | None, default: None) -> int | None: ...
def parse_int(text: str | None, default: int | None = None) -> int | None:
    """Parse client-supplied element text as an int, ``default`` on any failure.

    Client input is untrusted: a non-numeric ServerId/CollectionId/Type must
    degrade to a Status response, never raise (which the transport would turn
    into an HTTP 500 for that request).
    """
    if text is None:
        return default
    try:
        return int(text)
    except ValueError:
        return default


def format_email_datetime(value: datetime) -> str:
    """Format a datetime as the EAS email dateTime (yyyy-MM-ddTHH:mm:ss.fffZ)."""
    millis = timefmt.strftime(value.astimezone(UTC), "%Y-%m-%dT%H:%M:%S.%f")[:-3]
    return f"{millis}Z"


def strip_html(html: str) -> str:
    """HTML reduced to its readable plain text (the shared converter,
    :func:`pyexchangeserver.content.textconv.html_to_text`)."""
    return html_to_text(html)
