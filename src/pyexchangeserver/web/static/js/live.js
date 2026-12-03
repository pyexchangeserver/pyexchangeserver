// Live updates: the page's stream of "the mailbox changed" events, and what a pane
// does with them. Plain script, no framework.
//
// The stream is /live (Server-Sent Events). htmx's SSE extension turns `sse:changed` into an event
// on each live pane (`hx-trigger="sse:changed"`); it normally opens a browser EventSource, which
// cannot tell a 401 (signed out: stop) or a 503 (too many streams: poll) from a dropped
// connection. So the extension is given this file's own source object (htmx.createEventSource),
// which reads the stream with fetch() and so sees the status:
//   200  events: `watermark` (once), `changed`, `superseded` (a newer stream of this session
//        pushed this one out); comment lines are heartbeats
//   401  the session ended: stop, quietly
//   503  over the server's cap: poll, i.e. a `changed` event every 60 s (a pane whose folder did
//        not change answers 204, so polling is cheap)
//   else / a dropped connection: reconnect after 1 s, doubling to 60 s, with no console noise;
//        a reconnect also fires `changed` once (what happened meanwhile is unknown)
//
// A pane (`data-live-pane`) is refreshed by htmx; two rules sit in front of that:
//   * a hidden tab defers the refresh to the next time it is shown;
//   * a pane that contains `[data-live-editing]` (an open form, an editor with unsaved text) is
//     never re-rendered. Its `[data-changed-elsewhere]` bar is shown only if the item the editor
//     edits changed (any change of the mailbox is not enough: new mail must not interrupt an
//     event being edited). The editor says how to tell with `data-live-check`:
//       a URL     asked on each `changed` event (a read-only GET carrying the change number the
//                 form holds): 204 = still that version, 200 with the body "changed" or "gone"
//                 shows the bar; any other answer (a 5xx, an odd body) or a failed request shows
//                 nothing (a save still refuses a form that went stale). A "changed" or "gone"
//                 is a 200, not a 4xx: browsers log every 4xx as a console error
//       "none"    nothing it edits can go stale (the form of a new item): never the bar
//       absent    the editor does not say: any change shows the bar
(function () {
  "use strict";

  const BACKOFF_START_MS = 1000;
  const BACKOFF_MAX_MS = 60000;
  const POLL_MS = 60000;
  const NOTHING_TO_CHECK = "none"; // web/core/components/live.py: NOTHING_TO_CHECK
  const CHANGED_ANSWERS = ["changed", "gone"]; // web/core/panes.py: CHECK_CHANGED, CHECK_GONE

  function nextBackoff(ms) {
    return Math.min(ms * 2, BACKOFF_MAX_MS);
  }

  // The complete frames of `text` (separated by a blank line) and the unfinished rest.
  // A frame is {event, data}; a frame of comment lines only (a heartbeat) has event === null.
  function parseFrames(text) {
    const normalised = text.replace(/\r\n?/g, "\n");
    const parts = normalised.split("\n\n");
    const rest = parts.pop();
    const frames = [];
    for (const part of parts) {
      let event = null;
      const data = [];
      for (const line of part.split("\n")) {
        if (line.startsWith(":") || line === "") {
          continue;
        }
        const colon = line.indexOf(":");
        const field = colon === -1 ? line : line.slice(0, colon);
        const value = colon === -1 ? "" : line.slice(colon + 1).replace(/^ /, "");
        if (field === "event") {
          event = value;
        } else if (field === "data") {
          data.push(value);
        }
      }
      if (event !== null || data.length > 0) {
        frames.push({ event: event === null ? "message" : event, data: data.join("\n") });
      }
    }
    return { frames, rest };
  }

  class LiveSource extends EventTarget {
    constructor(url) {
      super();
      this.url = url;
      this.readyState = 0; // CONNECTING; the htmx extension reads it, we never report CLOSED
      this.onopen = null;
      this.onerror = null; // never called: this object handles its own failures
      this._backoff = BACKOFF_START_MS;
      this._connected = false; // has a stream ever been open
      this._closed = false;
      this._timer = null;
      this._abort = null;
      this._connect();
    }

    close() {
      this._closed = true;
      this.readyState = 2;
      if (this._timer !== null) {
        clearTimeout(this._timer);
        clearInterval(this._timer);
        this._timer = null;
      }
      if (this._abort) {
        this._abort.abort();
      }
    }

    _emit(name, data) {
      this.dispatchEvent(new MessageEvent(name, { data }));
    }

    _retry() {
      if (this._closed) {
        return;
      }
      const wait = this._backoff;
      this._backoff = nextBackoff(this._backoff);
      this._timer = setTimeout(() => this._connect(), wait);
    }

    // Polling instead of streaming: a `changed` event every minute, for good (until the page is
    // reloaded). Used when the server is full and after this stream was pushed out by a newer one.
    _poll() {
      if (this._closed || this._timer !== null) {
        return;
      }
      this._timer = setInterval(() => this._emit("changed", ""), POLL_MS);
    }

    async _connect() {
      this._timer = null;
      if (this._closed) {
        return;
      }
      this._abort = new AbortController();
      let response;
      try {
        response = await fetch(this.url, {
          headers: { Accept: "text/event-stream" },
          credentials: "same-origin",
          cache: "no-store",
          signal: this._abort.signal,
        });
      } catch (error) {
        this._retry();
        return;
      }
      if (response.status === 401) {
        this.close(); // signed out: nothing to reconnect to
        return;
      }
      if (response.status === 503) {
        this._poll();
        return;
      }
      if (!response.ok || !response.body) {
        this._retry();
        return;
      }
      this.readyState = 1;
      this._backoff = BACKOFF_START_MS;
      if (typeof this.onopen === "function") {
        this.onopen(new Event("open"));
      }
      if (this._connected) {
        this._emit("changed", ""); // a reconnect: refresh the panes once
      }
      this._connected = true;
      let superseded = false;
      try {
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        for (;;) {
          const { done, value } = await reader.read();
          if (done) {
            break;
          }
          buffer += decoder.decode(value, { stream: true });
          const parsed = parseFrames(buffer);
          buffer = parsed.rest;
          for (const frame of parsed.frames) {
            if (frame.event === "superseded") {
              superseded = true;
            }
            this._emit(frame.event, frame.data);
          }
        }
      } catch (error) {
        // a dropped connection: fall through to the reconnect
      }
      this.readyState = 0;
      if (superseded) {
        this._poll();
      } else {
        this._retry();
      }
    }
  }

  // ---- panes ------------------------------------------------------------------------------

  const deferred = new Map(); // pane element -> the function that issues its refresh

  function showChangedElsewhere(pane) {
    const notice = pane.querySelector("[data-changed-elsewhere]");
    if (notice) {
      notice.hidden = false;
    }
  }

  // Asks one editor's check URL; the bar goes up if the answer is "changed" or "gone". The answer
  // is dropped when the editor has meanwhile been replaced or moved to another version (a save
  // that landed while the request was out: the check named the version it replaced).
  async function checkEditor(pane, editor, url) {
    let changed;
    try {
      const response = await fetch(url, { credentials: "same-origin", cache: "no-store" });
      changed = response.status === 200 && CHANGED_ANSWERS.includes((await response.text()).trim());
    } catch (error) {
      return; // offline: the next event asks again
    }
    if (changed && document.contains(editor) && editor.getAttribute("data-live-check") === url) {
      showChangedElsewhere(pane);
    }
  }

  // A pane with an open editor is not refreshed: the bar goes up only if an editor says (or may
  // say) that what it edits changed.
  function warnIfEditedChanged(pane, editors) {
    const urls = [];
    for (const editor of editors) {
      const check = editor.getAttribute("data-live-check");
      if (check === null) {
        showChangedElsewhere(pane); // it does not say what it edits
        return;
      }
      if (check !== NOTHING_TO_CHECK) {
        urls.push([editor, check]);
      }
    }
    const notice = pane.querySelector("[data-changed-elsewhere]");
    if (notice && !notice.hidden) {
      return; // already up
    }
    for (const [editor, url] of urls) {
      checkEditor(pane, editor, url);
    }
  }

  function refreshOrWarn(pane, issue) {
    if (!document.contains(pane)) {
      return;
    }
    const editors = pane.querySelectorAll("[data-live-editing]");
    if (editors.length > 0) {
      warnIfEditedChanged(pane, Array.from(editors));
      return;
    }
    issue(true);
  }

  function onConfirm(event) {
    const detail = event.detail;
    const trigger = detail.triggeringEvent;
    if (!trigger || trigger.type !== "sse:changed" || !detail.elt.hasAttribute("data-live-pane")) {
      return;
    }
    event.preventDefault(); // we issue the request ourselves, now or later
    if (document.visibilityState === "hidden") {
      deferred.set(detail.elt, detail.issueRequest);
      return;
    }
    refreshOrWarn(detail.elt, detail.issueRequest);
  }

  // The pane's own URL carries `since` (the watermark it was rendered at). A pane that moved its
  // watermark without being re-rendered (the Notes editor after an autosave) updates
  // `data-watermark`; the refresh then asks with that one, so it is not told about its own save.
  function onConfigRequest(event) {
    const detail = event.detail;
    const trigger = detail.triggeringEvent;
    if (!trigger || trigger.type !== "sse:changed" || !detail.elt.hasAttribute("data-live-pane")) {
      return;
    }
    const watermark = detail.elt.getAttribute("data-watermark");
    if (!/^\d+$/.test(watermark || "")) {
      return;
    }
    const url = new URL(detail.path, window.location.origin);
    url.searchParams.set("since", watermark);
    detail.path = url.pathname + url.search;
  }

  function onVisibility() {
    if (document.visibilityState !== "visible") {
      return;
    }
    const waiting = Array.from(deferred.entries());
    deferred.clear();
    for (const [pane, issue] of waiting) {
      refreshOrWarn(pane, issue);
    }
  }

  if (typeof htmx !== "undefined") {
    htmx.createEventSource = (url) => new LiveSource(url);
  }
  document.addEventListener("htmx:confirm", onConfirm);
  document.addEventListener("htmx:configRequest", onConfigRequest);
  document.addEventListener("visibilitychange", onVisibility);

  window.webLive = { LiveSource, parseFrames, nextBackoff, onConfirm, onConfigRequest, onVisibility, deferred };
})();
