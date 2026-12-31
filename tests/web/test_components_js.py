# ruff: noqa: E501 - the node harness below is JavaScript in a string
"""``components.js`` under node with a stub ``document``: menus close on an outside click and
Escape, a dialog's Cancel closes it in place."""

from __future__ import annotations

import json
import subprocess

import pytest

from pyexchangeserver.web.core.static import STATIC_ROOT

from .harness import WebFactory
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
let alert = null;  // one in a form: its refused values show as the form's defaults
let question = null;  // one outside a form, such as a list asking for the password
const field = { type: "textarea", tagName: "TEXTAREA", value: "Away until Monday", defaultValue: "Away until Monday" };
const date = { type: "datetime-local", tagName: "INPUT", value: "", defaultValue: "", validity: { badInput: false } };
const box = { type: "checkbox", tagName: "INPUT", checked: false, defaultChecked: false };
const password = { type: "password", tagName: "INPUT", value: "", defaultValue: "" };
function select(options, attrs = {}) {
  return {
    type: "select-one", tagName: "SELECT", options, size: 0, ...attrs,
    get selectedIndex() { return options.findIndex(option => option.selected); },
  };
}
function option(selected, defaultSelected, disabled = false) {
  return { selected, defaultSelected, disabled };
}
// A select whose markup marks the stored choice, and three of a new rule with none marked:
// the browser shows the first option (the second when the first is disabled).
const chosen = [option(false, false), option(true, true)];
const implicit = [
  select([option(true, false), option(false, false)]),
  select([option(false, false, true), option(true, false)]),
  select([option(true, false)]),
];
const fields = [field, date, box, password, select(chosen), ...implicit];
const sheet = {
  querySelector: (sel) => {
    if (sel === ".sheet-close") return { click() { closed.push(true); } };
    if (sel === 'form [role="alert"]') return alert;
    return sel === '[role="alert"]' ? alert || question : null;
  },
  querySelectorAll: (sel) => (sel === "input, textarea, select" ? fields : []),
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
out.untouched = escape();
field.value = "Away until Tuesday";
out.typed = escape();
field.value = field.defaultValue;
date.validity.badInput = true;  // the browser reports "" for a half-typed date
out.halfDate = escape();
date.validity.badInput = false;
box.checked = true;
out.ticked = escape();
box.checked = false;
chosen[0].selected = true; chosen[1].selected = false;
out.chosen = escape();
chosen[0].selected = false; chosen[1].selected = true;
implicit[0].options[0].selected = false; implicit[0].options[1].selected = true;
out.implicitChosen = escape();
implicit[0].options[0].selected = true; implicit[0].options[1].selected = false;
alert = {};  // a refused save shows its values as the form's defaults
out.refused = escape();
alert = null;
out.composing = escape({ isComposing: true });
out.composingInSafari = escape({ isComposing: false, keyCode: 229 });
question = {};  // a move that needs the password asks for it; the field is still empty
out.asked = escape();
question = null;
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
    # A sheet as loaded closes, including selects that show their first option by default.
    assert out["untouched"] == 1
    # Typed text, a half-typed date, a ticked box, another choice, the values of a refused save
    # and an input method's Escape all keep it open.
    kept = ["typed", "halfDate", "ticked", "chosen", "implicitChosen", "refused", "composing"]
    kept += ["composingInSafari"]
    assert {name: out[name] for name in kept} == dict.fromkeys(kept, 1)
    # An alert outside a form (a question for the password, none typed) holds nothing back.
    assert out["asked"] == 2
    assert out["clean"] == 3


CARD_HARNESS = r"""
const fs = require("fs");
const listeners = {};
const later = [];
global.setTimeout = (fn) => { later.push(fn); };
global.document = {
  addEventListener: (name, fn) => { listeners[name] = fn; },
  querySelectorAll: () => [],
  querySelector: () => null,
};
eval(fs.readFileSync(process.argv[1], "utf8"));
const out = {};
// Enter with the focus on an element: whether the browser presses it, and once more for a held key
function enter(tag, repeat) {
  let pressed = true;
  const closest = (sel) => (sel.split(", ").includes(tag) ? {} : null);
  const target = { closest, matches: () => false };
  listeners.keydown({ key: "Enter", repeat, target, preventDefault() { pressed = false; } });
  return pressed;
}
for (const tag of ["button", "a", "summary", "input", "textarea"]) {
  out[tag] = [enter(tag, false), enter(tag, true)];
}
// a form is sent: whether by the browser
function send(form, byScript = false) {
  let sent = !byScript;
  listeners.submit({ target: form, defaultPrevented: byScript, preventDefault() { sent = false; } });
  return sent;
}
const card = { matches: (sel) => sel === ".dialog-card" };
const other = { matches: (sel) => sel === ".dialog-card" };
const page = { matches: () => false };
const htmx = { matches: (sel) => sel === ".dialog-card" };
out.card = [send(card), send(card), send(other), send(card)];
for (const fn of later.splice(0)) fn();
out.later = [send(card), send(card)];
out.page = [send(page), send(page)];
out.htmx = [send(htmx, true), send(htmx, true), send(htmx)];
console.log(JSON.stringify(out));
"""


def _cards() -> dict[str, list[bool]]:
    assert NODE is not None
    result = subprocess.run(  # noqa: S603
        [NODE, "-e", CARD_HARNESS, str(STATIC_ROOT / "js" / "components.js")],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(result.stdout)


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_enter_held_down_presses_a_button_once() -> None:
    """The card a button opens gives its first control, "Delete Folder", the focus as soon as it is
    there. The key that was still down pressed that too: the folder and its mail were gone for good,
    and nobody had been asked."""
    out = _cards()
    for tag in ("button", "a", "summary"):
        assert out[tag] == [True, False], tag
    assert out["textarea"] == [True, True], "in a text it goes on making lines"
    assert out["input"] == [True, True]


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_a_card_is_answered_once() -> None:
    """A double click on "Delete", or a second click before the next page came, sent the form again.
    The first request had deleted the message, so "Not found" was the page that stayed."""
    out = _cards()
    assert out["card"] == [True, False, True, False], "each card once"
    assert out["later"] == [True, False], "no page came: it may be sent again"
    assert out["page"] == [True, True], "other forms are the browser's business"
    assert out["htmx"] == [False, False, True], "and what htmx sends is htmx's"


BACK_HARNESS = r"""
const fs = require("fs");
const listeners = {};
const main = { id: "main" };
let there = main;
let over = [];
const menu = { open: true, removeAttribute() { this.open = false; } };
const card = (name) => ({ name, remove() { over = over.filter((other) => other !== this); } });
global.document = {
  addEventListener: (name, fn) => { listeners[name] = fn; },
  getElementById: (id) => (id === "main" ? there : null),
  querySelectorAll: (sel) => (sel === "details.menu[open]" ? [menu].filter((m) => m.open) : sel === "body > .dialog-backdrop, body > .sheet-backdrop" ? over.slice() : []),
  querySelector: () => null,
};
eval(fs.readFileSync(process.argv[1], "utf8"));
function back(response) {
  menu.open = true;
  over = [card("Move"), card("Scheduled")];
  const detail = { response, historyElt: "body" };
  listeners["htmx:historyCacheMissLoad"]({ detail });
  return { response: detail.response, into: detail.historyElt.id || detail.historyElt, over: over.map((c) => c.name), menu: menu.open };
}
const page = '<html><head><title>Sent</title></head><body><header></header><main id="main"><p>&lt;main id="main"&gt;</p></main></body></html>';
const out = { page: back(page), odd: back("<h1>Bad gateway</h1>") };
there = null;
out.bare = back(page);
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_back_replaces_what_is_in_main_and_closes_what_hung_over_it() -> None:
    """htmx puts the page it gets for Back in the place of the whole body, and a mail that was being
    written went with it. It takes the element with this attribute instead, where there is one."""
    assert NODE is not None
    result = subprocess.run(  # noqa: S603
        [NODE, "-e", BACK_HARNESS, str(STATIC_ROOT / "js" / "components.js")],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    out = json.loads(result.stdout)
    page = out["page"]
    assert page["response"].count("hx-history-elt") == 1
    assert '<header></header><main id="main" hx-history-elt>' in page["response"]
    assert (page["into"], page["over"], page["menu"]) == ("main", [], False)
    # an answer that is no page of ours, and a page that has no such element, are left to htmx
    for left in (out["odd"], out["bare"]):
        assert "hx-history-elt" not in left["response"] and left["into"] == "body"


CLOSING_HARNESS = r"""
const fs = require("fs");
const listeners = {};
let removed = 0, focused = 0;
const before = { isConnected: true, focus() { focused++; } };
const sheet = { querySelector: () => null, contains: () => true };
const link = (href, over) => ({
  getAttribute: () => href,
  closest: (sel) => (sel === ".sheet-backdrop" ? holder : sel === "body > .sheet-backdrop a[href]" && over ? found : null),
});
let found = null;
const close = link("/mail", true);
const holder = { remove() { removed++; }, querySelector: (sel) => (sel === ".sheet-close" ? close : sheet) };
global.document = {
  activeElement: before,
  addEventListener: (name, fn) => { (listeners[name] ||= []).push(fn); },
  querySelectorAll: () => [],
  querySelector: (sel) => (sel === ".sheet" ? sheet : null),
};
eval(fs.readFileSync(process.argv[1], "utf8"));
for (const fn of listeners["htmx:afterSettle"]) fn();  // the sheet was hung over the page
function press(target, more = {}) {
  found = target;
  removed = focused = 0;
  let left = true;
  const event = { target, button: 0, preventDefault() { left = false; }, ...more };
  for (const fn of listeners.click) fn(event);
  return [left, removed, focused];
}
console.log(JSON.stringify({
  close: press(close),
  back: press(link("/mail", true)),
  other: press(link("/mail/compose?draft=5", true)),
  tab: press(close, { ctrlKey: true }),
  ofThePage: press(link("/mail", false)),
}));
"""


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_a_sheet_that_hangs_over_the_page_closes_without_a_new_page() -> None:
    """Scheduled, opened while a mail was being written: its x is a plain link, for a page without
    scripts, and the page it loaded did not have the mail on it."""
    assert NODE is not None
    result = subprocess.run(  # noqa: S603
        [NODE, "-e", CLOSING_HARNESS, str(STATIC_ROOT / "js" / "components.js")],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    out = json.loads(result.stdout)
    gone, stays = [False, 1, 1], [True, 0, 0]  # left to the browser, taken away, the focus is back
    assert out["close"] == out["back"] == gone
    assert out["other"] == out["tab"] == out["ofThePage"] == stays


EARLY_HARNESS = r"""
const fs = require("fs");
const listeners = [];
global.document = {
  addEventListener: (name, fn, capture) => listeners.push({ name, fn, capture: capture === true }),
  querySelectorAll: () => [],
};
global.window = {};
eval(fs.readFileSync(process.argv[1], "utf8"));
const processed = [];
const fire = (name, target, capture) => {
  for (const each of listeners) {
    if (each.name === name && each.capture === capture) each.fn({ target, preventDefault() {} });
  }
};
const htmx = {
  process(element) {
    processed.push(element.kind);
    fire("htmx:afterProcessNode", element, false);
  },
};
// what is given to htmx on the way down, before the event is at the element itself
const use = (target, name = "click") => {
  processed.length = 0;
  fire(name, target, true);
  return processed.slice();
};
const element = (kind) => ({ kind, matches: () => false, closest(sel) { return sel.split(", ").includes(kind) ? this : null; } });
const folder = element("a[hx-get]");
const row = element("a[hx-get]");
const out = { "without htmx": use(folder) };
window.htmx = htmx;
out["a folder"] = use(folder);
out["the folder again"] = use(folder);
fire("htmx:afterProcessNode", row, false);
out["a row that htmx has"] = use(row);
out["the search field"] = use(element("form[hx-get]"), "submit");
out["a button of a form"] = use(element("form[hx-post]"));
out["a button that posts"] = use(element('[type="submit"][hx-post]'));
out["a button that does nothing by itself"] = use(element('[type="button"][hx-post]'));
out["a link to another app"] = use(element("a"));
out["the page"] = use({});
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_what_is_used_before_htmx_has_taken_it_over_is_given_to_it_first() -> None:
    """htmx does that when the page has settled, a moment after a new list is on the screen. The
    second press of a double click on a folder came before, and the browser loaded a whole new
    page: the mail that was being written was not on it."""
    assert NODE is not None
    result = subprocess.run(  # noqa: S603
        [NODE, "-e", EARLY_HARNESS, str(STATIC_ROOT / "js" / "components.js")],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert json.loads(result.stdout) == {
        "without htmx": [],  # (it stays the plain link it is)
        "a folder": ["a[hx-get]"],
        "the folder again": [],  # one that htmx has is left alone: its request may be on its way
        "a row that htmx has": [],
        "the search field": ["form[hx-get]"],
        "a button of a form": ["form[hx-post]"],
        "a button that posts": ['[type="submit"][hx-post]'],
        "a button that does nothing by itself": [],
        "a link to another app": [],
        "the page": [],
    }


async def test_a_page_opened_before_the_update_can_go_back(make_web: WebFactory) -> None:
    """Its script does not name ``<main>``, so its Back takes the whole body. If the page it gets
    had the attribute, htmx would put what is in ``<main>`` there: no top bar, and no place for the
    next folder."""
    harness = await make_web()
    for path in ("/mail", "/calendar", "/contacts", "/notes", "/reminders"):
        for headers in ({}, {"HX-Request": "true", "HX-History-Restore-Request": "true"}):
            text = await (await harness.client.get(path, headers=headers)).text()
            assert text.count('<main id="main"') == 1 and "hx-history-elt" not in text, path
