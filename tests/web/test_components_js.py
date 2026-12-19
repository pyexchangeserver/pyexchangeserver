# ruff: noqa: E501 - the node harness below is JavaScript in a string
"""``components.js`` under node with a stub ``document``: menus close on an outside click and
Escape, a dialog's Cancel closes it in place."""

from __future__ import annotations

import json
import subprocess

import pytest

from pyexchangeserver.web.core.static import STATIC_ROOT

from .jsrunner import NO_RUNTIME, NODE

HARNESS = r"""
const fs = require("fs");
const listeners = {};
const menuA = { open: true, removeAttribute() { this.open = false; } };
const menuB = { open: true, removeAttribute() { this.open = false; } };
const removed = [];
const dialog = { remove() { removed.push("dialog"); } };
const doc = {
  addEventListener: (name, fn) => { listeners[name] = fn; },
  querySelectorAll: () => [menuA, menuB].filter((m) => m.open),
  querySelector: (sel) => (sel === "[data-dismissable]" ? dialog : null),
};
global.document = doc;
eval(fs.readFileSync(process.argv[1], "utf8"));
const out = {};
function target(map) { return { closest: (sel) => map[sel] || null }; }
// a click inside menu A: B closes, A stays
listeners.click({ target: target({ "details.menu": menuA }) });
out.afterInsideClick = [menuA.open, menuB.open];
// a click elsewhere: A closes too
listeners.click({ target: target({}) });
out.afterOutsideClick = [menuA.open, menuB.open];
// Cancel inside a dismissable dialog
let prevented = false;
const dismiss = { closest: (sel) => (sel === "[data-dismissable]" ? dialog : null) };
listeners.click({ target: { closest: (sel) => (sel === "[data-dismiss]" ? dismiss : null) }, preventDefault() { prevented = true; } });
out.cancelPrevented = prevented;
out.removedAfterCancel = removed.length;
// Escape closes menus and the dialog
menuA.open = true;
listeners.keydown({ key: "Escape" });
out.afterEscape = [menuA.open, removed.length];
listeners.keydown({ key: "a" });
// Arrow keys open a menu, cycle through visible choices and keep focus there until Escape.
const focused = [];
function control(name, isSummary = false) {
  return {
    focus() { focused.push(name); doc.activeElement = this; },
    matches: selector => selector !== "summary" || isSummary,
    closest: selector => selector === "details.menu" ? menuA : null,
    getClientRects: () => name === "hidden" ? [] : [{}],
  };
}
const trigger = control("trigger", true);
menuA.querySelector = () => trigger;
const items = [trigger, control("hidden"), control("first"), control("last")];
menuA.querySelectorAll = () => items;
doc.activeElement = trigger;
function keydown(key, shiftKey = false) {
  listeners.keydown({ key, target: doc.activeElement, shiftKey, preventDefault() {} });
}
keydown("ArrowUp");
keydown("ArrowDown");
keydown("Escape");
out.menuKeys = [focused.slice(), menuA.open, removed.length];
// A modal confines Tab, restores the opener on dismissal, and respects hidden controls.
const opener = { isConnected: true, focus() { focused.push("restored"); } };
doc.activeElement = opener;
const first = control("cancel"), last = control("confirm");
first.closest = last.closest = () => null;
dialog.querySelectorAll = () => [first, control("hidden"), last];
dialog.querySelector = () => null;
dialog.contains = () => false;
listeners["htmx:afterSettle"]();
keydown("Tab", true);
keydown("Tab");
keydown("Escape");
out.dialogKeys = focused.slice(3);
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_menus_close_on_an_outside_click_and_escape_and_cancel_closes_a_dialog() -> None:
    assert NODE is not None
    result = subprocess.run(  # noqa: S603
        [NODE, "-e", HARNESS, str(STATIC_ROOT / "js" / "components.js")],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    out = json.loads(result.stdout)
    assert out["afterInsideClick"] == [True, False]
    assert out["afterOutsideClick"] == [False, False]
    assert out["cancelPrevented"] is True and out["removedAfterCancel"] == 1
    assert out["afterEscape"] == [False, 2]
    assert out["menuKeys"] == [["last", "first", "trigger"], False, 2]
    assert out["dialogKeys"] == ["cancel", "confirm", "cancel", "restored"]


SHEET_HARNESS = r"""
const fs = require("fs");
const listeners = {};
const closed = [];
const field = { type: "text", tagName: "TEXTAREA", value: "Away until Monday", defaultValue: "Away until Monday" };
const box = { type: "checkbox", tagName: "INPUT", checked: false, defaultChecked: false };
const option = { selected: true, defaultSelected: true };
const choice = { type: "select-one", tagName: "SELECT", options: [option] };
const sheet = {
  querySelector: (sel) => (sel === ".sheet-close" ? { click() { closed.push(true); } } : null),
  querySelectorAll: (sel) => (sel === "input, textarea, select" ? [field, box, choice] : []),
};
global.document = {
  addEventListener: (name, fn) => { listeners[name] = fn; },
  querySelectorAll: () => [],
  querySelector: (sel) => (sel === ".sheet" ? sheet : null),
};
eval(fs.readFileSync(process.argv[1], "utf8"));
function escape(extra = {}) {
  listeners.keydown({ key: "Escape", target: { closest: () => null }, preventDefault() {}, ...extra });
  return closed.length;
}
const out = {};
field.value = "Away until Tuesday";
out.typed = escape();
field.value = field.defaultValue;
box.checked = true;
out.ticked = escape();
box.checked = false;
option.selected = false;
out.chosen = escape();
option.selected = true;
out.composing = escape({ isComposing: true });
out.clean = escape();
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_escape_closes_a_settings_sheet_only_without_unsaved_changes() -> None:
    assert NODE is not None
    result = subprocess.run(  # noqa: S603
        [NODE, "-e", SHEET_HARNESS, str(STATIC_ROOT / "js" / "components.js")],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    out = json.loads(result.stdout)
    # Typed text, a ticked box or another choice stays; so does an input method's Escape.
    assert [out["typed"], out["ticked"], out["chosen"], out["composing"]] == [0, 0, 0, 0]
    assert out["clean"] == 1
