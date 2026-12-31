// A browser tab for compose.js: the page the server sent in a small DOM, a clock that moves only
// when the test says so, and requests the test performs on the real server, holds or loses.
// composer.py drives it over stdin and stdout, one JSON object a line. The editor (Squire) is a
// stub that holds the message's HTML. The rest behaves as measured in Chromium and WebKit, as far
// as the panel uses it: events bubble, the focus moves with the mouse, Enter in a field submits
// its form.
"use strict";
const fs = require("fs");
const input = JSON.parse(fs.readFileSync(process.argv[2], "utf8")); // {tree, script, engine}
const say = (record) => fs.writeSync(1, JSON.stringify(record) + "\n");

// ---- selectors: tag, *, #id, .class, [name], [name="value"], descendants, commas ----------------

const TOKEN = /(\s*,\s*)|(\s+)|([\w-]+|\*)|#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:="([^"]*)")?\]/y;
const compiled = new Map();
function compile(selector) {
  if (!compiled.has(selector)) {
    const groups = [[[]]];
    TOKEN.lastIndex = 0;
    while (TOKEN.lastIndex < selector.length) {
      const [text, comma, space, tag, id, name, attribute, value] = TOKEN.exec(selector) || [];
      if (text === undefined) throw new Error("selector not understood: " + selector);
      const steps = groups[groups.length - 1];
      if (comma) groups.push([[]]);
      else if (space) steps.push([]);
      else {
        steps[steps.length - 1].push((el) =>
          tag
            ? tag === "*" || el.localName === tag
            : id
            ? el.id === id
            : name
            ? el.classList.contains(name)
            : el.hasAttribute(attribute) &&
              (value === undefined || el.getAttribute(attribute) === value)
        );
      }
    }
    compiled.set(selector, groups);
  }
  return compiled.get(selector);
}
function matches(el, steps, at = steps.length - 1) {
  if (!steps[at].every((test) => test(el))) return false;
  if (at === 0) return true;
  for (let up = el.parentElement; up; up = up.parentElement) {
    if (matches(up, steps, at - 1)) return true;
  }
  return false;
}

// ---- events and nodes ---------------------------------------------------------------------------

