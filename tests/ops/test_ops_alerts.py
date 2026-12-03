"""The alert de-duplication state machine (pure: no clock, no network)."""

from __future__ import annotations

from collections.abc import Iterable

from pyxops import alerts
from pyxops.alerts import CheckState, Result, step

MIN = 60.0
H = 3600.0


def fail(key: str = "k", detail: str = "boom", confirm: int | None = None) -> Result:
    return Result(key, False, detail, "Label " + key, confirm)


def ok(key: str = "k") -> Result:
    return Result(key, True, "fine", "Label " + key)


def run(
    states: dict[str, CheckState],
    results: list[Result],
    t: float,
    suppressed: Iterable[str] = (),
    realert_s: float = alerts.DEFAULT_REALERT_S,
) -> list[alerts.Event]:
    return step(states, results, t, suppressed=suppressed, realert_s=realert_s)


def test_a_single_failing_run_does_not_alert() -> None:
    states: dict[str, CheckState] = {}
    assert run(states, [fail()], 0) == []
    assert states["k"].fails == 1 and not states["k"].alerted


def test_second_consecutive_failure_alerts_once() -> None:
    states: dict[str, CheckState] = {}
    run(states, [fail()], 0)
    events = run(states, [fail()], 5 * MIN)
    assert [e.kind for e in events] == ["alert"]
    assert events[0].since == 0 and events[0].detail == "boom"
    # and then nothing while it keeps failing, however many runs pass
    for i in range(3, 20):
        assert run(states, [fail()], i * 5 * MIN) == []


def test_a_blip_recovers_silently() -> None:
    states: dict[str, CheckState] = {}
    run(states, [fail()], 0)
    assert run(states, [ok()], 5 * MIN) == []
    assert states["k"].fails == 0
    # and a later single failure still needs confirming again
    assert run(states, [fail()], 10 * MIN) == []


def test_recovery_after_an_alert_says_so_once() -> None:
    states: dict[str, CheckState] = {}
    run(states, [fail()], 0)
    run(states, [fail()], 5 * MIN)
    events = run(states, [ok()], 20 * MIN)
    assert [e.kind for e in events] == ["recovered"]
    assert events[0].since == 0 and events[0].now == 20 * MIN
    assert run(states, [ok()], 25 * MIN) == []


def test_realert_while_failing_every_six_hours() -> None:
    states: dict[str, CheckState] = {}
    run(states, [fail()], 0)
    run(states, [fail()], 5 * MIN)  # alert at t=5min
    t = 5 * MIN
    realerts = []
    while t < 24 * H:
        t += 5 * MIN
        realerts += [e for e in run(states, [fail()], t, realert_s=6 * H) if e.kind == "realert"]
    assert len(realerts) == 3  # ~6h, ~12h, ~18h after the first alert (24h not reached)
    assert all(abs((e.now - 5 * MIN) % (6 * H)) < 5 * MIN for e in realerts)


def test_detail_changes_do_not_cause_new_alerts() -> None:
    states: dict[str, CheckState] = {}
    run(states, [fail(detail="98% used")], 0)
    run(states, [fail(detail="98% used")], 5 * MIN)
    assert run(states, [fail(detail="99% used")], 10 * MIN) == []
    assert states["k"].detail == "99% used"


def test_per_check_confirm_override() -> None:
    states: dict[str, CheckState] = {}
    events = run(states, [fail(confirm=1)], 0)
    assert [e.kind for e in events] == ["alert"]
    states2: dict[str, CheckState] = {}
    assert run(states2, [fail(confirm=3)], 0) == []
    assert run(states2, [fail(confirm=3)], 300) == []
    assert [e.kind for e in run(states2, [fail(confirm=3)], 600)] == ["alert"]


def test_independent_checks_do_not_interfere() -> None:
    states: dict[str, CheckState] = {}
    run(states, [fail("a"), ok("b")], 0)
    events = run(states, [fail("a"), fail("b")], 5 * MIN)
    assert [e.key for e in events] == ["a"]
    events = run(states, [ok("a"), fail("b")], 10 * MIN)
    assert [(e.key, e.kind) for e in events] == [("a", "recovered"), ("b", "alert")]


