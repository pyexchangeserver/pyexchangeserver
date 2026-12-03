"""The safe apply of settings WITHOUT the root helper.

With the helper, ``restart-server`` restarts the unit, waits for an answer and runs
``settings-revert`` if there is none. A container has no helper, and the supervisor (Docker's
restart policy, or systemd's ``Restart=always`` where ``PYEXCHANGE_SELF_RESTART=1``) can only start
the process again. So the process does the whole dance itself, with a small marker file in the state
directory:

1. *Apply.* The panel has stored the revert snapshot (``settings_revert``); :func:`request` writes
   the marker ``restarting`` and the process ends itself with SIGTERM (a clean exit, status 0).
2. *Start.* :func:`on_start`, before the settings are read, finds ``restarting`` and counts the
   start: the marker becomes ``starting``.
3. *Confirm.* :func:`confirm_when_listening` marks ``ok`` once the listeners accept connections.
4. *Failure.* A start that dies before it is confirmed (a bad value, a port taken, a crash) leaves
   ``starting`` behind. The NEXT start sees it, puts the snapshot back (``settings.revert``), marks
   ``reverting`` and starts with the old settings; once those listen, the marker is ``reverted``,
   which the panel reports. If that start dies too, the next one marks ``failed`` and stops
   touching anything.

Everything is counted in the marker (``starts``), not in memory: each start is a new process. The
marker is a file and the restart policy of the supervisor must restart on a clean exit
(``restart: unless-stopped`` / ``always``, systemd ``Restart=always``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from ..config import Config
from .helperclient import RestartState

log = logging.getLogger("pyexchangeserver")

MARKER_NAME = "restart-marker.json"
#: a restart that has not finished after this long is reported as interrupted
STALE_AFTER = 300.0
#: how long a start has to open its listeners before it is left unconfirmed
CONFIRM_TIMEOUT = 120.0

RESTARTING, STARTING, OK, REVERTING, REVERTED, FAILED = (
    "restarting",
    "starting",
    "ok",
    "reverting",
    "reverted",
    "failed",
)


@dataclass
class Marker:
    state: str
    started_at: str
    finished_at: str | None = None
    #: how many starts this restart has taken (0 until the first start reads the marker)
    starts: int = 0
    reverted: bool = False
    message: str = ""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def marker_path(state_dir: Path) -> Path:
    return state_dir / MARKER_NAME


def read(state_dir: Path | None) -> Marker | None:
    if state_dir is None:
        return None
    try:
        raw = json.loads(marker_path(state_dir).read_text(encoding="utf-8"))
        return Marker(
            state=str(raw["state"]),
            started_at=str(raw.get("started_at", "")),
            finished_at=raw.get("finished_at"),
            starts=int(raw.get("starts", 0)),
            reverted=bool(raw.get("reverted", False)),
            message=str(raw.get("message", "")),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write(state_dir: Path, marker: Marker) -> None:
    """Replace the marker atomically (a crash leaves the old or the new file, never half)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".restart-marker.", dir=state_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(asdict(marker), handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, marker_path(state_dir))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def request(state_dir: Path) -> Marker:
    """Record that a restart for a settings apply is about to happen."""
    marker = Marker(RESTARTING, _now(), message="the server is restarting to use the new settings")
    write(state_dir, marker)
    return marker


def end_process(sig: int = signal.SIGTERM) -> None:
    """End this process the way the supervisor does (a clean shutdown, then exit status 0)."""
    os.kill(os.getpid(), sig)


@dataclass(frozen=True)
class StartOutcome:
    #: "none" (nothing was pending), "applying" (this start uses the new settings),
    #: "reverted" (the settings were put back; reload them), "failed"
    kind: str
    message: str = ""

    @property
    def reload_settings(self) -> bool:
        return self.kind == "reverted"