class Event {
  constructor(type, more) {
    Object.assign(this, {
      type,
      bubbles: true,
      defaultPrevented: false,
      stopped: false,
      relatedTarget: null,
      key: "",
    }, more);
  }
  preventDefault() {
    this.defaultPrevented = true;
  }
  stopPropagation() {
    this.stopped = true;
  }
}
class Target {
  constructor() {
    this.listeners = [];
  }
  addEventListener(type, fn, capture) {
    this.listeners.push({ type, fn, capture: !!capture });
  }
  hear(event, capture) {
    for (const l of this.listeners.slice()) {
      if (l.type === event.type && (capture === undefined || l.capture === capture)) {
        l.fn.call(this, event);
      }
    }
  }
  dispatchEvent(event) {
    event.target = this;
    const path = [];
    for (let node = this.parentNode; node; node = node.parentNode) path.push(node);
    for (const node of path.slice().reverse()) if (!event.stopped) node.hear(event, true);
    if (!event.stopped) this.hear(event);
    if (event.bubbles) { for (const node of path) if (!event.stopped) node.hear(event, false); }
    return !event.defaultPrevented;
  }
}
class Node extends Target {
  constructor() {
    super();
    this.parentNode = null;
    this.childNodes = [];
  }
  get parentElement() {
    return this.parentNode instanceof Element ? this.parentNode : null;
  }
  get children() {
    return this.childNodes.filter((node) => node instanceof Element);
  }
  get isConnected() {
    return document.contains(this);
  }
  contains(node) {
    for (let n = node; n; n = n.parentNode) if (n === this) return true;
    return false;
  }
  insertBefore(node, before) {
    if (node.parentNode) {
      node.parentNode.childNodes = node.parentNode.childNodes.filter((n) => n !== node);
    }
    this.childNodes.splice(
      before ? this.childNodes.indexOf(before) : this.childNodes.length,
      0,
      node,
    );
    node.parentNode = this;
    return node;
  }
  append(...nodes) {
    for (const node of nodes) {
      this.insertBefore(typeof node === "string" ? new Text(node) : node, null);
    }
  }
  remove() {
    if (!this.parentNode) return;
    // Chromium tells the page that the focus is lost with the element that had it; WebKit does not.
    if (this.contains(active)) {
      if (input.engine === "chromium") focusOn(null);
      else active = null;
    }
    this.parentNode.childNodes = this.parentNode.childNodes.filter((node) => node !== this);
    this.parentNode = null;
  }
  replaceWith(...nodes) {
    for (const node of nodes) this.parentNode.insertBefore(node, this);
    this.remove();
  }
  *descendants() {
    for (const node of this.children) {
      yield node;
      yield* node.descendants();
    }
  }
  querySelectorAll(selector) {
    const groups = compile(selector);
    return Array.from(this.descendants()).filter((el) =>
      groups.some((steps) => matches(el, steps))
    );
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
  get textContent() {
    return this.childNodes.map((node) => node.textContent).join("");
  }
  set textContent(text) {
    this.childNodes = [];
    if (text !== "") this.append(String(text));
  }
}
class Text extends Node {
  constructor(data) {
    super();
    this.data = data;
  }
  get textContent() {
    return this.data;
  }
}
class Element extends Node {
  constructor(tag) {
    super();
    this.localName = tag;
    this.attributes = new Map();
  }
  get nodeName() {
    return this.localName.toUpperCase();
  }
  get origin() {
    return new URL(this.href).origin;
  }
  getAttribute(name) {
    return this.attributes.has(name) ? this.attributes.get(name) : null;
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }
  hasAttribute(name) {
    return this.attributes.has(name);
  }
  removeAttribute(name) {
    this.attributes.delete(name);
  }
  toggleAttribute(name, on) {
    if (on) this.setAttribute(name, "");
    else this.removeAttribute(name);
  }
  get classList() {
    const now = () => (this.getAttribute("class") || "").split(/\s+/).filter(Boolean);
    const set = (names) => this.setAttribute("class", Array.from(new Set(names)).join(" "));
    return {
      contains: (name) => now().includes(name),
      add: (...names) => set([...now(), ...names]),
      remove: (...names) => set(now().filter((name) => !names.includes(name))),
      toggle: (name, on = !now().includes(name)) => {
        set(on ? [...now(), name] : now().filter((n) => n !== name));
        return on;
      },
    };
  }
  matches(selector) {
    return compile(selector).some((steps) => matches(this, steps));
  }
  closest(selector) {
    for (let el = this; el; el = el.parentElement) if (el.matches(selector)) return el;
    return null;
  }
  get value() {
    if (this.typed !== undefined) return this.typed;
    if (this.localName === "textarea") return this.textContent;
    if (this.localName !== "select") return this.getAttribute("value") || "";
    const options = this.querySelectorAll("option");
    const chosen = options.find((option) => option.hasAttribute("selected")) || options[0];
    return chosen ? chosen.getAttribute("value") : "";
  }
  set value(text) {
    this.typed = String(text);
  }
  // (the cursor is at the end of what was typed)
  get selectionStart() {
    return this.value.length;
  }
  get selectionEnd() {
    return this.value.length;
  }
  get elements() {
    return new Proxy({}, { get: (_, name) => this.querySelector('[name="' + name + '"]') });
  }
  get hidden() {
    return this.hasAttribute("hidden");
  }
  set hidden(on) {
    this.toggleAttribute("hidden", on);
  }
  get disabled() {
    return this.hasAttribute("disabled");
  }
  set disabled(on) {
    this.toggleAttribute("disabled", on);
    if (on && active === this) focusOn(null);
  }
  focus() {
    focusOn(this);
  }
  click() {
    if (!this.disabled) click(this);
  }
  scrollIntoView() {}
}
for (
  const [property, attribute] of [
    ["id", "id"],
    ["className", "class"],
    ["title", "title"],
    ["href", "href"],
    ["target", "target"],
    ["rel", "rel"],
    ["type", "type"],
    ["content", "content"],
    ["max", "max"],
  ]
) {
  Object.defineProperty(Element.prototype, property, {
    get() {
      return this.getAttribute(attribute) || "";
    },
    set(value) {
      this.setAttribute(attribute, value);
    },
  });
}
class Document extends Node {
  constructor() {
    super();
    this.readyState = "complete";
    this.visibilityState = "visible";
  }
  get body() {
    return this.querySelector("body");
  }
  get activeElement() {
    return active || this.querySelector("body");
  }
  hasFocus() {
    return !elsewhere;
  }
  createElement(tag) {
    return new Element(tag);
  }
  createDocumentFragment() {
    return new Node();
  }
  importNode(node) {
    return node;
  }
}

// ---- the focus, the mouse and the keyboard ------------------------------------------------------

let active = null;
let elsewhere = false; // another window has the focus
function focusOn(el) {
  const old = active;
  if (old === el || (el && (el.disabled || !el.isConnected))) return;
  active = null;
  if (old && old.isConnected) {
    old.dispatchEvent(new Event("blur", { bubbles: false, relatedTarget: el }));
    old.dispatchEvent(new Event("focusout", { relatedTarget: el }));
  }
  if (active === null) active = el; // (unless a listener moved it)
}
// Where the focus goes when the mouse goes down on ``el``: Safari gives a button or a link none.
function focusable(el) {
  for (let up = el; up; up = up.parentElement) {
    if (up.disabled) continue;
    if (
      ["input", "select", "textarea"].includes(up.localName) || up.hasAttribute("contenteditable")
    ) return up;
    if (["button", "a"].includes(up.localName) && input.engine !== "safari") return up;
  }
  return null;
}
function click(el) {
  if (!el.dispatchEvent(new Event("click"))) return;
  const button = el.closest("button");
  if (button && button.isConnected && !button.disabled && button.type === "submit") {
    button.closest("form").dispatchEvent(new Event("submit"));
  }
}
function press(el) {
  if (el.dispatchEvent(new Event("mousedown"))) focusOn(focusable(el));
  if (el.isConnected && !(el.closest("button") || el).disabled) click(el);
}
// Whether the browser was left to do with the key what it does. (Nothing, with one that belongs to
// an input method.)
function key(el, name, more = {}) {
  if (!el.dispatchEvent(new Event("keydown", { key: name, ...more }))) return false;
  if (more.isComposing || more.keyCode === 229) return true;
  const form = name === "Enter" && el.localName === "input" ? el.closest("form") : null;
  if (form) form.querySelectorAll("button").find((button) => button.type === "submit").click();
  else if (name === "Enter" && el.localName === "button") el.click();
  return true;
}
function put(el, text, more) {
  el.value += text;
  el.dispatchEvent(new Event("input", more));
}

// ---- time ---------------------------------------------------------------------------------------

let now = Date.parse("2026-01-05T09:00:00Z");
let timers = [];
let lastTimer = 0;
Date.now = () => now;

// ---- the network: every request goes to the test ------------------------------------------------

const requests = new Map(); // id -> {held, answer(record), fail()}
let lastRequest = 0;
let woken = () => {};
function ask(record, answer, fail) {
  const id = ++lastRequest;
  requests.set(id, { held: false, answer, fail });
  say({ request: id, ...record });
  return id;
}
class File {
  constructor(spec) {
    Object.assign(this, spec);
  }
}
class FormData {
  constructor() {
    this.fields = [];
  }
  append(name, value, filename) {
    this.fields.push(
      value instanceof File
        ? [name, { token: value.token, name: filename ?? value.name, type: value.type }]
        : [name, String(value)],
    );
  }
}
class XMLHttpRequest {
  constructor() {
    this.upload = {};
    this.headers = {};
    this.status = 0;
    this.responseText = "";
  }
  open(method, url) {
    this.url = url;
  }
  setRequestHeader(name, value) {
    this.headers[name] = value;
  }
  send(form) {
    this.id = ask(
      { kind: "upload", url: this.url, headers: this.headers, fields: form.fields },
      (answer) => {
        this.status = answer.status;
        this.responseText = answer.text;
        this.onload();
      },
      () => this.onerror(),
    );
    requests.get(this.id).progress = (loaded, total) =>
      this.upload.onprogress({ lengthComputable: true, loaded, total });
  }
  abort() {
    const entry = requests.get(this.id);
    if (entry) entry.answer = entry.fail = () => {};
  }
}
function fetch(url, init = {}) {
  return new Promise((resolve, reject) => {
    const id = ask(
      {
        kind: "fetch",
        url,
        headers: init.headers || {},
        body: init.body === undefined ? null : String(init.body),
        keepalive: !!init.keepalive,
      },
      (answer) =>
        resolve({
          status: answer.status,
          ok: answer.status < 300,
          json: async () => JSON.parse(answer.text),
        }),
      () => reject(new TypeError("Failed to fetch")),
    );
    if (init.signal) {
      init.signal.addEventListener("abort", () => {
        const entry = requests.get(id);
        if (entry) {
          entry.fail();
          entry.answer = entry.fail = () => {};
        }
      });
    }
  });
}

// ---- the window ---------------------------------------------------------------------------------

const document = new Document();
const onWindow = new Target();
let editor = null;
const toasts = [];
const loads = []; // what the page asked htmx to load
const beside = []; // what became of the draft in the message that is open beside the list
class Squire {
  constructor(root) {
    this.root = root;
    this.html = "";
    this.typed = [];
    this.moved = [];
    this.pasting = [];
    this.pictures = [];
    this.formats = new Set(); // the tags that the cursor is in
    this.empty = new Set(); // those that were just put in, and have no letter yet
    this.asked = []; // what the panel had it do with them
    root.setAttribute("contenteditable", "true");
    // (Squire takes an empty <b> out again when the text loses the focus)
    root.addEventListener("blur", () => {
      const left = Array.from(this.formats).filter((tag) => !this.empty.has(tag));
      if (this.empty.size > 0) this.cursorIn(left);
    });
    editor = this;
  }
  setHTML(html) {
    this.html = html;
  }
  getHTML() {
    return this.html;
  }
  getRoot() {
    return this.root;
  }
  addEventListener(type, fn) {
    if (type === "input") this.typed.push(fn);
    if (type === "pathChange") this.moved.push(fn);
    if (type === "willPaste") this.pasting.push(fn);
    if (type === "pasteImage") this.pictures.push(fn);
  }
  moveCursorToStart() {}
  focus() {
    focusOn(this.root);
  }
  destroy() {
    this.destroyed = true;
  }
  getSelection() {
    return { commonAncestorContainer: this.root };
  }
  hasFormat(tag) {
    return this.formats.has(tag);
  }
  cursorIn(tags, empty = []) {
    this.formats = new Set(tags);
    this.empty = new Set(empty);
    for (const fn of this.moved) fn();
  }
}
// As in Squire: each of these only puts in, or only takes out.
for (
  const [method, tag, out] of [
    ["bold", "B"],
    ["italic", "I"],
    ["underline", "U"],
    ["strikethrough", "S"],
    ["makeUnorderedList", "UL", ["OL"]],
    ["makeOrderedList", "OL", ["UL"]],
    ["increaseQuoteLevel", "BLOCKQUOTE"],
    ["removeBold", null, ["B"]],
    ["removeItalic", null, ["I"]],
    ["removeUnderline", null, ["U"]],
    ["removeStrikethrough", null, ["S"]],
    ["removeList", null, ["UL", "OL"]],
    ["removeQuote", null, ["BLOCKQUOTE"]],
  ]
) {
  Squire.prototype[method] = function () {
    this.asked.push(method);
    const stays = (other) => !(out || []).includes(other);
    const left = Array.from(this.formats).filter(stays);
    const empty = Array.from(this.empty).filter(stays);
    this.cursorIn(tag ? [...left, tag] : left, tag ? [...empty, tag] : empty);
  };
}
Object.defineProperty(globalThis, "location", {
  value: { origin: "https://webmail.test" },
  configurable: true,
});
Object.assign(globalThis, {
  window: globalThis,
  document,
  Squire,
  File,
  FormData,
  XMLHttpRequest,
  fetch,
  addEventListener: (type, fn) => onWindow.addEventListener(type, fn),
  setTimeout: (fn, ms) => {
    timers.push({ id: ++lastTimer, at: now + (ms || 0), fn });
    return lastTimer;
  },
  clearTimeout: (id) => {
    timers = timers.filter((timer) => timer.id !== id);
  },
  mailUi: {
    toast: (text) => toasts.push(text),
    refresh() {},
    draftChanged(mid, gone) {
      beside.push([mid, gone ? "gone" : "changed"]);
      return false;
    },
  },
  htmx: { ajax: (method, url) => loads.push(url) },
});
if (!globalThis.crypto) globalThis.crypto = require("crypto").webcrypto;

function build(record) {
  if (typeof record === "string") return new Text(record);
  const el = new Element(record[0]);
  for (const [name, value] of Object.entries(record[1])) el.setAttribute(name, value);
  el.append(...record[2].map(build));
  return el;
}
function written(node) {
  if (node instanceof Text) return node.data;
  const attributes = Array.from(node.attributes, ([name, value]) => ` ${name}="${value}"`);
  const inside = node.childNodes.map(written).join("");
  return `<${node.localName}${attributes.join("")}>${inside}</${node.localName}>`;
}
document.append(build(input.tree));
(0, eval)(fs.readFileSync(input.script, "utf8"));

// ---- what the test asks for ---------------------------------------------------------------------

const settle = async () => {
  for (let i = 0; i < 80; i++) await null;
};
// Until the page has nothing to do but wait: for the clock, or for a request the test holds.
async function idle() {
  await settle();
  while (Array.from(requests.values()).some((entry) => !entry.held)) {
    await new Promise((resolve) => {
      woken = resolve;
    });
    await settle();
  }
}
async function pass(ms) {
  for (const until = now + ms;;) {
    await idle();
    const due = timers.filter((timer) =>
      timer.at <= until
    ).sort((a, b) => a.at - b.at || a.id - b.id)[0];
    if (!due) {
      now = until;
      return;
    }
    now = Math.max(now, due.at);
    timers = timers.filter((timer) => timer !== due);
    due.fn();
  }
}
const shown = (el) => !!el && !el.closest("[hidden]");
function state() {
  const page = window.composePanel;
  const panel = page.panel.isConnected ? page.panel : null;
  const all = (selector) => (panel ? page.outside(panel.querySelectorAll(selector)) : []);
  const text = (selector) => all(selector).filter(shown).map((el) => el.textContent).join(" ");
  return {
    open: !!panel,
    sending: page.sending,
    mid: page.mid,
    cn: page.cn,
    html: editor.html,
    writable: editor.root.getAttribute("contenteditable") === "true",
    destroyed: !!editor.destroyed,
    asked: editor.asked,
    pressed: all(".compose-format button").filter((el) =>
      el.getAttribute("aria-pressed") === "true"
    ).map((el) => el.getAttribute("aria-label")),
    focus: document.activeElement.id,
    notice: text(".compose-notice"),
    status: text(".compose-status"),
    toasts,
    loads,
    beside,
    conflict: all(".compose-conflict").some(shown),
    gone: all(".compose-gone").some(shown),
    bar: text(".compose-gone span"),
    question: all(".compose-dialog").some(shown),
    later: all(".compose-later").some(shown),
    refusal: text('[data-later="error"]'),
    buttons: all("button").filter(shown).map((el) =>
      el.getAttribute("aria-label") || el.textContent
    ),
    chips: Object.fromEntries(
      ["to", "cc", "bcc"].map((
        field,
      ) => [
        field,
        all('[data-chips="' + field + '"] .chip').map((chip) =>
          (chip.classList.contains("is-invalid") ? "red " : "") +
          chip.querySelector(".chip-label").textContent
        ),
      ]),
    ),
    typed: Object.fromEntries(
      all("[data-chip-input]").map((el) => [el.getAttribute("data-chip-input"), el.value]),
    ),
    suggestions: all(".compose-suggest li").filter(shown).map((item) =>
      (item.getAttribute("aria-selected") === "true" ? "> " : "") + item.getAttribute("data-address")
    ),
    files: all(".compose-files li").map((item) => ({
      name: item.querySelector(".compose-file-name").textContent,
      line: item.textContent.replace("×", ""),
      number: item.getAttribute("data-number"),
      going: item.classList.contains("is-uploading"),
      failed: item.classList.contains("is-failed"),
    })),
  };
}
const find = (selector) => {
  const el = document.querySelector(selector);
  if (!el) throw new Error("nothing matches " + selector);
  return el;
};
const commands = {
  look() {},
  write({ html }) {
    focusOn(editor.root);
    editor.html = html;
    for (const fn of editor.typed) fn(new Event("input"));
  },
  fill({ selector, text }) {
    const el = find(selector);
    focusOn(el);
    el.value = text;
    el.dispatchEvent(new Event("input"));
  },
  // another message is begun in this tab: htmx puts its panel at the end of the body
  open({ tree }) {
    const panel = build(tree);
    document.body.append(panel);
    panel.dispatchEvent(new Event("htmx:afterSettle"));
  },
  // a folder is opened: something else is put into <main>
  folder() {
    document.querySelector("#main").textContent = "Another folder";
  },
  cursorIn({ tags }) {
    focusOn(editor.root);
    editor.cursorIn(tags);
  },
  // Squire shows a paste to who asks (willPaste), with its nodes, and then takes it in.
  pasteHtml({ html, tree }) {
    const fragment = new Node();
    fragment.append(...tree.map(build));
    for (const fn of editor.pasting) fn(new Event("willPaste", { detail: { html, fragment } }));
    commands.write({ html: editor.html + fragment.childNodes.map(written).join("") });
  },
  // key by key, as a person does it
  type({ selector, text }) {
    const el = find(selector);
    focusOn(el);
    for (const letter of text) {
      if (key(el, letter)) put(el, letter);
    }
  },
  // A word an input method puts together: every step of it is in the field, and the page is told.
  // ``taken``: what came of it; the key that takes it over belongs to the input method.
  compose({ selector, steps, taken, more }) {
    const el = find(selector);
    const before = el.value;
    focusOn(el);
    for (const step of steps) {
      el.value = before;
      put(el, step, { isComposing: true });
    }
    if (taken === null) return;
    el.dispatchEvent(new Event("keydown", { key: "Enter", ...more }));
    if (el.value !== before + taken) {
      el.value = before;
      put(el, taken, { isComposing: true });
    }
    el.dispatchEvent(new Event("compositionend"));
  },
  // A field of one line has no line breaks: a browser leaves them out, or makes blanks of them.
  paste({ selector, text }) {
    const el = selector ? find(selector) : document.activeElement;
    focusOn(el);
    const clipboardData = { getData: (type) => (type === "text/plain" ? text : "") };
    if (el.dispatchEvent(new Event("paste", { clipboardData }))) {
      put(el, text.replace(/[\r\n]+$/, "").replace(/[\r\n]+/g, " "));
    }
  },
  // What a program put on the clipboard, by its types. Squire hears of it first: it takes the HTML
  // or the text, and tells of a picture where there is neither (or one that was in a page).
  pasteTypes({ types, html }) {
    const has = (type) => types.includes(type);
    const picture = has("image/png") && !(has("text/rtf") && has("text/html"));
    if (picture && !has("text/plain")) { for (const fn of editor.pictures) fn(); }
    const files = has("image/png") ? [{ type: "image/png" }] : [];
    const names = types.filter((type) => type.startsWith("text/")).concat(files.length ? "Files" : []);
    const getData = (type) => (type === "text/html" && has(type) ? html : "");
    const clipboardData = { types: names, files, getData };
    editor.root.dispatchEvent(new Event("paste", { clipboardData }));
  },
  press({ selector }) {
    press(find(selector));
  },
  // with a finger: the keyboard stays, and the focus where it is
  tap({ selector }) {
    click(find(selector));
  },
  key({ selector, key: name, more }) {
    const el = selector ? find(selector) : document.activeElement;
    if (selector) focusOn(el);
    return key(el, name, more);
  },
  away() {
    focusOn(null);
  },
  // another window gets the focus: the field in this one says "blur", and is the active one still
  otherWindow() {
    elsewhere = true;
    document.activeElement.dispatchEvent(new Event("blur", { bubbles: false }));
  },
  attach({ files }) {
    const el = find("#compose-file");
    el.files = files.map((file) => new File(file));
    el.dispatchEvent(new Event("change"));
  },
  // the x of the line that shows the file ``name`` (the ``nth`` one of them)
  takeOff({ name, nth }) {
    press(
      document.querySelectorAll(".compose-file").filter((el) =>
        el.querySelector(".compose-file-name").textContent === name
      )[nth || 0].querySelector(".chip-remove"),
    );
  },
  tick({ ms }) {
    return pass(ms);
  },
  // the tab is put behind another one, or the phone is locked; and it is looked at again
  // htmx has put the page before this one into <main>; ``narrow``: on a phone
  back({ narrow }) {
    globalThis.matchMedia = (query) => ({ matches: narrow && query === "(max-width: 860px)" });
    document.dispatchEvent(new Event("htmx:historyRestore"));
  },
  look_at({ visible }) {
    document.visibilityState = visible ? "visible" : "hidden";
    document.dispatchEvent(new Event("visibilitychange"));
  },
  // the page goes: whether it asks to stay, then its last moment
  leave({ stay }) {
    const event = new Event("beforeunload");
    onWindow.hear(event);
    if (!stay) onWindow.hear(new Event("pagehide"));
    return event.defaultPrevented;
  },
  answer({ id, lost, ...answer }) {
    const entry = requests.get(id);
    requests.delete(id);
    if (lost) entry.fail();
    else entry.answer(answer);
  },
  progress({ id, loaded, total }) {
    requests.get(id).progress(loaded, total);
  },
};
// What is hidden has the focus until the page is drawn the next time, in both engines.
const draw = () => active && active.closest("[hidden]") && focusOn(null);
async function run(command) {
  const result = await commands[command.do](command);
  draw();
  await idle();
  draw();
  say({ done: true, result: result === undefined ? null : result, state: state() });
}

let buffered = "";
let queue = Promise.resolve();
process.stdin.on("data", (chunk) => {
  buffered += chunk;
  for (let end; (end = buffered.indexOf("\n")) >= 0;) {
    const line = JSON.parse(buffered.slice(0, end));
    buffered = buffered.slice(end + 1);
    if (line.do) {
      queue = queue.then(() => run(line)).catch((error) =>
        say({ broken: String((error && error.stack) || error) })
      );
      continue;
    }
    // what becomes of a request the page has just made
    const entry = requests.get(line.reply);
    if (line.held) entry.held = true;
    else {
      requests.delete(line.reply);
      if (line.lost) entry.fail();
      else entry.answer(line);
    }
    woken();
  }
});
process.stdin.on("end", () => process.exit(0));
settle().then(() => say({ done: true, result: null, state: state() }));