def test_suppressed_checks_keep_their_state_and_report_nothing() -> None:
    states: dict[str, CheckState] = {}
    run(states, [fail("a")], 0)
    run(states, [fail("a")], 5 * MIN)  # alerting
    # maintenance: "a" is not run at all
    assert run(states, [], 10 * MIN, suppressed=["a"]) == []
    assert states["a"].alerted and states["a"].fails == 2
    # window over, still failing: no duplicate alert, and a recovery is reported
    assert run(states, [fail("a")], 15 * MIN) == []
    assert [e.kind for e in run(states, [ok("a")], 20 * MIN)] == ["recovered"]


def test_checks_that_no_longer_exist_are_forgotten() -> None:
    states: dict[str, CheckState] = {}
    run(states, [fail("gone")], 0)
    run(states, [ok("other")], 5 * MIN)
    assert "gone" not in states


def test_undelivered_alert_is_retried_next_run() -> None:
    states: dict[str, CheckState] = {}
    run(states, [fail()], 0)
    events = run(states, [fail()], 5 * MIN)
    alerts.undo_undelivered(states, events)
    retry = run(states, [fail()], 10 * MIN)
    assert [e.kind for e in retry] == ["alert"]
    assert retry[0].since == 0


def test_undelivered_recovery_is_retried_next_run() -> None:
    states: dict[str, CheckState] = {}
    run(states, [fail()], 0)
    run(states, [fail()], 5 * MIN)
    events = run(states, [ok()], 10 * MIN)
    assert [e.kind for e in events] == ["recovered"]
    alerts.undo_undelivered(states, events)
    again = run(states, [ok()], 15 * MIN)
    assert [e.kind for e in again] == ["recovered"]
    assert run(states, [ok()], 20 * MIN) == []


def test_undelivered_realert_keeps_its_original_schedule() -> None:
    states: dict[str, CheckState] = {}
    run(states, [fail()], 0)
    run(states, [fail()], 5 * MIN)
    events = run(states, [fail()], 5 * MIN + 6 * H, realert_s=6 * H)
    assert [e.kind for e in events] == ["realert"]
    alerts.undo_undelivered(states, events)
    assert [e.kind for e in run(states, [fail()], 10 * MIN + 6 * H, realert_s=6 * H)] == ["realert"]


def test_state_round_trips_through_json() -> None:
    states: dict[str, CheckState] = {}
    run(states, [fail("a")], 0)
    run(states, [fail("a")], 300)
    again = alerts.states_from_json(alerts.states_to_json(states))
    assert again == states
    assert alerts.states_from_json("garbage") == {}
    # unknown fields are ignored (a fresh state); non-dict entries are dropped
    assert alerts.states_from_json({"x": {"unknown_field": 1}, "y": "no"}) == {"x": CheckState()}


def test_single_event_message_format() -> None:
    states: dict[str, CheckState] = {}
    run(states, [fail("disk.root", "98% used")], 0)
    ev = run(states, [fail("disk.root", "98% used")], 300)[0]
    title, body, prio, tags = alerts.format_event(ev)
    assert title == "[pyx] ALERT: Label disk.root"
    assert body.startswith("98% used (since ")
    assert prio == "high" and tags
    rec = run(states, [ok("disk.root")], 3600)[0]
    title, body, prio, _ = alerts.format_event(rec)
    assert title == "[pyx] OK: Label disk.root" and "after 1 h" in body and prio == "low"


def test_batch_of_several_events_is_one_message_with_a_line_each() -> None:
    states: dict[str, CheckState] = {}
    results = [fail(f"c{i}", f"detail {i}", confirm=1) for i in range(12)]
    events = run(states, results, 0)
    title, body, prio, _ = alerts.format_batch(events)
    assert title == "[pyx] 12 problem(s)"
    lines = body.splitlines()
    assert len(lines) == 9 and lines[-1] == "... and 4 more"
    assert prio == "high"
    # a mixed batch
    states2: dict[str, CheckState] = {}
    run(states2, [fail("a", confirm=1), fail("b", confirm=1)], 0)
    mixed = run(states2, [ok("a"), fail("c", confirm=1), fail("b", confirm=1)], 600)
    title, body, _, _ = alerts.format_batch(mixed)
    assert title == "[pyx] 1 problem(s), 1 recovered"
