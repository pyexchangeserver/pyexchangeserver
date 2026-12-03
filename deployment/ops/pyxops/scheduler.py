"""The ops jobs of a Docker install: one long-running loop, the container's command.

    python -m pyxops.scheduler          # what the `monitor` compose profile runs

It does what the systemd timers do on a host install, at the same times (UTC):

* the monitor every 5 minutes, the first run 3 minutes after the start;
* the DMARC digest on Mondays at 08:00 (only when an ntfy address is set: it has nowhere to go
  otherwise);
* the restore drill on Sundays at 04:30 (only when the backup settings are present).

Each job is its own ``python -m pyxops.<job>`` subprocess, on its own thread, so a slow drill never
delays the monitor (and with it the dead-man ping), a job that dies of memory or hangs cannot take
the loop down (a timeout kills it), and nothing a job imports or leaks stays in the loop's process.
A job that fails or raises is logged and the loop goes on. SIGTERM stops the loop and its jobs at
once.

Catching up: the time each job last started is kept in ``<state_dir>/scheduler.json``. When the
container was down over a slot, that job runs once at the next start, not once per missed slot. A
job that was cut short by a stop is not recorded, so it runs again at the next start. On a fresh
volume nothing is "missed": the first slot is the next one.

What is due is a pure function (:func:`due_jobs`), which the tests exercise.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .common import Settings, atomic_write_json, load_secrets, log, read_json

#: how often the loop looks at the clock
TICK_SECONDS = 5.0
#: how long a stopping job gets after SIGTERM before it is killed
STOP_GRACE_SECONDS = 5.0


@dataclass(frozen=True)
class Job:
    name: str
    module: str
    timeout: float
    #: every ``every`` ... (set this) ...
    every: timedelta | None = None
    #: ... or once a week at ``weekday`` (Monday = 0), ``hour``:``minute`` UTC
    weekday: int = 0
    hour: int = 0
    minute: int = 0
    #: the first run of an ``every`` job, after the start
    first_after: timedelta = timedelta(0)
    #: which preconditions the job needs: "backup" (S3 settings) or "ntfy" (an alert address)
    needs: str = ""


#: The same times and time limits as ``deployment/ops/*.timer`` and ``*.service``.
JOBS: tuple[Job, ...] = (
    Job(
        "monitor",
        "pyxops.monitor",
        timeout=280,
        every=timedelta(minutes=5),
        first_after=timedelta(minutes=3),
    ),
    Job(
        "dmarc_digest",
        "pyxops.dmarc_digest",
        timeout=600,
        weekday=0,
        hour=8,
        minute=0,
        needs="ntfy",
    ),
    Job(
        "restore_drill",
        "pyxops.drill",
        timeout=3600,
        weekday=6,
        hour=4,
        minute=30,
        needs="backup",
    ),
)


def latest_slot(job: Job, now: datetime) -> datetime | None:
    """The most recent weekly slot at or before ``now``; None for an interval job."""
    if job.every is not None:
        return None
    slot = now.replace(hour=job.hour, minute=job.minute, second=0, microsecond=0)
    slot -= timedelta(days=(now.weekday() - job.weekday) % 7)
    if slot > now:
        slot -= timedelta(days=7)
    return slot


def initial_last_runs(jobs: Sequence[Job], start: datetime) -> dict[str, datetime]:
    """What a job without a record counts as having last run: for an interval job, so that its
    first run is ``first_after`` from the start; for a weekly job, the start itself (a fresh install
    does not run a weekly job at once)."""
    return {
        job.name: (start + job.first_after - job.every) if job.every is not None else start
        for job in jobs
    }


def due_jobs(
    jobs: Sequence[Job],
    now: datetime,
    last_runs: Mapping[str, datetime],
    *,
    available: Callable[[Job], bool] = lambda _job: True,
    running: frozenset[str] = frozenset(),
) -> list[Job]:
    """The jobs to start now, in the order given.

    An interval job is due when ``every`` has passed since it last started; a weekly job when its
    latest slot is later than its last start (so a slot missed while stopped is run once, and a job
    that started after its slot is not run again). A job that is still running is never due, and
    neither is one whose preconditions (``available``) do not hold."""
    out: list[Job] = []
    for job in jobs:
        if job.name in running or not available(job):
            continue
        last = last_runs.get(job.name)
        if job.every is not None:
            due = last is None or now - last >= job.every
        else:
            slot = latest_slot(job, now)
            due = slot is not None and (last is None or last < slot)
        if due:
            out.append(job)
    return out


def load_last_runs(path: Path, jobs: Sequence[Job], start: datetime) -> dict[str, datetime]:
    """The recorded start times, with the defaults of :func:`initial_last_runs` for the rest."""
    runs = initial_last_runs(jobs, start)
    raw = read_json(path)
    if isinstance(raw, dict):
        for job in jobs:
            try:
                stamp = datetime.fromisoformat(str(raw[job.name]))
            except (KeyError, ValueError):
                continue
            runs[job.name] = stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
    return runs


def _signal(proc: subprocess.Popen[bytes], sig: int) -> None:
    """Signal a job and everything it started (it leads its own session)."""
    with contextlib.suppress(OSError):
        os.killpg(proc.pid, sig)


class Scheduler:
    def __init__(
        self,
        settings: Settings,
        *,
        jobs: Sequence[Job] = JOBS,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    ) -> None:
        self.settings = settings
        self.jobs = tuple(jobs)
        self.clock = clock
        self._popen = popen
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self._active: set[str] = set()
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        self._threads: list[threading.Thread] = []
        self._state_file = settings.state_dir / "scheduler.json"
        self.last_runs = load_last_runs(self._state_file, self.jobs, clock())

    # -- what may run ------------------------------------------------------------------------ #

    def available(self, job: Job) -> bool:
        if not job.needs:
            return True
        secrets = load_secrets(self.settings)
        if job.needs == "backup":
            return secrets.backup_configured
        return bool(secrets.ntfy_url)

    # -- the loop ---------------------------------------------------------------------------- #

    def tick(self) -> list[str]:
        """Start whatever is due; returns the names started."""
        with self._lock:
            running = frozenset(self._active)
        started: list[str] = []
        for job in due_jobs(
            self.jobs, self.clock(), self.last_runs, available=self.available, running=running
        ):
            self._start(job)
            started.append(job.name)
        return started

    def _start(self, job: Job) -> None:
        self.last_runs[job.name] = self.clock()
        thread = threading.Thread(target=self._run_job, args=(job,), name=job.name, daemon=True)
        with self._lock:
            self._active.add(job.name)
        self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        thread.start()

    def _run_job(self, job: Job) -> None:
        started = self.clock()
        log(f"scheduler: starting {job.name}")
        interrupted = False
        try:
            proc = self._popen([sys.executable, "-m", job.module], start_new_session=True)
            with self._lock:
                self._procs[job.name] = proc
            if self.stop.is_set():  # a stop came while the job was starting
                _signal(proc, signal.SIGTERM)
            try:
                code = proc.wait(timeout=job.timeout)
            except subprocess.TimeoutExpired:
                _signal(proc, signal.SIGKILL)
                proc.wait()
                log(f"scheduler: {job.name} killed after {job.timeout:g} s")
            else:
                interrupted = self.stop.is_set() and code < 0
                log(f"scheduler: {job.name} finished, exit {code}")
        except Exception as exc:  # never end the loop for one job
            log(f"scheduler: {job.name} could not run ({type(exc).__name__})")
        finally:
            with self._lock:
                self._procs.pop(job.name, None)
                self._active.discard(job.name)
            if interrupted:  # cut short by a stop: run it again at the next start
                self.last_runs[job.name] = started - timedelta(days=8)
            else:
                self._save()

    def _save(self) -> None:
        try:
            atomic_write_json(
                self._state_file,
                {name: when.isoformat() for name, when in self.last_runs.items()},
            )
        except OSError as exc:
            log(f"scheduler: cannot save {self._state_file.name} ({type(exc).__name__})")

    def run(self) -> None:
        self.settings.state_dir.mkdir(parents=True, exist_ok=True)
        log("scheduler: started")
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # a bad tick must not end the loop
                log(f"scheduler: tick failed ({type(exc).__name__})")
            self.stop.wait(TICK_SECONDS)
        self._stop_jobs()
        log("scheduler: stopped")

    def _stop_jobs(self) -> None:
        with self._lock:
            procs = list(self._procs.values())
        for proc in procs:
            if proc.poll() is None:
                _signal(proc, signal.SIGTERM)
        for thread in self._threads:
            thread.join(timeout=STOP_GRACE_SECONDS)
        for proc in procs:
            if proc.poll() is None:
                _signal(proc, signal.SIGKILL)
        for thread in self._threads:
            thread.join(timeout=1.0)


def main(argv: list[str] | None = None) -> int:
    del argv
    settings = Settings.from_env()
    scheduler = Scheduler(settings)

    def stop(_signum: int, _frame: object) -> None:
        scheduler.stop.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    scheduler.run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
