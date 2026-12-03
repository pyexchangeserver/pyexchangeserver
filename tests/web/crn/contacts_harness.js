const fs = require("fs");
const config = JSON.parse(process.argv[1]);
const listeners = { document: {}, body: {}, window: {} };
const add = (where) => (name, fn) => { (listeners[where][name] = listeners[where][name] || []).push(fn); };
const log = { draws: [], canvases: [], alerts: [] };
function stubCanvas() {
  const canvas = {
    width: 0, height: 0,
    getContext: () => ({ fillStyle: "", fillRect() {}, drawImage: (...args) => log.draws.push(args) }),
    toDataURL: (type, quality) =>
      "data:" + type + ";base64," + "A".repeat(Math.round(canvas.width * canvas.height * quality * config.density)),
  };
  log.canvases.push(canvas);
  return canvas;
}
const extra = {};
const action = { value: "keep" };
const data = { value: "" };
const preview = { tagName: "SPAN", replaced: null, replaceWith(node) { this.replaced = node; } };
const form = {
  classList: { _s: new Set(), add(c) { this._s.add(c); }, remove(c) { this._s.delete(c); }, contains(c) { return this._s.has(c); } },
  querySelector: (s) => ({ "[data-photo-action]": action, "[data-photo-data]": data, "[data-photo-preview]": preview,
    "[data-selection-bar]": bar, })[s] || null,
  querySelectorAll: (s) => (s === ".contact-check" ? boxes : s === ".contact-check:checked" ? boxes.filter((b) => b.checked) : []),
};
const count = { textContent: "" };
const needs = [{ disabled: true }, { disabled: true }];
const bar = { hidden: true, querySelector: () => count, querySelectorAll: (s) => (s === "[data-selection-needs]" ? needs : []) };
const boxes = [{ checked: false, value: "11" }, { checked: false, value: "12" }, { checked: false, value: "13" }];
global.window = { createImageBitmap: async () => ({ width: 800, height: 600 }), alert: (m) => log.alerts.push(m),
  location: { pathname: "/contacts" }, addEventListener: add("window"), htmx: null };
global.document = { addEventListener: add("document"), body: { addEventListener: add("body") },
  createElement: (tag) => (tag === "canvas" ? stubCanvas() : { setAttribute() {} }),
  getElementById: (id) => (id === "contacts-selection" ? form : null),
  querySelectorAll: (s) => (s === "#contacts-selection .contact-check:checked" ? boxes.filter((b) => b.checked) : []) };
eval(fs.readFileSync(process.argv[2], "utf8"));
(async () => {
  if (config.scenario === "photo") {
    const input = { matches: (s) => s === "[data-photo-input]", files: [{}], value: "x", closest: () => form };
    for (const fn of listeners.document.change || []) await fn({ target: input });
  } else {
    const trigger = { closest: (s) => (s === "[data-select-all]" ? {} : null) };
    const clear = { closest: (s) => (s === "[data-selection-clear]" ? {} : null) };
    const box = { matches: (s) => s === ".contact-check" };
    const sent = (id) => {
      const formData = { fields: [], append(name, value) { this.fields.push([name, value]); } };
      for (const fn of listeners.document.formdata || []) fn({ target: { id }, formData });
      return formData.fields;
    };
    if (config.scenario === "select") {
      for (const fn of listeners.document.click || []) fn({ target: trigger });
    } else if (config.scenario === "export") {
      for (const fn of listeners.document.click || []) fn({ target: trigger });
      boxes[1].checked = false;
      for (const fn of listeners.document.change || []) fn({ target: box });
      extra.needs_after_uncheck = needs.map((b) => b.disabled);
      extra.exported = sent("contacts-export");
      extra.other_form = sent("some-other-form");
      for (const fn of listeners.document.click || []) fn({ target: clear });
      extra.needs_after_clear = needs.map((b) => b.disabled);
      extra.exported_after_clear = sent("contacts-export");
    }
    extra.needs_after_select = needs.map((b) => b.disabled);
  }
  console.log(JSON.stringify({ action: action.value, length: data.value.length, log: { ...log, canvases: log.canvases.map((c) => [c.width, c.height]) },
    bar: bar.hidden, count: count.textContent, selecting: form.classList.contains("selecting"),
    checked: boxes.map((b) => b.checked), replaced: !!preview.replaced, ...extra }));
})();
