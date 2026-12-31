# ruff: noqa: E501 - the node harnesses below are JavaScript in a string
"""``mail.js`` behaviour, run under node with a stub DOM (skipped without node): the shortcuts, the
tab-title unread count and the mark-read POST."""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any

import pytest

from pyexchangeserver.web.core.static import STATIC_ROOT

from ..jsrunner import NO_RUNTIME, NODE

HARNESS = r"""
const fs = require("fs");
const config = JSON.parse(process.argv[1]);
const listeners = {};
const clicks = [];
const prevented = [];
const posts = [];
const controls = {};
for (const name of config.controls) {
  controls[`[data-shortcut="${name}"]`] = {
    click: () => clicks.push(name),
    name,
    getAttribute: (attr) => (attr === "aria-disabled" && (config.disabled || []).includes(name) ? "true" : null),
  };
}
const search = {
  focus: () => clicks.push("focus-search"),
  blur: () => clicks.push("blur-search"),
  matches: (s) => s === '[data-shortcut-target="search"]',
  closest: () => search,
  value: "",
  setSelectionRange: () => {},
};
const rows = config.rows.map((mid, index) => ({
  mid,
  attrs: {},
  hasAttribute(name) { return name in this.attrs; },
  getAttribute(name) { return name === "data-mid" ? this.mid : this.attrs[name] ?? null; },
  setAttribute(name, value) { this.attrs[name] = value; },
  removeAttribute(name) { delete this.attrs[name]; },
  classList: { remove: () => {}, toggle: () => {}, contains: () => false },
  scrollIntoView: () => {},
  click() { clicks.push("row-" + mid); },
}));
const unread = config.unread === null ? null : {
  getAttribute: () => String(config.unread),
};
const reader = config.reader ? {
  attrs: { "data-mark-read": "/mail/message/7/read", "data-mark-delay": "0",
           "data-mark-conversation": "1", "data-mid": "7" },
  getAttribute(name) { return this.attrs[name] ?? null; },
  hasAttribute(name) { return name in this.attrs; },
  removeAttribute(name) { delete this.attrs[name]; },
} : null;
global.document = {
  readyState: "complete",
  title: config.title,
  addEventListener: (name, fn) => { (listeners[name] ||= []).push(fn); },
  querySelector: (selector) => {
    if (selector in controls) return controls[selector];
    if (selector === "#compose, .dialog-backdrop") return config.composeOpen ? { open: true } : null;
    if (selector === '[data-shortcut-target="search"]') return search;
    if (selector === "[data-inbox-unread]") return unread;
    if (selector === ".reader[data-mark-read]") return reader;
    if (selector === ".reader[data-mid]") return reader;
    if (selector.startsWith('.mail-row[data-mid="')) return null;
    return null;
  },
  querySelectorAll: (selector) => (selector === ".mail-row" ? rows : []),
  contains: () => true,
  getElementById: () => null,
};
const loads = [];
global.window = {
  setTimeout: (fn) => { fn(); return 1; },
  clearTimeout: () => {},
  addEventListener: () => {},
  htmx: { ajax: (method, url, where) => loads.push([method, url, where.target]) },
};
global.document.querySelector.meta = null;
const realQuery = document.querySelector;
document.querySelector = (selector) =>
  selector === 'meta[name="csrf-token"]' ? { content: "tok" } : realQuery(selector);
global.fetch = (url, options) => {
  posts.push({ url, method: options.method, headers: options.headers, body: options.body });
  return Promise.resolve({ status: 204 });
};
global.URLSearchParams = URLSearchParams;
eval(fs.readFileSync(process.argv[2], "utf8"));
const drawn = (config.drafts || []).map(([mid, gone]) => window.mailUi.draftChanged(mid, gone));
for (const press of config.presses) {
  const event = {
    key: press.key, ctrlKey: !!press.ctrl, metaKey: !!press.meta, altKey: false,
    shiftKey: !!press.shift, defaultPrevented: false, repeat: !!press.held,
    isComposing: !!press.composing, keyCode: press.code || 0,
    target: press.typing
      ? search
      : {
          closest: (sel) => (press.inside && sel.includes("#compose") ? { inside: true } : null),
          matches: () => false,
        },
    preventDefault() { prevented.push(press.key); },
  };
  for (const fn of listeners["keydown"] || []) fn(event);
}
for (const fn of listeners["htmx:afterSettle"] || []) fn({ target: reader || {} });
setTimeout(() => {
  console.log(JSON.stringify({ clicks, prevented, posts, title: document.title, loads, drawn }));
}, 0);
"""


def run(**overrides: Any) -> dict[str, Any]:
    assert NODE is not None
    config: dict[str, Any] = {
        "controls": ["compose", "reply", "replyall", "forward", "delete", "close"],
        "rows": [],
        "unread": None,
        "title": "Inbox - Webmail",
        "reader": False,
        "presses": [],
    }
    config.update(overrides)
    result = subprocess.run(  # noqa: S603
        [NODE, "-e", HARNESS, json.dumps(config), str(STATIC_ROOT / "js" / "mail.js")],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


pytestmark = pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)


