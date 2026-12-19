const fs = require("fs");
const config = JSON.parse(process.argv[1]);
const listeners = { document: {}, body: {} };
const add = (where) => (name, fn) => { (listeners[where][name] = listeners[where][name] || []).push(fn); };
const triggered = [];
const input = { value: "milk", focused: false, focus() { this.focused = true; } };
const quickForm = {
  matches: (s) => s === "[data-quick-add]",
  querySelector: () => input,
};
const dateRows = { hidden: true };
const timeInput = { hidden: true };
const slot = { cleared: false, replaceChildren() { this.cleared = true; } };
global.window = { htmx: { trigger: (el, name) => triggered.push([el.id, name]) } };
global.document = {
  addEventListener: add("document"),
  body: { addEventListener: add("body") },
  getElementById: (id) => (id === "reminders-live" ? { id } : id === "reminder-popover" ? slot : null),
  querySelector: (s) => (s === "[data-quick-add] input[name=title]" ? input : null),
  querySelectorAll: (s) => (s === '[data-toggle-target="reminder-date"]' ? [dateRows] : s === '[data-toggle-target="reminder-time"]' ? [timeInput] : []),
};
eval(fs.readFileSync(process.argv[2], "utf8"));
const out = {};
for (const fn of listeners.body["reminders-changed"] || []) fn({});
out.triggered = triggered;
for (const fn of listeners.document["htmx:afterRequest"] || []) fn({ target: quickForm, detail: { successful: true } });
out.quick = { value: input.value, focused: input.focused };
input.value = "eggs";
for (const fn of listeners.document["htmx:afterRequest"] || []) {
  fn({ target: quickForm, detail: { successful: true, xhr: { status: 422 } } });
}
out.rejected = input.value;
const box = { matches: (s) => s === "[data-toggle]", dataset: { toggle: "reminder-date" }, checked: true };
for (const fn of listeners.document.change || []) fn({ target: box });
out.shown = dateRows.hidden;
box.checked = false;
for (const fn of listeners.document.change || []) fn({ target: box });
out.hidden = dateRows.hidden;
const close = { closest: (s) => (s === "[data-popover-close]" ? {} : null) };
for (const fn of listeners.document.click || []) fn({ target: close });
out.closed = slot.cleared;
console.log(JSON.stringify(out));
