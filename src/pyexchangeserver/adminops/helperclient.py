"""The server's side of ``pyx-admin-helper``: an async client, typed results.

The helper is a root service on a unix socket (``deployment/ops/pyx_admin_helper.py``). This module
speaks its one-request-per-connection JSON protocol and nothing else: it imports no web, EAS or EWS
code, so any layer can use it.

Failure is told apart on purpose:

* :class:`HelperUnavailable` -- the socket is missing, refuses us, or the helper never answers. The
  panels catch exactly this and show the commands to run by hand instead of a button.
* :class:`HelperMissing` -- there is no socket at all: this machine has no helper, or its socket
  unit is stopped (a subclass of :class:`HelperUnavailable`).
* :class:`HelperTimeout` -- it accepted the call but did not answer in the verb's time (a subclass
  of :class:`HelperUnavailable`: for a restart, the outcome is then in ``status()``, see below).
* :class:`HelperRefused` -- it answered "no" (bad request, ``exists``, ``not_configured``, ``busy``,
  ``failed`` ...). ``code`` is its short error name.

A restart of the server kills this process's connection to the helper when the server itself is the
caller, so the answer of ``restart_server()`` may never arrive. The helper writes its outcome to a
state file; ``status()`` returns it as ``ServerStatus.restart``.
"""

from __future__ import annotations

import asyncio
import json
import socket
from dataclasses import dataclass, field
from typing import Any

from .audit import Anchor

DEFAULT_SOCKET = "/run/pyx-admin-helper.sock"
MAX_REPLY_BYTES = 1 << 20

#: seconds the client waits for each verb (the restart waits for two server starts and a revert)
TIMEOUTS: dict[str, float] = {
    "status": 60.0,
    "restart-server": 330.0,
    "rspamd-enable": 660.0,
    "rspamd-disable": 150.0,
    "monitor-enable": 90.0,
    "monitor-disable": 90.0,
    "alerts-configure": 30.0,
    "alerts-test": 40.0,
    "alerts-send": 40.0,
    "backup-configure": 30.0,
    "backup-enable": 90.0,
    "backup-disable": 90.0,
    "journal": 40.0,
    "audit-anchor": 10.0,
    "audit-anchors": 20.0,
}
CONNECT_TIMEOUT = 5.0


class HelperError(Exception):
    """Base of everything this client raises."""


class HelperUnavailable(HelperError):  # noqa: N818
    """The helper cannot be reached: no socket, connection refused, or no (valid) answer."""


class HelperMissing(HelperUnavailable):
    """There is no helper socket on this machine."""


class HelperTimeout(HelperUnavailable):
    """The helper did not answer within the verb's time."""


