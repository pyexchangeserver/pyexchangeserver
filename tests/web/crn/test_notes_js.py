"""``notes.js`` under node with a stub DOM (skipped without node): the autosave schedule, the
paragraph styles and the reading of Squire's path."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from pyexchangeserver.web.core.static import STATIC_ROOT

from ..jsrunner import NO_RUNTIME, NODE

HARNESS = (Path(__file__).parent / "notes_harness.js").read_text(encoding="utf-8")


def _run() -> dict:
    assert NODE is not None
    done = subprocess.run(  # noqa: S603
        [NODE, "-e", HARNESS, "{}", str(STATIC_ROOT / "js" / "notes.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(done.stdout)


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_autosave_waits_for_a_pause_but_never_more_than_fifteen_seconds() -> None:
    out = _run()
    assert out["before_pause"] == 0 and out["at_pause"] == [5000]  # a 5 s pause saves
    assert out["states_after_pause"] == ["dirty", "saving", "saved"]
    # typing every second never pauses: saved when 15 s have passed since the first unsaved change
    assert out["continuous"][:2] == [15000, 30000]
    assert out["clean_flush"] == 0  # only when changed
    assert out["blur"] == [1000]  # blur saves at once, and nothing is saved again later
    assert out["during_save"] == [5000, 10000]  # typing during a save is saved after it


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_a_conflict_stops_autosave_and_a_failed_save_is_tried_again() -> None:
    out = _run()
    assert out["conflict"] == {"calls": [5000], "halted": True, "last": "conflict"}
    assert out["after_error"] == [5000] and out["retried"] == [5000, 10000]
    assert out["last_state"] == "saved"
    assert out["busy_while_saving"] is True


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_pasted_html_is_cleaned_without_data_attributes_ids_names_and_form_controls() -> None:
    """Squire's default cleaner keeps data-*, id, class and form controls, so a pasted
    ``<form data-note-form data-save-url=...>`` could start as a note form and autosave (with the
    CSRF header) to any path it names."""
    out = _run()
    options = out["sanitize_options"]
    assert options["ALLOW_DATA_ATTR"] is False
    assert options["FORBID_ATTR"] == ["id", "name"]
    assert options["FORBID_TAGS"] == ["form", "input", "button", "select", "textarea"]
    # Squire's own five options are kept
    assert (options["RETURN_DOM"], options["RETURN_DOM_FRAGMENT"], options["WHOLE_DOCUMENT"]) == (
        True,
        True,
        False,
    )
    assert options["ALLOW_UNKNOWN_PROTOCOLS"] is True and options["FORCE_BODY"] is False
    assert out["sanitized"] == [{"imported": True}, {"empty": True}]  # imported into this document
    assert out["sanitize_same_options"] is True


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_only_the_panes_own_form_is_started_as_a_note_form() -> None:
    out = _run()
    assert out["selector"] == ("#pane-detail > #note-live > form[data-note-form]:not([data-ready])")
    assert out["queried"][0] == out["selector"]
    assert all("[data-note-form]" not in q or q == out["selector"] for q in out["queried"])


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_the_changed_elsewhere_bar_of_our_own_save_goes_when_the_response_is_seen() -> None:
    """The live event of the user's own autosave can arrive before the save's response, while
    the form still holds the old change number: the bar must be checked again afterwards."""
    out = _run()
    assert out["bar_before_response"] is False  # the first check found a newer version: shown
    assert out["bar_after_response"] is True  # the second, with the saved version, hides it
    assert out["asked"] == [7, 8]
    assert out["bar_other_writer"] is False  # a real change elsewhere keeps the bar
    assert out["bar_offline"] is False and out["idle_asked"] == 0


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_the_open_editor_names_the_note_check_with_the_number_it_holds() -> None:
    """`live.js` asks `data-live-check` before it shows "changed elsewhere" over unsaved text."""
    out = _run()
    assert out["check_urls"] == ["/notes/n/7/check?cn=12", "/notes/n/7/check?cn=1%202%26x%3D3"]


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_paragraph_styles_restyle_blocks_and_list_items_and_the_path_is_read() -> None:
    out = _run()
    assert out["restyled"] == ["H2:one", "H2:a", "H2:b", "#text:loose"]
    assert out["to_body"] == ["DIV:Title"] and out["to_pre"] == ["PRE:code"]
    styles = [(p["block"], p["list"]) for p in out["paths"]]
    assert styles == [
        ("h1", None),
        ("div", None),
        ("h3", None),
        ("pre", None),
        (None, "ul"),
        (None, "ol"),
        (None, "dash"),
        ("div", None),
        ("div", None),
    ]