def test_each_shortcut_presses_the_control_that_carries_its_name() -> None:
    presses = [
        {"key": "c"},
        {"key": "r"},
        {"key": "R", "shift": True},
        {"key": "f"},
        {"key": "Delete"},
        {"key": "Backspace"},
        {"key": "Escape"},
    ]
    out = run(presses=presses)
    assert out["clicks"] == [
        "compose",
        "reply",
        "replyall",
        "forward",
        "delete",
        "delete",
        "close",
    ]
    assert len(out["prevented"]) == len(presses)


def test_delete_held_down_is_pressed_once() -> None:
    """With messages ticked and another one open, Delete took the ticked ones, and its repetitions
    the open one: the ticks were gone by then."""
    held = [{"key": "Delete"}, {"key": "Delete", "held": True}, {"key": "Delete", "held": True}]
    assert run(presses=held)["clicks"] == ["delete"]
    assert run(presses=[{"key": "Delete"}, {"key": "Delete"}])["clicks"] == ["delete", "delete"]
    rows = ["6", "7", "8", "9"]
    down = [{"key": "ArrowDown"}, {"key": "ArrowDown", "held": True}]
    assert len(run(rows=rows, presses=down)["clicks"]) == 2, "the arrows do go on"


def test_a_shortcut_without_its_control_does_nothing() -> None:
    out = run(controls=[], presses=[{"key": "r"}, {"key": "Delete"}, {"key": "x"}])
    assert out["clicks"] == [] and out["prevented"] == []


def test_typing_or_a_modifier_key_never_triggers_a_shortcut() -> None:
    out = run(
        presses=[
            {"key": "c", "typing": True},
            {"key": "r", "ctrl": True},
            {"key": "f", "meta": True},
        ]
    )
    assert out["clicks"] == []


def test_slash_focuses_the_search_and_escape_leaves_it() -> None:
    out = run(presses=[{"key": "/"}, {"key": "Escape", "typing": True}])
    assert out["clicks"] == ["focus-search", "blur-search"]


def test_escape_that_takes_back_a_word_of_an_input_method_stays_in_the_search() -> None:
    escape = {"key": "Escape", "typing": True}
    out = run(presses=[{"key": "/"}, {**escape, "composing": True}, {**escape, "code": 229}])
    assert out["clicks"] == ["focus-search"]


def test_arrows_open_the_next_or_previous_row() -> None:
    # message 7 is open (the reader's data-mid), so its row is the current one
    down = run(rows=["6", "7", "8"], reader=True, presses=[{"key": "ArrowDown"}])
    assert down["clicks"] == ["row-8"]
    up = run(rows=["6", "7", "8"], reader=True, presses=[{"key": "ArrowUp"}])
    assert up["clicks"] == ["row-6"]
    first = run(rows=["10", "11"], presses=[{"key": "ArrowDown"}])  # nothing open yet
    assert first["clicks"] == ["row-10"]
    edge = run(rows=["6", "7"], reader=True, presses=[{"key": "ArrowDown"}])
    assert edge["clicks"] == []


def test_the_tab_title_carries_the_inbox_unread_count() -> None:
    assert run(unread=3)["title"] == "(3) Inbox - Webmail"
    assert run(unread=0, title="(9) Inbox - Webmail")["title"] == "Inbox - Webmail"
    assert run(unread=5, title="(2) Flagged - Webmail")["title"] == "(5) Flagged - Webmail"


def test_the_open_message_is_marked_read_with_a_post_carrying_the_csrf_token() -> None:
    out = run(reader=True)
    assert len(out["posts"]) == 1
    post = out["posts"][0]
    assert post["url"] == "/mail/message/7/read" and post["method"] == "POST"
    assert post["headers"]["X-CSRF-Token"] == "tok"
    assert post["body"] == "read=1&conversation=1"


def test_the_open_draft_is_drawn_again_or_closed_when_the_composer_is_done_with_it() -> None:
    """A draft that was sent went on saying "This message has not been sent" beside the list. (The
    close button draws the lists again as well.)"""
    sent = run(reader=True, drafts=[[7, True]])
    assert (sent["clicks"], sent["loads"], sent["drawn"]) == (["close"], [], [True])
    saved = run(reader=True, drafts=[[7, False]])
    again = ["GET", "/mail/message/7?row=message", "#pane-detail"]
    assert (saved["clicks"], saved["loads"], saved["drawn"]) == ([], [again], [False])
    for other in (run(reader=True, drafts=[[8, True], [8, False]]), run(drafts=[[7, True]])):
        assert other["clicks"] == other["loads"] == [] and not any(other["drawn"])


def test_without_a_reader_nothing_is_posted() -> None:
    assert run(reader=False)["posts"] == []


