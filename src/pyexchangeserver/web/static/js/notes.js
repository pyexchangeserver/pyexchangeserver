// Notes: script of the Notes pages only (loaded by no other page).
// Plain script, no framework; every gesture is a thin layer over a
// plain POST. The jobs:
//   * the editor: load the vendored DOMPurify and Squire from this origin, turn the note's <div>
//     into a Squire editor, and drive it from the toolbar (the Aa menu: B/I/U/S, Title, Heading,
//     Subheading, Body, Monospaced, bulleted, dashed and numbered lists);
//   * autosave: after a 5 s pause in typing, at the latest 15 s after the first unsaved change, on
//     blur, when another note or a dialog is opened, and when the page is hidden; only when the
//     text changed; the change number goes with every save and a 409 shows "changed elsewhere";
//   * `data-live-editing` on the form while there is anything unsaved, so a live refresh never
//     replaces the text, and with it `data-live-check`: the note's check URL with the change number
//     the form holds (live.js shows its "changed elsewhere" bar only when the check says this note
//     changed, not for any other change of the mailbox; a bar that only echoes our own save is
//     hidden again, also when the live event arrives before the save's response);
//   * pasted or dropped HTML is cleaned by Squire through DOMPurify; the options here drop data-*
//     attributes, ids, names and form controls, so a paste can never bring a second note form
//     (with its own save and discard URLs) into the editor;
//   * keep the list fresh after our own save, and highlight the open note's row;
//   * move to another folder (saves first, then follows the note to its new address) and discard
//     a new note that was left empty.
(function () {
  "use strict";

  const PAUSE_MS = 5000;
  const MAX_MS = 15000;

  // ---- autosave schedule (pure: clock, timers and the save call are passed in) ----------------

  function createAutosaver(options) {
    const pauseMs = options.pauseMs || PAUSE_MS;
    const maxMs = options.maxMs || MAX_MS;
    const now = options.now;
    const setTimer = options.setTimer;
    const clearTimer = options.clearTimer;
    const save = options.save;
    const onState = options.onState || function () {};
    let dirty = false;
    let firstDirtyAt = 0;
    let timer = null;
    let running = null;
    let halted = false;

    function schedule() {
      if (timer !== null) {
        clearTimer(timer);
      }
      const wait = Math.max(0, Math.min(pauseMs, firstDirtyAt + maxMs - now()));
      timer = setTimer(run, wait);
    }

    async function run() {
      timer = null;
      if (halted) {
        return null;
      }
      if (running) {
        return running;
      }
      if (!dirty) {
        return null;
      }
      dirty = false;
      firstDirtyAt = 0;
      onState("saving");
      running = (async () => {
        let result;
        try {
          result = await save();
        } catch (error) {
          result = { ok: false };
        }
        if (result && result.conflict) {
          halted = true;
          dirty = true;
          onState("conflict");
        } else if (!result || !result.ok) {
          // not saved (offline, a server fault): keep the text dirty and try again after a pause
          if (!dirty) {
            dirty = true;
            firstDirtyAt = now();
          }
          onState("error");
          schedule();
        } else {
          onState(dirty ? "dirty" : "saved");
          if (dirty) {
            schedule();
          }
        }
        return result;
      })();
      try {
        return await running;
      } finally {
        running = null;
      }
    }

    return {
      // the text changed
      changed() {
        if (halted) {
          return;
        }
        if (!dirty) {
          dirty = true;
          firstDirtyAt = now();
        }
        onState("dirty");
        schedule();
      },
      // save now if there is anything to save (blur, leaving)
      flush() {
        if (timer !== null) {
          clearTimer(timer);
          timer = null;
        }
        if (running) {
          return running.then(() => (dirty ? run() : null));
        }
        return run();
      },
      isDirty() {
        return dirty || running !== null;
      },
      isHalted() {
        return halted;
      },
    };
  }

  // ---- paragraph styles (the Aa menu): the blocks Squire hands to modifyBlocks --------------

  const BLOCK_NAME = /^(DIV|P|H[1-6]|PRE|BLOCKQUOTE)$/;

  function renamed(node, tag) {
    const element = node.ownerDocument.createElement(tag);
    while (node.firstChild) {
      element.appendChild(node.firstChild);
    }
    return element;
  }

  // The blocks of `frag` as `tag` blocks (a list item becomes a block of its own).
  function restyle(frag, tag) {
    const upper = tag.toUpperCase();
    for (const node of Array.from(frag.childNodes)) {
      if (node.nodeType !== 1) {
        continue;
      }
      if (node.nodeName === "UL" || node.nodeName === "OL") {
        const items = Array.from(node.childNodes).filter((child) => child.nodeName === "LI");
        const holder = node.ownerDocument.createDocumentFragment();
        for (const item of items) {
          holder.appendChild(renamed(item, upper));
        }
        frag.replaceChild(holder, node);
      } else if (BLOCK_NAME.test(node.nodeName)) {
        frag.replaceChild(renamed(node, upper), node);
      }
    }
    return frag;
  }

  // What the cursor is in, from Squire's path string ("BODY>DIV>H1", "DIV>UL.dashed>LI").
  function styleOfPath(path) {
    const text = String(path || "");
    if (/UL[^>]*\.dashed/.test(text)) {
      return { block: null, list: "dash" };
    }
    if (/(^|>)UL(\.|>|$)/.test(text) || /(^|>)UL$/.test(text)) {
      return { block: null, list: "ul" };
    }
    if (/(^|>)OL(\.|>|$)/.test(text)) {
      return { block: null, list: "ol" };
    }
    for (const tag of ["H1", "H2", "H3", "PRE"]) {
      if (new RegExp("(^|>)" + tag + "(\\.|>|$)").test(text)) {
        return { block: tag.toLowerCase(), list: null };
      }
    }
    return { block: "div", list: null };
  }

  const INLINE = {
    bold: ["B", "removeBold"],
    italic: ["I", "removeItalic"],
    underline: ["U", "removeUnderline"],
    strikethrough: ["S", "removeStrikethrough"],
  };

  // ---- cleaning what is pasted into the editor ----------------------------------------------------

  // Squire's own cleaner is DOMPurify with these first five options. DOMPurify's defaults also keep
  // data-* attributes, ids, names and form controls, so HTML pasted from a web page could put a
  // `<form data-note-form data-save-url=...>` into the editor, and the page script would start it
  // as a note form: autosave and discard POST (with the CSRF header) to any path it names.
  const PURIFY_OPTIONS = {
    ALLOW_UNKNOWN_PROTOCOLS: true,
    WHOLE_DOCUMENT: false,
    RETURN_DOM: true,
    RETURN_DOM_FRAGMENT: true,
    FORCE_BODY: false,
    ALLOW_DATA_ATTR: false,
    FORBID_ATTR: ["id", "name"],
    FORBID_TAGS: ["form", "input", "button", "select", "textarea"],
  };

  // Squire's `sanitizeToDOMFragment` option: HTML in, a fragment of this document out.
  function makeSanitizer(purify, doc) {
    return function sanitizeToDOMFragment(html) {
      const cleaned = purify.sanitize(html, PURIFY_OPTIONS);
      return cleaned ? doc.importNode(cleaned, true) : doc.createDocumentFragment();
    };
  }

  // The one real note form: the editor pane's own form, never anything inside the editor.
  const NOTE_FORM_SELECTOR = "#pane-detail > #note-live > form[data-note-form]:not([data-ready])";

  // ---- the editor on a page ----------------------------------------------------------------

  let current = null; // { form, editor, saver, discard }
  let libraries = null;
  let leaving = false; // the page is going away: saves must outlive it (fetch keepalive)

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const element = document.createElement("script");
      element.src = src;
      element.onload = resolve;
      element.onerror = reject;
      document.head.appendChild(element);
    });
  }

  function loadLibraries(form) {
    if (!libraries) {
      libraries = loadScript(form.dataset.purify).then(() => loadScript(form.dataset.squire));
    }
    return libraries;
  }

  function csrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") : "";
  }

  function paneOf(form) {
    return form.closest("#note-live");
  }

  function refreshList() {
    const list = document.getElementById("notes-live");
    if (list && window.htmx) {
      window.htmx.trigger(list, "sse:changed");
    }
  }

  async function post(url, fields, keepalive) {
    const body = new URLSearchParams(fields);
    return fetch(url, {
      method: "POST",
      headers: { "X-CSRF-Token": csrfToken(), "Content-Type": "application/x-www-form-urlencoded" },
      body,
      credentials: "same-origin",
      keepalive: Boolean(keepalive) && body.toString().length < 60000,
    });
  }

  function setStatus(form, text) {
    const status = form.querySelector("[data-note-status]");
    if (status) {
      status.textContent = text;
    }
  }

  function markOpenRow() {
    const match = /^\/notes\/n\/(\d+)/.exec(window.location.pathname);
    const open = match ? match[1] : null;
    for (const row of document.querySelectorAll(".note-row[data-mid]")) {
      if (open !== null && row.dataset.mid === open) {
        row.setAttribute("aria-current", "true");
      } else {
        row.removeAttribute("aria-current");
      }
    }
  }

  // The note's check (`GET .../check?cn=`): 204 while the note still has the change number `cn`,
  // else 200 with "changed" or "gone".
  function versionCheckUrl(base, cn) {
    return base + "?cn=" + encodeURIComponent(cn);
  }

  // A live refresh that only echoes our own save is not "changed elsewhere": ask whether the note
  // is still the version we hold (`options.isCurrent()`), and hide the bar when it is. The check
  // runs when the bar appears AND again when a save has returned: the live event for our own save
  // can arrive before the save's response, while the form still holds the old change number, and
  // that first check then finds a newer version and leaves the bar up (inviting a Reload that
  // would throw the edit away).
  function createNoticeWatcher(options) {
    const notice = options.notice;
    return async function recheck() {
      if (notice.hidden) {
        return;
      }
      let isCurrent = false;
      try {
        isCurrent = await options.isCurrent();
      } catch (error) {
        // offline: the bar stays
      }
      if (isCurrent) {
        notice.hidden = true;
      }
    };
  }

  // Returns the function that re-runs the check (the save calls it), or null without a bar.
  function watchNotice(form) {
    const pane = paneOf(form);
    const notice = pane && pane.querySelector("[data-changed-elsewhere]");
    if (!notice) {
      return null;
    }
    const recheck = createNoticeWatcher({
      notice,
      isCurrent: async () => {
        if (!current || current.form !== form) {
          return false;
        }
        const url = versionCheckUrl(form.dataset.checkUrl, form.querySelector("#note-cn").value);
        const response = await fetch(url, { credentials: "same-origin", cache: "no-store" });
        return response.status === 204;
      },
    });
    if (typeof MutationObserver !== "undefined") {
      new MutationObserver(recheck).observe(notice, { attributes: true, attributeFilter: ["hidden"] });
    }
    return recheck;
  }

  async function initEditor(form) {
    form.dataset.ready = "1";
    const root = form.querySelector("[data-note-editor]");
    try {
      await loadLibraries(form);
    } catch (error) {
      setStatus(form, "The editor could not be loaded.");
      return;
    }
    if (!document.contains(form)) {
      return;
    }
    if (current && current.editor && current.form !== form) {
      try {
        current.editor.destroy();
      } catch (error) {
        // the old pane is gone already
      }
    }
    // Squire empties the element it is given, so the note is taken out first and put back through
    // its (stricter) cleaner.
    const initialHtml = root.innerHTML;
    const editor = new window.Squire(root, {
      blockTag: "DIV",
      sanitizeToDOMFragment: makeSanitizer(window.DOMPurify, document),
    });
    editor.setHTML(initialHtml);
    root.classList.toggle("note-blank", !root.textContent);
    root.removeAttribute("aria-readonly");
    const saveButton = form.querySelector("[data-note-save]");
    setStatus(form, "Autosave on");
    const cnInput = form.querySelector("#note-cn");
    let savedHtml = editor.getHTML();
    let recheckNotice = null;

    // Unsaved text: the live refresh must not replace it, and shows the "changed elsewhere" bar
    // only for a change of this note, as the check says (against the version the form holds now).
    function markEditing() {
      form.setAttribute("data-live-editing", "");
      form.setAttribute("data-live-check", versionCheckUrl(form.dataset.checkUrl, cnInput.value));
    }

    const saver = createAutosaver({
      now: () => Date.now(),
      setTimer: (fn, ms) => setTimeout(fn, ms),
      clearTimer: (id) => clearTimeout(id),
      save: async () => {
        const html = editor.getHTML();
        let response;
        try {
          response = await post(form.dataset.saveUrl, { cn: cnInput.value, html }, leaving);
        } catch (error) {
          return { ok: false };
        }
        if (response.status === 409) {
          return { conflict: true };
        }
        if (!response.ok) {
          return { ok: false };
        }
        const data = await response.json();
        cnInput.value = String(data.cn);
        if (form.hasAttribute("data-live-editing")) {
          markEditing(); // a live event from now on is asked about the version just saved
        }
        savedHtml = html;
        const stamp = form.querySelector("[data-note-stamp]");
        if (stamp && data.stamp) {
          stamp.textContent = data.stamp;
        }
        const pane = paneOf(form);
        if (pane) {
          pane.setAttribute("data-watermark", String(data.watermark));
        }
        if (recheckNotice) {
          recheckNotice(); // the bar may be our own save's echo, which came before this response
        }
        refreshList();
        return { ok: true };
      },
      onState: (state) => {
        if (state === "dirty" || state === "saving" || state === "error") {
          markEditing();
        } else if (state === "saved") {
          form.removeAttribute("data-live-editing");
          form.removeAttribute("data-live-check");
        }
        form.dataset.saveState = state;
        saveButton.hidden = state !== "dirty" && state !== "error";
        const words = {
          dirty: "Unsaved changes",
          saving: "Saving\u2026",
          saved: "Saved",
          error: "Not saved \u2013 trying again",
          conflict: "This note changed somewhere else.",
        };
        setStatus(form, words[state] || "");
        if (state === "conflict") {
          const notice = form.closest("#note-live").querySelector("[data-changed-elsewhere]");
          if (notice) {
            notice.hidden = false;
          }
        }
      },
    });

    function check() {
      root.classList.toggle("note-blank", !root.textContent);
      if (editor.getHTML() !== savedHtml) {
        saver.changed();
      }
    }

    function updateMenus() {
      const style = styleOfPath(editor.getPath());
      for (const item of form.querySelectorAll("[data-block]")) {
        if (item.dataset.block === style.block) {
          item.setAttribute("aria-current", "true");
        } else {
          item.removeAttribute("aria-current");
        }
      }
      for (const item of form.querySelectorAll("[data-list]")) {
        if (item.dataset.list === style.list) {
          item.setAttribute("aria-current", "true");
        } else {
          item.removeAttribute("aria-current");
        }
      }
      for (const button of form.querySelectorAll("[data-format]")) {
        const entry = INLINE[button.dataset.format];
        button.setAttribute("aria-pressed", entry && editor.hasFormat(entry[0]) ? "true" : "false");
      }
    }

    editor.addEventListener("input", check);
    editor.addEventListener("pathChange", updateMenus);
    editor.addEventListener("blur", () => saver.flush());
    saveButton.addEventListener("click", () => saver.flush());
    root.addEventListener("keydown", (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        saver.flush();
      }
    });
    updateMenus();
    for (const menu of form.querySelectorAll("details.format-menu")) {
      menu.addEventListener("toggle", updateMenus);
    }

    form.addEventListener("mousedown", (event) => {
      // the toolbar must not take the selection away from the text
      if (event.target.closest && event.target.closest(".note-toolbar, [data-note-save]") && !event.target.closest("input")) {
        event.preventDefault();
      }
    });

    form.addEventListener("click", async (event) => {
      const target = event.target.closest ? event.target : null;
      if (!target) {
        return;
      }
      const format = target.closest("[data-format]");
      const block = target.closest("[data-block]");
      const list = target.closest("[data-list]");
      const move = target.closest("[data-move-fid]");
      if (format) {
        const entry = INLINE[format.dataset.format];
        if (entry) {
          if (editor.hasFormat(entry[0])) {
            editor[entry[1]]();
          } else {
            editor[format.dataset.format]();
          }
        }
      } else if (block) {
        editor.modifyBlocks((frag) => restyle(frag, block.dataset.block));
        closeMenu(block);
      } else if (list) {
        applyList(editor, list.dataset.list, styleOfPath(editor.getPath()).list);
        closeMenu(list);
      } else if (move) {
        event.preventDefault();
        await moveTo(form, saver, Number(move.dataset.moveFid));
        return;
      } else {
        return;
      }
      editor.focus();
      check();
      updateMenus();
    });

    current = { form, editor, saver, discard: () => discardIfEmpty(form, root) };
    recheckNotice = watchNotice(form);
    if (form.dataset.new === "1") {
      editor.focus();
      editor.moveCursorToStart();
    }
  }

  function closeMenu(inside) {
    const menu = inside.closest("details.menu");
    if (menu) {
      menu.removeAttribute("open");
    }
  }

  function applyList(editor, kind, active) {
    if (active === kind) {
      editor.removeList();
      return;
    }
    if (active) {
      editor.removeList();
    }
    if (kind === "ol") {
      editor.makeOrderedList();
      return;
    }
    editor.makeUnorderedList();
    if (kind === "dash") {
      const selection = window.getSelection();
      let node = selection && selection.anchorNode;
      while (node && node.nodeName !== "UL") {
        node = node.parentNode;
      }
      if (node) {
        node.classList.add("dashed");
      }
    }
  }

  // Save, then follow the note to its new folder (a move gives it a new address).
  async function moveTo(form, saver, fid) {
    await saver.flush();
    if (saver.isHalted()) {
      return;
    }
    const scope = new URL(form.dataset.listUrl, window.location.origin).searchParams;
    const fields = { fid: String(fid), folder: scope.get("folder") || "all", q: scope.get("q") || "" };
    const response = await post(form.dataset.moveUrl, fields, false);
    if (response.ok) {
      const data = await response.json();
      window.location.href = data.url;
    } else {
      setStatus(form, "The note could not be moved.");
    }
  }

  // A new note nobody wrote in is removed when the user goes elsewhere.
  function discardIfEmpty(form, root) {
    if (root.textContent.trim() === "") {
      post(form.dataset.discardUrl, {}, true).then(refreshList, () => {});
    }
  }

  function leave() {
    if (current && document.contains(current.form)) {
      current.saver.flush();
      current.discard();
    }
  }

  // ---- page-wide wiring ---------------------------------------------------------------------

  function scan() {
    for (const form of document.querySelectorAll(NOTE_FORM_SELECTOR)) {
      initEditor(form);
    }
  }

  document.addEventListener("htmx:load", scan);
  document.addEventListener("DOMContentLoaded", () => {
    scan();
    markOpenRow();
  });

  // Opening another note or a dialog saves this one first.
  document.addEventListener("htmx:beforeRequest", (event) => {
    const target = event.detail && event.detail.target;
    if (target && (target.id === "pane-detail" || target.id === "dialog-slot") && current) {
      if (target.id === "pane-detail") {
        leave();
      } else {
        current.saver.flush();
      }
    }
  });

  window.addEventListener("pagehide", () => {
    leaving = true;
    leave();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden" && current && document.contains(current.form)) {
      leaving = true;
      current.saver.flush();
      leaving = false;
    }
  });
  document.body.addEventListener("notes-changed", refreshList);
  document.addEventListener("htmx:afterSettle", markOpenRow);
  window.addEventListener("popstate", markOpenRow);
  document.addEventListener("click", (event) => {
    const row = event.target.closest && event.target.closest(".note-row[data-mid]");
    if (row) {
      for (const other of document.querySelectorAll(".note-row[aria-current]")) {
        other.removeAttribute("aria-current");
      }
      row.setAttribute("aria-current", "true");
    }
  });

  window.webNotes = {
    createAutosaver,
    createNoticeWatcher,
    versionCheckUrl,
    makeSanitizer,
    restyle,
    styleOfPath,
    PURIFY_OPTIONS,
    NOTE_FORM_SELECTOR,
  };
})();
