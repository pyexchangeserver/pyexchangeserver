# ruff: noqa: E501 - the node harness below is JavaScript in a string
"""``live.js`` under node with stubs for the browser: the stream reader, its reconnect rules, and
the pane rules (hidden tab, editing). Skipped without node (as ``test_app_js``)."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from pyexchangeserver.web.core.static import STATIC_ROOT

from .jsrunner import NO_RUNTIME, NODE

HARNESS = r"""
const fs = require("fs");
const scenario = process.argv[1];
const docListeners = {};
const timers = [];
const log = [];
globalThis.window = globalThis;
globalThis.htmx = {};
globalThis.document = {
  visibilityState: "visible",
  addEventListener: (name, fn) => { docListeners[name] = fn; },
  contains: () => true,
};
globalThis.setTimeout = (fn, ms) => { timers.push({ fn, ms, kind: "timeout", live: true }); return timers.length; };
globalThis.setInterval = (fn, ms) => { timers.push({ fn, ms, kind: "interval", live: true }); return timers.length; };
const clear = (id) => { if (timers[id - 1]) timers[id - 1].live = false; };
globalThis.clearTimeout = clear;
globalThis.clearInterval = clear;
const flush = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };
const bytes = (text) => new TextEncoder().encode(text);

function streamOf(chunks) {
  let i = 0;
  return new ReadableStream({
    pull(controller) {
      if (i < chunks.length) controller.enqueue(bytes(chunks[i++])); else controller.close();
    },
  });
}
function ok(chunks) { return { status: 200, ok: true, body: streamOf(chunks) }; }
function status(code) { return { status: code, ok: false, body: null }; }

const calls = [];
let script = [];
globalThis.fetch = async (url, options) => {
  calls.push({ url, accept: options.headers && options.headers.Accept, credentials: options.credentials });
  const next = script.shift();
  if (next === "network") throw new TypeError("network");
  return next;
};

eval(fs.readFileSync(process.argv[2], "utf8"));
const live = window.webLive;
const events = [];
function watch(source) {
  for (const name of ["watermark", "changed", "superseded"]) {
    source.addEventListener(name, (e) => events.push([e.type, e.data]));
  }
}
const live_timers = () => timers.filter((t) => t.live).map((t) => [t.kind, t.ms]);