#: The buttons that act, by the markup the server (or ``showToast``) gives them, and ``closest`` for
#: selectors of elements by a tag, classes and attributes, one in another (``a b``, ``a > b``). Any
#: other selector finds nothing.
CONTROLS = r"""
function fits(node, selector) {
  const parts = /^([a-z]*)((?:\.[\w-]+|\[[\w-]+(?:\^?="[^"]*")?\])*)$/.exec(selector);
  if (!parts || (parts[1] && parts[1] !== node.tag)) return false;
  return (parts[2].match(/\.[\w-]+|\[[^\]]+\]/g) || []).every((part) => {
    if (part[0] === ".") return (node.classes || []).includes(part.slice(1));
    const [, name, how, value] = /^\[([\w-]+)(?:(\^?=)"([^"]*)")?\]$/.exec(part);
    const own = (node.attrs || {})[name];
    return own !== undefined && (!how || (how === "=" ? own === value : own.startsWith(value)));
  });
}
function fitsAt(path, index, selector) {
  const steps = selector.split(" ");
  if (!path[index] || !fits(path[index], steps.pop())) return false;
  let above = index + 1;
  while (steps.length) {
    let step = steps.pop();
    const child = step === ">";
    if (child) step = steps.pop();
    while (!child && path[above] && !fits(path[above], step)) above++;
    if (!path[above] || !fits(path[above], step)) return false;
    above++;
  }
  return true;
}
function button(on, waiting, menu) {
  const form = (...classes) => ({ tag: "form", classes, attrs: { action: "/mail/actions/trash" } });
  const path = {
    bar: [{ tag: "button" }, form("mail-action", "tool-form")],
    link: [{ tag: "a", classes: ["tool-button"], attrs: { "data-mail-dialog": "" } }],
    cancel: [{ tag: "a", classes: ["dialog-button"], attrs: { "data-dismiss": "" } }],
    undo: [{ tag: "button", classes: ["mail-toast-undo"] }],
    sheet: [
      { tag: "a", classes: ["sheet-close"], attrs: { href: "/mail" } },
      { tag: "div", classes: ["sheet"] },
      { tag: "div", classes: ["sheet-backdrop"] },
      { tag: "body" },
    ],
    reply: [{ tag: "a", classes: ["tool-button"], attrs: { href: "/mail/compose?reply=7" } }],
  }[on];
  if (waiting) (path.at(-1).classes ||= []).push("htmx-request");
  if (menu) path.push({ tag: "ul", attrs: { id: "mail-context-menu" } });
  const at = (index) => path[index] && Object.assign(path[index], {
    matches: (selector) => selector.split(", ").some((one) => fitsAt(path, index, one)),
    closest: (selector) => {
      const wanted = selector.replace(/^#([\w-]+)$/, '[id="$1"]').split(", ");
      const found = path.findIndex((_, i) => i >= index && wanted.some((one) => fitsAt(path, i, one)));
      return found === -1 ? null : at(found);
    },
  });
  return at(0);
}
"""

