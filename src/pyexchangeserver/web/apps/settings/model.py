"""Browser descriptions and account-wide web preferences."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from ...core.prefs import CLOCK_KEY, TIMEZONE_KEY, WEEK_START_KEY, set_pref
from ...core.sessions import BrowserRow, list_browsers

#: Checked in order: Edge and Opera also say "Chrome", Chrome also says "Safari".
_BROWSERS = (
    (re.compile(r"Edg(?:e|A|iOS)?/"), "Edge"),
    (re.compile(r"OPR/|Opera"), "Opera"),
    (re.compile(r"Firefox/|FxiOS/"), "Firefox"),
    (re.compile(r"Chrome/|CriOS/"), "Chrome"),
    (re.compile(r"Safari/"), "Safari"),
)
#: iPhone and iPad first: their agents also say "like Mac OS X".
_SYSTEMS = (
    (re.compile(r"iPhone"), "iPhone"),
    (re.compile(r"iPad"), "iPad"),
    (re.compile(r"Android"), "Android"),
    (re.compile(r"Windows"), "Windows"),
    (re.compile(r"Mac OS X|Macintosh"), "Mac"),
    (re.compile(r"CrOS"), "ChromeOS"),
    (re.compile(r"Linux|X11"), "Linux"),
)


def describe_browser(user_agent: str) -> str:
    """ "Safari on iPhone"; "Unknown browser" when the agent says nothing we know."""
    browser = next((name for pattern, name in _BROWSERS if pattern.search(user_agent)), None)
    system = next((name for pattern, name in _SYSTEMS if pattern.search(user_agent)), None)
    if browser and system:
        return f"{browser} on {system}"
    return browser or system or "Unknown browser"


@dataclass(frozen=True, slots=True)
class Browser:
    id_hash: str
    description: str
    ip: str | None
    last_seen_at: datetime
    keep: bool
    current: bool


def signed_in_browsers(session: Session, user_id: int, current_id_hash: str) -> list[Browser]:
    """The user's signed-in browsers; the one asking is marked and listed first."""
    rows: list[BrowserRow] = list_browsers(session, user_id)
    browsers = [
        Browser(
            r.id_hash,
            describe_browser(r.user_agent),
            r.ip,
            r.last_seen_at,
            r.keep,
            r.id_hash == current_id_hash,
        )
        for r in rows
    ]
    return sorted(browsers, key=lambda b: not b.current)


def save_regional(session: Session, user_id: int, zone: str, clock: str, week: str) -> None:
    """Write all three choices in one transaction. Invalid values roll the whole update back."""
    set_pref(session, user_id, TIMEZONE_KEY, zone)
    set_pref(session, user_id, CLOCK_KEY, clock)
    set_pref(session, user_id, WEEK_START_KEY, week)
