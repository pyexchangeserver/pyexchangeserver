"""A fake ``pyx-admin-helper`` client for the admin panel tests: it records every call, answers
from fields the test sets, and can be absent. Nothing here touches a socket or the machine."""

from __future__ import annotations

from typing import Any

from pyexchangeserver.adminops.audit import Anchor
from pyexchangeserver.adminops.helperclient import (
    ComponentResult,
    HelperRefused,
    HelperUnavailable,
    JournalResult,
    RestartState,
    ServerStatus,
)


def restart_state(state: str = "ok", message: str = "", *, reverted: bool = False) -> RestartState:
    return RestartState(
        state=state,
        message=message,
        started_at="2026-11-06T12:00:00Z",
        finished_at=None if state == "running" else "2026-11-06T12:00:30Z",
        reverted=reverted,
        revert_ok=True if reverted else None,
        attempts=(),
    )


class FakeHelper:
    def __init__(self, *, absent: bool = False) -> None:
        self.absent = absent
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.docker = True
        self.containers: dict[str, str] = {}
        self.services = {"pyexchangeserver": "active", "litestream": "inactive"}
        self.timers: dict[str, dict[str, str]] = {}
        self.monitor_last_run: float | None = None
        self.monitor_failing: tuple[str, ...] = ()
        self.jobs: dict[str, dict[str, Any]] = {}
        self.configured = {"s3": False, "ssec_key": False, "ntfy": False, "rspamd_password": False}
        self.restart: RestartState | None = None
        self.journal_lines: tuple[str, ...] = ()
        self.refuse: dict[str, tuple[str, str]] = {}
        self.secret: dict[str, str] = {}
        self.data: dict[str, dict[str, Any]] = {}
        self.anchors: list[Anchor] = []

    def _enter(self, verb: str, **args: Any) -> None:
        self.calls.append((verb, args))
        if self.absent:
            raise HelperUnavailable("the helper socket does not exist")
        if verb in self.refuse:
            code, message = self.refuse[verb]
            raise HelperRefused(code, message)

    def verbs(self) -> list[str]:
        return [v for v, _ in self.calls]

    async def status(self) -> ServerStatus:
        self._enter("status")
        return ServerStatus(
            docker=self.docker,
            containers=dict(self.containers),
            services=dict(self.services),
            timers=dict(self.timers),
            monitor_last_run=self.monitor_last_run,
            monitor_failing=self.monitor_failing,
            jobs=dict(self.jobs),
            configured=dict(self.configured),
            restart=self.restart,
        )

    async def restart_server(self) -> RestartState:
        self._enter("restart-server")
        self.restart = self.restart or restart_state("ok")
        return self.restart

    async def _component(self, verb: str, message: str = "done", **args: Any) -> ComponentResult:
        self._enter(verb, **args)
        return ComponentResult(
            message=message, data=dict(self.data.get(verb, {})), secret=self.secret.get(verb)
        )

    async def rspamd_enable(self) -> ComponentResult:
        return await self._component("rspamd-enable", "rspamd is running")

    async def rspamd_disable(self) -> ComponentResult:
        return await self._component("rspamd-disable", "rspamd is stopped")

    async def monitor_enable(self, **args: Any) -> ComponentResult:
        # as the real client: a name that is not known is not sent
        return await self._component("monitor-enable", **{k: v for k, v in args.items() if v})

    async def monitor_disable(self) -> ComponentResult:
        return await self._component("monitor-disable")

    async def alerts_configure(self, **args: Any) -> ComponentResult:
        return await self._component("alerts-configure", **args)

    async def alerts_test(self) -> ComponentResult:
        return await self._component("alerts-test", "test alert sent")

    async def alerts_send(self, **args: Any) -> ComponentResult:
        return await self._component("alerts-send", **args)

    async def backup_configure(self, **args: Any) -> ComponentResult:
        return await self._component("backup-configure", **args)

    async def backup_enable(self) -> ComponentResult:
        return await self._component("backup-enable")

    async def backup_disable(self) -> ComponentResult:
        return await self._component("backup-disable")

    async def audit_anchors(self) -> list[Anchor]:
        self._enter("audit-anchors")
        return list(self.anchors)

    async def journal(self, unit: str, *, level: str = "info", lines: int = 100) -> JournalResult:
        self._enter("journal", unit=unit, level=level, lines=lines)
        return JournalResult(unit=unit, lines=self.journal_lines)
