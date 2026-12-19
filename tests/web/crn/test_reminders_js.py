"""``reminders.js`` under node with a stub DOM (skipped without node)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from pyexchangeserver.web.core.static import STATIC_ROOT

from ..jsrunner import NO_RUNTIME, NODE

HARNESS = (Path(__file__).parent / "reminders_harness.js").read_text(encoding="utf-8")


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_the_page_refreshes_after_its_own_write_and_the_details_form_toggles_rows() -> None:
    assert NODE is not None
    done = subprocess.run(  # noqa: S603
        [NODE, "-e", HARNESS, "{}", str(STATIC_ROOT / "js" / "reminders.js")],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    out = json.loads(done.stdout)
    assert out["triggered"] == [["reminders-live", "sse:changed"]]  # the list asks for news at once
    assert out["quick"] == {"value": "", "focused": True}  # quick add is ready for the next one
    assert out["rejected"] == "eggs"  # a validation response keeps the text for editing
    assert out["shown"] is False and out["hidden"] is True  # the "Remind me on a Day" switch
    assert out["closed"] is True  # Cancel empties the popover slot
