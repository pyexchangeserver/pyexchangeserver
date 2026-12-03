"""An inbound invite's SUMMARY of many blanks does not stall the server (lens-injection-1).

The SUMMARY is the external sender's. Stripping the blanks around its line breaks with one regex
was quadratic on a long run of blanks with no break, and the regex holds the GIL, so the whole
process froze. The title is now made by a split and a join, linear in the length.
"""

from __future__ import annotations

import time

from pyexchangeserver.content.mime import ParsedMessage
from pyexchangeserver.delivery import _calendar_summary


def _summary(value: str, subject: str = "") -> str | None:
    parsed = ParsedMessage(subject=subject)
    return _calendar_summary({"summary": value}, parsed)


def test_a_long_run_of_blanks_is_cheap() -> None:
    value = "a" + " \t" * 20000 + "x"
    start = time.perf_counter()
    result = _summary(value)
    assert time.perf_counter() - start < 1.0
    assert result is not None and result.startswith("a")


def test_line_breaks_still_become_one_space() -> None:
    assert _summary("Team \r\n  sync\n\nnow") == "Team sync now"
    assert _summary("  \nx\n") == "x"
