# ruff: noqa: E501 - the node harness below is JavaScript in a string
"""``calendar.js`` under node with a stub ``document``: a double-click opens an editor (the existing
event's, or a new one at the clicked time), the editor's end follows its start."""

from __future__ import annotations

import json
import subprocess

import pytest

from pyexchangeserver.web.core.static import STATIC_ROOT

from ..jsrunner import NO_RUNTIME, NODE

HARNESS = r"""
const fs = require("fs");
const listeners = {};
const loaded = [];
global.window = { htmx: { ajax: (method, url, options) => loaded.push([method, url, options.target]) }, location: { origin: "http://x", href: "" } };
global.document = {
  addEventListener: (name, fn) => { (listeners[name] = listeners[name] || []).push(fn); },
  querySelectorAll: () => [],
  getElementById: () => null,
  querySelector: () => null,
  visibilityState: "visible",
};
global.setInterval = () => 0;
eval(fs.readFileSync(process.argv[1], "utf8"));
const fire = (name, event) => (listeners[name] || []).forEach((fn) => fn(event));
const out = {};
function target(map) { return { closest: (sel) => map[sel] || null }; }
const attrs = (obj) => ({ getAttribute: (name) => obj[name] });

// a double-click on an event opens its editor in the panel
const existing = attrs({ "data-edit-url": "/calendar/event/7/edit" });
let prevented = false;
fire("dblclick", { target: target({ "[data-edit-url]": existing }), preventDefault() { prevented = true; } });
out.editEvent = [loaded.shift(), prevented];

// on empty time of a day column: a new event at the clicked 15 minutes (420 px of 960 = 10:30)
const column = Object.assign(attrs({ "data-date": "2026-10-27" }), {
  querySelector: () => ({ getBoundingClientRect: () => ({ top: 100, height: 960 }) }),
});
fire("dblclick", { target: target({ ".cal-col[data-date]": column }), clientY: 520, preventDefault() {} });
out.newInColumn = loaded.shift();
fire("dblclick", { target: target({ ".cal-col[data-date]": column }), clientY: 100, preventDefault() {} });
out.newAtMidnight = loaded.shift();
fire("dblclick", { target: target({ ".cal-col[data-date]": column }), clientY: 1059, preventDefault() {} });
out.newAtEnd = loaded.shift();

// the all-day row and a day of the month
fire("dblclick", { target: target({ ".cal-allday-cell[data-date]": attrs({ "data-date": "2026-10-22" }) }), preventDefault() {} });
out.newAllDay = loaded.shift();
fire("dblclick", { target: target({ ".cal-cell[data-date]": attrs({ "data-date": "2026-10-30" }) }), preventDefault() {} });
out.newInMonth = loaded.shift();
// a double-click on a link inside a month cell is the link's
fire("dblclick", { target: target({ ".cal-cell[data-date]": attrs({ "data-date": "2026-10-30" }), a: {} }), preventDefault() {} });
out.linkInCell = loaded.length;

// the editor: moving the start moves the end by as much, and the end date never falls before the start
const fields = {
  start_date: { value: "2026-10-20" }, end_date: { value: "2026-10-20" },
  start_time: { value: "09:00" }, end_time: { value: "10:30" },
};
const form = { dataset: {}, elements: { namedItem: (name) => fields[name] } };
const inForm = (field) => ({ target: Object.assign(field, { closest: (sel) => (sel === ".event-form" ? form : null) }) });
fire("focusin", inForm(fields.start_time));
fields.start_time.value = "11:00";
fire("change", inForm(fields.start_time));
out.endAfterStartMove = fields.end_time.value;
fields.start_date.value = "2026-10-25";
fire("change", inForm(fields.start_date));
out.endDateAfterStartDate = fields.end_date.value;
fields.start_time.value = "23:30";
fire("change", inForm(fields.start_time));
out.overnight = [fields.end_date.value, fields.end_time.value];
fields.start_date.value = "2026-10-20";
fire("change", inForm(fields.start_date));
out.movedEarlier = [fields.end_date.value, fields.end_time.value];

// Enter in a field presses the form's first button: over an invitation's answers that is Accept, in
// the editor Save, and Send while it asks "Send update to 2 invitees?"
out.enter = {};
const has = (one) => (sel) => sel.split(", ").includes(one);
for (const [name, tag, form, key, asks] of [
  ["comment", "input", ".cal-answer-form", "Enter"], ["reply or not", "select", ".cal-answer-form", "Enter"],
  ["the button itself", "button", ".cal-answer-form", "Enter"], ["another key", "input", ".cal-answer-form", "a"],
  ["the title of an event", "input", ".event-form", "Enter"], ["the title, with the question", "input", ".event-form", "Enter", true],
  ["the notes, with the question", "textarea", ".event-form", "Enter", true], ["Send", "button", ".event-form", "Enter", true],
  ["a search", "input", ".mail-search", "Enter"],
]) {
  let stopped = false;
  const owner = { matches: has(form), querySelector: (sel) => (asks && sel === ".cal-confirm" ? {} : null) };
  const field = { matches: has(tag), closest: (sel) => (has(form)(sel) ? owner : null) };
  fire("keydown", { key, target: field, defaultPrevented: false, preventDefault() { stopped = true; } });
  out.enter[name] = stopped;
}

// Escape presses the editor's Cancel, but for the one with which an input method takes a word back
out.escape = {};
for (const [name, more] of [
  ["alone", {}], ["of an input method", { isComposing: true }],
  ["of an input method (Safari)", { isComposing: false, keyCode: 229 }], ["another key", { key: "a" }],
  ["heard already", { defaultPrevented: true }],
]) {
  let cancelled = 0;
  const editor = { querySelector: (sel) => (sel === "[data-cancel]" ? { click() { cancelled++; } } : null) };
  global.document.querySelector = (sel) => (sel === ".event-form" ? editor : null);
  fire("keydown", { key: "Escape", target: { matches: () => false }, defaultPrevented: false, preventDefault() {}, ...more });
  out.escape[name] = cancelled;
}

// a redraw of the pane keeps the scroll; a navigation click starts at the working day
const grid = { scrollTop: 480 };
const fresh = { scrollTop: 0, getAttribute: () => "7", querySelector: () => ({ getBoundingClientRect: () => ({ height: 60 }) }) };
global.document.querySelector = (sel) => (sel === ".cal-scroll" ? grid : null);
const root = { querySelectorAll: () => [fresh], id: "cal-pane" };
fire("htmx:beforeSwap", { detail: { target: { id: "cal-pane" }, requestConfig: { verb: "post" } } });
fire("htmx:afterSwap", { target: root });
out.keptByRedraw = fresh.scrollTop;
fresh.scrollTop = 0;
fire("htmx:beforeSwap", { detail: { target: { id: "cal-pane" }, requestConfig: { verb: "get", triggeringEvent: { type: "click" } } } });
fire("htmx:afterSwap", { target: root });
out.afterNavigation = fresh.scrollTop;
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_double_click_opens_an_editor_and_the_end_follows_the_start() -> None:
    assert NODE is not None
    result = subprocess.run(  # noqa: S603
        [NODE, "-e", HARNESS, str(STATIC_ROOT / "js" / "calendar.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["editEvent"] == [["GET", "/calendar/event/7/edit", "#event-panel"], True]
    assert out["newInColumn"] == [
        "GET",
        "/calendar/event/new?date=2026-10-27&start=10%3A30",
        "#event-panel",
    ]
    assert out["newAtMidnight"][1] == "/calendar/event/new?date=2026-10-27&start=00%3A00"
    assert out["newAtEnd"][1] == "/calendar/event/new?date=2026-10-27&start=23%3A45"
    assert out["newAllDay"][1] == "/calendar/event/new?date=2026-10-22&all_day=1"
    assert out["newInMonth"][1] == "/calendar/event/new?date=2026-10-30"
    assert out["linkInCell"] == 0
    assert out["endAfterStartMove"] == "12:30"
    assert out["endDateAfterStartDate"] == "2026-10-25"
    assert out["overnight"] == ["2026-10-26", "01:00"]
    assert out["movedEarlier"] == ["2026-10-21", "01:00"]
    assert out["enter"] == {
        "comment": True,
        "reply or not": True,
        "the button itself": False,
        "another key": False,
        "the title of an event": False,
        "the title, with the question": True,
        "the notes, with the question": False,
        "Send": False,
        "a search": False,
    }
    assert out["escape"] == {
        "alone": 1,
        "of an input method": 0,
        "of an input method (Safari)": 0,
        "another key": 0,
        "heard already": 0,
    }
    assert out["keptByRedraw"] == 480
    assert out["afterNavigation"] == 408  # leave space for the 7 AM label
