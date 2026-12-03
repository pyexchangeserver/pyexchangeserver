const fs = require("fs");
const listeners = {};
const add = (name, fn) => { (listeners[name] = listeners[name] || []).push(fn); };
const queried = [];
global.window = { addEventListener: add, location: { pathname: "/notes" } };
global.document = {
  addEventListener: add,
  body: { addEventListener: add },
  querySelector: () => null,
  querySelectorAll: (selector) => { queried.push(selector); return []; },
  getElementById: () => null,
  contains: () => true,
  createElement: () => ({}),
};
eval(fs.readFileSync(process.argv[2], "utf8"));
const { createAutosaver, createNoticeWatcher, versionCheckUrl, makeSanitizer, restyle, styleOfPath, PURIFY_OPTIONS, NOTE_FORM_SELECTOR } =
  global.window.webNotes;

// ---- a manual clock -------------------------------------------------------------------------
function clock() {
  const state = { t: 0, timers: [], next: 1 };
  state.now = () => state.t;
  state.setTimer = (fn, ms) => { const id = state.next++; state.timers.push({ id, at: state.t + ms, fn }); return id; };
  state.clearTimer = (id) => { state.timers = state.timers.filter((x) => x.id !== id); };
  state.settle = () => new Promise((resolve) => setImmediate(resolve));
  state.advance = async (ms) => {
    const end = state.t + ms;
    for (;;) {
      const due = state.timers.filter((x) => x.at <= end).sort((a, b) => a.at - b.at)[0];
      if (!due) break;
      state.timers = state.timers.filter((x) => x.id !== due.id);
      state.t = due.at;
      due.fn();
      await state.settle();
    }
    state.t = end;
    await state.settle();
  };
  return state;
}

function saver(c, results) {
  const calls = [];
  const states = [];
  const s = createAutosaver({
    now: c.now, setTimer: c.setTimer, clearTimer: c.clearTimer,
    save: async () => { calls.push(c.t); return results.length ? results.shift() : { ok: true }; },
    onState: (x) => states.push(x),
  });
  return { s, calls, states };
}

// ---- a fake DOM for restyle -----------------------------------------------------------------
class Node_ {
  constructor(doc, name, type) { this.ownerDocument = doc; this.nodeName = name; this.nodeType = type; this.childNodes = []; this.parentNode = null; }
  get firstChild() { return this.childNodes[0] || null; }
  _detach() { if (this.parentNode) { this.parentNode.childNodes = this.parentNode.childNodes.filter((n) => n !== this); this.parentNode = null; } }
  appendChild(n) {
    if (n.nodeName === "#fragment") { for (const k of [...n.childNodes]) this.appendChild(k); return n; }
    n._detach(); n.parentNode = this; this.childNodes.push(n); return n;
  }
  replaceChild(n, old) {
    const at = this.childNodes.indexOf(old);
    const incoming = n.nodeName === "#fragment" ? [...n.childNodes] : [n];
    for (const k of incoming) k._detach();
    this.childNodes.splice(at, 1, ...incoming);
    for (const k of incoming) k.parentNode = this;
    old.parentNode = null;
    return old;
  }
  get text() { return this.childNodes.map((k) => (k.nodeType === 3 ? k.data : k.text)).join(""); }
}
const doc = {
  createElement: (tag) => new Node_(doc, tag.toUpperCase(), 1),
  createDocumentFragment: () => new Node_(doc, "#fragment", 11),
  text: (data) => { const n = new Node_(doc, "#text", 3); n.data = data; return n; },
};
function block(tag, text) { const n = doc.createElement(tag); n.appendChild(doc.text(text)); return n; }
function shape(frag) { return frag.childNodes.map((n) => n.nodeName + ":" + (n.nodeType === 3 ? n.data : n.text)); }