ACTIONS_HARNESS = r"""
const fs = require("fs");
const config = JSON.parse(process.argv[1]);
const listeners = {};
const onWindow = {};
const log = { toasts: [], clicks: [], triggers: [], fetches: [], removed: [] };

function element(tag) {
  const el = {
    tag, attrs: {}, children: [], className: "", textContent: "", hidden: false, style: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    setAttribute(name, value) { this.attrs[name] = value; },
    getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; },
    hasAttribute(name) { return name in this.attrs; },
    removeAttribute(name) { delete this.attrs[name]; },
    append(...nodes) { this.children.push(...nodes); },
    appendChild(node) { this.children.push(node); return node; },
    addEventListener(name, fn) { (this.handlers ||= {})[name] = fn; },
    remove() { log.removed.push(this); },
    click() { log.clicks.push(this); },
  };
  return el;
}

const rows = config.rows.map((mid) => {
  const row = element("a");
  const pick = element("button");
  pick.attrs["data-mail-pick"] = "";
  pick.previousElementSibling = row;
  pick.closest = (sel) => (sel === ".mail-row-item > [data-mail-pick]" ? pick : null);
  row.nextElementSibling = pick;
  row.attrs["data-mid"] = mid;
  row.closest = (sel) => (sel === ".mail-row" ? row : null);
  return row;
});
const reader = config.openMid ? element("div") : null;
if (reader) reader.attrs["data-mid"] = String(config.openMid);
// the controls a key or the script itself clicks: that is a click event too, with the count 0
const closeLink = element("a");
closeLink.closest = () => null;
closeLink.click = () => { if (click(closeLink, false, 0)) log.clicks.push(closeLink); };
const bin = button("bar");
bin.click = () => { if (click(bin, false, 0)) log.clicks.push(bin); };

let listKey = null;
let answer = "";  // what the server says to "Select All"
let said = null;  // and to an action: the event in its answer
global.document = {
  readyState: "complete",
  title: "Inbox - Webmail",
  body: element("body"),
  addEventListener: (name, fn) => { (listeners[name] ||= []).push(fn); },
  querySelector: (sel) => {
    if (sel === 'meta[name="csrf-token"]') return { content: "tok" };
    if (sel === "[data-select-params]") {
      const attrs = { "data-select-params": listKey, "data-threaded": config.grouped ? "1" : "0" };
      return listKey === null ? null : { getAttribute: (name) => attrs[name] };
    }
    if (sel === ".reader[data-mid]") return reader;
    if (sel === '[data-shortcut="close"]') return reader ? closeLink : null;
    if (sel === '[data-shortcut="delete-selected"]') return bin;
    return null;
  },
  querySelectorAll: (sel) => (sel === ".mail-row" ? rows : []),
  getElementById: (id) => (id === "mail-list" || id === "mail-sidebar" ? element("div") : null),
  contains: () => true,
  createElement: element,
};
global.window = {
  setTimeout: (fn) => 1,
  clearTimeout: () => {},
  addEventListener: (name, fn) => { (onWindow[name] ||= []).push(fn); },
};
global.htmx = { trigger: (target, name) => log.triggers.push(name), process: () => {} };
global.fetch = (url, options) => {
  log.fetches.push({ url, body: options.body });
  return Promise.resolve({
    ok: true, status: 204, headers: { get: () => said }, text: () => Promise.resolve(answer),
  });
};
global.URLSearchParams = URLSearchParams;
eval(fs.readFileSync(process.argv[2], "utf8"));

function fire(name, event) {
  event.stopImmediatePropagation = () => { event.stopped = true; };
  for (const fn of listeners[name] || []) if (!event.stopped) fn(event);
}
// ``count``: the number of the click among those the browser counts together; ``lost``: a press
// without its click. Says whether the click went through, for the scripts and for the browser.
function click(target, meta, count = 1, lost = false) {
  if (count) fire("mousedown", { target, detail: count });
  if (lost) return null;
  const event = {
    target, metaKey: !!meta, shiftKey: false, ctrlKey: false, detail: count,
    preventDefault() { this.prevented = true; }, stopPropagation() {},
  };
  fire("click", event);
  if (!event.stopped) return true;
  return event.prevented ? false : "only the scripts did not see it";
}
let drag = null;
const menu = element("ul");  // the right-click menu
function actionForm(around) {
  const form = element("form");
  form.matches = (sel) => sel === "form.mail-action";
  form.closest = (sel) =>
    sel.split(", ").includes("form.mail-action") ? form : sel === "#mail-context-menu" ? around : null;
  return form;
}
const barForm = actionForm(null);
const menuForm = actionForm(menu);
let lastLink = null;
const out = {};
(async () => {
for (const step of config.steps) {
  if (step.select !== undefined) click(rows[step.select], true);
  if (step.pick !== undefined) {
    const pick = rows[step.pick].nextElementSibling;
    click(pick, false, step.count);
    (out.pressed ||= []).push(pick.getAttribute("aria-pressed"));
  }
  if (step.selectAll !== undefined) {
    answer = step.selectAll;
    const button = element("button");
    button.closest = (sel) => (sel === "[data-mail-select-all]" ? button : null);
    click(button, false);
    await new Promise((done) => setTimeout(done, 0));
  }
  if (step.refresh !== undefined) {   // the same list again: [row, its newest message, its older ones]
    for (const [index, mid, older] of step.refresh) {
      rows[index].attrs["data-mid"] = mid;
      rows[index].attrs["data-older"] = older;
    }
    fire("htmx:afterSwap", { target: {} });
    out.ticked = rows.map((row) => row.nextElementSibling.getAttribute("aria-pressed"));
  }
  if (step.clear) {
    const clear = element("button");
    clear.closest = (sel) => sel === ".mail-selection [data-clear-selection]" ? clear : null;
    click(clear, false);
  }
  if (step.configure !== undefined) {
    // the form as the page holds it, wrapped as htmx wraps it: ``in`` says false of every field
    const data = new FormData();
    data.append("mids", step.configure);
    data.append("conversation", step.conversation || "0");
    const elt = step.menu ? menuForm : barForm;
    fire("htmx:configRequest", { detail: { elt, parameters: htmxParameters(data) } });
    out.mids = data.get("mids");
    out.conversation = data.get("conversation");
  }
  if (step.press) {   // a click on a button that acts; its request may be unanswered still
    const { on = "bar", waiting, menu: inTheMenu, count } = step.press;
    (out.went ||= []).push(click(button(on, waiting, inTheMenu), false, count));
  }
  if (step.clickRow !== undefined) {
    (out.went ||= []).push(click(rows[step.clickRow], false, step.count, step.lost));
  }
  if (step.key) {
    fire("keydown", { key: step.key, target: { closest: () => null }, preventDefault() {} });
  }
  if (step.dialog) {
    const link = element("a");
    link.attrs["data-mail-dialog"] = "";
    link.matches = () => false;
    link.closest = (sel) =>
      sel.split(", ").includes("[data-mail-dialog]") ? link : sel === "#mail-context-menu" && step.menu ? menu : null;
    const detail = { elt: link, parameters: {}, path: step.dialog };
    fire("htmx:configRequest", { detail });
    out.path = detail.path;
    lastLink = link;
  }
  if (step.refused) {   // the server's answer to the last form or link is an error
    const elt = step.link ? lastLink : barForm;
    fire("htmx:responseError", { detail: { elt, xhr: { status: step.refused } } });
  }
  if (step.acted) {   // the answer to the request of that form
    fire("mail-acted", { target: step.menu ? menuForm : barForm, detail: step.acted });
    (out.closed ||= []).push(log.clicks.includes(closeLink));
  }
  if (step.leave) {   // to another window
    for (const fn of onWindow.blur || []) fn({});
  }
  if (step.undo) {
    const toast = document.body.children.find((c) => c.className === "mail-toast");
    toast.children[1].handlers.click();
  }
  if (step.list !== undefined) {   // another folder / search is on screen now
    listKey = step.list;
    fire("htmx:afterSwap", { target: {} });
  }
  if (step.dragstart !== undefined) {
    const row = rows[step.dragstart];
    drag = { types: ["application/x-mail-mids"], data: {},
             setData(type, value) { this.data[type] = value; }, getData(type) { return this.data[type] || ""; } };
    fire("dragstart", { target: row, dataTransfer: drag });
  }
  if (step.drop !== undefined) {
    const folder = element("div");
    folder.attrs["data-fid"] = "7";
    folder.closest = (sel) => (sel.startsWith(".mail-folder") ? folder : null);
    // a drag from this page carries what dragstart set; a foreign one carries its own data
    const transfer = step.drop.foreign
      ? { types: ["application/x-mail-mids"], getData: () => step.drop.foreign }
      : drag;
    said = step.drop.said ? JSON.stringify({ "mail-acted": step.drop.said }) : null;
    fire("drop", { target: folder, dataTransfer: transfer, preventDefault() {} });
    await new Promise((done) => setTimeout(done, 0));
  }
}
out.fetches = log.fetches;
out.toast = document.body.children.map(
  (c) => c.className + "|" + c.children.map((x) => x.textContent).join("/"),
);
out.triggers = log.triggers;
out.closedReader = log.clicks.includes(closeLink);
out.binned = log.clicks.filter((control) => control === bin).length;
console.log(JSON.stringify(out));
})();
"""


