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
