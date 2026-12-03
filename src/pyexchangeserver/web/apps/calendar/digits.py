"""Reading numbers out of text a browser (or anyone) sent.

``str.isdigit()`` is not "is a number ``int()`` takes": it is true for ``"²"`` and for the digits
of other scripts, which ``int()`` then refuses, and ``int()`` itself refuses more than 4300 digits.
Every id, count and minute count of the Calendar is read here, so a hostile value is "not a number"
(a 4xx or a default), never an exception.
"""

from __future__ import annotations

#: The longest id (a ``mid`` / ``fid`` / ``change_number``) that is read.
ID_DIGITS = 18


def is_number(text: str, *, max_len: int = ID_DIGITS) -> bool:
    """Whether ``text`` is 1 to ``max_len`` ASCII digits."""
    return 0 < len(text) <= max_len and text.isascii() and text.isdigit()


def number_of(text: str, default: int = 0, *, max_len: int = 9) -> int:
    """``text`` as a whole number (one leading ``-`` allowed), else ``default``."""
    body = text[1:] if text.startswith("-") else text
    return int(text) if is_number(body, max_len=max_len) else default


#: What an alert field with more digits than a number of minutes can have reads as: out of range,
#: so the editor says "up to four weeks before" instead of dropping it.
HUGE = 10**9


def alert_of(text: str) -> int | None:
    """Minutes before the start; ``None`` for no alert (``"none"``, or no number at all)."""
    if not (text.isascii() and text.isdigit()):
        return None
    return int(text) if len(text) <= 9 else HUGE
