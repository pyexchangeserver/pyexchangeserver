"""``contacts.js`` under node with a stub DOM (skipped without node): the photo is shrunk until
its base64 fits the phone's 48 KB, and "select all" shows the selection bar."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pyexchangeserver.web.core.static import STATIC_ROOT

from ..jsrunner import NO_RUNTIME, NODE

HARNESS = (Path(__file__).parent / "contacts_harness.js").read_text(encoding="utf-8")


def _run(scenario: str, density: float = 0.8) -> dict[str, Any]:
    assert NODE is not None
    done = subprocess.run(  # noqa: S603
        [
            NODE,
            "-e",
            HARNESS,
            json.dumps({"scenario": scenario, "density": density}),
            str(STATIC_ROOT / "js" / "contacts.js"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(done.stdout)


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_a_photo_is_cropped_square_and_shrunk_until_it_fits_48kb() -> None:
    out = _run("photo")
    assert out["action"] == "replace" and 0 < out["length"] <= 48 * 1024
    assert out["replaced"]  # the monogram became the photo
    assert all(w == h for w, h in out["log"]["canvases"])  # square
    first = out["log"]["draws"][0]
    assert first[1:5] == [100, 0, 600, 600]  # the centre square of an 800x600 image
    assert out["log"]["alerts"] == []


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_remove_a_newly_selected_photo_restores_the_initials_before_saving() -> None:
    out = _run("remove-photo")
    assert out["can_remove"] and out["removed"]
    assert out["action"] == "remove" and out["length"] == 0
    assert out["initials"] == "AL"


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_a_photo_that_cannot_be_made_small_enough_is_refused_and_nothing_is_set() -> None:
    out = _run("photo", density=100.0)
    assert out["action"] == "keep" and out["length"] == 0
    assert len(out["log"]["alerts"]) == 1


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_select_all_shows_the_bar_and_checks_every_row() -> None:
    out = _run("select")
    assert out["selecting"] and out["bar"] is False
    assert out["checked"] == [True, True, True] and out["count"] == "3 selected"
    assert out["needs_after_select"] == [False, False]  # Export and Delete have something to act on


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_pick_contacts_starts_empty_and_tapping_a_row_selects_it_without_opening_it() -> None:
    out = _run("pick")
    assert out["selecting"] and out["initial"] == [False, False, False]
    assert out["stayed"] and out["count"] == "1 selected"
    assert out["exported"] == [["mid", "12"]]


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_export_is_a_get_form_that_gets_the_checked_ids_and_nothing_with_nothing_checked() -> None:
    """The export has its own form (no CSRF token); the checked boxes are added to it when it
    is submitted, no other form is touched, and Export/Delete are off while nothing is checked."""
    out = _run("export")
    assert out["needs_after_uncheck"] == [False, False]
    assert out["exported"] == [["mid", "11"], ["mid", "13"]]
    assert out["other_form"] == []
    assert out["needs_after_clear"] == [True, True] and out["exported_after_clear"] == []
