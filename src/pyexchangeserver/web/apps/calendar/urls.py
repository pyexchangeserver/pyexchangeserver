"""The Calendar's URLs: one place builds them, so a link, a form and a test agree.

The page is ``/calendar?view=week&date=2026-10-26`` (bookmarkable; ``view`` is ``day``, ``week``
or ``month``). A selected event adds ``event=<mid>`` or ``event=<mid>:<InstanceId>``; the editor,
a search and the sidebar's inline forms are further parameters of the same page.
"""

from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import urlencode

from .digits import is_number

PAGE = "/calendar"


def event_key(mid: int, instance: str = "") -> str:
    return f"{mid}:{instance}" if instance else str(mid)


def split_event_key(key: str) -> tuple[int, str] | None:
    """``"12"`` or ``"12:20261026T090000Z"`` -> ``(12, instance)``; ``None`` for anything else."""
    head, _, instance = key.partition(":")
    if not is_number(head):
        return None
    if instance and not (
        len(instance) == 16 and is_number(instance[:8], max_len=8) and instance.endswith("Z")
    ):
        return None
    return int(head), instance


def page_url(
    view: str,
    day: date,
    *,
    query: str = "",
    event: str = "",
    edit: bool = False,
    new: str = "",
    new_calendar: bool = False,
    edit_calendar: int | None = None,
) -> str:
    """The page for a view and a day, with whatever panel or inline form is open."""
    params: dict[str, str] = {"view": view, "date": day.isoformat()}
    if query:
        params["q"] = query
    if event:
        params["event"] = event
    if edit:
        params["edit"] = "1"
    if new:
        params["new"] = new
    if new_calendar:
        params["new_calendar"] = "1"
    if edit_calendar is not None:
        params["edit_calendar"] = str(edit_calendar)
    return f"{PAGE}?{urlencode(params)}"


def event_url(mid: int | str, *, instance: str = "") -> str:
    base = f"{PAGE}/event/{mid}"
    return f"{base}?{urlencode({'occ': instance})}" if instance else base


def edit_url(mid: int, *, instance: str = "") -> str:
    return event_url(mid, instance=instance).replace(f"/event/{mid}", f"/event/{mid}/edit", 1)


def delete_url(mid: int, *, instance: str = "") -> str:
    return event_url(mid, instance=instance).replace(f"/event/{mid}", f"/event/{mid}/delete", 1)


def event_check_url(mid: int, change_number: int) -> str:
    """An open event editor's check (``data-live-check``): ``204`` while the event still has
    ``change_number``, else ``200`` with ``changed`` or ``gone``."""
    return f"{PAGE}/event/{mid}/check?{urlencode({'cn': change_number})}"


def calendar_check_url(fid: int, change_number: int) -> str:
    """The same for the sidebar's rename form: ``change_number`` is the calendar folder's."""
    return f"{PAGE}/calendars/{fid}/check?{urlencode({'cn': change_number})}"


def new_event_url(day: date, *, start: str = "", all_day: bool = False, calendar: int = 0) -> str:
    params = {"date": day.isoformat()}
    if start:
        params["start"] = start
    if all_day:
        params["all_day"] = "1"
    if calendar:
        params["calendar"] = str(calendar)
    return f"{PAGE}/event/new?{urlencode(params)}"


def shifted(view: str, day: date, step: int) -> date:
    """The day ``step`` views away (``-1`` back, ``1`` forward)."""
    if view == "day":
        return day + timedelta(days=step)
    if view == "week":
        return day + timedelta(days=7 * step)
    month = day.month - 1 + step
    year, month = day.year + month // 12, month % 12 + 1
    last = ((date(year + month // 12, month % 12 + 1, 1)) - timedelta(days=1)).day
    return date(year, month, min(day.day, last))
