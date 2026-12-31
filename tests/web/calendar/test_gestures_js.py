# ruff: noqa: E501 - the node harness below is JavaScript in a string
"""The drag gestures of ``calendar.js`` under node with a stub ``document``: the arithmetic of a
move, resize and create, the ORDER of a change (who is asked, when the POST goes, what Undo does),
and a pointer drag simulated end to end down to the POST it makes."""

from __future__ import annotations

import json
import subprocess

import pytest

from pyexchangeserver.web.core.static import STATIC_ROOT

from ..jsrunner import NO_RUNTIME, NODE

HARNESS = r"""
const fs = require("fs");
const listeners = {};
const posts = [];
const loaded = [];
global.window = { htmx: { ajax: (m, url, o) => loaded.push([m, url, o.target]) }, location: { origin: "http://x", href: "http://x/calendar?view=week&date=2026-10-20" } };
let pane = { getAttribute: () => "/calendar?view=week&date=2026-10-20&since=3" };
const bodyChildren = [];
function element() {
  const e = { children: [], className: "", textContent: "", hidden: false, listeners: {}, setAttribute() {}, appendChild(c) { this.children.push(c); return c; },
    addEventListener(name, fn) { this.listeners[name] = fn; } };
  return e;
}
const body = Object.assign(element(), { classList: { add() {}, remove() {} } });
let toast = null;
global.document = {
  addEventListener: (name, fn) => { (listeners[name] = listeners[name] || []).push(fn); },
  removeEventListener: (name, fn) => { listeners[name] = (listeners[name] || []).filter((f) => f !== fn); },
  querySelectorAll: () => [],
  getElementById: (id) => (id === "cal-pane" ? pane : id === "cal-toast" ? toast : null),
  querySelector: (sel) => (sel === 'meta[name="csrf-token"]' ? { content: "tok" } : null),
  createElement: () => element(),
  body: Object.assign(body, { appendChild(c) { toast = c; return c; } }),
  visibilityState: "visible",
};
global.fetch = (url, options) => {
  posts.push([url, options.body, options.headers["X-CSRF-Token"]]);
  return Promise.resolve({ status: 200, json: () => Promise.resolve({ status: "saved", change: 9, key: "7", mid: 7 }) });
};
global.setInterval = () => 0;
eval(fs.readFileSync(process.argv[1], "utf8"));
const G = window.CalendarGestures;
const fire = (name, event) => (listeners[name] || []).forEach((fn) => fn(event));
const out = {};
const tick = () => new Promise((r) => setTimeout(r, 5));

// --- arithmetic on the wall clock
out.shift = [G.shiftWall("2026-10-24T22:00", 600), G.shiftWall("2026-10-31T23:45", 15), G.shiftWall("2027-03-27T23:30", 24 * 60)];
out.days = [G.dayDifference("2026-10-20", "2026-10-22"), G.dayDifference("2026-10-24", "2026-10-20"), G.dayDifference("2026-10-25", "2026-10-26")];
const timed = { mid: "7", occurrence: "", start: "2026-10-20T09:00", end: "2026-10-20T10:30", change: "4", guests: 0, allDay: false };
out.planMove = G.planMove(timed, "2026-10-21T09:45");
out.planResize = G.planResize(timed, "2026-10-20T11:15");
out.planCreate = G.planCreate("2026-10-21", 54, 58);
out.planCreateToMidnight = G.planCreate("2026-10-21", 90, 95).fields;
const chip = { mid: "8", occurrence: "20261026T090000Z", start: "2026-10-22", end: "2026-10-23", change: "2", guests: 0, allDay: true };
out.planAllDay = G.planMove(chip, "2026-10-24T00:00");

// --- the order of a change
function fakes(answers) {
  const log = [];
  const deps = {
    post: (url, fields) => { log.push(["post", url, fields]); return Promise.resolve(answers.shift()); },
    refresh: () => log.push(["refresh"]),
    toast: (text, buttons, ms) => log.push(["toast", text, buttons.map((b) => b.label), ms, buttons]),
    ask: (question, send, cancel) => log.push(["ask", question, send, cancel]),
    hold: (label, ms, commit, undo) => log.push(["hold", label, ms, commit, undo]),
  };
  return { log, deps };
}
const names = (log) => log.map((l) => l[0]);
(async () => {
  // no invitees: POST now, refresh, an Undo bar for 5 s; Undo posts the way back with the new version
  let f = fakes([{ status: 200, body: { change: 9, key: "7" } }, { status: 200, body: {} }]);
  const plain = G.planMove(timed, "2026-10-21T09:45");
  G.commitChange(plain, f.deps);
  out.plainFirst = names(f.log);
  await tick();
  out.plainAfter = names(f.log);
  out.plainPost = f.log[0][2];
  const toastEntry = f.log.find((l) => l[0] === "toast");
  out.plainToast = [toastEntry[1], toastEntry[2], toastEntry[3]];
  toastEntry[4][0].run();
  await tick();
  out.undoPost = f.log.filter((l) => l[0] === "post")[1][2];

  // invitees: ask first, no POST; Cancel puts it back
  f = fakes([]);
  G.commitChange(G.planMove({ ...timed, guests: 2 }, "2026-10-21T09:45"), f.deps);
  out.askedFirst = [names(f.log), f.log[0][1]];
  f.log[0][3]();
  out.afterCancel = names(f.log);

  // invitees: Send holds the Undo, and only the end of the 5 s posts (with send_update)
  f = fakes([{ status: 200, body: { change: 9, key: "7" } }]);
  G.commitChange(G.planMove({ ...timed, guests: 1 }, "2026-10-21T09:45"), f.deps);
  out.oneInvitee = f.log[0][1];
  f.log[0][2](); // Send
  out.afterSend = [names(f.log), f.log[1][1], f.log[1][2]];
  f.log[1][3](); // the 5 s are up
  await tick();
  out.afterHold = names(f.log);
  out.heldPost = f.log.find((l) => l[0] === "post")[2].send_update;
  // once it has gone out there is no Undo after the fact (it would post without send_update, the
  // server would answer 428 and nothing would happen): the bar only says it was done
  const sentToast = f.log.find((l) => l[0] === "toast");
  out.afterSendToast = [sentToast[1], sentToast[2]];

  // a stale count (none on the page, three on the server): Send posts with send_update, no Undo after
  f = fakes([{ status: 428, body: { invitees: 3 } }, { status: 200, body: { change: 9, key: "7" } }]);
  G.commitChange(G.planMove(timed, "2026-10-21T09:45"), f.deps);
  await tick();
  f.log.find((l) => l[0] === "ask")[2](); // Send
  f.log.find((l) => l[0] === "hold")[3](); // the 5 s are up
  await tick();
  out.staleSent = [
    f.log.filter((l) => l[0] === "post").map((l) => l[2].send_update || null),
    f.log.filter((l) => l[0] === "toast").map((l) => l[2]),
  ];

  // an Undo the server refuses says so (and redraws), it never fails silently
  for (const status of [428, 409]) {
    f = fakes([{ status: 200, body: { change: 9, key: "7" } }, { status, body: { invitees: 2 } }]);
    G.commitChange(G.planMove(timed, "2026-10-21T09:45"), f.deps);
    await tick();
    f.log.find((l) => l[0] === "toast")[4][0].run();
    await tick();
    const toasts = f.log.filter((l) => l[0] === "toast");
    out["undoRefused" + status] = [toasts.length, toasts[toasts.length - 1][1], toasts[toasts.length - 1][2], names(f.log).slice(-1)[0]];
  }

  // invitees: Send then Undo -- nothing was ever posted
  f = fakes([]);
  G.commitChange(G.planMove({ ...timed, guests: 1 }, "2026-10-21T09:45"), f.deps);
  f.log[0][2]();
  f.log[1][4](); // Undo
  out.sendThenUndo = names(f.log);

  // the server may know better than the page: 428 asks again with ITS count; 409 says so
  f = fakes([{ status: 428, body: { invitees: 3 } }]);
  G.commitChange(G.planMove(timed, "2026-10-21T09:45"), f.deps);
  await tick();
  out.stale = f.log.find((l) => l[0] === "ask")[1];
  f = fakes([{ status: 409, body: {} }]);
  G.commitChange(G.planMove(timed, "2026-10-21T09:45"), f.deps);
  await tick();
  out.conflict = [f.log.find((l) => l[0] === "toast")[1], names(f.log).includes("refresh")];

  // --- a pointer drag, down to the POST it makes
  const grids = {};
  const makeColumn = (date, left) => {
    const grid = { children: [], getBoundingClientRect: () => ({ top: 0, height: 960 }), appendChild(n) { n.parentNode = grid; grid.children.push(n); return n; } };
    grids[date] = grid;
    return { getAttribute: (n) => (n === "data-date" ? date : null), getBoundingClientRect: () => ({ left, right: left + 100 }), querySelector: (s) => (s === ".cal-grid" ? grid : null) };
  };
  const colA = makeColumn("2026-10-20", 0);
  const colB = makeColumn("2026-10-21", 100);
  const attrs = { "data-event": "7", "data-start": "2026-10-20T09:00", "data-end": "2026-10-20T10:30", "data-change": "4", "data-guests": "0" };
  const block = { className: "cal-event cal-red r-37 s-6", parentNode: grids["2026-10-20"], classList: { add() {}, remove() {} }, getAttribute: (n) => attrs[n] || null,
    closest(sel) { return sel === ".cal-col[data-date]" ? colA : null; } };
  const hit = (map) => ({ closest: (sel) => (sel in map ? map[sel] : null) });
  global.document.querySelectorAll = (sel) => (sel === ".cal-col[data-date]" ? [colA, colB] : []);
  const down = hit({ ".cal-event[data-movable]": block });
  fire("pointerdown", { target: down, button: 0, pointerType: "mouse", clientX: 50, clientY: 365 });
  fire("pointermove", { clientX: 150, clientY: 395, preventDefault() {} }); // a day right, three rows down
  out.dragClass = block.className;
  out.dragParent = block.parentNode === grids["2026-10-21"];
  fire("pointerup", {});
  await tick();
  out.dragPost = posts.length ? posts[posts.length - 1] : null;

  // a press that never moves is a click: nothing is posted
  const before = posts.length;
  fire("pointerdown", { target: down, button: 0, pointerType: "mouse", clientX: 50, clientY: 365 });
  fire("pointermove", { clientX: 51, clientY: 366, preventDefault() {} });
  fire("pointerup", {});
  await tick();
  out.clickPosts = posts.length - before;

  // resize: the handle is a child, the bottom edge moves two rows
  const resizeBlock = { ...block, className: "cal-event cal-red r-37 s-6", parentNode: grids["2026-10-20"] };
  const handle = hit({ ".cal-event[data-movable]": resizeBlock, ".cal-resize": {} });
  fire("pointerdown", { target: handle, button: 0, pointerType: "mouse", clientX: 50, clientY: 420 });
  fire("pointermove", { clientX: 50, clientY: 440, preventDefault() {} });
  out.resizeClass = resizeBlock.className;
  fire("pointerup", {});
  await tick();
  out.resizePost = posts[posts.length - 1];

  // create: drag over empty time from 10:00 down to 11:00 (rows 40 .. 43)
  const empty = hit({ ".cal-event": null, ".cal-col[data-date] .cal-grid": {}, ".cal-col[data-date]": colB });
  fire("pointerdown", { target: empty, button: 0, pointerType: "mouse", clientX: 150, clientY: 405 });
  fire("pointermove", { clientX: 150, clientY: 435, preventDefault() {} });
  out.ghost = grids["2026-10-21"].children.length ? grids["2026-10-21"].children[grids["2026-10-21"].children.length - 1].className : "";
  fire("pointerup", {});
  await tick();
  out.createPost = posts[posts.length - 1];
  out.createThenOpens = loaded.length ? loaded[loaded.length - 1] : null;

  // a meeting asks about its guests; Back draws the pane anew: the question goes unanswered, nothing
  // is posted, and the next drag starts. A change that waits out its Undo is not touched by Back.
  const meeting = { ...block, className: "cal-event cal-red r-37 s-6", parentNode: grids["2026-10-20"], getAttribute: (k) => (k === "data-guests" ? "2" : attrs[k] || null) };
  const drag = () => {
    fire("pointerdown", { target: hit({ ".cal-event[data-movable]": meeting }), button: 0, pointerType: "mouse", clientX: 50, clientY: 365 });
    fire("pointermove", { clientX: 50, clientY: 395, preventDefault() {} });
    fire("pointerup", {});
    return toast.hidden ? null : toast.children.map((c) => c.textContent);
  };
  toast = null;
  const posted = posts.length;
  out.back = [drag()];
  fire("htmx:historyCacheMissLoad", { detail: {} });
  out.back.push(toast.hidden);
  toast = null;
  out.back.push(drag());
  toast.children[1].listeners.click(); // Send
  fire("htmx:historyCacheMissLoad", { detail: {} });
  out.back.push(toast.hidden, posts.length - posted);

  // the answered invitation redraws the pane
  const n = loaded.length;
  fire("invitation-answered", {});
  out.answeredReloads = [loaded.length - n, loaded[loaded.length - 1]];
  console.log(JSON.stringify(out));
  process.exit(0);
})();
"""


@pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)
def test_the_drag_gestures_plan_order_and_post_as_the_server_expects() -> None:
    assert NODE is not None
    result = subprocess.run(  # noqa: S603
        [NODE, "-e", HARNESS, str(STATIC_ROOT / "js" / "calendar.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    out = json.loads(result.stdout)
    # wall-clock arithmetic: it never crosses a time zone, so a clock change cannot move it
    assert out["shift"] == ["2026-10-25T08:00", "2026-11-01T00:00", "2027-03-28T23:30"]
    assert out["days"] == [2, -4, 1]
    base = {"change_number": "4", "occ": ""}
    assert out["planMove"]["url"] == "/calendar/event/7/move"
    assert out["planMove"]["fields"] == {"start_date": "2026-10-21", "start_time": "09:45", **base}
    assert out["planMove"]["undoFields"] == {
        "start_date": "2026-10-20",
        "start_time": "09:00",
        **base,
    }
    assert out["planResize"]["url"] == "/calendar/event/7/resize"
    assert out["planResize"]["fields"] == {"end_date": "2026-10-20", "end_time": "11:15", **base}
    assert out["planResize"]["undoFields"] == {
        "end_date": "2026-10-20",
        "end_time": "10:30",
        **base,
    }
    assert out["planCreate"]["url"] == "/calendar/event/new"
    assert out["planCreate"][
        "fields"
    ] == {  # rows 54..58: 13:30 up to the end of row 58 (the end is exclusive)
        "title": "",
        "start_date": "2026-10-21",
        "start_time": "13:30",
        "end_date": "2026-10-21",
        "end_time": "14:45",
    }
    assert out["planCreateToMidnight"]["end_date"] == "2026-10-22"
    assert out["planCreateToMidnight"]["end_time"] == "00:00"
    # an all-day chip is a date and its occurrence is named
    assert out["planAllDay"]["fields"] == {
        "start_date": "2026-10-24",
        "start_time": "",
        "change_number": "2",
        "occ": "20261026T090000Z",
    }
    # no invitees: the POST goes at once, then the page redraws and offers Undo for 5 s
    assert out["plainFirst"] == ["post"]
    assert out["plainAfter"] == ["post", "refresh", "toast"]
    assert "send_update" not in out["plainPost"]
    assert out["plainToast"] == ["Event moved", ["Undo"], 5000]
    assert out["undoPost"] == {
        "start_date": "2026-10-20",
        "start_time": "09:00",
        "change_number": "9",
        "occ": "",
    }
    # invitees: asked first (and nothing posted); Cancel puts it back
    assert out["askedFirst"] == [["ask"], "Send update to 2 invitees?"]
    assert out["afterCancel"] == ["ask", "refresh"]
    # Send starts the 5 s Undo, and the POST (with send_update) waits for it to run out
    assert out["oneInvitee"] == "Send update to 1 invitee?"
    assert out["afterSend"] == [["ask", "hold"], "Event moved", 5000]
    assert out["afterHold"] == ["ask", "hold", "post", "refresh", "toast"]
    assert out["heldPost"] == "1"
    assert out["afterSendToast"] == ["Event moved", []]  # no Undo once the update has gone out
    assert out["staleSent"] == [[None, "1"], [[]]]
    assert out["undoRefused428"] == [
        2,
        "That would send an update to the invitees. Move the event instead.",
        [],
        "refresh",
    ]
    assert out["undoRefused409"] == [
        2,
        "This event changed somewhere else. It was reloaded.",
        [],
        "refresh",
    ]
    # Undo before the POST: nobody is mailed (the pane is redrawn from the server, unchanged)
    assert out["sendThenUndo"] == ["ask", "hold", "refresh"]
    # the server's word wins over the page's count; a conflict is said and the pane reloaded
    assert out["stale"] == "Send update to 3 invitees?"
    assert out["conflict"] == ["This event changed somewhere else. It was reloaded.", True]
    # a real drag: a day to the right and three rows down, the block follows, then the POST
    assert out["dragClass"] == "cal-event cal-red r-40 s-6" and out["dragParent"] is True
    url, body, token = out["dragPost"]
    assert url == "/calendar/event/7/move" and token == "tok"
    assert (
        "start_date=2026-10-21" in body
        and "start_time=09%3A45" in body
        and "change_number=4" in body
    )
    assert out["clickPosts"] == 0  # a press that never moves is a click
    assert out["resizeClass"] == "cal-event cal-red r-37 s-8"  # two rows longer
    url, body, _ = out["resizePost"]
    assert (
        url == "/calendar/event/7/resize"
        and "end_date=2026-10-20" in body
        and "end_time=11%3A00" in body
    )
    assert out["ghost"] == "cal-event cal-ghost r-41 s-4"
    url, body, _ = out["createPost"]
    assert (
        url == "/calendar/event/new" and "start_time=10%3A00" in body and "end_time=11%3A00" in body
    )
    assert out["createThenOpens"] == [
        "GET",
        "/calendar?view=week&date=2026-10-20&event=7&edit=1",
        "#cal-pane",
    ]
    question = ["Send update to 2 invitees?", "Send", "Cancel"]
    assert out["back"] == [question, True, question, False, 0]
    assert out["answeredReloads"][0] == 1
    assert out["answeredReloads"][1][1] == "/calendar?view=week&date=2026-10-20"