class HelperRefused(HelperError):  # noqa: N818
    """The helper answered with an error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class RestartState:
    #: running | ok | reverted | failed | interrupted
    state: str
    message: str
    started_at: str
    finished_at: str | None
    reverted: bool
    revert_ok: bool | None
    attempts: tuple[dict[str, Any], ...]

    @property
    def finished(self) -> bool:
        return self.state in ("ok", "reverted", "failed", "interrupted")


@dataclass(frozen=True)
class ServerStatus:
    docker: bool
    containers: dict[str, str]
    services: dict[str, str]
    timers: dict[str, dict[str, str]]
    monitor_last_run: float | None
    monitor_failing: tuple[str, ...]
    jobs: dict[str, dict[str, Any]]
    configured: dict[str, bool]
    restart: RestartState | None


@dataclass(frozen=True)
class ComponentResult:
    """The answer of the component verbs. ``secret`` is a value shown once (the rspamd password,
    a new encryption key); never store or log it."""

    message: str
    data: dict[str, Any] = field(default_factory=dict)
    secret: str | None = None

    @property
    def docker_missing(self) -> bool:
        return self.data.get("docker") is False


@dataclass(frozen=True)
class JournalResult:
    unit: str
    lines: tuple[str, ...]


JOURNAL_UNITS = (
    "pyexchangeserver",
    "litestream",
    "pyx-monitor",
    "pyx-config-backup",
    "pyx-restore-drill",
    "pyx-dmarc-digest",
    "pyx-admin-helper",
)
JOURNAL_LEVELS = ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug")
JOURNAL_MAX_LINES = 500


def printable(text: str, limit: int) -> str:
    """``text`` as printable ASCII of at most ``limit`` characters (anything else becomes ``?``)."""
    cleaned = "".join(c if " " <= c <= "~" else "?" for c in text)
    return cleaned[:limit] or "?"


def _restart_state(raw: Any) -> RestartState | None:
    if not isinstance(raw, dict):
        return None
    return RestartState(
        state=str(raw.get("state", "")),
        message=str(raw.get("message", "")),
        started_at=str(raw.get("started_at", "")),
        finished_at=raw.get("finished_at"),
        reverted=bool(raw.get("reverted")),
        revert_ok=raw.get("revert_ok"),
        attempts=tuple(a for a in raw.get("attempts", []) if isinstance(a, dict)),
    )


class HelperClient:
    def __init__(
        self, socket_path: str = DEFAULT_SOCKET, *, timeouts: dict[str, float] | None = None
    ) -> None:
        self.socket_path = socket_path
        self.timeouts = {**TIMEOUTS, **(timeouts or {})}

    async def call(self, verb: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send one request; return the reply's ``data`` or raise. Prefer the typed methods."""
        payload = (
            json.dumps({"verb": verb, "args": args or {}}, separators=(",", ":")) + "\n"
        ).encode()
        total = self.timeouts.get(verb, 60.0)
        try:
            async with asyncio.timeout(total):
                return await self._exchange(payload)
        except TimeoutError:
            raise HelperTimeout(f"the helper did not answer {verb} in {total:g} s") from None

    async def _exchange(self, payload: bytes) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.setblocking(False)
            try:
                await asyncio.wait_for(loop.sock_connect(sock, self.socket_path), CONNECT_TIMEOUT)
            except FileNotFoundError:
                raise HelperMissing(
                    f"the helper socket {self.socket_path} does not exist"
                ) from None
            except (OSError, TimeoutError) as exc:
                raise HelperUnavailable(f"cannot reach the helper ({type(exc).__name__})") from None
            # The helper may say no and close without having read the request. Sending the rest of
            # it or reading on then fails, and what it said counts all the same.
            broke = ""
            try:
                await loop.sock_sendall(sock, payload)
                sock.shutdown(socket.SHUT_WR)
            except OSError as exc:
                broke = f"the helper connection broke ({type(exc).__name__})"
            raw = bytearray()
            try:
                # One read gives what has arrived so far; the helper closes when it has said it all.
                while piece := await loop.sock_recv(sock, MAX_REPLY_BYTES + 1 - len(raw)):
                    raw += piece
            except OSError as exc:
                broke = f"the helper connection broke ({type(exc).__name__})"
        if not raw or len(raw) > MAX_REPLY_BYTES:
            raise HelperUnavailable(broke or "the helper sent no usable answer")
        try:
            reply = json.loads(raw)
        except ValueError:
            raise HelperUnavailable(broke or "the helper sent an answer that is not JSON") from None
        if not isinstance(reply, dict) or not isinstance(reply.get("ok"), bool):
            raise HelperUnavailable("the helper sent an answer of the wrong shape")
        if not reply["ok"]:
            raise HelperRefused(
                str(reply.get("error") or "failed"), str(reply.get("message") or "")
            )
        data = reply.get("data")
        out = dict(data) if isinstance(data, dict) else {}
        out["_message"] = str(reply.get("message") or "")
        return out

    # ---- typed verbs --------------------------------------------------------------------------

    async def status(self) -> ServerStatus:
        d = await self.call("status")
        raw_monitor = d.get("monitor")
        monitor: dict[str, Any] = raw_monitor if isinstance(raw_monitor, dict) else {}
        last_run = monitor.get("last_run")
        return ServerStatus(
            docker=bool(d.get("docker")),
            containers=dict(d.get("containers") or {}),
            services=dict(d.get("services") or {}),
            timers=dict(d.get("timers") or {}),
            monitor_last_run=last_run if isinstance(last_run, (int, float)) else None,
            monitor_failing=tuple(str(x) for x in monitor.get("failing") or ()),
            jobs=dict(d.get("jobs") or {}),
            configured={str(k): bool(v) for k, v in (d.get("configured") or {}).items()},
            restart=_restart_state(d.get("restart")),
        )

    async def restart_server(self) -> RestartState:
        """Ask for the safe restart. May raise :class:`HelperUnavailable` because the restart
        killed the caller: then read ``status().restart`` for the outcome."""
        d = await self.call("restart-server")
        state = _restart_state(d.get("restart"))
        if state is None:
            raise HelperUnavailable("the helper sent no restart outcome")
        return state

    async def _component(self, verb: str, args: dict[str, Any] | None = None) -> ComponentResult:
        d = await self.call(verb, args)
        message = str(d.pop("_message", ""))
        secret = None
        for key in ("password", "ssec_key"):
            if isinstance(d.get(key), str):
                secret = d.pop(key)
        return ComponentResult(message=message, data=d, secret=secret)

    async def rspamd_enable(self) -> ComponentResult:
        return await self._component("rspamd-enable")

    async def rspamd_disable(self) -> ComponentResult:
        return await self._component("rspamd-disable")

    async def monitor_enable(
        self, *, public_host: str = "", webmail_host: str = ""
    ) -> ComponentResult:
        """Turn the monitor on. A new box passes its own host names: the monitor otherwise probes
        the names of the box it was written for."""
        args: dict[str, Any] = {}
        if public_host:
            args["public_host"] = public_host
        if webmail_host:
            args["webmail_host"] = webmail_host
        return await self._component("monitor-enable", args)

    async def monitor_disable(self) -> ComponentResult:
        return await self._component("monitor-disable")

    async def alerts_configure(
        self,
        *,
        ntfy_server: str,
        ntfy_topic: str,
        healthcheck_url: str = "",
        overwrite: bool = False,
    ) -> ComponentResult:
        args: dict[str, Any] = {
            "ntfy_server": ntfy_server,
            "ntfy_topic": ntfy_topic,
            "overwrite": overwrite,
        }
        if healthcheck_url:
            args["healthcheck_url"] = healthcheck_url
        return await self._component("alerts-configure", args)

    async def alerts_test(self) -> ComponentResult:
        return await self._component("alerts-test")

    async def alerts_send(
        self, *, title: str, message: str, priority: str = "default"
    ) -> ComponentResult:
        """Push a short notice through the configured ntfy. Printable ASCII only: anything else is
        replaced, so the helper's schema never refuses a notice for its characters."""
        return await self._component(
            "alerts-send",
            {
                "title": printable(title, 80),
                "message": printable(message, 300),
                "priority": priority,
            },
        )

    async def backup_configure(
        self,
        *,
        endpoint: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        overwrite: bool = False,
    ) -> ComponentResult:
        return await self._component(
            "backup-configure",
            {
                "endpoint": endpoint,
                "bucket": bucket,
                "access_key_id": access_key_id,
                "secret_access_key": secret_access_key,
                "overwrite": overwrite,
            },
        )

    async def audit_anchor(self, row_id: int, row_hash: str) -> None:
        """Keep one audit row's id and hash outside the database (append-only, in the helper)."""
        await self.call("audit-anchor", {"id": row_id, "hash": row_hash})

    async def audit_anchors(self) -> list[Anchor]:
        """The anchors the helper holds, oldest first (thinned to a few hundred)."""
        d = await self.call("audit-anchors")
        out: list[Anchor] = []
        for item in d.get("anchors") or ():
            if (
                isinstance(item, list)
                and len(item) == 2
                and type(item[0]) is int
                and isinstance(item[1], str)
            ):
                out.append(Anchor(item[0], item[1]))
        return out

    async def backup_enable(self) -> ComponentResult:
        return await self._component("backup-enable")

    async def backup_disable(self) -> ComponentResult:
        return await self._component("backup-disable")

    async def journal(self, unit: str, *, level: str = "info", lines: int = 100) -> JournalResult:
        d = await self.call("journal", {"unit": unit, "level": level, "lines": lines})
        return JournalResult(
            unit=str(d.get("unit", unit)), lines=tuple(str(x) for x in d.get("lines") or ())
        )