def _htmx_parameters() -> str:
    """The function of the shipped htmx that makes the ``parameters`` of ``htmx:configRequest`` out
    of a form's data (``formDataProxy`` in its source), named ``htmxParameters``."""
    (path,) = (STATIC_ROOT / "vendor").glob("htmx-2*.min.js")
    text = path.read_text(encoding="utf-8")
    (found,) = re.finditer(
        r"function (\w+)\((\w+)\)\{return new Proxy\(\2,\{get:function\(\w+,\w+\)"
        r"\{if\(typeof \w+===\"symbol\"\)",
        text,
    )
    depth, end = 0, text.index("{", found.start())
    while depth or end == text.index("{", found.start()):
        depth += {"{": 1, "}": -1}.get(text[end], 0)
        end += 1
    return "function htmxParameters" + text[found.end(1) : end] + ";"


def run_actions(**overrides: Any) -> dict[str, Any]:
    assert NODE is not None
    config: dict[str, Any] = {"rows": ["1", "2", "3"], "openMid": None, "steps": []}
    config.update(overrides)
    script = _htmx_parameters() + CONTROLS + ACTIONS_HARNESS
    result = subprocess.run(  # noqa: S603
        [NODE, "-e", script, json.dumps(config), str(STATIC_ROOT / "js" / "mail.js")],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_an_action_takes_the_multi_selection_over_the_open_message() -> None:
    plain = run_actions(steps=[{"configure": "9"}])
    assert plain["mids"] == "9"
    selected = run_actions(steps=[{"select": 0}, {"select": 2}, {"configure": "9"}])
    assert sorted(selected["mids"].split(",")) == ["1", "3"]


def test_the_bar_over_the_list_acts_on_the_ticked_messages() -> None:
    """Its forms are rendered with no message in them. mail.js used to ask ``"mids" in
    parameters``, which htmx's proxy answers with false, so Trash, Archive, Flag, Junk and the read
    marks did nothing for ticked messages: "That did not work. Reload the page and try again."."""
    bar = run_actions(steps=[{"pick": 0}, {"pick": 1}, {"configure": ""}])
    assert bar["mids"] == "1,2"


@pytest.mark.parametrize("menu", [False, True], ids=["ticked rows", "right-click menu"])
@pytest.mark.parametrize("grouped", [False, True], ids=["single messages", "conversations"])
def test_an_action_on_rows_covers_what_the_rows_of_this_list_stand_for(
    grouped: bool, menu: bool
) -> None:
    """The button over an open message brings its own ``conversation`` along, for the message it was
    made for. For rows it is the list on screen that counts."""
    wrong = "0" if grouped else "1"
    steps = [{"list": "folder=5"}, {"pick": 0}, {"pick": 1}]
    form = {"configure": "1,2" if menu else "9", "conversation": wrong, "menu": menu}
    acted = run_actions(grouped=grouped, steps=[*steps, form])
    assert acted["mids"] == "1,2"
    assert acted["conversation"] == ("1" if grouped else "0")
    address = f"/mail/confirm/delete?folder=5&conversation={wrong}&mids="
    link = {"dialog": address + ("1%2C2" if menu else "9"), "menu": menu}
    said = run_actions(grouped=grouped, steps=[*steps, link])["path"]
    assert said == address.replace(wrong, "1" if grouped else "0") + "1%2C2"
    alone = run_actions(
        grouped=grouped, steps=[{"list": "folder=5"}, {"configure": "9", "conversation": wrong}]
    )
    assert (alone["mids"], alone["conversation"]) == ("9", wrong), "nothing ticked: its own"


def test_a_dialog_link_takes_the_selection_into_its_address() -> None:
    plain = run_actions(steps=[{"dialog": "/mail/move?folder=5&mids=9"}])
    assert plain["path"] == "/mail/move?folder=5&mids=9"
    chosen = run_actions(
        steps=[{"select": 0}, {"select": 1}, {"dialog": "/mail/move?folder=5&mids=9"}]
    )
    assert chosen["path"] == "/mail/move?folder=5&mids=1%2C2&conversation=0"
    bare = run_actions(steps=[{"select": 2}, {"dialog": "/mail/move?folder=5"}])
    assert bare["path"] == "/mail/move?folder=5&conversation=0&mids=3"


def test_a_finished_action_shows_a_toast_with_undo_and_refreshes_the_lists() -> None:
    done = run_actions(
        steps=[
            {"acted": {"action": "trash", "text": "Moved to Trash", "undo": "12:5", "error": False}}
        ]
    )
    assert done["toast"] == ["mail-toast|Moved to Trash/Undo"]
    assert done["triggers"] == ["sse:changed", "sse:changed"], "list and sidebar refresh"


def test_an_error_is_a_toast_without_undo_and_the_open_message_closes_when_it_moved() -> None:
    refused = run_actions(
        steps=[
            {
                "acted": {
                    "action": "trash",
                    "text": "Deleting from Trash cannot be undone.",
                    "error": True,
                }
            }
        ]
    )
    assert refused["toast"] == ["mail-toast|Deleting from Trash cannot be undone."]
    assert refused["triggers"] == []
    moved = run_actions(
        openMid=7,
        steps=[
            {"configure": "7"},
            {"acted": {"action": "move", "text": "Moved to Work", "undo": "9:1", "error": False}},
        ],
    )
    assert moved["closedReader"] is True and moved["triggers"] == []


TRASHED = {"action": "trash", "text": "Moved to Trash", "undo": "Zx9_k2", "error": False}


@pytest.mark.parametrize("way", ["bar", "right-click menu", "drag"])
def test_the_open_message_closes_with_the_conversation_that_moved(way: str) -> None:
    """A reply came into the open conversation: its row stands for the reply now, and only the id of
    the reply is sent. The page went on showing a message that lay in Trash."""

    def after(grouped: bool, row: int) -> bool:
        steps: list[dict[str, Any]] = [
            {"list": "folder=5"},
            {"refresh": [[0, "9", "7,6"], [1, "2", ""]]},
        ]
        if way == "drag":
            steps += [{"dragstart": row}, {"drop": {"said": TRASHED | {"action": "move"}}}]
        elif way == "bar":
            steps += [{"pick": row}, {"configure": ""}, {"acted": TRASHED}]
        else:
            mid = ["9", "2"][row]
            steps += [{"configure": mid, "menu": True}, {"acted": TRASHED, "menu": True}]
        return run_actions(openMid=7, grouped=grouped, steps=steps)["closedReader"]

    assert after(True, 0) is True
    assert after(True, 1) is False, "another conversation went"
    assert after(False, 0) is False, "a single message went"


def test_an_answer_belongs_to_the_request_it_is_for() -> None:
    """A ticked row to Trash and, before that is answered, the open one from the right-click menu:
    the first answer closed the open message, the second found nothing to close."""
    done = run_actions(
        openMid=2,
        steps=[
            {"pick": 0},
            {"configure": ""},
            {"configure": "2", "menu": True},
            {"acted": TRASHED},
            {"acted": TRASHED, "menu": True},
        ],
    )
    assert done["closed"] == [False, True]


def test_a_tick_set_while_an_action_is_under_way_stays() -> None:
    """The answer cleared every tick. With a slow one the next tick was gone again, and Delete, with
    nothing ticked, took the open message."""
    steps = [{"pick": 0}, {"configure": ""}, {"pick": 1}, {"acted": TRASHED}, {"configure": "9"}]
    done = run_actions(openMid=9, steps=steps)
    assert done["mids"] == "2" and done["closedReader"] is False


@pytest.mark.parametrize("by", ["button", "link"])
def test_a_tick_whose_message_is_gone_is_taken_off(by: str) -> None:
    """The phone had moved the ticked message. "1 selected" stayed with no row ticked, and every
    Delete asked for that message again instead of taking the open one."""
    ask = {"configure": ""} if by == "button" else {"dialog": "/mail/confirm/delete?folder=5&mids="}
    refused = {"refused": 404, "link": by == "link"}
    done = run_actions(steps=[{"pick": 0}, ask, refused, {"configure": "9"}])
    assert done["mids"] == "9" and done["triggers"] == ["sse:changed", "sse:changed"]
    assert done["toast"] == ["mail-toast|That did not work. Reload the page and try again."]
    broken = run_actions(steps=[{"pick": 0}, ask, refused | {"refused": 500}, {"configure": "9"}])
    assert broken["mids"] == "1", "a fault says nothing about the message"


@pytest.mark.parametrize("on", ["bar", "link", "cancel", "undo", "sheet"])
def test_a_double_click_on_a_button_that_acts_is_one_click(on: str) -> None:
    """The answer to the first click clears the ticks. The second half of a double click then took
    the open message too, or fell on the row that had come under the pointer and opened it."""
    first, second = {"press": {"on": on, "count": 1}}, {"press": {"on": on, "count": 2}}
    assert run_actions(steps=[first, second])["went"] == [True, False]
    onto_a_row = [first, {"clickRow": 0, "count": 2}, {"clickRow": 0}]
    assert run_actions(steps=onto_a_row)["went"] == [True, False, True]
    a_row = [{"clickRow": 0}, {"clickRow": 0, "count": 2}, first, first]
    assert run_actions(steps=a_row)["went"] == [True] * 4
    reply = [{"press": {"on": "reply"}}, {"clickRow": 0, "count": 2}]
    assert run_actions(steps=reply)["went"] == [True, True], "it acts on nothing"


def test_a_double_click_begun_in_another_window_opens_the_row() -> None:
    """A Mac keeps the first click on a window in the background from the page, which gets the second
    one only, with the count 2. The action done here before is not its first half."""
    onto_a_row = {"clickRow": 0, "count": 2}
    back = run_actions(steps=[{"press": {}}, {"leave": True}, onto_a_row])
    assert back["went"] == [True, True]


def test_the_page_closing_the_open_message_does_not_split_a_double_click() -> None:
    """A folder in "Move to...", double-clicked: the first click moves the open message and the page
    closes it, by a click of its own. The second half opened the row that lay under the card."""
    done = run_actions(
        openMid=7,
        steps=[
            {"configure": "7"},
            {"press": {"count": 1}},
            {"acted": TRASHED | {"action": "move"}},
            {"clickRow": 0, "count": 2},
        ],
    )
    assert done["closedReader"] is True and done["went"] == [True, False]


def test_ticking_and_deleting_quickly_at_one_place_takes_every_tick() -> None:
    """Tick, Delete, and the next row has come up under the pointer: the browser counts the next tick
    as the second click there. It is no half of a double click on the bin the key pressed."""
    steps = [{"pick": 0}, {"key": "Delete"}, {"acted": TRASHED}, {"pick": 1, "count": 2}]
    assert run_actions(openMid=7, steps=steps)["pressed"] == ["true", "true"]
    clicked = [{"pick": 0}, {"press": {}}, {"acted": TRASHED}, {"pick": 1, "count": 2}]
    assert run_actions(openMid=7, steps=clicked)["pressed"] == ["true", "false"], "the bin itself"
    keys = [{"pick": 0}, {"press": {}}, {"key": "Delete"}, {"key": "Delete"}]
    assert run_actions(steps=keys)["binned"] == 2, "nor does a click with the mouse stop the keys"


def test_a_double_click_whose_first_half_is_lost_still_opens_the_row() -> None:
    """The list is drawn again after an action. When that happens between the press and the release
    the browser makes no click of them, and the page gets the second half of the double click only."""
    lost = {"clickRow": 0, "count": 1, "lost": True}
    done = run_actions(steps=[{"press": {}}, lost, {"clickRow": 0, "count": 2}])
    assert done["went"] == [True, None, True]


def test_a_second_click_waits_for_the_answer_to_the_first() -> None:
    """htmx keeps a second request of a form until the first is answered. With the ticks gone it took
    the open message, or none: "That did not work" replaced the Undo."""
    waiting = {"press": {"waiting": True}}
    assert run_actions(steps=[waiting])["went"] == [False]
    twice = [waiting, {"clickRow": 0, "count": 2}]
    assert run_actions(steps=twice)["went"] == [False, False], "nor its second half"
    elsewhere = {"press": {"waiting": True, "menu": True}}
    assert run_actions(steps=[elsewhere])["went"] == [True], "the menu, on another row"


def test_undo_posts_the_id_the_server_gave_not_the_moved_messages() -> None:
    """Audit F4/W8: the Undo is an opaque id (the server keeps what moved); the client sends it
    back as ``undo`` and no message ids or destination folders."""
    done = run_actions(
        steps=[
            {
                "acted": {
                    "action": "trash",
                    "text": "Moved to Trash",
                    "undo": "Zx9_k2",
                    "error": False,
                }
            },
            {"undo": True},
        ]
    )
    (post,) = done["fetches"]
    assert post["url"] == "/mail/actions/undo" and post["body"] == "undo=Zx9_k2"


def test_pick_buttons_work_without_modifier_keys_and_clear_the_bulk_action() -> None:
    picked = run_actions(steps=[{"pick": 0}, {"pick": 1}, {"pick": 0}, {"configure": "9"}])
    assert picked["pressed"] == ["true", "true", "false"]
    assert picked["mids"] == "2"
    cleared = run_actions(steps=[{"pick": 0}, {"clear": True}, {"configure": "9"}])
    assert cleared["mids"] == "9"


@pytest.mark.parametrize("grouped", [False, True], ids=["single messages", "conversations"])
def test_a_row_taken_out_of_select_all_is_out_of_it(grouped: bool) -> None:
    """The server gives one id for each row the list has: with the ids of a conversation's older
    messages in the selection too, taking the tick off its row left them there, and Delete took the
    whole conversation along with the ticked ones, from Trash for good."""
    done = run_actions(
        grouped=grouped,
        steps=[{"list": "folder=5"}, {"selectAll": "1,2,3,44"}, {"pick": 2}, {"configure": ""}],
    )
    (asked,) = done["fetches"]
    assert asked["url"] == "/mail/mids?folder=5" + ("&conversation=1" if grouped else "")
    assert done["pressed"] == ["false"], "the click took the tick off"
    assert done["mids"] == "1,2,44", "44 is a row the page has not loaded"


def test_a_ticked_conversation_that_gets_a_message_leaves_the_selection() -> None:
    """The refreshed row was drawn without its tick, and the action took the conversation all the
    same, with the reply nobody had seen."""
    ticked = [{"list": "folder=5"}, {"pick": 0}, {"pick": 1}]
    quiet = run_actions(
        grouped=True, steps=[*ticked, {"refresh": [[0, "1", "7,6"]]}, {"configure": ""}]
    )
    assert quiet["ticked"] == ["true", "true", "false"] and quiet["mids"] == "1,2"
    reply = run_actions(
        grouped=True, steps=[*ticked, {"refresh": [[0, "9", "1,7,6"]]}, {"configure": ""}]
    )
    assert reply["ticked"] == ["false", "true", "false"] and reply["mids"] == "2"


def test_the_selection_does_not_follow_the_user_to_another_folder() -> None:
    """Audit F3: Trash / Move / Delete acted on up to 500 messages of the previous folder."""
    same = run_actions(
        steps=[
            {"list": "folder=5"},
            {"select": 0},
            {"select": 1},
            {"list": "folder=5"},  # a refresh of the same list keeps it
            {"configure": "9"},
        ]
    )
    assert sorted(same["mids"].split(",")) == ["1", "2"]
    moved = run_actions(
        steps=[
            {"list": "folder=5"},
            {"select": 0},
            {"select": 1},
            {"list": "folder=6"},  # another folder
            {"configure": "9"},
        ]
    )
    assert moved["mids"] == "9"
    searched = run_actions(
        steps=[
            {"list": "folder=5"},
            {"select": 0},
            {"list": "folder=5&q=invoice"},  # another list: the search
            {"dialog": "/mail/move?folder=5&mids=9"},
        ]
    )
    assert searched["path"] == "/mail/move?folder=5&mids=9"
    left = run_actions(
        steps=[{"list": "folder=5"}, {"select": 0}, {"list": ""}, {"configure": "9"}]
    )
    assert left["mids"] == "9", "a page with no list (settings) clears it too"


def test_a_message_being_written_or_a_dialog_owns_the_keyboard() -> None:
    """Audit F6: Backspace with focus on a compose toolbar button, or on the page after a chip's x
    removed the focused button, trashed the open message behind the panel."""
    presses = [{"key": "Backspace"}, {"key": "Delete"}, {"key": "r"}, {"key": "ArrowDown"}]
    with_panel = run(rows=["6", "7"], reader=True, composeOpen=True, presses=presses)
    assert with_panel["clicks"] == [] and with_panel["prevented"] == []
    inside = run(
        rows=["6", "7"],
        reader=True,
        presses=[{**p, "inside": True} for p in presses],
    )
    assert inside["clicks"] == []
    free = run(rows=["6", "7"], reader=True, presses=presses[:3])
    assert free["clicks"] == ["delete", "delete", "reply"]


def test_a_disabled_control_has_no_shortcut_to_press() -> None:
    """Audit F11: r / R / f with no message open opened a blank compose."""
    off = run(
        disabled=["reply", "replyall", "forward"],
        presses=[{"key": "r"}, {"key": "R", "shift": True}, {"key": "f"}, {"key": "c"}],
    )
    assert off["clicks"] == ["compose"], "only the control that is switched on answers"


def test_a_drop_moves_only_what_this_page_started_dragging() -> None:
    """Audit F10: the dragged data can be set by any other window; a drop on Junk teaches the
    spam filter."""
    own = run_actions(steps=[{"dragstart": 1}, {"drop": {}}])
    (post,) = own["fetches"]
    assert (
        post["url"] == "/mail/actions/move" and "mids=2" in post["body"] and "to=7" in post["body"]
    )
    for grouped in (False, True):
        dropped = run_actions(
            grouped=grouped, steps=[{"list": "folder=5"}, {"dragstart": 1}, {"drop": {}}]
        )
        assert f"conversation={int(grouped)}" in dropped["fetches"][0]["body"]
    foreign = run_actions(steps=[{"drop": {"foreign": "1,2,3"}}])
    assert foreign["fetches"] == [], "a drag that did not start here is ignored"
    forged = run_actions(steps=[{"dragstart": 0}, {"drop": {"foreign": "9,8,7"}}])
    (post,) = forged["fetches"]
    assert "mids=1" in post["body"] and "9" not in post["body"].split("&to=")[0], (
        "and a drag that did start here is moved by what dragstart recorded"
    )
