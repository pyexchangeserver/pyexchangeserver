"""The 5-minute monitor: run every check, de-duplicate, notify, ping the dead-man switch.

    python -m pyxops.monitor            # what pyx-monitor.timer runs
    python -m pyxops.monitor --dry-run  # run the checks, print the verdicts, change nothing

Flow of one run: take a lock (a slow run never overlaps the next) -> run the checks -> advance the
per-check state machine (:mod:`pyxops.alerts`) -> send at most ONE ntfy message for whatever changed
-> save state -> if every check is ok, ping ``PYX_HEALTHCHECK_URL`` (the external dead-man switch:
its silence means "the monitor, the box or the network is down", which nothing on the box could
report).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import sys
import time
from collections.abc import Callable

from . import alerts, maintenance
from .checks import MAINTENANCE_SUPPRESSED_PREFIXES, Deps, all_checks, run_all
from .common import (
    Redactor,
    Settings,
    atomic_write_json,
    load_secrets,
    log,
    ping_healthcheck,
    read_json,
    send_ntfy,
)

REALERT_HOURS_DEFAULT = 6.0

Sender = Callable[..., bool]


def load_state(settings: Settings) -> tuple[dict[str, alerts.CheckState], float | None]:
    raw = read_json(settings.state_dir / "monitor_state.json")
    if not isinstance(raw, dict):
        return {}, None
    first = raw.get("first_seen")
    return alerts.states_from_json(raw.get("checks")), first if isinstance(
        first, (int, float)
    ) else None


def save_state(
    settings: Settings, states: dict[str, alerts.CheckState], first_seen: float, now: float
) -> None:
    atomic_write_json(
        settings.state_dir / "monitor_state.json",
        {"first_seen": first_seen, "last_run": now, "checks": alerts.states_to_json(states)},
    )


def run_once(
    settings: Settings,
    deps: Deps,
    *,
    send: Sender = send_ntfy,
    ping: Sender = ping_healthcheck,
    realert_hours: float = REALERT_HOURS_DEFAULT,
    dry_run: bool = False,
) -> tuple[list[alerts.Result], list[alerts.Event]]:
    """One monitor pass. Returns the results and the events (notified or not)."""
    now = deps.now()
    redact = Redactor(deps.secrets.values())
    states, first_seen = load_state(settings)
    first_seen = first_seen if first_seen is not None else now
    deps.first_seen = first_seen
    window = maintenance.active(settings, now)

    def suppressed(key: str) -> bool:
        return window is not None and key.startswith(MAINTENANCE_SUPPRESSED_PREFIXES)

    results = run_all(deps, log=lambda m: log(m, redact=redact), skip=suppressed)
    skipped = [key for key, _fn in all_checks(deps) if suppressed(key)]
    events = alerts.step(
        states,
        results,
        now,
        suppressed=skipped,
        realert_s=realert_hours * 3600,
    )
    if dry_run:
        return results, events
    if events:
        title, body, priority, tags = alerts.format_batch(events)
        delivered = send(
            deps.secrets.ntfy_url, title, body, priority=priority, tags=tags, redact=redact
        )
        if not delivered:
            log("notification could not be delivered; will retry next run", redact=redact)
            alerts.undo_undelivered(states, events)
    save_state(settings, states, first_seen, now)
    if all(r.ok for r in results):
        ping(deps.secrets.healthcheck_url, redact=redact)
    return results, events


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pyxops.monitor")
    parser.add_argument(
        "--dry-run", action="store_true", help="run checks, notify nothing, save nothing"
    )
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    secrets = load_secrets(settings)
    redact = Redactor(secrets.values())
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    lock = (settings.state_dir / "monitor.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another monitor run is still going; skipping this one")
        return 0
    try:
        deps = Deps(settings=settings, secrets=secrets, now=time.time)
        results, events = run_once(settings, deps, dry_run=args.dry_run)
        bad = [r for r in results if not r.ok]
        for r in results:
            log(f"{'ok  ' if r.ok else 'FAIL'} {r.key}: {r.detail}", redact=redact)
        log(
            f"monitor: {len(results) - len(bad)} ok, {len(bad)} failing, "
            f"{len(events)} notification(s)" + (" [dry run]" if args.dry_run else ""),
            redact=redact,
        )
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
