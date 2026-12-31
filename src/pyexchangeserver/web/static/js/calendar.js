// Calendar: script of the Calendar pages only (loaded by no other page).
// Plain script, no framework; every gesture is a thin layer over a plain POST
// or GET that the server answers without a browser (the links and forms of the page).
//
//   * a click selects an event (the server also renders the selection into the page);
//   * a double-click on an event opens its editor; on empty time in a day column, on an all-day
//     row or on a day of the month, a new event there (the editor for /calendar/event/new);
//   * the time grid scrolls to the working day (or the hour before now) when it is drawn, and a
//     redraw by a save or a toggle keeps the hour it was scrolled to;
//   * the pane redraws every five minutes so the current-time line moves, unless it is being edited;
//   * in the editor: the end follows the start (the length stays) and Escape cancels;
//   * Enter in a field mails nobody: over an invitation's answers (the comment for the organizer) and
//     in the editor while it asks "Send update to 2 invitees?" only the button itself does;
//   * drag an event to move it (to another day too), drag its bottom edge to resize it, drag on
//     empty time to create one. Each is a plain POST (/calendar/event/{id}/move, /resize,
//     /calendar/event/new) answered in JSON. Without invitees the change is saved at once and an
//     Undo bar stays for 5 s; with invitees the bar first asks "Send update to N invitees?"
//     (Send / Cancel), and after Send the Undo is held in the page for 5 s BEFORE the POST, so a
//     mistaken drag mails nobody;
//   * an answered invitation (the invitation-answered event) redraws the pane.
(function () {
  "use strict";

  const ROWS_PER_DAY = 96;
  const MINUTES_PER_ROW = 15;
  const REFRESH_MS = 5 * 60 * 1000;

  function load(url, targetSelector) {
    if (window.htmx && typeof window.htmx.ajax === "function") {
      window.htmx.ajax("GET", url, { target: targetSelector, swap: "outerHTML" });
    } else {
      window.location.href = url;
    }
  }

  function pad(n) {
    return String(n).padStart(2, "0");
  }

  // "HH:MM" of a click inside a day column, snapped to the 15-minute grid the events sit on.
  function timeAt(column, clientY) {
    const grid = column.querySelector(".cal-grid");
    if (!grid) {
      return "";
    }
    const box = grid.getBoundingClientRect();
    if (box.height <= 0) {
      return "";
    }
    const row = Math.max(0, Math.min(ROWS_PER_DAY - 1, Math.floor(((clientY - box.top) / box.height) * ROWS_PER_DAY)));
    const minutes = row * MINUTES_PER_ROW;
    return pad(Math.floor(minutes / 60)) + ":" + pad(minutes % 60);
  }

  function newEventUrl(date, extra) {
    const params = new URLSearchParams({ date: date });
    for (const key of Object.keys(extra || {})) {
      params.set(key, extra[key]);
    }
    return "/calendar/event/new?" + params.toString();
  }

  document.addEventListener("click", (event) => {
    const target = event.target;
    if (!target || typeof target.closest !== "function") {
      return;
    }
    const chosen = target.closest("[data-event]");
    if (chosen) {
      for (const other of document.querySelectorAll(".cal-event.is-selected, .cal-line.is-selected")) {
        other.classList.remove("is-selected");
      }
      chosen.classList.add("is-selected");
    }
  });

  document.addEventListener("dblclick", (event) => {
    const target = event.target;
    if (!target || typeof target.closest !== "function") {
      return;
    }
    const existing = target.closest("[data-edit-url]");
    if (existing) {
      event.preventDefault();
      load(existing.getAttribute("data-edit-url"), "#event-panel");
      return;
    }
    const column = target.closest(".cal-col[data-date]");
    if (column) {
      const start = timeAt(column, event.clientY);
      load(newEventUrl(column.getAttribute("data-date"), start ? { start: start } : {}), "#event-panel");
      return;
    }
    const allDay = target.closest(".cal-allday-cell[data-date]");
    if (allDay) {
      load(newEventUrl(allDay.getAttribute("data-date"), { all_day: "1" }), "#event-panel");
      return;
    }
    const cell = target.closest(".cal-cell[data-date]");
    if (cell && !target.closest("a")) {
      load(newEventUrl(cell.getAttribute("data-date"), {}), "#event-panel");
    }
  });

  function scrollGrid(root) {
    for (const scroller of root.querySelectorAll(".cal-scroll[data-scroll-hour]")) {
      const hour = Number(scroller.getAttribute("data-scroll-hour"));
      const label = scroller.querySelector(".cal-hour");
      if (label && Number.isFinite(hour)) {
        // A tall screen can show the working morning and the current hour together.
        const height = label.getBoundingClientRect().height;
        const before = Math.floor((scroller.clientHeight || 0) / height / 2);
        const first = before ? Math.max(7, hour + 1 - before) : hour;
        // Leave room above the first hour for the centred time label.
        scroller.scrollTop = first * height - Math.min(12, height * 0.2);
      }
    }
  }

  // Redrawing the pane (a save, a calendar shown or hidden, the clock) keeps the hour the person
  // had scrolled to; a day or week reached by navigation starts at the working day.
  let keptScroll = null;
  document.addEventListener("htmx:beforeSwap", (event) => {
    const detail = event.detail || {};
    const target = detail.target;
    const grid = document.querySelector(".cal-scroll");
    keptScroll = target && target.id === "cal-pane" && grid && detail.keepScroll !== false ? grid.scrollTop : null;
    const trigger = detail.requestConfig && detail.requestConfig.triggeringEvent;
    if (trigger && trigger.type === "click" && detail.requestConfig.verb === "get") {
      keptScroll = null;
    }
  });

  document.addEventListener("DOMContentLoaded", () => scrollGrid(document));
  document.addEventListener("htmx:afterSwap", (event) => {
    const root = event.target && event.target.querySelectorAll ? event.target : document;
    scrollGrid(root);
    if (keptScroll !== null) {
      for (const scroller of root.querySelectorAll(".cal-scroll")) {
        scroller.scrollTop = keptScroll;
      }
    }
    keptScroll = null;
    if (root.id === "event-panel") {
      const aside = document.getElementById("cal-aside");
      if (aside) {
        aside.scrollTop = 0;
      }
    }
  });

  // Redraw the pane from the server (the current-time line moves, an answer or a drag landed).
  function refreshPane() {
    const pane = document.getElementById("cal-pane");
    const url = pane ? pane.getAttribute("hx-get") : "";
    if (url) {
      const probe = new URL(url, window.location.origin);
      probe.searchParams.delete("since");
      load(probe.pathname + probe.search, "#cal-pane");
    }
  }

  // The current-time line moves by a redraw; an open editor is never redrawn.
  setInterval(() => {
    const pane = document.getElementById("cal-pane");
    if (!pane || document.visibilityState === "hidden" || pane.querySelector("[data-live-editing]")) {
      return;
    }
    refreshPane();
  }, REFRESH_MS);

  document.addEventListener("invitation-answered", refreshPane);

  // In the editor: the end follows the start by the same length.
  function minutesOf(time) {
    const parts = /^(\d{1,2}):(\d{2})/.exec(time || "");
    return parts ? Number(parts[1]) * 60 + Number(parts[2]) : null;
  }

  document.addEventListener("change", (event) => {
    const field = event.target;
    const form = field && typeof field.closest === "function" ? field.closest(".event-form") : null;
    if (!form) {
      return;
    }
    const startDate = form.elements.namedItem("start_date");
    const endDate = form.elements.namedItem("end_date");
    const startTime = form.elements.namedItem("start_time");
    const endTime = form.elements.namedItem("end_time");
    if (field === startDate && startDate.value) {
      const old = form.dataset.startDate;
      if (old && endDate.value && old <= endDate.value) {
        const shifted = shiftWall(endDate.value, dayDifference(old, startDate.value) * 1440);
        if (shifted) {
          endDate.value = shifted.slice(0, 10);
        }
      } else if (!endDate.value || endDate.value < startDate.value) {
        endDate.value = startDate.value;
      }
      form.dataset.startDate = startDate.value;
    }
    if (field === startTime) {
      const before = Number(form.dataset.startMinutes);
      const after = minutesOf(startTime.value);
      const end = minutesOf(endTime.value);
      if (Number.isFinite(before) && after !== null && end !== null && startDate.value && endDate.value) {
        const duration = dayDifference(startDate.value, endDate.value) * 1440 + end - before;
        const next = shiftWall(endDate.value + "T" + endTime.value, after - before);
        if (duration >= 0 && next) {
          endDate.value = next.slice(0, 10);
          endTime.value = next.slice(11, 16);
        }
      }
      if (after !== null) {
        form.dataset.startMinutes = String(after);
      }
    }
  });

  document.addEventListener("focusin", (event) => {
    const field = event.target;
    const form = field && typeof field.closest === "function" ? field.closest(".event-form") : null;
    if (form && form.dataset.startMinutes === undefined) {
      const startTime = form.elements.namedItem("start_time");
      const minutes = startTime ? minutesOf(startTime.value) : null;
      form.dataset.startMinutes = String(minutes);
      form.dataset.startDate = form.elements.namedItem("start_date").value;
    }
  });

  // Enter in a field of a form presses the form's first submit button. Over an invitation that is
  // Accept: "Sorry, I am away that week", Enter, and the organizer was told Yes. In the editor it is
  // Send once it asks about the invitees: a second address, Enter, and the first had the invitation.
  document.addEventListener("keydown", (event) => {
    const field = event.target;
    if (event.key !== "Enter" || !field || typeof field.matches !== "function" ||
        !field.matches("input, select")) {
      return;
    }
    const form = field.closest(".cal-answer-form, .event-form");
    if (form && (form.matches(".cal-answer-form") || form.querySelector(".cal-confirm"))) {
      event.preventDefault();
    }
  });

  document.addEventListener("keydown", (event) => {
    // An input method (Chinese, Japanese) takes a word back with Escape: that key is not ours.
    // Safari says so by the code of the key alone.
    const composing = event.isComposing || event.keyCode === 229;
    if (event.defaultPrevented || composing || event.key !== "Escape") {
      return;
    }
    const form = document.querySelector(".event-form");
    const cancel = form ? form.querySelector("[data-cancel]") : null;
    if (cancel) {
      cancel.click();
    }
  });

  // ----------------------------------------------------------------------------------------------
  // Drag: move, resize, create
  // ----------------------------------------------------------------------------------------------

  const UNDO_MS = 5000;
  const DRAG_PX = 4;

  // Wall-clock text ("2026-10-26T09:00", or a bare date) <-> minutes on a plain day count. The server
  // reads the wall clock in the viewer's zone, so the arithmetic here is on the wall, never on instants.
  function wallMinutes(text) {
    const m = /^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2}))?/.exec(text || "");
    if (!m) {
      return null;
    }
    return Date.UTC(+m[1], +m[2] - 1, +m[3], +(m[4] || 0), +(m[5] || 0)) / 60000;
  }

  function wallText(minutes) {
    const d = new Date(minutes * 60000);
    return (
      d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1) + "-" + pad(d.getUTCDate()) +
      "T" + pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes())
    );
  }

  function shiftWall(text, minutes) {
    const base = wallMinutes(text);
    return base === null ? null : wallText(base + minutes);
  }

  function dayDifference(fromDate, toDate) {
    const a = wallMinutes(fromDate);
    const b = wallMinutes(toDate);
    return a === null || b === null ? 0 : Math.round((b - a) / 1440);
  }

  // The change a finished drag asks for: the URL, the fields (what the server needs to decide) and
  // the fields that put it back (the Undo).
  function planMove(data, newStartText) {
    const was = String(data.start).slice(0, 16);
    const split = (text) => ({ date: text.slice(0, 10), time: data.allDay ? "" : text.slice(11, 16) });
    const next = split(newStartText);
    const prev = split(was.length === 10 ? was + "T00:00" : was);
    const base = { change_number: data.change, occ: data.occurrence || "" };
    return {
      url: "/calendar/event/" + data.mid + "/move",
      fields: Object.assign({ start_date: next.date, start_time: next.time }, base),
      undoFields: Object.assign({ start_date: prev.date, start_time: prev.time }, base),
      guests: data.guests,
      label: "Event moved",
    };
  }

  function planResize(data, newEndText) {
    const base = { change_number: data.change, occ: data.occurrence || "" };
    return {
      url: "/calendar/event/" + data.mid + "/resize",
      fields: Object.assign({ end_date: newEndText.slice(0, 10), end_time: newEndText.slice(11, 16) }, base),
      undoFields: Object.assign({ end_date: data.end.slice(0, 10), end_time: data.end.slice(11, 16) }, base),
      guests: data.guests,
      label: "Event resized",
    };
  }

  function planCreate(dateText, firstRow, lastRow) {
    const start = dateText + "T" + pad(Math.floor((firstRow * MINUTES_PER_ROW) / 60)) + ":" + pad((firstRow * MINUTES_PER_ROW) % 60);
    const end = shiftWall(dateText + "T00:00", (lastRow + 1) * MINUTES_PER_ROW);
    return {
      url: "/calendar/event/new",
      fields: { title: "", start_date: start.slice(0, 10), start_time: start.slice(11, 16), end_date: end.slice(0, 10), end_time: end.slice(11, 16) },
      label: "Event created",
    };
  }

  // The order of a change: who is asked, when the POST goes, what Undo does. `deps` are the page's
  // (post, ask, hold, toast, refresh); a test passes fakes.
  //   no invitees: POST now; saved -> a bar with Undo for 5 s (which POSTs the way back);
  //   invitees:    ask "Send update to N invitees?"; Cancel -> put it back (nothing was posted);
  //                Send -> a bar with Undo for 5 s, THEN the POST (with send_update=1). Undo -> back.
  function commitChange(change, deps) {
    // `mailed`: this POST carried send_update=1 (the invitees were asked and told).
    const answer = (result, mailed) => {
      if (result.status === 200) {
        deps.refresh();
        if (change.undoFields && !mailed) {
          const body = result.body || {};
          deps.toast(change.label, [{
            label: "Undo",
            run: () => deps.post(change.url, Object.assign({}, change.undoFields, { change_number: String(body.change || "") }))
              .then((undone) => {
                if (undone.status !== 200) {
                  deps.toast(refusal(undone, "That could not be undone."), [], UNDO_MS);
                }
                deps.refresh();
              }),
          }], UNDO_MS);
        } else if (change.undoFields) {
          // A meeting change that was sent has no Undo after the fact: putting it back would mail
          // the invitees again, and that is theirs to be asked about (drag it back and Send).
          deps.toast(change.label, [], UNDO_MS);
        } else if (result.body && result.body.key && change.then) {
          change.then(result.body);
        }
      } else if (result.status === 428) {
        ask(result.body && result.body.invitees);
      } else {
        deps.toast(refusal(result, "That change could not be saved."), [], UNDO_MS);
        deps.refresh();
      }
    };
    // What a refused POST says (409 and 428 are the two the server answers on purpose).
    const refusal = (result, fallback) =>
      result.status === 409 ? "This event changed somewhere else. It was reloaded." :
        result.status === 428 ? "That would send an update to the invitees. Move the event instead." :
          (result.body && result.body.message) || fallback;
    const send = () => deps.post(change.url, Object.assign({}, change.fields, { send_update: "1" })).then((result) => answer(result, true));
    const ask = (count) => {
      const n = Number(count);
      deps.ask(
        "Send update to " + n + " invitee" + (n === 1 ? "" : "s") + "?",
        () => deps.hold(change.label, UNDO_MS, send, () => deps.refresh()),
        () => deps.refresh(),
      );
    };
    if (change.guests > 0) {
      ask(change.guests);
    } else {
      deps.post(change.url, change.fields).then((result) => answer(result, false));
    }
  }

  // The bar at the bottom of the page: created on demand, outside the pane so a redraw keeps it.
  let toastTimer = null;
  function toastElement() {
    let bar = document.getElementById("cal-toast");
    if (!bar) {
      bar = document.createElement("div");
      bar.id = "cal-toast";
      bar.className = "cal-toast";
      bar.setAttribute("role", "status");
      document.body.appendChild(bar);
    }
    return bar;
  }

  function clearToast() {
    modalToast = false;
    if (toastTimer !== null) {
      clearTimeout(toastTimer);
      toastTimer = null;
    }
    const bar = document.getElementById("cal-toast");
    if (bar) {
      bar.hidden = true;
      bar.textContent = "";
    }
  }

  // buttons: [{label, run, primary}]; `ms` > 0 hides the bar after that long (then `expired`).
  function showToast(text, buttons, ms, expired) {
    clearToast();
    const bar = toastElement();
    bar.hidden = false;
    const words = document.createElement("span");
    words.className = "cal-toast-text";
    words.textContent = text;
    bar.appendChild(words);
    for (const button of buttons) {
      const element = document.createElement("button");
      element.type = "button";
      element.className = "cal-toast-button" + (button.primary ? " is-primary" : "");
      element.textContent = button.label;
      element.addEventListener("click", () => {
        clearToast();
        button.run();
      });
      bar.appendChild(element);
    }
    if (ms > 0) {
      toastTimer = setTimeout(() => {
        clearToast();
        if (expired) {
          expired();
        }
      }, ms);
    }
  }

  function csrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.content : "";
  }

  function postFields(url, fields) {
    return fetch(url, {
      method: "POST",
      keepalive: true,
      credentials: "same-origin",
      headers: { "X-CSRF-Token": csrfToken(), Accept: "application/json", "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams(fields).toString(),
    }).then(
      (response) => response.json().then((body) => ({ status: response.status, body: body }), () => ({ status: response.status, body: {} })),
      () => ({ status: 0, body: { message: "The server could not be reached." } }),
    );
  }

  // A change waiting out its 5 s Undo before it is POSTed, or a question waiting for Send / Cancel
  // (`modalToast`): no other drag starts meanwhile. Leaving the page sends a held change first, so
  // a change the person had let stand is never silently dropped.
  let held = null;
  let modalToast = false;

  function flushHeld() {
    if (held) {
      const commit = held;
      held = null;
      clearToast();
      commit();
    }
  }

  const pageDeps = {
    post: postFields,
    refresh: refreshPane,
    toast: (text, buttons, ms) => showToast(text, buttons, ms),
    ask: (question, send, cancel) => {
      showToast(question, [{ label: "Send", primary: true, run: send }, { label: "Cancel", run: cancel }], 0);
      modalToast = true;
    },
    // the Undo bar that comes BEFORE the POST: expiry commits, Undo drops it
    hold: (label, ms, commit, undo) => {
      held = commit;
      showToast(label, [{ label: "Undo", run: () => { held = null; undo(); } }], ms, () => { held = null; commit(); });
    },
  };

  if (typeof window.addEventListener === "function") {
    window.addEventListener("pagehide", flushHeld);
  }
  // Back and Forward draw the pane anew: a question about a change that was dragged there and is
  // not saved is answered with that. (A change that waits out its Undo still goes.)
  document.addEventListener("htmx:historyCacheMissLoad", () => {
    if (modalToast) {
      clearToast();
    }
  });
  // A link is draggable by default: the browser would start its own drag and cancel ours.
  document.addEventListener("dragstart", (event) => {
    const target = event.target;
    if (target && typeof target.closest === "function" && target.closest(".cal-event[data-movable]")) {
      event.preventDefault();
    }
  });

  function dataOf(block) {
    const [mid, occurrence] = (block.getAttribute("data-event") || "").split(":");
    return {
      mid: mid,
      occurrence: occurrence || "",
      start: block.getAttribute("data-start") || "",
      end: block.getAttribute("data-end") || "",
      change: block.getAttribute("data-change") || "0",
      guests: Number(block.getAttribute("data-guests") || "0"),
      allDay: !(block.getAttribute("data-start") || "").includes("T"),
    };
  }

  function columnAt(clientX, columns) {
    for (const column of columns) {
      const box = column.getBoundingClientRect();
      if (clientX >= box.left && clientX < box.right) {
        return column;
      }
    }
    return null;
  }

  function classNumber(element, prefix) {
    const m = new RegExp("(?:^|\\s)" + prefix + "-(\\d+)(?:\\s|$)").exec(element.className);
    return m ? Number(m[1]) : null;
  }

  function setClassNumber(element, prefix, value) {
    element.className = element.className.replace(new RegExp("(^|\\s)" + prefix + "-\\d+(?=\\s|$)"), "$1" + prefix + "-" + value);
  }

  let drag = null;

  function startDrag(event) {
    if ((event.pointerType === "mouse" && event.button !== 0) || drag) {
      return;
    }
    if (held || modalToast) {
      return; // a change is waiting for its answer or its Undo: finish that first
    }
    const target = event.target;
    if (!target || typeof target.closest !== "function" || target.closest("input, select, textarea, button")) {
      return;
    }
    const block = target.closest(".cal-event[data-movable]");
    const columns = Array.from(document.querySelectorAll(".cal-col[data-date]"));
    if (block) {
      const column = block.closest(".cal-col[data-date]");
      if (column) {
        const grid = column.querySelector(".cal-grid");
        const rowHeight = grid ? grid.getBoundingClientRect().height / ROWS_PER_DAY : 0;
        if (rowHeight <= 0) {
          return;
        }
        const resizing = Boolean(target.closest(".cal-resize"));
        drag = {
          mode: resizing ? "resize" : "move", block, columns, column, rowHeight, grid,
          x: event.clientX, y: event.clientY, row: classNumber(block, "r"), span: classNumber(block, "s"),
          rowDelta: 0, dayDelta: 0, moved: false, data: dataOf(block),
        };
        if (resizing) {
          const endDay = drag.data.end.slice(0, 10);
          const colDay = column.getAttribute("data-date");
          const atMidnight = drag.data.end.slice(11, 16) === "00:00" && dayDifference(colDay, endDay) === 1;
          if (endDay !== colDay && !atMidnight) {
            drag = null;
            return;
          }
        }
      } else {
        const cell = block.closest("[data-date]");
        if (!cell) {
          return;
        }
        drag = { mode: "move-day", block, origin: cell.getAttribute("data-date"), x: event.clientX, y: event.clientY, target: null, moved: false, data: dataOf(block) };
      }
    } else if (!target.closest(".cal-event") && target.closest(".cal-col[data-date] .cal-grid")) {
      const column = target.closest(".cal-col[data-date]");
      const grid = column.querySelector(".cal-grid");
      const box = grid.getBoundingClientRect();
      const rowHeight = box.height / ROWS_PER_DAY;
      if (rowHeight <= 0) {
        return;
      }
      const row = Math.max(0, Math.min(ROWS_PER_DAY - 1, Math.floor((event.clientY - box.top) / rowHeight)));
      drag = { mode: "create", column, grid, rowHeight, top: box.top, first: row, last: row, x: event.clientX, y: event.clientY, moved: false, ghost: null };
    } else {
      return;
    }
    document.addEventListener("pointermove", moveDrag);
    document.addEventListener("pointerup", endDrag);
    document.addEventListener("pointercancel", cancelDrag);
  }

  function moveDrag(event) {
    if (!drag) {
      return;
    }
    if (!drag.moved && Math.abs(event.clientX - drag.x) < DRAG_PX && Math.abs(event.clientY - drag.y) < DRAG_PX) {
      return;
    }
    if (!drag.moved) {
      drag.moved = true;
      document.body.classList.add("is-dragging-event");
      if (drag.block) {
        drag.block.classList.add("is-dragging");
      }
    }
    event.preventDefault();
    if (drag.mode === "move") {
      const column = columnAt(event.clientX, drag.columns) || drag.column;
      const want = drag.row + Math.round((event.clientY - drag.y) / drag.rowHeight);
      const row = Math.max(1, Math.min(ROWS_PER_DAY - drag.span + 1, want));
      drag.rowDelta = row - drag.row;
      drag.dayDelta = dayDifference(drag.column.getAttribute("data-date"), column.getAttribute("data-date"));
      setClassNumber(drag.block, "r", row);
      const grid = column.querySelector(".cal-grid");
      if (grid && drag.block.parentNode !== grid) {
        grid.appendChild(drag.block);
      }
    } else if (drag.mode === "resize") {
      const span = Math.max(1, Math.min(ROWS_PER_DAY - drag.row + 1, drag.span + Math.round((event.clientY - drag.y) / drag.rowHeight)));
      drag.rowDelta = span - drag.span;
      setClassNumber(drag.block, "s", span);
    } else if (drag.mode === "create") {
      const row = Math.max(0, Math.min(ROWS_PER_DAY - 1, Math.floor((event.clientY - drag.top) / drag.rowHeight)));
      drag.last = row;
      const first = Math.min(drag.first, row);
      const last = Math.max(drag.first, row);
      if (!drag.ghost) {
        drag.ghost = document.createElement("div");
        drag.ghost.className = "cal-event cal-ghost r-1 s-1";
        drag.grid.appendChild(drag.ghost);
      }
      setClassNumber(drag.ghost, "r", first + 1);
      setClassNumber(drag.ghost, "s", last - first + 1);
    } else if (drag.mode === "move-day") {
      const under = typeof document.elementFromPoint === "function" ? document.elementFromPoint(event.clientX, event.clientY) : null;
      const cell = under && typeof under.closest === "function" ? under.closest(".cal-allday-cell[data-date], .cal-cell[data-date]") : null;
      if (drag.target && drag.target !== cell) {
        drag.target.classList.remove("is-drop-target");
      }
      drag.target = cell;
      if (cell) {
        cell.classList.add("is-drop-target");
      }
    }
  }

  function finishDrag() {
    document.removeEventListener("pointermove", moveDrag);
    document.removeEventListener("pointerup", endDrag);
    document.removeEventListener("pointercancel", cancelDrag);
    document.body.classList.remove("is-dragging-event");
    const finished = drag;
    drag = null;
    return finished;
  }

  function cancelDrag() {
    const finished = finishDrag();
    if (finished && finished.moved) {
      refreshPane();
    }
  }

  function endDrag() {
    const done = finishDrag();
    if (!done || !done.moved) {
      return;
    }
    // the click that ends a drag must not open the event
    const swallow = (event) => { event.preventDefault(); event.stopPropagation(); };
    document.addEventListener("click", swallow, true);
    setTimeout(() => document.removeEventListener("click", swallow, true), 100);
    if (done.mode === "move") {
      const minutes = done.dayDelta * 1440 + done.rowDelta * MINUTES_PER_ROW;
      if (minutes === 0) {
        refreshPane();
        return;
      }
      commitChange(planMove(done.data, shiftWall(done.data.start, minutes)), pageDeps);
    } else if (done.mode === "resize") {
      if (done.rowDelta === 0) {
        refreshPane();
        return;
      }
      commitChange(planResize(done.data, shiftWall(done.data.end, done.rowDelta * MINUTES_PER_ROW)), pageDeps);
    } else if (done.mode === "create") {
      const first = Math.min(done.first, done.last);
      const last = Math.max(done.first, done.last);
      const plan = planCreate(done.column.getAttribute("data-date"), first, last);
      pageDeps.post(plan.url, plan.fields).then((result) => {
        if (result.status === 200 && result.body && result.body.key) {
          const here = new URL(window.location.href);
          const params = new URLSearchParams({ view: here.searchParams.get("view") || "week", date: here.searchParams.get("date") || plan.fields.start_date, event: result.body.key, edit: "1" });
          load("/calendar?" + params.toString(), "#cal-pane");
          const body = result.body;
          showToast(plan.label, [{
            label: "Undo",
            run: () => pageDeps.post("/calendar/event/" + body.mid + "/delete", { change_number: String(body.change), scope: "all", occ: "" }).then(refreshPane),
          }], UNDO_MS);
        } else {
          showToast((result.body && result.body.message) || "The event could not be created.", [], UNDO_MS);
          refreshPane();
        }
      });
    } else if (done.mode === "move-day") {
      if (done.target) {
        done.target.classList.remove("is-drop-target");
      }
      const days = done.target ? dayDifference(done.origin, done.target.getAttribute("data-date")) : 0;
      if (days === 0) {
        refreshPane();
        return;
      }
      commitChange(planMove(done.data, shiftWall(done.data.start, days * 1440)), pageDeps);
    }
  }

  document.addEventListener("pointerdown", startDrag);

  window.CalendarGestures = {
    shiftWall, dayDifference, planMove, planResize, planCreate, commitChange,
  };
})();