def on_start(
    state_dir: Path | None, revert: Callable[[], bool], *, now: Callable[[], str] = _now
) -> StartOutcome:
    """Called once at the very start of a process, before the database's settings are read.

    ``revert`` puts the snapshot back and says whether there was one. Never raises: a marker that
    cannot be read or written is no reason to stop the server from starting."""
    none = StartOutcome("none")
    marker = read(state_dir)
    if marker is None or state_dir is None:
        return none
    try:
        if marker.state == RESTARTING:
            marker.state, marker.starts = STARTING, marker.starts + 1
            marker.message = "the server started with the new settings and is not confirmed yet"
            write(state_dir, marker)
            return StartOutcome("applying", marker.message)
        if marker.state == STARTING:
            # the start before this one never opened its listeners: back to the old settings
            had_snapshot = False
            try:
                had_snapshot = revert()
            except Exception:  # noqa: BLE001 - the revert must not stop the server from starting
                log.exception("putting the settings back failed")
            marker.state, marker.starts, marker.reverted = REVERTING, marker.starts + 1, True
            marker.message = (
                "the server did not start with the new settings; the old ones were put back"
                if had_snapshot
                else "the server did not start with the new settings; no snapshot to put back"
            )
            write(state_dir, marker)
            return StartOutcome("reverted", marker.message)
        if marker.state == REVERTING:
            marker.state, marker.finished_at = FAILED, now()
            marker.message = "the server did not start even with the old settings put back"
            write(state_dir, marker)
            return StartOutcome("failed", marker.message)
    except OSError:
        log.exception("the restart marker could not be written")
    return none


def confirm(state_dir: Path | None) -> str | None:
    """The listeners are open: close the marker. Returns the new state, or ``None`` if none was
    waiting for a confirmation."""
    marker = read(state_dir)
    if marker is None or state_dir is None or marker.state not in (STARTING, REVERTING):
        return None
    marker.state = OK if marker.state == STARTING else REVERTED
    marker.finished_at = _now()
    marker.message = (
        "the server restarted and answers: the new settings are in use"
        if marker.state == OK
        else "the server did not start with the new settings, so the old ones were put back"
    )
    write(state_dir, marker)
    return marker.state


def probe_host(hosts: tuple[str, ...]) -> str:
    """The address to connect to on this machine for a listener bound to ``hosts``."""
    host = hosts[0] if hosts else "0.0.0.0"  # noqa: S104 - only compared, never bound
    if host in ("0.0.0.0", ""):  # noqa: S104
        return "127.0.0.1"
    if host == "::":
        return "::1"
    return host


async def _accepts(host: str, port: int) -> bool:
    try:
        _reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 3.0)
    except (OSError, TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return True


async def confirm_when_listening(
    config: Config, *, timeout: float = CONFIRM_TIMEOUT, interval: float = 0.5
) -> str | None:
    """Wait until the SMTP and the web listener accept connections, then :func:`confirm`.

    Returns the new marker state, or ``None`` when nothing was waiting or the listeners never
    opened within ``timeout`` (the marker is then left as it is: if the process dies, the next
    start reverts)."""
    marker = read(config.state_dir)
    if marker is None or marker.state not in (STARTING, REVERTING):
        return None
    web_port = config.direct_https_port if config.direct_tls else config.http_port
    targets = [
        (probe_host(config.smtp_host), config.smtp_port),
        (probe_host(config.http_host), web_port),
    ]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all([await _accepts(host, port) for host, port in targets]):
            return confirm(config.state_dir)
        await asyncio.sleep(interval)
    log.warning("the listeners did not open within %d s; the restart is not confirmed", timeout)
    return None


# ---- what the panel shows -----------------------------------------------------------------

_PANEL_STATE = {
    RESTARTING: "running",
    STARTING: "running",
    REVERTING: "running",
    OK: "ok",
    REVERTED: "reverted",
    FAILED: "failed",
}


def restart_state(marker: Marker | None, *, now: float | None = None) -> RestartState | None:
    """The marker as the panels' :class:`RestartState` (the same card as the helper's outcome)."""
    if marker is None:
        return None
    state = _PANEL_STATE.get(marker.state, "interrupted")
    if state == "running":
        try:
            age = (now if now is not None else time.time()) - datetime.fromisoformat(
                marker.started_at
            ).timestamp()
        except ValueError:
            age = 0.0
        if age > STALE_AFTER:
            state = "interrupted"
    return RestartState(
        state=state,
        message=marker.message,
        started_at=marker.started_at,
        finished_at=marker.finished_at,
        reverted=marker.reverted,
        revert_ok=True if marker.reverted and state == "reverted" else None,
        attempts=tuple({"start": n + 1} for n in range(marker.starts)),
    )


def current_state(state_dir: Path | None) -> RestartState | None:
    return restart_state(read(state_dir))


def revert_from_database(config: Config) -> bool:
    """Put the stored revert snapshot back, in a short transaction of its own (used by ``main``)."""
    from ..store import create_db_engine, create_session_factory, session_scope
    from . import settings

    engine = create_db_engine(config.database_url)
    try:
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            return settings.revert(session)
    finally:
        engine.dispose()
