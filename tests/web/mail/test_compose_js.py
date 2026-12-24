# ruff: noqa: E501 - the node harness below is JavaScript in a string
"""``compose.js`` under node (skipped without it): the address parsing the recipient chips use. The
rest of the panel needs a browser (Squire, the DOM); every request it makes is tested through its
endpoint in ``test_compose.py``."""

from __future__ import annotations

import json
import subprocess

import pytest

from pyexchangeserver.web.core.static import STATIC_ROOT

from ..jsrunner import NO_RUNTIME, NODE

pytestmark = pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)

HARNESS = r"""
const fs = require("fs");
global.document = {
  readyState: "complete",
  addEventListener: () => {},
  querySelector: () => null,
  getElementById: () => null,
};
global.window = { addEventListener: () => {} };
eval(fs.readFileSync(process.argv[1], "utf8"));
const ui = window.composeUi;
const cases = JSON.parse(process.argv[2]);
console.log(JSON.stringify({
  parsed: cases.parse.map((text) => ui.parseAddress(text)),
  split: cases.split.map((text) => ui.splitEntries(text)),
  format: cases.format.map((person) => ui.formatAddress(person)),
}));
"""


def run(**cases: list) -> dict:
    result = subprocess.run(  # noqa: S603
        [
            NODE or "",
            "-e",
            HARNESS,
            str(STATIC_ROOT / "js" / "compose.js"),
            json.dumps({"parse": [], "split": [], "format": [], **cases}),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_an_address_is_read_with_or_without_a_name() -> None:
    found = run(
        parse=[
            "ada@example.net",
            "Ada Lovelace <ada@example.net>",
            '"Lovelace, Ada" <ada@example.net>',
            "<ada@example.net>",
            "  spaced@example.net  ",
            "not an address",
        ]
    )["parsed"]
    assert found == [
        {"name": "", "address": "ada@example.net"},
        {"name": "Ada Lovelace", "address": "ada@example.net"},
        {"name": "Lovelace, Ada", "address": "ada@example.net"},
        {"name": "", "address": "ada@example.net"},
        {"name": "", "address": "spaced@example.net"},
        {"name": "", "address": "not an address"},
    ]


def test_a_pasted_run_is_split_at_commas_outside_names_and_brackets() -> None:
    (parts,) = run(split=['a@x.org, "Doe, Jane" <j@y.org>; c@z.org\nd@w.org,,'])["split"]
    assert parts == ["a@x.org", '"Doe, Jane" <j@y.org>', "c@z.org", "d@w.org"]


def test_a_person_is_written_as_a_header_safe_name_and_address() -> None:
    written = run(
        format=[
            {"name": "", "address": "a@x.org"},
            {"name": 'Ada "The" <Countess>, Lovelace', "address": "ada@x.org"},
        ]
    )["format"]
    assert written == ["a@x.org", "Ada The Countess Lovelace <ada@x.org>"]


# --------------------------------------------------------------------------------------------
# The panel itself compose.js under node with a stub DOM and a stub fetch
# --------------------------------------------------------------------------------------------

PANEL_HARNESS = r"""
const fs = require("fs");
const scenario = process.argv[1];
const log = { fetches: [], toasts: [], refreshed: 0, timers: 0, purify: null, squireOptions: null };

function makeEl(name, extra) {
  const el = {
    name, attrs: {}, hidden: true, value: "", textContent: "", disabled: false, children: [],
    classList: { toggle() { return false; }, add() {}, remove() {}, contains() { return false; } },
    getAttribute(n) { return n in this.attrs ? this.attrs[n] : null; },
    setAttribute(n, v) { this.attrs[n] = String(v); },
    hasAttribute(n) { return n in this.attrs; },
    removeAttribute(n) { delete this.attrs[n]; },
    addEventListener() {}, focus() {}, blur() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
    closest() { return null; }, matches() { return false; }, contains() { return false; },
    append() {}, appendChild() {}, insertBefore() {}, remove() { this.removed = true; },
  };
  return Object.assign(el, extra || {});
}
const rootEl = makeEl("editor-root");
const parts = {
  "#compose-initial": makeEl("#compose-initial", { value: "<div><br></div>" }),
  "#compose-from": makeEl("#compose-from", { value: "alice@example.invalid" }),
  ".compose-form": makeEl(".compose-form", { elements: { in_reply_to: { value: "" }, references: { value: "" } } }),
};
const part = (sel) => (parts[sel] ||= makeEl(sel));
let chips = { to: [], cc: [], bcc: [] };
const onPanel = {};  // what compose.js listens to on the panel
const panel = makeEl("#compose", {
  id: "compose",
  addEventListener(name, fn) { (onPanel[name] ||= []).push(fn); },
  attrs: { "data-compose-id": "0123456789abcdef0123456789abcdef" },
  querySelector: (sel) => (sel === ".chip.is-invalid" ? null : part(sel)),
  querySelectorAll: (sel) => {
    const m = /^\[data-chips="(\w+)"\] \.chip$/.exec(sel);
    return m ? chips[m[1]] : [];
  },
});
globalThis.window = globalThis;
window.addEventListener = () => {};
window.setTimeout = () => ++log.timers;   // timers never fire on their own here
window.clearTimeout = () => {};
globalThis.document = {
  readyState: "complete",
  addEventListener() {},
  querySelector(sel) {
    if (sel === "#compose") return panel;
    if (sel === 'meta[name="csrf-token"]') return { content: "token" };
    return null;
  },
  contains: () => true,
  createDocumentFragment: () => ({ fragment: true }),
  importNode: (node) => ({ imported: node }),
};
window.Squire = class {
  constructor(el, options) { this.html = ""; log.squireOptions = options; }
  setHTML(h) { this.html = h; }
  getHTML() { return this.html; }
  addEventListener() {}
  getRoot() { return rootEl; }
  moveCursorToStart() {}
  focus() { log.focused = (log.focused || 0) + 1; }
};
if (scenario !== "no-purify") {
  window.DOMPurify = { sanitize: (html, config) => { log.purify = { html, config }; return { cleaned: true }; } };
}
window.mailUi = { toast: (text) => log.toasts.push(text), refresh: () => log.refreshed++ };

eval(fs.readFileSync(process.argv[2], "utf8"));
const compose = window.composePanel;
const settle = async () => { for (let i = 0; i < 60; i++) await null; };
const posted = () => log.fetches.map((f) => f.url + (f.body ? " " + f.body : ""));
const json = (status, body) => Promise.resolve({ status, json: async () => body });

(async () => {
  const extra = {};
  if (scenario === "save-fails") {
    // BunkerWeb answers 502 with its own HTML page during a restart: response.json() throws.
    globalThis.fetch = async (url, init) => {
      log.fetches.push({ url, body: init && init.body });
      return { status: 502, json: async () => { throw new SyntaxError("Unexpected token <"); } };
    };
    compose.editor.html = "<div>A long reply the user typed</div>";
    compose.requestClose();
    compose.choose("save");
  } else if (scenario === "save-conflict") {
    globalThis.fetch = (url, init) => {
      log.fetches.push({ url, body: init && init.body });
      return json(409, { conflict: true, cn: 9 });
    };
    compose.editor.html = "<div>typed</div>";
    compose.requestClose();
    compose.choose("save");
  } else if (scenario === "save-now") {
    globalThis.fetch = (url, init) => {
      log.fetches.push({ url, body: init.body });
      return json(200, { ok: true, mid: 5, cn: 2, attachments: [] });
    };
    compose.editor.html = "<div>Remember this</div>";
    compose.saveNow();
    await settle();
    compose.saveNow(); // already saved
  } else if (scenario === "save-ok") {
    globalThis.fetch = (url, init) => {
      log.fetches.push({ url, body: init && init.body });
      return json(200, { ok: true, mid: 5, cn: 2, attachments: [] });
    };
    compose.editor.html = "<div>typed</div>";
    compose.requestClose();
    compose.choose("save");
  } else if (scenario === "discard-while-creating") {
    let release = null;
    globalThis.fetch = (url, init) => {
      log.fetches.push({ url, body: init && init.body });
      if (url === "/mail/compose/save") {
        return new Promise((resolve) => {
          release = () => resolve({ status: 200, json: async () => ({ ok: true, mid: 42, cn: 7, attachments: [] }) });
        });
      }
      return Promise.resolve({ status: 204, json: async () => ({}) });
    };
    compose.editor.html = "<div>Never mind</div>";
    compose.save();            // the 5 s pause save (or a focusout save) creating the draft
    compose.requestClose();
    compose.choose("discard"); // "Don't Save" while that create is still on the wire
    release();
  } else if (scenario === "discard-after-saved") {
    globalThis.fetch = (url, init) => {
      log.fetches.push({ url, body: init && init.body });
      return json(200, { ok: true, mid: 42, cn: 7, attachments: [] });
    };
    compose.editor.html = "<div>x</div>";
    await compose.save();
    compose.editor.html = "<div>more</div>";
    compose.requestClose();
    compose.choose("discard");
  } else if (scenario === "gone") {
    // a saved draft with a file; elsewhere the draft is deleted; Send answers 410
    const file = makeEl("li");
    const list = part(".compose-files");
    list.children = [file];
    let step = 0;
    globalThis.fetch = (url, init) => {
      log.fetches.push({ url, body: init && init.body });
      step += 1;
      if (url === "/mail/compose/save" && step === 1) {
        return json(200, { ok: true, mid: 42, cn: 7, attachments: [{ number: 0, name: "c.pdf", size: 9 }] });
      }
      if (url === "/mail/compose/send") return json(410, { gone: true });
      return json(200, { ok: true, mid: 77, cn: 1, attachments: [] });
    };
    chips.to = [makeEl("chip", { attrs: { "data-name": "", "data-address": "far@example.invalid" } })];
    compose.editor.html = "<div>attached</div>";
    await compose.save();
    await compose.send();
    extra.afterFirstSend = { gone: compose.gone, mid: compose.mid, fileRemoved: !!file.removed,
                             bar: part(".compose-gone").hidden, status: part(".compose-status").textContent };
    const before = log.fetches.length;
    await compose.send();               // Send again: nothing is made, nothing is sent
    await compose.save();               // and no autosave makes the draft again either
    extra.sentAgain = log.fetches.length - before;
    extra.sendStatus = part(".compose-status").textContent;
    // the explicit choice
    const savenew = makeEl("button", { attrs: { "data-compose": "savenew" } });
    savenew.closest = () => savenew;
    compose.click({ target: savenew });
    await settle();
    extra.saveAsNew = log.fetches[log.fetches.length - 1];
    extra.afterSaveAsNew = { gone: compose.gone, mid: compose.mid, bar: part(".compose-gone").hidden,
                             status: part(".compose-status").textContent };
  } else if (scenario === "later" || scenario === "later-refused") {
    // Send later: the dialog asks for a time, the server holds the message
    const dialog = part(".compose-later");
    const when = makeEl("when", { value: "" });
    const error = makeEl("error");
    dialog.querySelector = (sel) => (sel === '[data-later="when"]' ? when : sel === '[data-later="error"]' ? error : null);
    globalThis.fetch = (url, init) => {
      log.fetches.push({ url, body: init && init.body });
      return scenario === "later"
        ? json(200, { ok: true, scheduled: true, when: "Dec 1, 2026 at 9:00 AM" })
        : json(422, { error: "That time has already passed." });
    };
    chips.to = [makeEl("chip", { attrs: { "data-name": "", "data-address": "far@example.invalid" } })];
    compose.editor.html = "<div>later</div>";
    await compose.later("open");
    extra.opened = !dialog.hidden;
    await compose.later("go");                       // no time chosen: nothing is posted
    extra.noTime = { error: error.textContent, shown: !error.hidden, posted: log.fetches.length };
    when.value = "2026-12-01T09:00";
    await compose.later("go");
    extra.afterGo = { error: error.textContent, sending: compose.sending, dialogHidden: dialog.hidden };
    if (scenario === "later-refused") {
      compose.later("cancel");
      extra.cancelled = dialog.hidden;
      await compose.later("open");
      let prevented = false;
      compose.escape({ key: "x", preventDefault: () => { prevented = true; }, stopPropagation: () => {} });
      extra.otherKeyKeepsIt = !dialog.hidden && !prevented;
      compose.escape({ key: "Escape", preventDefault: () => { prevented = true; }, stopPropagation: () => {} });
      extra.escaped = dialog.hidden && prevented;
    }
  } else if (scenario === "enter") {
    // what the browser does with an Enter nobody stops: it presses the form's submit button, Send
    extra.pressed = {};
    for (const [name, field, more] of [
      ["subject", "#compose-subject", {}], ["from", "#compose-from", {}], ["with Ctrl", "#compose-subject", { ctrlKey: true }],
      ["ends a word", "#compose-subject", { isComposing: true }], ["ends a word (Safari)", "#compose-subject", { keyCode: 229 }],
      ["in the message", "#compose-editor", {}], ["another key", "#compose-subject", { key: "a" }],
    ]) {
      log.focused = 0;
      let stopped = false;
      const target = makeEl(field, { matches: (sel) => sel.split(", ").includes(field) });
      const event = { key: "Enter", target, preventDefault: () => { stopped = true; }, stopPropagation() {}, ...more };
      for (const fn of onPanel.keydown) fn(event);
      extra.pressed[name] = [stopped, log.focused];
    }
  } else if (scenario === "lookalikes") {
    const real = makeEl("chip", { attrs: { "data-name": "Real", "data-address": "real@example.invalid" } });
    const planted = makeEl("chip", { attrs: { "data-name": "", "data-address": "evil@example.invalid" } });
    rootEl.contains = (node) => node === planted;       // pasted into the message being written
    chips.to = [real, planted];
    extra.people = compose.people("to");
  } else if (scenario === "sanitizer") {
    extra.hasSanitizer = typeof log.squireOptions.sanitizeToDOMFragment === "function";
    const fragment = log.squireOptions.sanitizeToDOMFragment("<p data-x=1 id=a>hi</p>");
    extra.fragment = fragment;
    extra.purify = log.purify;
  } else if (scenario === "no-purify") {
    extra.hasSanitizer = "sanitizeToDOMFragment" in log.squireOptions;
  }
  await settle();
  console.log(JSON.stringify({
    toasts: log.toasts, fetches: posted(), closed: compose.closed,
    panelRemoved: !!panel.removed, mid: compose.mid, status: part(".compose-status").textContent,
    dialogHidden: part(".compose-dialog").hidden, ...extra,
  }));
})();
"""


def panel(scenario: str) -> dict:
    assert NODE is not None
    result = subprocess.run(  # noqa: S603
        [NODE, "-e", PANEL_HARNESS, scenario, str(STATIC_ROOT / "js" / "compose.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_explicit_save_keeps_the_editor_open_without_duplicate_saves() -> None:
    found = panel("save-now")
    assert found["mid"] == 5 and not found["closed"] and not found["panelRemoved"]
    assert found["status"] == "Draft saved"
    assert [f.split(" ")[0] for f in found["fetches"]] == ["/mail/compose/save"]


def test_the_save_choice_closes_and_says_saved_only_when_the_save_worked() -> None:
    """Audit F1: Close -> Save while the save cannot reach the app (a 502 page during a restart,
    offline, a conflict, an expired session): the panel stays with its text; no 'Draft saved'."""
    failed = panel("save-fails")
    assert [f.split(" ")[0] for f in failed["fetches"]] == ["/mail/compose/save"]
    assert "Draft saved" not in failed["toasts"] and not failed["panelRemoved"]
    assert failed["dialogHidden"] is True, "the question goes away"
    assert "Could not save" in failed["status"], "and the reason stays in view"
    conflict = panel("save-conflict")
    assert "Draft saved" not in conflict["toasts"] and not conflict["panelRemoved"]
    ok = panel("save-ok")
    assert ok["toasts"] == ["Draft saved"] and ok["panelRemoved"] and ok["closed"]


def test_enter_after_the_subject_goes_on_to_the_message_and_does_not_send() -> None:
    """Send is the form's submit button, which Enter in a text field (and, in some browsers, in a
    list) presses."""
    stopped_and_focused, left_alone = [True, 1], [False, 0]
    assert panel("enter")["pressed"] == {
        "subject": stopped_and_focused,
        "from": stopped_and_focused,
        "with Ctrl": stopped_and_focused,
        "ends a word": left_alone,
        "ends a word (Safari)": left_alone,
        "in the message": left_alone,
        "another key": left_alone,
    }


def test_dont_save_during_the_first_save_still_discards_the_draft_that_save_makes() -> None:
    """Audit F5: the draft the in-flight save creates is deleted once its answer names it."""
    found = panel("discard-while-creating")
    assert found["mid"] == 42
    assert [f.split(" ")[0] for f in found["fetches"]] == [
        "/mail/compose/save",
        "/mail/compose/discard",
    ]
    assert found["fetches"][1].endswith("mid=42")
    assert found["panelRemoved"], "the panel closes at once; the cleanup follows its answer"


def test_dont_save_with_no_save_in_flight_discards_only_a_draft_made_here() -> None:
    found = panel("discard-after-saved")
    assert [f.split(" ")[0] for f in found["fetches"]] == [
        "/mail/compose/save",
        "/mail/compose/discard",
    ]


def test_a_draft_deleted_elsewhere_is_never_made_again_by_send_or_autosave() -> None:
    """Audit W4: Send answered 410, compose.js forgot the draft but kept the file chips, and the
    next Send made a NEW draft from the fields alone and mailed it without the files."""
    found = panel("gone")
    first = found["afterFirstSend"]
    assert first["gone"] is True and first["mid"] == 42, "the draft is remembered as gone"
    assert first["fileRemoved"], "the chips are re-rendered from the server's answer: no files"
    assert first["bar"] is False, "the panel says so and offers Save as New Draft"
    assert "attachments" in first["status"]
    assert found["sentAgain"] == 0, "Send and autosave do nothing while the draft is gone"
    assert "Save as New Draft" in found["sendStatus"]
    # the explicit choice makes a new draft from the fields, with no draft id, no change number
    request = found["saveAsNew"]
    assert request["url"] == "/mail/compose/save"
    assert "mid=" not in request["body"] and "cn=" not in request["body"]
    after = found["afterSaveAsNew"]
    assert after["gone"] is False and after["mid"] == 77 and after["bar"] is True
    assert "attach them again" in after["status"]


def test_markup_pasted_into_the_message_cannot_pose_as_a_recipient() -> None:
    """Audit F8: the panel finds its chips by data-* attributes; a look-alike inside the message
    being written is not one of them."""
    assert panel("lookalikes")["people"] == [{"name": "Real", "address": "real@example.invalid"}]


def test_the_editor_cleans_what_it_takes_in_with_dompurify_without_data_attributes_or_ids() -> None:
    found = panel("sanitizer")
    assert found["hasSanitizer"]
    config = found["purify"]["config"]
    assert config["ALLOW_DATA_ATTR"] is False
    assert {"id", "name"} <= set(config["FORBID_ATTR"])
    assert {"form", "input", "button", "select", "textarea"} <= set(config["FORBID_TAGS"])
    assert config["RETURN_DOM_FRAGMENT"] is True and config["WHOLE_DOCUMENT"] is False
    assert found["fragment"] == {"imported": {"cleaned": True}}


def test_without_dompurify_squires_own_default_is_left_alone() -> None:
    assert panel("no-purify")["hasSanitizer"] is False


def test_send_later_asks_for_a_time_and_posts_it_to_the_schedule_endpoint() -> None:
    done = panel("later")
    assert done["opened"] is True
    assert done["noTime"] == {"error": "Choose a date and a time.", "shown": True, "posted": 0}
    (request,) = done["fetches"]
    assert request.startswith("/mail/compose/schedule ")
    assert "when=2026-12-01T09%3A00" in request and "to=far%40example.invalid" in request
    assert done["toasts"] == ["Scheduled for Dec 1, 2026 at 9:00 AM"]
    assert done["closed"] is True and done["panelRemoved"] is True


def test_a_refused_time_is_said_in_the_dialog_and_the_message_stays_to_be_sent_or_changed() -> None:
    refused = panel("later-refused")
    assert refused["afterGo"]["error"] == "That time has already passed."
    assert refused["afterGo"]["sending"] is False
    assert refused["closed"] is not True and refused["panelRemoved"] is False
    assert refused["cancelled"] is True
    # keyboard: Escape closes the question as Cancel does; another key does not
    assert refused["otherKeyKeepsIt"] is True and refused["escaped"] is True
