// Mail: script of the Mail pages only (loaded by no other page). Plain
// script, no framework; every gesture is a thin layer over a plain POST or GET the server answers
// without a browser.
(function () {
  "use strict";

  const BASE_TITLE = /^\(\d+\)\s+/;

  function csrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.content : "";
  }

  // ---- the unread count in the tab title ---------------------------------------------------

  function updateTitle() {
    const sidebar = document.querySelector("[data-inbox-unread]");
    if (!sidebar) {
      return;
    }
    const unread = parseInt(sidebar.getAttribute("data-inbox-unread") || "0", 10);
    const base = document.title.replace(BASE_TITLE, "");
    document.title = unread > 0 ? "(" + unread + ") " + base : base;
  }

  // ---- mark read after the message is shown (the GET never does it) ----------------------

  let markTimer = null;

  function scheduleMarkRead(scope) {
    const reader = (scope || document).querySelector(".reader[data-mark-read]");
    if (!reader) {
      return;
    }
    const url = reader.getAttribute("data-mark-read");
    const delay = parseInt(reader.getAttribute("data-mark-delay") || "0", 10);
    const conversation = reader.getAttribute("data-mark-conversation") === "1" ? "1" : "0";
    const mid = reader.getAttribute("data-mid");
    window.clearTimeout(markTimer);
    markTimer = window.setTimeout(() => {
      if (!document.contains(reader) || !reader.hasAttribute("data-mark-read")) {
        return;
      }
      reader.removeAttribute("data-mark-read");
      fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-CSRF-Token": csrfToken(),
        },
        body: new URLSearchParams({ read: "1", conversation: conversation }).toString(),
      })
        .then((response) => {
          if (response.status === 204) {
            const row = document.querySelector('.mail-row[data-mid="' + mid + '"]');
            if (row) {
              row.classList.remove("is-unread");
            }
          }
        })
        .catch(() => {});
    }, delay);
  }

  // ---- the open row stays marked through list refreshes ---------------------------------

  function openMid() {
    const reader = document.querySelector(".reader[data-mid]");
    return reader ? reader.getAttribute("data-mid") : null;
  }

  function markOpenRow() {
    const mid = openMid();
    for (const row of document.querySelectorAll(".mail-row")) {
      if (mid !== null && row.getAttribute("data-mid") === mid) {
        row.setAttribute("aria-current", "true");
      } else {
        row.removeAttribute("aria-current");
      }
    }
  }

  // ---- multi-select (Shift / Cmd or Ctrl); the actions come next ----------------

  const selected = new Set();
  let anchor = null;

  // The selection belongs to the list it was made in (the folder, the search). It used to survive
  // a change of folder, so Trash / Move / Junk and Delete acted on up to 500 messages of the
  // previous folder that were no longer on screen. A refresh of the same list (the
  // live update, "load more") keeps its selection; any other page, or another list, clears it.
  let listKey = null;

  function listIdentity() {
    const header = document.querySelector("[data-select-params]");
    return header ? header.getAttribute("data-select-params") : "";
  }

  function forgetSelectionOfAnotherList() {
    const key = listIdentity();
    if (key !== listKey) {
      listKey = key;
      selected.clear();
      anchor = null;
    }
  }

  function paintSelection() {
    for (const row of document.querySelectorAll(".mail-row")) {
      const on = selected.has(row.getAttribute("data-mid"));
      row.classList.toggle("is-selected", on);
      const pick = row.nextElementSibling;
      if (pick && pick.hasAttribute("data-mail-pick")) {
        pick.setAttribute("aria-pressed", String(on));
      }
    }
    syncSelection();
  }

  document.addEventListener(
    "click",
    (event) => {
      if (!event.target.closest) {
        return;
      }
      if (event.target.closest(".mail-selection [data-clear-selection]")) {
        selected.clear();
        paintSelection();
        return;
      }
      const pick = event.target.closest(".mail-row-item > [data-mail-pick]");
      const row = pick ? pick.previousElementSibling : event.target.closest(".mail-row");
      if (!row) {
        return;
      }
      const mid = row.getAttribute("data-mid");
      if (event.shiftKey && anchor !== null) {
        event.preventDefault();
        event.stopPropagation();
        const rows = Array.from(document.querySelectorAll(".mail-row"));
        const from = rows.findIndex((r) => r.getAttribute("data-mid") === anchor);
        const to = rows.indexOf(row);
        selected.clear();
        for (const r of rows.slice(Math.min(from, to), Math.max(from, to) + 1)) {
          selected.add(r.getAttribute("data-mid"));
        }
        paintSelection();
      } else if (pick || event.metaKey || event.ctrlKey) {
        event.preventDefault();
        event.stopPropagation();
        if (selected.has(mid)) {
          selected.delete(mid);
        } else {
          selected.add(mid);
        }
        anchor = mid;
        paintSelection();
      } else {
        selected.clear();
        anchor = mid;
        paintSelection();
        for (const other of document.querySelectorAll(".mail-row[aria-current]")) {
          other.removeAttribute("aria-current");
        }
        row.setAttribute("aria-current", "true");
      }
    },
    true,
  );

  // ---- requests: loaded rows survive a list refresh; actions take the selection --------------

  let lastActionMids = "";

  function selectionMids() {
    return Array.from(selected);
  }

  document.addEventListener("htmx:configRequest", (event) => {
    const elt = event.detail.elt;
    const params = event.detail.parameters;
    if (!elt || !params) {
      return;
    }
    if (elt.id === "mail-list") {
      const rows = elt.querySelectorAll(".mail-row").length;
      if (rows > 50) {
        params.limit = String(Math.min(rows, 400));
      }
      return;
    }
    if (!elt.closest) {
      return;
    }
    const inContextMenu = !!elt.closest("#mail-context-menu");
    const actionForm = elt.matches("form.mail-action") ? elt : elt.closest("form.mail-action");
    if (actionForm) {
      // The context menu and a dialog name their messages themselves; every other control acts
      // on the multi-selection when there is one, else on what it was rendered for.
      const explicit = inContextMenu || actionForm.hasAttribute("data-explicit-mids");
      if (!explicit && selected.size > 0 && "mids" in params) {
        params.mids = selectionMids().join(",");
      }
      lastActionMids = String(params.mids || "");
    } else if (elt.hasAttribute("data-mail-dialog") && !inContextMenu && selected.size > 0) {
      // A dialog link (Move..., delete for good): the selection replaces the ids in its address.
      const ids = encodeURIComponent(selectionMids().join(","));
      const path = String(event.detail.path || "");
      event.detail.path = /([?&])mids=[^&]*/.test(path)
        ? path.replace(/([?&])mids=[^&]*/, "$1mids=" + ids)
        : path + (path.includes("?") ? "&" : "?") + "mids=" + ids;
    }
  });

  // ---- search keeps its focus across the swap -------------------------------------------

  let searchWasFocused = false;

  document.addEventListener("htmx:beforeRequest", (event) => {
    const elt = event.detail.elt;
    searchWasFocused = !!(elt && elt.classList && elt.classList.contains("mail-search"));
  });

  function refocusSearch() {
    if (!searchWasFocused) {
      return;
    }
    searchWasFocused = false;
    const field = document.querySelector('[data-shortcut-target="search"]');
    if (field) {
      field.focus();
      const end = field.value.length;
      field.setSelectionRange(end, end);
    }
  }

  // ---- events the server sends --------------------------------------------------------------

  document.addEventListener("mail-remote-allowed", (event) => {
    const mid = event.detail && event.detail.mid;
    const frame = document.querySelector('iframe[name="mail-body-' + mid + '"]');
    if (frame) {
      frame.src = "/mail/message/" + mid + "/body";
    }
    const bar = document.querySelector('[data-remote-bar="' + mid + '"]');
    if (bar) {
      bar.remove();
    }
  });

  document.addEventListener("invitation-answered", (event) => {
    const target = event.target;
    const bar = target && target.closest ? target.closest(".invite-bar") : null;
    if (bar) {
      bar.textContent = "Response sent.";
    }
  });

  document.addEventListener("click", (event) => {
    const load = event.target.closest ? event.target.closest("[data-remote-load]") : null;
    if (load) {
      const bar = load.closest("[data-remote-bar]");
      if (bar) {
        window.setTimeout(() => bar.remove(), 0);
      }
    }
  });

  // ---- keyboard shortcuts --------------------------------------------------------------------
  // c compose, r reply, Shift+r reply all, f forward, Delete / Backspace delete, up / down move,
  // Esc close, / search. Each one clicks the control carrying data-shortcut="<name>" when the page
  // has it, so a shortcut exists exactly when its button does.

  function press(name) {
    const control = document.querySelector('[data-shortcut="' + name + '"]');
    if (!control) {
      return false;
    }
    if (control.getAttribute && control.getAttribute("aria-disabled") === "true") {
      return false; // a control that is switched off has no shortcut
    }
    control.click();
    return true;
  }

  function move(step) {
    const rows = Array.from(document.querySelectorAll(".mail-row"));
    if (rows.length === 0) {
      return;
    }
    const current = rows.findIndex((row) => row.hasAttribute("aria-current"));
    const next = current === -1 ? (step > 0 ? 0 : rows.length - 1) : current + step;
    if (next < 0 || next >= rows.length) {
      return;
    }
    rows[next].scrollIntoView({ block: "nearest" });
    rows[next].click();
  }

  document.addEventListener("keydown", (event) => {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) {
      return;
    }
    const target = event.target;
    const typing =
      target && target.closest && target.closest("input, textarea, select, [contenteditable]");
    if (typing) {
      if (event.key === "Escape" && target.matches('[data-shortcut-target="search"]')) {
        target.blur();
      }
      return;
    }
    // A message being written, or a dialog, owns the keyboard: focus on its buttons (or on the
    // page after a chip's x removed the focused button) is not "no message open", and Backspace
    // there must not trash the message behind it.
    if (
      (target && target.closest && target.closest("#compose, [role=dialog], [role=alertdialog]")) ||
      document.querySelector("#compose, .dialog-backdrop") ||
      document.querySelector(".sheet-backdrop")
    ) {
      return;
    }
    let handled = false;
    switch (event.key) {
      case "c":
        handled = press("compose");
        break;
      case "r":
        handled = press("reply");
        break;
      case "R":
        handled = press("replyall");
        break;
      case "f":
        handled = press("forward");
        break;
      case "Delete":
      case "Backspace":
        handled = press(selected.size ? "delete-selected" : "delete");
        break;
      case "ArrowDown":
        move(1);
        handled = true;
        break;
      case "ArrowUp":
        move(-1);
        handled = true;
        break;
      case "Escape":
        if (selected.size) {
          selected.clear();
          paintSelection();
          handled = true;
        } else {
          handled = press("close");
        }
        break;
      case "/": {
        const field = document.querySelector('[data-shortcut-target="search"]');
        if (field) {
          if (selected.size) {
            selected.clear();
            paintSelection();
          }
          field.focus();
          handled = true;
        }
        break;
      }
      default:
        break;
    }
    if (handled) {
      event.preventDefault();
    }
  });

  // ---- toast with Undo --------------------------------------------------------------------

  let toastTimer = null;

  function removeToast() {
    window.clearTimeout(toastTimer);
    for (const old of document.querySelectorAll(".mail-toast")) {
      old.remove();
    }
  }

  function showToast(text, undo) {
    removeToast();
    const box = document.createElement("div");
    box.className = "mail-toast";
    box.setAttribute("role", "status");
    const label = document.createElement("span");
    label.textContent = text;
    box.appendChild(label);
    if (undo) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "mail-toast-undo";
      button.textContent = "Undo";
      button.addEventListener("click", () => {
        removeToast();
        // ``undo`` is the id the server gave the action: it keeps what the action moved.
        postAction("undo", { undo: undo }).then((response) => {
          if (response && response.ok) {
            refreshPanes();
          }
        });
      });
      box.appendChild(button);
    }
    document.body.appendChild(box);
    toastTimer = window.setTimeout(removeToast, 5000);
  }

  function postAction(action, params) {
    return fetch("/mail/actions/" + action, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-CSRF-Token": csrfToken(),
        "HX-Request": "true",
      },
      body: new URLSearchParams(params).toString(),
    })
      .then((response) => {
        const header = response.headers.get("HX-Trigger");
        if (header) {
          try {
            const acted = JSON.parse(header)["mail-acted"];
            if (acted && acted.action !== "undo") {
              handleActed(acted, String(params.mids || ""));
            } else if (acted && acted.error) {
              showToast(acted.text || "That did not work.", null);
            }
          } catch (error) {
            // an answer that is not ours: ignore it
          }
        }
        return response;
      })
      .catch(() => {
        showToast("Could not reach the server.", null);
        return null;
      });
  }

  function refreshPanes() {
    if (typeof htmx === "undefined") {
      return;
    }
    for (const id of ["mail-list", "mail-sidebar"]) {
      const pane = document.getElementById(id);
      if (pane) {
        htmx.trigger(pane, "sse:changed");
      }
    }
  }

  // What the server says an action did: a toast (with Undo for what can be undone), the lists
  // refresh, an open message that moved or was deleted is closed.
  function handleActed(detail, mids) {
    for (const dialog of document.querySelectorAll(".dialog-backdrop[data-dismissable]")) {
      dialog.remove();
    }
    if (detail.error) {
      showToast(detail.text || "That did not work.", null);
      return;
    }
    const open = openMid();
    const acted = mids.split(",").filter((mid) => mid !== "");
    selected.clear();
    paintSelection();
    syncSelection();
    const gone = ["trash", "junk", "notjunk", "archive", "move"].includes(detail.action);
    if (detail.text) {
      showToast(detail.text, detail.undo || null);
    }
    if (gone && open !== null && acted.includes(open) && press("close")) {
      return; // the close link re-renders the whole page, lists included
    }
    refreshPanes();
  }

  document.addEventListener("mail-acted", (event) => {
    handleActed(event.detail || {}, lastActionMids);
  });

  document.addEventListener("htmx:responseError", (event) => {
    const elt = event.detail && event.detail.elt;
    if (elt && elt.closest && elt.closest("form.mail-action, [data-mail-dialog]")) {
      showToast("That did not work. Reload the page and try again.", null);
    }
  });

  // ---- the selection drives the list toolbar and the empty reader ------

  function syncSelection() {
    const bar = document.querySelector(".mail-selection");
    if (bar) {
      bar.hidden = !selected.size;
      bar.querySelector("[data-selection-count]").textContent = selected.size + " selected";
    }
    const empty = document.querySelector(".reader-empty");
    if (empty) {
      const enabled = selected.size > 0;
      empty.classList.toggle("has-selection", enabled);
      const title = empty.querySelector("[data-empty-title]");
      if (title) {
        title.textContent =
          selected.size === 0
            ? "No Message Selected"
            : selected.size === 1
              ? "1 Message Selected"
              : selected.size + " Messages Selected";
      }
    }
  }

  function rowState(row) {
    return {
      unread: row.getAttribute("data-unread") === "1",
      flagged: row.getAttribute("data-flagged") === "1",
      junk: row.getAttribute("data-junk") === "1",
    };
  }

  function showFor(container, state) {
    for (const item of container.querySelectorAll("[data-show-if]")) {
      const rule = item.getAttribute("data-show-if");
      const show =
        (rule === "unread" && state.unread) ||
        (rule === "read" && !state.unread) ||
        (rule === "flagged" && state.flagged) ||
        (rule === "unflagged" && !state.flagged) ||
        (rule === "junk" && state.junk) ||
        (rule === "not-junk" && !state.junk);
      item.hidden = !show;
    }
  }

  function syncMenus() {
    const row = document.querySelector(".mail-row[aria-current]");
    const menu = document.querySelector(".reader-more");
    if (row && menu) {
      showFor(menu, rowState(row));
    }
  }

  // ---- select all (everything the list shows, up to the server's cap) ---------------------------

  document.addEventListener("click", (event) => {
    const button = event.target.closest ? event.target.closest("[data-mail-select-all]") : null;
    if (!button) {
      return;
    }
    const header = document.querySelector("[data-select-params]");
    for (const menu of document.querySelectorAll("details.menu[open]")) {
      menu.removeAttribute("open");
    }
    if (!header) {
      return;
    }
    const key = listIdentity();
    fetch("/mail/mids?" + key, {
      credentials: "same-origin",
    })
      .then((response) => (response.ok ? response.text() : ""))
      .then((text) => {
        if (key !== listIdentity()) {
          return; // the user switched folders before the response arrived
        }
        selected.clear();
        for (const mid of text.split(",")) {
          if (mid !== "") {
            selected.add(mid);
          }
        }
        paintSelection();
        syncSelection();
      })
      .catch(() => {});
  });

  // The gear's Refresh: ask the panes again instead of reloading the page.
  document.addEventListener("click", (event) => {
    const refresh = event.target.closest ? event.target.closest("[data-mail-refresh]") : null;
    if (refresh) {
      event.preventDefault();
      for (const menu of document.querySelectorAll("details.menu[open]")) {
        menu.removeAttribute("open");
      }
      refreshPanes();
    }
  });

  // ---- right-click menu on a row -----------------------------------------------------------------

  function contextMenu() {
    return document.getElementById("mail-context-menu");
  }

  function hideContextMenu() {
    const menu = contextMenu();
    if (menu) {
      menu.hidden = true;
    }
  }

  document.addEventListener("contextmenu", (event) => {
    const row = event.target.closest ? event.target.closest(".mail-row") : null;
    const menu = contextMenu();
    if (!row || !menu) {
      return;
    }
    event.preventDefault();
    const mid = row.getAttribute("data-mid");
    const mids = selected.has(mid) ? selectionMids() : [mid];
    const joined = mids.join(",");
    showFor(menu, rowState(row));
    for (const input of menu.querySelectorAll('form.mail-action input[name="mids"]')) {
      input.value = joined;
    }
    for (const link of menu.querySelectorAll("[data-href-base]")) {
      const base = link.getAttribute("data-href-base");
      const target = base + encodeURIComponent(link.hasAttribute("data-href-single") ? mid : joined);
      link.setAttribute("href", target);
      link.setAttribute("hx-get", target);
      if (window.htmx) {
        htmx.process(link);
      }
    }
    menu.hidden = false;
    const width = menu.offsetWidth;
    const height = menu.offsetHeight;
    menu.style.left = Math.max(4, Math.min(event.clientX, window.innerWidth - width - 4)) + "px";
    menu.style.top = Math.max(4, Math.min(event.clientY, window.innerHeight - height - 4)) + "px";
  });

  document.addEventListener("click", (event) => {
    const menu = contextMenu();
    if (menu && !menu.hidden && !(event.target.closest && event.target.closest("#mail-context-menu"))) {
      hideContextMenu();
    }
    if (event.target.closest && event.target.closest("#mail-context-menu a, #mail-context-menu button")) {
      window.setTimeout(hideContextMenu, 0);
    }
  });
  window.addEventListener("scroll", hideContextMenu, true);
  window.addEventListener("blur", hideContextMenu);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      hideContextMenu();
    }
  });

  // ---- drag a row (or the selection) onto a folder ----------------------------------------------

  const DRAG_TYPE = "application/x-mail-mids";

  // The messages being dragged, remembered at THIS page's dragstart. A drop uses only these: the
  // data a drag carries can be set by any other window, and a drop on Junk teaches the spam filter.
  let dragMids = null;

  document.addEventListener("dragstart", (event) => {
    const row = event.target.closest ? event.target.closest(".mail-row") : null;
    if (!row || !event.dataTransfer) {
      return;
    }
    const mid = row.getAttribute("data-mid");
    const mids = selected.has(mid) ? selectionMids() : [mid];
    dragMids = mids.join(",");
    event.dataTransfer.setData(DRAG_TYPE, dragMids);
    event.dataTransfer.effectAllowed = "move";
    row.classList.add("is-dragging");
  });

  document.addEventListener("dragend", () => {
    dragMids = null;
    for (const row of document.querySelectorAll(".is-dragging")) {
      row.classList.remove("is-dragging");
    }
    for (const folder of document.querySelectorAll(".is-drop-target")) {
      folder.classList.remove("is-drop-target");
    }
  });

  function dropTarget(event) {
    const folder = event.target.closest ? event.target.closest(".mail-folder[data-drop]") : null;
    const types = event.dataTransfer ? Array.from(event.dataTransfer.types || []) : [];
    return folder && dragMids !== null && types.includes(DRAG_TYPE) ? folder : null;
  }

  document.addEventListener("dragover", (event) => {
    const folder = dropTarget(event);
    if (folder) {
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";
      folder.classList.add("is-drop-target");
    }
  });

  document.addEventListener("dragleave", (event) => {
    const folder = event.target.closest ? event.target.closest(".mail-folder") : null;
    if (folder) {
      folder.classList.remove("is-drop-target");
    }
  });

  document.addEventListener("drop", (event) => {
    const folder = dropTarget(event);
    if (!folder) {
      return;
    }
    event.preventDefault();
    folder.classList.remove("is-drop-target");
    const mids = dragMids;
    dragMids = null;
    const header = document.querySelector("[data-select-params]");
    const current = header ? new URLSearchParams(header.getAttribute("data-select-params")) : null;
    postAction("move", {
      mids: mids,
      to: folder.getAttribute("data-fid"),
      folder: current ? current.get("folder") || "" : "",
      conversation: header && header.getAttribute("data-threaded") === "1" ? "1" : "0",
    });
  });

  // ---- links that carry message ids in their address: take the selection ------------------------

  // ---- wiring ------------------------------------------------------------------------------

  document.addEventListener("htmx:afterSettle", (event) => {
    updateTitle();
    markOpenRow();
    refocusSearch();
    syncSelection();
    syncMenus();
    const target = event.target;
    if (target && target.querySelector && target.querySelector(".reader")) {
      scheduleMarkRead(target);
    } else if (target && target.classList && target.classList.contains("reader")) {
      scheduleMarkRead(target.parentNode);
    }
  });

  document.addEventListener("htmx:afterSwap", () => {
    forgetSelectionOfAnotherList();
    paintSelection();
    syncSelection();
  });

  function start() {
    document.documentElement?.classList.add("mail-enhanced");
    forgetSelectionOfAnotherList();
    updateTitle();
    markOpenRow();
    syncSelection();
    syncMenus();
    scheduleMarkRead(document);
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }

  window.mailUi = { toast: showToast, refresh: refreshPanes };

  window.mailSelection = {
    mids: () => Array.from(selected).map((mid) => parseInt(mid, 10)),
    clear: () => {
      selected.clear();
      paintSelection();
    },
  };
})();