(async () => {
  const out = {};

  // 1. a pause of 5 s saves once
  let c = clock(); let { s, calls, states } = saver(c, []);
  s.changed(); await c.advance(4999); out.before_pause = calls.length;
  await c.advance(1); out.at_pause = calls.slice(); out.states_after_pause = states.slice();

  // 2. typing without a pause: still saved 15 s after the first change, then again
  c = clock(); ({ s, calls } = saver(c, []));
  for (let i = 0; i < 40; i++) { s.changed(); await c.advance(1000); }
  out.continuous = calls.slice();

  // 3. nothing changed: flush saves nothing
  c = clock(); ({ s, calls } = saver(c, []));
  await s.flush(); out.clean_flush = calls.length;

  // 4. blur saves at once, and the pause timer is not left behind
  c = clock(); ({ s, calls } = saver(c, []));
  s.changed(); await c.advance(1000); await s.flush(); await c.advance(10000);
  out.blur = calls.slice();

  // 5. a conflict stops autosaving
  c = clock(); ({ s, calls, states } = saver(c, [{ conflict: true }]));
  s.changed(); await c.advance(5000); s.changed(); await c.advance(60000);
  out.conflict = { calls: calls.slice(), halted: s.isHalted(), last: states[states.length - 1] };

  // 6. a failed save is tried again after a pause
  c = clock(); ({ s, calls, states } = saver(c, [{ ok: false }]));
  s.changed(); await c.advance(5000); out.after_error = calls.slice();
  await c.advance(5000); out.retried = calls.slice(); out.last_state = states[states.length - 1];

  // 7. typing during a save is saved afterwards
  c = clock(); calls = [];
  let release; const gate = new Promise((r) => { release = r; });
  let n = 0; const states7 = [];
  s = createAutosaver({ now: c.now, setTimer: c.setTimer, clearTimer: c.clearTimer, onState: (x) => states7.push(x),
    save: async () => { calls.push(c.t); n++; if (n === 1) await gate; return { ok: true }; } });
  s.changed(); await c.advance(5000); s.changed(); out.busy_while_saving = s.isDirty();
  release(); await c.settle(); await c.advance(5000);
  out.during_save = calls.slice();

  // restyle: paragraphs and list items become the chosen block
  const frag = doc.createDocumentFragment();
  frag.appendChild(block("DIV", "one"));
  const ul = doc.createElement("UL"); ul.appendChild(block("LI", "a")); ul.appendChild(block("LI", "b"));
  frag.appendChild(ul);
  frag.appendChild(doc.text("loose"));
  out.restyled = shape(restyle(frag, "h2"));
  const frag2 = doc.createDocumentFragment(); frag2.appendChild(block("H1", "Title"));
  out.to_body = shape(restyle(frag2, "div"));
  const frag3 = doc.createDocumentFragment(); frag3.appendChild(block("DIV", "code"));
  out.to_pre = shape(restyle(frag3, "pre"));

  // What Squire's cleaner is told, and where the page looks for a note form
  const calls8 = [];
  const fragment = { fragment: true };
  const imported = { imported: true };
  const sanitize = makeSanitizer(
    { sanitize: (html, options) => { calls8.push([html, options]); return html === "gone" ? null : fragment; } },
    { importNode: (node, deep) => (node === fragment && deep === true ? imported : null), createDocumentFragment: () => ({ empty: true }) },
  );
  out.sanitized = [sanitize("<b>x</b>"), sanitize("gone")];
  out.sanitize_options = calls8[0][1];
  out.sanitize_same_options = calls8.every((c) => c[1] === PURIFY_OPTIONS);
  queried.length = 0;
  for (const fn of listeners.DOMContentLoaded || []) fn();
  out.selector = NOTE_FORM_SELECTOR;
  out.queried = queried.slice();

  // The "changed elsewhere" bar of our own save goes once the save's response has been seen
  let held = 7; const server = 8; const asked = [];
  const bar = { hidden: false };
  const recheck = createNoticeWatcher({ notice: bar, isCurrent: async () => { asked.push(held); return held === server; } });
  await recheck();                        // the live event came first: the form still holds the old version
  out.bar_before_response = bar.hidden;
  held = 8; await recheck();              // the save returned: the form holds the saved version
  out.bar_after_response = bar.hidden;
  const other = { hidden: false };
  await createNoticeWatcher({ notice: other, isCurrent: async () => false })();   // someone else wrote
  out.bar_other_writer = other.hidden;
  const offline = { hidden: false };
  await createNoticeWatcher({ notice: offline, isCurrent: async () => { throw new Error("offline"); } })();
  out.bar_offline = offline.hidden;
  const idle = { hidden: true }; let idle_asked = 0;
  await createNoticeWatcher({ notice: idle, isCurrent: async () => { idle_asked++; return true; } })();
  out.idle_asked = idle_asked;           // no bar, no question
  out.asked = asked;

  // the check the open editor names (`data-live-check`) and asks (the watcher): the number it holds
  out.check_urls = [versionCheckUrl("/notes/n/7/check", "12"), versionCheckUrl("/notes/n/7/check", "1 2&x=3")];

  out.paths = ["BODY>DIV>H1", "BODY>DIV", "BODY>H3", "BODY>PRE", "DIV>UL>LI", "DIV>OL>LI", "DIV>UL.dashed>LI", "", "BODY>DIV>B"].map((p) => styleOfPath(p));
  console.log(JSON.stringify(out));
})();
