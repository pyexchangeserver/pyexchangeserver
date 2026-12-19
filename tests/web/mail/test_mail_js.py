# ruff: noqa: E501 - the node harnesses below are JavaScript in a string
"""``mail.js`` behaviour, run under node with a stub DOM (skipped without node): the shortcuts, the
tab-title unread count and the mark-read POST."""

from __future__ import annotations

import json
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
global.window = {
  setTimeout: (fn) => { fn(); return 1; },
  clearTimeout: () => {},
  addEventListener: () => {},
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
const out = { };
for (const press of config.presses) {
  const event = {
    key: press.key, ctrlKey: !!press.ctrl, metaKey: !!press.meta, altKey: false,
    shiftKey: !!press.shift, defaultPrevented: false,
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
  console.log(JSON.stringify({ clicks, prevented, posts, title: document.title }));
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


def test_without_a_reader_nothing_is_posted() -> None:
    assert run(reader=False)["posts"] == []


ACTIONS_HARNESS = r"""
const fs = require("fs");
const config = JSON.parse(process.argv[1]);
const listeners = {};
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
const closeLink = element("a");

let listKey = null;
global.document = {
  readyState: "complete",
  title: "Inbox - Webmail",
  body: element("body"),
  addEventListener: (name, fn) => { (listeners[name] ||= []).push(fn); },
  querySelector: (sel) => {
    if (sel === 'meta[name="csrf-token"]') return { content: "tok" };
    if (sel === "[data-select-params]") return listKey === null ? null : { getAttribute: () => listKey };
    if (sel === ".reader[data-mid]") return reader;
    if (sel === '[data-shortcut="close"]') return reader ? closeLink : null;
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
  addEventListener: () => {},
};
global.htmx = { trigger: (target, name) => log.triggers.push(name), process: () => {} };
global.fetch = (url, options) => {
  log.fetches.push({ url, body: options.body });
  return Promise.resolve({ ok: true, status: 204, headers: { get: () => null } });
};
global.URLSearchParams = URLSearchParams;
eval(fs.readFileSync(process.argv[2], "utf8"));

function fire(name, event) { for (const fn of listeners[name] || []) fn(event); }
function click(row, meta) {
  fire("click", {
    target: row, metaKey: !!meta, shiftKey: false, ctrlKey: false,
    preventDefault() {}, stopPropagation() {},
  });
}
let drag = null;
const form = element("form");
form.matches = (sel) => sel === "form.mail-action";
form.closest = (sel) => (sel === "form.mail-action" ? form : null);
const out = {};
for (const step of config.steps) {
  if (step.select !== undefined) click(rows[step.select], true);
  if (step.pick !== undefined) {
    const pick = rows[step.pick].nextElementSibling;
    click(pick, false);
    (out.pressed ||= []).push(pick.getAttribute("aria-pressed"));
  }
  if (step.clear) {
    const clear = element("button");
    clear.closest = (sel) => sel === ".mail-selection [data-clear-selection]" ? clear : null;
    click(clear, false);
  }
  if (step.configure) {
    const parameters = { mids: step.configure };
    fire("htmx:configRequest", { detail: { elt: form, parameters } });
    out.mids = parameters.mids;
  }
  if (step.dialog) {
    const link = element("a");
    link.attrs["data-mail-dialog"] = "";
    link.matches = () => false;
    link.closest = () => null;
    const detail = { elt: link, parameters: {}, path: step.dialog };
    fire("htmx:configRequest", { detail });
    out.path = detail.path;
  }
  if (step.acted) {
    fire("mail-acted", { detail: step.acted });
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
    fire("drop", { target: folder, dataTransfer: transfer, preventDefault() {} });
  }
}
out.fetches = log.fetches;
out.toast = document.body.children.map(
  (c) => c.className + "|" + c.children.map((x) => x.textContent).join("/"),
);
out.triggers = log.triggers;
out.closedReader = log.clicks.includes(closeLink);
console.log(JSON.stringify(out));
"""


def run_actions(**overrides: Any) -> dict[str, Any]:
    assert NODE is not None
    config: dict[str, Any] = {"rows": ["1", "2", "3"], "openMid": None, "steps": []}
    config.update(overrides)
    result = subprocess.run(  # noqa: S603
        [NODE, "-e", ACTIONS_HARNESS, json.dumps(config), str(STATIC_ROOT / "js" / "mail.js")],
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


def test_a_dialog_link_takes_the_selection_into_its_address() -> None:
    plain = run_actions(steps=[{"dialog": "/mail/move?folder=5&mids=9"}])
    assert plain["path"] == "/mail/move?folder=5&mids=9"
    chosen = run_actions(
        steps=[{"select": 0}, {"select": 1}, {"dialog": "/mail/move?folder=5&mids=9"}]
    )
    assert chosen["path"] == "/mail/move?folder=5&mids=1%2C2"
    bare = run_actions(steps=[{"select": 2}, {"dialog": "/mail/move?folder=5"}])
    assert bare["path"] == "/mail/move?folder=5&mids=3"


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
    foreign = run_actions(steps=[{"drop": {"foreign": "1,2,3"}}])
    assert foreign["fetches"] == [], "a drag that did not start here is ignored"
    forged = run_actions(steps=[{"dragstart": 0}, {"drop": {"foreign": "9,8,7"}}])
    (post,) = forged["fetches"]
    assert "mids=1" in post["body"] and "9" not in post["body"].split("&to=")[0], (
        "and a drag that did start here is moved by what dragstart recorded"
    )
