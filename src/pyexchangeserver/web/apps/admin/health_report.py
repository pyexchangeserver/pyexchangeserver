"""Gathering the health picture for the Health page and the Dashboard: the in-process checks
(:mod:`adminops.healthchecks`) and the monitor's last results from the helper. Works with the
helper absent: the monitor part then says what is missing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime

from ....adminops import healthchecks
from ....adminops.healthchecks import BAD, INFO, OK, WARN, Check
from ....config import Config
from ....rspamd import RspamdClient
from ...core.dbwork import DbWork
from . import helper_access

MONITOR_STALE = 3600.0
RSPAMD_WAIT = 4.0


@dataclass(frozen=True)
class MonitorView:
    """What the monitor (a timer on the machine, run by the helper's status) last found."""

    present: bool
    problem: str = ""
    active: str = ""
    last_run: datetime | None = None
    failing: tuple[str, ...] = ()
    services: tuple[tuple[str, str], ...] = ()

    @property
    def status(self) -> str:
        if not self.present:
            return INFO
        if self.failing:
            return BAD
        if self.active != "active" or self.last_run is None:
            return INFO
        stale = (datetime.now(UTC) - self.last_run).total_seconds() > MONITOR_STALE
        return WARN if stale else OK


@dataclass(frozen=True)
class Report:
    checks: tuple[Check, ...]
    monitor: MonitorView
    helper_present: bool

    @property
    def status(self) -> str:
        parts = [*self.checks, Check("monitor", "Monitor", self.monitor.status, "")]
        return healthchecks.worst(parts)


async def _rspamd_answers(config: Config) -> bool | None:
    client = RspamdClient.from_config(config)
    if client is None:
        return None
    try:
        return await asyncio.wait_for(client.stats(), RSPAMD_WAIT) is not None
    except TimeoutError:
        return False


def _monitor(view: helper_access.HelperView) -> MonitorView:
    st = view.status
    if st is None:
        return MonitorView(False, problem=view.problem)
    timer = st.timers.get("pyx-monitor.timer", {})
    last = (
        datetime.fromtimestamp(st.monitor_last_run, UTC)
        if st.monitor_last_run is not None
        else None
    )
    return MonitorView(
        True,
        active=timer.get("active", ""),
        last_run=last,
        failing=st.monitor_failing,
        services=tuple(sorted(st.services.items())),
    )


async def gather(dbwork: DbWork, config: Config) -> Report:
    local, answered, view = await asyncio.gather(
        dbwork.read(lambda s: healthchecks.local_checks(s, config), key="admin-health"),
        _rspamd_answers(config),
        helper_access.probe(),
    )
    checks = (*local, healthchecks.rspamd_check(config, answered))
    return Report(checks, _monitor(view), view.present)
