"""Alert de-duplication: alert on a state change, remind while it lasts, say when it is over.

A check is "failing" or "ok" on each monitor run (every 5 minutes). Per check this module keeps:

* ``fails`` -- consecutive failing runs. The first alert needs ``confirm`` of them (default 2) so a
  one-run blip (a restart, a network hiccup) never reaches the phone;
* ``alerted`` / ``last_alert`` -- whether an alert is outstanding and when it was last sent. While a
  check keeps failing it is repeated every ``realert_s`` (default 6 hours), not on every run;
* on the first ok run after an alert, one "recovered" message. A failure that never alerted
  (shorter than ``confirm`` runs) recovers silently.

The functions are pure (state in, state + events out) so the whole machine is unit-tested without
clocks or network. Delivery is the caller's job; :func:`undo_undelivered` rewinds the state of any
event whose notification could not be sent, so it is retried on the next run instead of lost.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

DEFAULT_CONFIRM = 2
DEFAULT_REALERT_S = 6 * 3600


@dataclass(frozen=True)
class Result:
    """One check's verdict for this run."""

    key: str
    ok: bool
    detail: str = ""
    label: str = ""
    #: consecutive failing runs required before the first alert (None = the default)
    confirm: int | None = None


@dataclass
class CheckState:
    fails: int = 0
    since: float | None = None  # when the current failing streak began
    alerted: bool = False
    last_alert: float | None = None
    detail: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CheckState:
        known = {
            k: raw[k] for k in ("fails", "since", "alerted", "last_alert", "detail") if k in raw
        }
        return cls(**known)


@dataclass(frozen=True)
class Event:
    kind: Literal["alert", "realert", "recovered"]
    key: str
    label: str
    detail: str
    since: float | None
    now: float
    #: what ``last_alert`` / ``alerted`` were before this event, for :func:`undo_undelivered`
    prev_last_alert: float | None = None
    prev_alerted: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


def step(
    states: dict[str, CheckState],
    results: Iterable[Result],
    now: float,
    *,
    suppressed: Iterable[str] = (),
    confirm: int = DEFAULT_CONFIRM,
    realert_s: float = DEFAULT_REALERT_S,
) -> list[Event]:
    """Advance ``states`` (mutated in place) by one run and return the notifications due.

    ``suppressed`` keys (a maintenance window) keep their state untouched and report nothing.
    A key that is neither in ``results`` nor suppressed is dropped: the check no longer exists."""
    events: list[Event] = []
    suppressed = set(suppressed)
    seen: set[str] = set(suppressed)
    for res in results:
        seen.add(res.key)
        st = states.setdefault(res.key, CheckState())
        label = res.label or res.key
        if res.ok:
            if st.alerted:
                events.append(
                    Event(
                        "recovered", res.key, label, res.detail, st.since, now, st.last_alert, True
                    )
                )
            st.fails, st.since, st.alerted, st.last_alert, st.detail = 0, None, False, None, ""
            continue
        st.fails += 1
        st.detail = res.detail
        if st.since is None:
            st.since = now
        need = res.confirm if res.confirm is not None else confirm
        if not st.alerted:
            if st.fails >= need:
                events.append(
                    Event("alert", res.key, label, res.detail, st.since, now, None, False)
                )
                st.alerted, st.last_alert = True, now
        elif st.last_alert is None or now - st.last_alert >= realert_s:
            events.append(
                Event("realert", res.key, label, res.detail, st.since, now, st.last_alert, True)
            )
            st.last_alert = now
    for key in [k for k in states if k not in seen]:
        del states[key]
    return events


def undo_undelivered(states: dict[str, CheckState], undelivered: Iterable[Event]) -> None:
    """Rewind the state of events whose notification failed, so the next run emits them again."""
    for ev in undelivered:
        st = states.get(ev.key)
        if st is None:
            states[ev.key] = CheckState(
                fails=1,
                since=ev.since,
                alerted=True,
                last_alert=ev.prev_last_alert,
                detail=ev.detail,
            )
            continue
        if ev.kind == "recovered":
            # the check recovered but we could not say so: stay "alerted" and recover again next run
            st.alerted, st.last_alert = True, ev.prev_last_alert
            st.since = ev.since
        else:
            st.alerted, st.last_alert = ev.prev_alerted, ev.prev_last_alert


def states_to_json(states: Mapping[str, CheckState]) -> dict[str, Any]:
    return {k: asdict(v) for k, v in states.items()}


def states_from_json(raw: Any) -> dict[str, CheckState]:
    out: dict[str, CheckState] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, dict):
                try:
                    out[str(k)] = CheckState.from_dict(v)
                except TypeError:
                    continue
    return out


# --------------------------------------------------------------------------- #
# message formatting
# --------------------------------------------------------------------------- #


def _hhmm(ts: float | None) -> str:
    return "?" if ts is None else datetime.fromtimestamp(ts, UTC).strftime("%H:%M UTC")


def _dur(seconds: float) -> str:
    seconds = max(int(seconds), 0)
    if seconds < 3600:
        return f"{max(seconds // 60, 1)} min"
    if seconds < 172800:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} d"


def format_event(ev: Event) -> tuple[str, str, str, str]:
    """(title, one short line, ntfy priority, ntfy tags) for one event. No secrets by construction:
    labels and details come from the check code, never from mail content."""
    if ev.kind == "recovered":
        span = f" after {_dur(ev.now - ev.since)}" if ev.since is not None else ""
        return (
            f"[pyx] OK: {ev.label}",
            f"Recovered{span}. {ev.detail}".strip(),
            "low",
            "white_check_mark",
        )
    if ev.kind == "realert":
        span = f"for {_dur(ev.now - ev.since)}" if ev.since is not None else "still"
        return (
            f"[pyx] STILL FAILING: {ev.label}",
            f"{ev.detail} (failing {span})",
            "default",
            "warning",
        )
    return (
        f"[pyx] ALERT: {ev.label}",
        f"{ev.detail} (since {_hhmm(ev.since)})",
        "high",
        "rotating_light",
    )


def format_batch(events: list[Event]) -> tuple[str, str, str, str]:
    """One notification for a run: the single event as is, or a summary with a line per event."""
    if len(events) == 1:
        return format_event(events[0])
    rank = {"min": 0, "low": 1, "default": 2, "high": 3, "urgent": 4}
    lines: list[str] = []
    best = "low"
    for ev in events[:8]:
        title, body, prio, _tags = format_event(ev)
        verb = {"alert": "ALERT", "realert": "STILL", "recovered": "OK"}[ev.kind]
        lines.append(f"{verb} {ev.label}: {body}")
        if rank[prio] > rank[best]:
            best = prio
    if len(events) > 8:
        lines.append(f"... and {len(events) - 8} more")
    alerts = sum(1 for e in events if e.kind != "recovered")
    title = (
        f"[pyx] {alerts} problem(s)"
        + (f", {len(events) - alerts} recovered" if alerts < len(events) else "")
        if alerts
        else f"[pyx] OK: {len(events)} recovered"
    )
    return title, "\n".join(lines), best, "warning" if alerts else "white_check_mark"