async function main() {
  const out = {};
  if (scenario === "parse") {
    out.a = live.parseFrames("event: watermark\ndata: 5\n\n: heartbeat\n\nevent: changed\ndata: 6\n\nevent: cha");
    out.b = live.parseFrames("event: x\r\ndata: 1\r\ndata: 2\r\n\r\n");
    out.backoff = [1000, 2000, 4000, 8000, 16000, 32000, 60000, 60000].map(live.nextBackoff);
    out.factory = typeof htmx.createEventSource === "function";
  } else if (scenario === "stream") {
    script = [ok(["event: watermark\nda", "ta: 5\n\n: heartbeat\n\nevent: changed\ndata: 6\n\n"])];
    const source = new live.LiveSource("/live");
    watch(source);
    await flush();
    out.events = events;
    out.calls = calls;
    out.timers = live_timers();
  } else if (scenario === "unauthorised") {
    script = [status(401)];
    const source = new live.LiveSource("/live");
    await flush();
    out.timers = live_timers();
    out.readyState = source.readyState;
    out.calls = calls.length;
  } else if (scenario === "full") {
    script = [status(503)];
    const source = new live.LiveSource("/live");
    watch(source);
    await flush();
    out.timers = live_timers();
    timers.find((t) => t.live).fn();
    out.events = events;
    out.calls = calls.length;
  } else if (scenario === "backoff") {
    script = ["network", "network", status(502), "network", "network", "network", "network", "network", "network", "network"];
    new live.LiveSource("/live");
    const waits = [];
    for (let i = 0; i < 9; i++) {
      await flush();
      const t = timers.filter((x) => x.live && x.kind === "timeout").pop();
      waits.push(t.ms);
      t.live = false;
      t.fn();
    }
    out.waits = waits;
  } else if (scenario === "reconnect") {
    script = [ok(["event: watermark\ndata: 5\n\n"]), ok(["event: watermark\ndata: 5\n\n"])];
    const source = new live.LiveSource("/live");
    watch(source);
    await flush();
    out.firstTimers = live_timers(); // the stream ended: one reconnect after 1 s
    timers.find((t) => t.live).fn();
    await flush();
    out.events = events; // the reconnect fired a `changed` for the panes
    out.calls = calls.length;
  } else if (scenario === "superseded") {
    script = [ok(["event: watermark\ndata: 5\n\n", "event: superseded\ndata: \n\n"])];
    const source = new live.LiveSource("/live");
    watch(source);
    await flush();
    out.timers = live_timers(); // poll, not reconnect
    out.calls = calls.length;
    source.close();
    out.afterClose = live_timers();
  } else if (scenario === "panes") {
    const issued = [];
    const mk = (opts) => {
      const notice = { hidden: true };
      const elt = {
        hasAttribute: (n) => n === "data-live-pane" && opts.pane !== false,
        querySelector: (sel) => {
          if (sel === "[data-live-editing]") return opts.editing ? {} : null;
          if (sel === "[data-changed-elsewhere]") return notice;
          return null;
        },
        querySelectorAll: (sel) => (sel === "[data-live-editing]" && opts.editing ? [{ getAttribute: () => null }] : []),
      };
      let prevented = false;
      const event = {
        detail: { elt, triggeringEvent: { type: opts.type || "sse:changed" }, issueRequest: (skip) => issued.push([opts.name, skip]) },
        preventDefault: () => { prevented = true; },
      };
      return { event, notice, wasPrevented: () => prevented };
    };
    const a = mk({ name: "plain" });
    live.onConfirm(a.event);
    const b = mk({ name: "editing", editing: true });
    live.onConfirm(b.event);
    const c = mk({ name: "click", type: "click" });
    live.onConfirm(c.event);
    const d = mk({ name: "not-a-pane", pane: false });
    live.onConfirm(d.event);
    document.visibilityState = "hidden";
    const e = mk({ name: "hidden" });
    live.onConfirm(e.event);
    const afterHidden = issued.length;
    live.onVisibility(); // still hidden: nothing
    const stillWaiting = live.deferred.size;
    document.visibilityState = "visible";
    live.onVisibility();
    out.issued = issued;
    out.prevented = [a, b, c, d, e].map((x) => x.wasPrevented());
    out.noticeShown = [a, b].map((x) => !x.notice.hidden);
    out.hiddenIssuedEarly = afterHidden;
    out.stillWaiting = stillWaiting;
    out.deferredAfter = live.deferred.size;
  } else if (scenario === "editing") {
    // An open editor (`data-live-editing`) and what it says about its item (`data-live-check`).
    const editor = (check) => {
      const attrs = { "data-live-editing": "" };
      if (check !== undefined) attrs["data-live-check"] = check;
      return { attrs, getAttribute: (n) => (n in attrs ? attrs[n] : null) };
    };
    const detached = new Set();
    document.contains = (el) => !detached.has(el);
    // a check's answer: 204 unchanged, 200 with "changed" / "gone"; anything else is unknown
    const respond = (code, text = "") => ({ status: code, ok: code >= 200 && code < 300, body: null, text: async () => text });
    // one live event on a pane holding `editors`; `answers` are what the check requests get
    const event = async (editors, answers, opts = {}) => {
      const notice = { hidden: opts.barUp !== true };
      const issued = [];
      const pane = {
        hasAttribute: (n) => n === "data-live-pane",
        querySelector: (sel) => (sel === "[data-changed-elsewhere]" ? notice : sel === "[data-live-editing]" ? editors[0] || null : null),
        querySelectorAll: (sel) => (sel === "[data-live-editing]" ? editors : []),
      };
      const e = {
        detail: { elt: pane, triggeringEvent: { type: "sse:changed" }, issueRequest: (skip) => issued.push(skip) },
        preventDefault: () => {},
      };
      script = answers.slice();
      calls.length = 0;
      live.onConfirm(e);
      const sync = { bar: !notice.hidden, asked: calls.length };
      await flush();
      return { sync, bar: !notice.hidden, asked: calls.map((c) => [c.url, c.credentials]), issued: issued.length, pane, notice };
    };
    const url = "/calendar/event/5/check?cn=9";
    out.unchanged = await event([editor(url)], [respond(204)]);
    out.changed = await event([editor(url)], [respond(200, "changed")]);
    out.gone = await event([editor(url)], [respond(200, "gone")]);
    out.server_error = await event([editor(url)], [respond(500)]);
    out.offline = await event([editor(url)], ["network"]);
    // unknown answers show nothing: a route-level 404, a 409, an odd body (a sign-in page), a body that cannot be read
    out.not_found = await event([editor(url)], [respond(404, "Not found")]);
    out.conflict = await event([editor(url)], [respond(409, "changed")]);
    out.odd_body = await event([editor(url)], [respond(200, "<html>Sign in</html>")]);
    out.unreadable = await event([editor(url)], [{ status: 200, ok: true, body: null, text: async () => { throw new TypeError("network"); } }]);
    out.nothing = await event([editor("none")], []);
    out.unsaid = await event([editor()], []);
    out.two_unchanged = await event([editor(url), editor("none")], [respond(204)]);
    out.two_changed = await event([editor(url), editor("/calendar/calendars/3/check?cn=2")], [respond(204), respond(200, "changed")]);
    out.unsaid_among = await event([editor(url), editor()], []);
    out.bar_already_up = await event([editor(url)], [respond(200, "changed")], { barUp: true });
    // the answer to a check names a version the editor no longer holds / an editor that is gone
    const moved = editor(url);
    script = [respond(200, "changed")]; calls.length = 0;
    const pane = { hasAttribute: (n) => n === "data-live-pane", querySelector: () => ({ hidden: true }), querySelectorAll: () => [moved] };
    const notice = { hidden: true };
    pane.querySelector = (sel) => (sel === "[data-changed-elsewhere]" ? notice : moved);
    live.onConfirm({ detail: { elt: pane, triggeringEvent: { type: "sse:changed" }, issueRequest: () => {} }, preventDefault: () => {} });
    moved.attrs["data-live-check"] = "/calendar/event/5/check?cn=10"; // a save landed meanwhile
    await flush();
    out.stale_version = !notice.hidden;
    const closing = editor(url);
    const notice2 = { hidden: true };
    const pane2 = { hasAttribute: (n) => n === "data-live-pane", querySelector: (sel) => (sel === "[data-changed-elsewhere]" ? notice2 : closing), querySelectorAll: () => [closing] };
    script = [respond(200, "changed")];
    live.onConfirm({ detail: { elt: pane2, triggeringEvent: { type: "sse:changed" }, issueRequest: () => {} }, preventDefault: () => {} });
    detached.add(closing); // the pane was replaced (a save, a navigation) while the check was out
    await flush();
    out.detached = !notice2.hidden;
    // a hidden tab asks when it is shown again, not before
    document.visibilityState = "hidden";
    const hiddenNotice = { hidden: true };
    const hiddenEditor = editor(url);
    const hiddenPane = { hasAttribute: (n) => n === "data-live-pane", querySelector: (sel) => (sel === "[data-changed-elsewhere]" ? hiddenNotice : hiddenEditor), querySelectorAll: () => [hiddenEditor] };
    script = [respond(200, "changed")]; calls.length = 0;
    live.onConfirm({ detail: { elt: hiddenPane, triggeringEvent: { type: "sse:changed" }, issueRequest: () => {} }, preventDefault: () => {} });
    await flush();
    out.hidden_asked_early = calls.length;
    document.visibilityState = "visible";
    live.onVisibility();
    await flush();
    out.hidden_asked_on_show = calls.length;
    out.hidden_bar = !hiddenNotice.hidden;
  } else if (scenario === "configrequest") {
    globalThis.location = { origin: "http://web.test" };
    const request = (opts) => {
      const detail = {
        elt: { hasAttribute: (n) => n === "data-live-pane" && opts.pane !== false, getAttribute: () => opts.watermark },
        triggeringEvent: { type: opts.type || "sse:changed" },
        path: opts.path,
      };
      docListeners["htmx:configRequest"]({ detail });
      return detail.path;
    };
    out.paths = [
      request({ path: "/notes/n/7?since=3", watermark: "9" }),
      request({ path: "/mail/pane/list?folder=5&since=3&open=2", watermark: "9" }),
      request({ path: "/contacts/list", watermark: "9" }),
      request({ path: "/notes/n/7?since=3", watermark: "9", type: "click" }),
      request({ path: "/notes/n/7?since=3", watermark: "9", pane: false }),
      request({ path: "/notes/n/7?since=3", watermark: "" }),
    ];
  }
  console.log(JSON.stringify(out));
}
main();
"""


def _run(scenario: str) -> dict[str, object]:
    assert NODE is not None
    result = subprocess.run(  # noqa: S603
        [NODE, "-e", HARNESS, scenario, str(STATIC_ROOT / "js" / "live.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(result.stdout)


pytestmark = pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)


def test_frames_are_parsed_across_chunk_boundaries_and_comments_are_ignored() -> None:
    out = _run("parse")
    assert out["a"] == {
        "frames": [
            {"event": "watermark", "data": "5"},
            {"event": "changed", "data": "6"},
        ],
        "rest": "event: cha",
    }
    assert out["b"] == {"frames": [{"event": "x", "data": "1\n2"}], "rest": ""}


def test_backoff_doubles_from_one_second_to_a_minute_and_stays_there() -> None:
    assert _run("parse")["backoff"] == [2000, 4000, 8000, 16000, 32000, 60000, 60000, 60000]


def test_htmx_is_given_the_streaming_source_instead_of_eventsource() -> None:
    assert _run("parse")["factory"] is True


def test_a_stream_is_read_with_fetch_and_dispatches_its_events() -> None:
    out = _run("stream")
    assert out["events"] == [["watermark", "5"], ["changed", "6"]]
    assert out["calls"] == [
        {"url": "/live", "accept": "text/event-stream", "credentials": "same-origin"}
    ]
    assert out["timers"] == [["timeout", 1000]]  # the stream ended: reconnect after 1 s


def test_a_401_stops_for_good() -> None:
    out = _run("unauthorised")
    assert out["timers"] == [] and out["calls"] == 1 and out["readyState"] == 2


def test_a_503_falls_back_to_polling_every_sixty_seconds() -> None:
    out = _run("full")
    assert out["timers"] == [["interval", 60000]]
    assert out["events"] == [["changed", ""]]
    assert out["calls"] == 1  # it does not retry the stream


def test_reconnects_back_off_from_one_second_and_never_exceed_a_minute() -> None:
    assert _run("backoff")["waits"] == [1000, 2000, 4000, 8000, 16000, 32000, 60000, 60000, 60000]


def test_a_reconnect_refreshes_the_panes_once() -> None:
    out = _run("reconnect")
    assert out["firstTimers"] == [["timeout", 1000]]
    assert out["events"] == [["watermark", "5"], ["changed", ""], ["watermark", "5"]]
    assert out["calls"] == 2


def test_a_superseded_stream_polls_instead_of_reconnecting() -> None:
    out = _run("superseded")
    assert out["timers"] == [["interval", 60000]] and out["calls"] == 1
    assert out["afterClose"] == []


def test_panes_refresh_unless_hidden_or_being_edited() -> None:
    out = _run("panes")
    # a visible, idle pane refreshes now; an edited pane shows "changed elsewhere" instead;
    # other triggers and non-panes are left to htmx
    assert out["prevented"] == [True, True, False, False, True]
    assert out["issued"] == [["plain", True], ["hidden", True]]
    assert out["noticeShown"] == [False, True]
    # the hidden tab waits for the next time it is shown (and not before)
    assert out["hiddenIssuedEarly"] == 1
    assert out["stillWaiting"] == 1
    assert out["deferredAfter"] == 0


def test_an_open_editor_shows_the_bar_only_when_its_own_item_changed() -> None:
    """New mail (or any change that is not the edited item) must not interrupt an editor.
    The editor's `data-live-check` is asked on each event; 204 = still that version, a 200 with
    the body "changed" or "gone" = the bar. Never a 4xx: the browser logs one as a console error."""
    out: dict[str, Any] = _run("editing")
    url = "/calendar/event/5/check?cn=9"
    asked = [[url, "same-origin"]]
    # an unrelated change: asked once, answered 204, no bar; the pane is never re-rendered
    assert out["unchanged"]["asked"] == asked and out["unchanged"]["bar"] is False
    # the item changed or is gone: the bar; any other answer is "unknown" and shows nothing (a save
    # still refuses a stale form): a 5xx, a route-level 404, a 409, a body that is not one of the
    # two words (a sign-in page), a body that cannot be read, a failed request
    assert out["changed"]["bar"] is True and out["gone"]["bar"] is True
    for name in ("server_error", "offline", "not_found", "conflict", "odd_body", "unreadable"):
        assert out[name]["asked"] == asked and out[name]["bar"] is False, name
    for name in (
        "unchanged",
        "changed",
        "gone",
        "server_error",
        "offline",
        "not_found",
        "conflict",
        "odd_body",
        "unreadable",
        "nothing",
        "unsaid",
    ):
        assert out[name]["issued"] == 0, name  # an editing pane is never refreshed
    # nothing to go stale (a new item): no request, never the bar
    assert out["nothing"]["asked"] == [] and out["nothing"]["bar"] is False
    # an editor that does not say what it edits keeps the old rule: the bar, at once
    assert out["unsaid"]["sync"] == {"bar": True, "asked": 0} and out["unsaid"]["bar"] is True
    assert out["unsaid_among"]["bar"] is True and out["unsaid_among"]["asked"] == []
    # two editors in one pane (the event editor and the calendar form): each is asked; "none" is not
    assert out["two_unchanged"]["asked"] == asked and out["two_unchanged"]["bar"] is False
    assert len(out["two_changed"]["asked"]) == 2 and out["two_changed"]["bar"] is True
    # a bar that is up is not asked about again
    assert out["bar_already_up"]["asked"] == [] and out["bar_already_up"]["bar"] is True
    # an answer about a version the editor no longer holds, or about an editor that is gone, is dropped
    assert out["stale_version"] is False and out["detached"] is False
    # a hidden tab asks when it is shown again
    assert out["hidden_asked_early"] == 0 and out["hidden_asked_on_show"] == 1
    assert out["hidden_bar"] is True


def test_a_pane_refresh_asks_with_the_panes_current_watermark() -> None:
    """The refresh URL carries `since`; an editor that saved moves `data-watermark` and the refresh
    uses that one. Other triggers, non-panes and a missing watermark leave the path alone."""
    out = _run("configrequest")
    assert out["paths"] == [
        "/notes/n/7?since=9",
        "/mail/pane/list?folder=5&since=9&open=2",
        "/contacts/list?since=9",
        "/notes/n/7?since=3",
        "/notes/n/7?since=3",
        "/notes/n/7?since=3",
    ]
