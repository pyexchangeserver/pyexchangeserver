"""The scheduler of the ``monitor`` compose profile: what is due when (a pure function), the
catch-up after a stop, and the loop itself with real short-lived subprocesses."""

from __future__ import annotations

import re
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pyxops import scheduler
from pyxops.common import Settings
from pyxops.scheduler import JOBS, Job, Scheduler, due_jobs, initial_last_runs, latest_slot

REPO = Path(__file__).resolve().parents[2]
MONITOR, DIGEST, DRILL = JOBS


def at(day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    """2026-11-<day> (the 1st is a Sunday, the 2nd a Monday)."""
    return datetime(2026, 11, day, hour, minute, second, tzinfo=UTC)


def names(jobs: list[Job]) -> list[str]:
    return [j.name for j in jobs]


# --------------------------------------------------------------------------- #
# the times are the systemd timers'
# --------------------------------------------------------------------------- #


def test_the_dates_in_these_tests() -> None:
    assert at(1).weekday() == 6 and at(2).weekday() == 0


def test_times_match_the_systemd_timers() -> None:
    drill = (REPO / "deployment/ops/pyx-restore-drill.timer").read_text()
    digest = (REPO / "deployment/ops/pyx-dmarc-digest.timer").read_text()
    monitor = (REPO / "deployment/ops/pyx-monitor.timer").read_text()
    assert "OnCalendar=Sun *-*-* 04:30:00" in drill
    assert (DRILL.weekday, DRILL.hour, DRILL.minute) == (6, 4, 30)
    assert "OnCalendar=Mon *-*-* 08:00:00" in digest
    assert (DIGEST.weekday, DIGEST.hour, DIGEST.minute) == (0, 8, 0)
    assert "OnBootSec=3min" in monitor and "OnUnitActiveSec=5min" in monitor
    assert MONITOR.every == timedelta(minutes=5) and MONITOR.first_after == timedelta(minutes=3)


def test_time_limits_match_the_services() -> None:
    for job, unit, limit in (
        (MONITOR, "pyx-monitor", 280),
        (DIGEST, "pyx-dmarc-digest", 600),
        (DRILL, "pyx-restore-drill", 3600),
    ):
        text = (REPO / f"deployment/ops/{unit}.service").read_text()
        assert f"TimeoutStartSec={limit}" in text and job.timeout == limit


# --------------------------------------------------------------------------- #
# latest_slot / due_jobs
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("now", "slot"),
    [
        (at(2, 8, 0), at(2, 8, 0)),  # exactly on the slot
        (at(2, 7, 59, 59), datetime(2026, 10, 26, 8, tzinfo=UTC)),
        (at(2, 23), at(2, 8, 0)),
        (at(5, 12), at(2, 8, 0)),
        (at(9, 8, 0, 1), at(9, 8, 0)),
    ],
)
def test_latest_monday_slot(now: datetime, slot: datetime) -> None:
    assert latest_slot(DIGEST, now) == slot


def test_latest_sunday_slot_and_none_for_an_interval_job() -> None:
    assert latest_slot(DRILL, at(1, 4, 30)) == at(1, 4, 30)
    assert latest_slot(DRILL, at(1, 4, 29)) == datetime(2026, 10, 25, 4, 30, tzinfo=UTC)
    assert latest_slot(DRILL, at(3)) == at(1, 4, 30)
    assert latest_slot(MONITOR, at(3)) is None


def test_the_monitor_runs_three_minutes_after_the_start_then_every_five() -> None:
    start = at(3, 10)
    last = initial_last_runs(JOBS, start)
    assert names(due_jobs(JOBS, start, last)) == []
    assert names(due_jobs(JOBS, start + timedelta(minutes=2, seconds=59), last)) == []
    assert names(due_jobs(JOBS, start + timedelta(minutes=3), last)) == ["monitor"]
    last["monitor"] = start + timedelta(minutes=3)
    assert names(due_jobs(JOBS, start + timedelta(minutes=7, seconds=59), last)) == []
    assert names(due_jobs(JOBS, start + timedelta(minutes=8), last)) == ["monitor"]


def test_a_fresh_install_does_not_run_the_weekly_jobs_at_once() -> None:
    start = at(4, 12)  # a Wednesday, past both of this week's slots
    last = initial_last_runs(JOBS, start)
    assert names(due_jobs(JOBS, start, last)) == []
    last["monitor"] = at(8, 4, 29)
    assert names(due_jobs(JOBS, at(8, 4, 30), last)) == ["restore_drill"]  # the next Sunday


def test_a_weekly_job_runs_once_per_slot() -> None:
    last = {"monitor": at(2, 8, 0), "dmarc_digest": at(1), "restore_drill": at(8, 5)}
    assert names(due_jobs(JOBS, at(2, 7, 59), last)) == []
    assert names(due_jobs(JOBS, at(2, 8, 0), last)) == ["dmarc_digest"]
    last["dmarc_digest"] = at(2, 8, 0, 2)
    for later in (at(2, 8, 1), at(2, 12), at(6), at(8, 7, 59)):
        assert names(due_jobs(JOBS, later, {**last, "monitor": later})) == []
    assert names(due_jobs(JOBS, at(9, 8, 0), {**last, "monitor": at(9, 8, 0)})) == ["dmarc_digest"]


def test_a_missed_slot_is_caught_up_once_not_once_per_missed_week() -> None:
    old = at(1) - timedelta(days=30)
    last = {"monitor": old, "dmarc_digest": old, "restore_drill": old}
    now = at(18, 10)  # a month of Mondays and Sundays missed
    first = due_jobs(JOBS, now, last)
    assert names(first) == ["monitor", "dmarc_digest", "restore_drill"]
    for job in first:
        last[job.name] = now  # what a start records
    assert due_jobs(JOBS, now + timedelta(seconds=5), last) == []
    assert due_jobs(JOBS, now + timedelta(minutes=4), last) == []


def test_a_running_job_is_not_started_again_and_unavailable_jobs_are_skipped() -> None:
    old = at(1) - timedelta(days=30)
    last = {"monitor": old, "dmarc_digest": old, "restore_drill": old}
    now = at(18, 10)
    got = due_jobs(JOBS, now, last, running=frozenset({"monitor"}))
    assert names(got) == ["dmarc_digest", "restore_drill"]
    got = due_jobs(JOBS, now, last, available=lambda j: j.needs != "backup")
    assert names(got) == ["monitor", "dmarc_digest"]


def test_no_record_at_all_counts_as_due_for_a_direct_call() -> None:
    assert names(due_jobs([MONITOR, DIGEST], at(3), {})) == ["monitor", "dmarc_digest"]


# --------------------------------------------------------------------------- #
# the record of the last starts
# --------------------------------------------------------------------------- #


def test_load_last_runs_reads_the_record_and_defaults_the_rest(tmp_path: Path) -> None:
    path = tmp_path / "scheduler.json"
    start = at(10, 9)
    assert scheduler.load_last_runs(path, JOBS, start) == initial_last_runs(JOBS, start)
    path.write_text('{"dmarc_digest": "2026-11-09T08:00:03+00:00", "restore_drill": "nonsense"}')
    got = scheduler.load_last_runs(path, JOBS, start)
    assert got["dmarc_digest"] == datetime(2026, 11, 9, 8, 0, 3, tzinfo=UTC)
    assert (
        got["restore_drill"] == start
        and got["monitor"] == initial_last_runs(JOBS, start)["monitor"]
    )
    path.write_text("[1, 2")
    assert scheduler.load_last_runs(path, JOBS, start)["restore_drill"] == start


# --------------------------------------------------------------------------- #
# the loop, with real subprocesses
# --------------------------------------------------------------------------- #


def docker_box(tmp_path: Path, *, ntfy: bool = True, backup: bool = True) -> Settings:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    if ntfy:
        (secrets / "monitor.env").write_text("PYX_NTFY_URL=https://ntfy.invalid/topic-example-1\n")
    if backup:
        (secrets / "litestream.env").write_text(
            "LITESTREAM_ACCESS_KEY_ID=AKIAEXAMPLE000\nLITESTREAM_SECRET_ACCESS_KEY=s3cret-example\n"
            "PYX_BACKUP_BUCKET=b\nPYX_BACKUP_ENDPOINT=https://s3.example.org\n"
        )
    return Settings.from_env(
        {
            "PYX_OPS_DEPLOYMENT": "docker",
            "PYX_OPS_BACKUP_DIR": str(secrets),
            "PYX_OPS_STATE_DIR": str(tmp_path / "state"),
        }
    )


class Spawner:
    """Replaces Popen: every job becomes ``python -c <script>`` and the command is recorded."""

    def __init__(self, script: str = "pass") -> None:
        self.script = script
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str], **kw: Any) -> subprocess.Popen[bytes]:
        self.commands.append(cmd)
        return subprocess.Popen[bytes]([sys.executable, "-c", self.script], **kw)


def wait_idle(sched: Scheduler, limit: float = 10.0) -> None:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        with sched._lock:
            if not sched._active:
                return
        time.sleep(0.02)
    raise AssertionError("jobs still running")


def clock_at(box: list[datetime]):  # noqa: ANN201
    return lambda: box[0]


def test_tick_starts_due_jobs_as_python_dash_m_and_records_the_start(tmp_path: Path) -> None:
    settings = docker_box(tmp_path)
    now = [at(1, 12)]
    spawn = Spawner()
    sched = Scheduler(settings, clock=clock_at(now), popen=spawn)
    assert sched.tick() == []
    now[0] = at(1, 12, 3)
    assert sched.tick() == ["monitor"]
    wait_idle(sched)
    assert spawn.commands == [[sys.executable, "-m", "pyxops.monitor"]]
    assert sched.tick() == []  # not again in the same second
    saved = (settings.state_dir / "scheduler.json").read_text()
    assert re.search(r'"monitor": "2026-11-01T12:03:00\+00:00"', saved)
    now[0] = at(1, 12, 8)
    assert sched.tick() == ["monitor"]
    wait_idle(sched)


def test_a_restart_catches_up_a_missed_slot_once(tmp_path: Path) -> None:
    settings = docker_box(tmp_path)
    settings.state_dir.mkdir(parents=True)
    (settings.state_dir / "scheduler.json").write_text(
        '{"monitor": "2026-11-09T07:00:00+00:00", "dmarc_digest": "2026-11-02T08:00:05+00:00",'
        ' "restore_drill": "2026-11-08T04:30:09+00:00"}'
    )
    now = [at(9, 10)]  # the container was down over Monday 08:00
    spawn = Spawner()
    sched = Scheduler(settings, clock=clock_at(now), popen=spawn)
    assert sched.tick() == ["monitor", "dmarc_digest"]
    wait_idle(sched)
    assert sched.tick() == []
    again = Scheduler(settings, clock=clock_at(now), popen=spawn)  # restarted at once
    assert again.tick() == []


def test_jobs_with_missing_preconditions_are_not_started(tmp_path: Path) -> None:
    settings = docker_box(tmp_path, ntfy=False, backup=False)
    now = [at(1, 12)]
    sched = Scheduler(settings, clock=clock_at(now), popen=Spawner())
    sched.last_runs.update(
        {n: at(1) - timedelta(days=30) for n in ("dmarc_digest", "restore_drill")}
    )
    assert sched.tick() == []  # the monitor is not due yet
    now[0] = at(1, 12, 3)
    assert sched.tick() == ["monitor"]
    wait_idle(sched)


def test_the_drill_runs_only_when_backup_is_configured(tmp_path: Path) -> None:
    for backup, expected in ((True, ["restore_drill"]), (False, [])):
        box = tmp_path / str(backup)
        box.mkdir()
        sched = Scheduler(
            docker_box(box, backup=backup), clock=clock_at([at(8, 5)]), popen=Spawner()
        )
        sched.last_runs.update({"monitor": at(8, 5), "dmarc_digest": at(8, 5)})
        sched.last_runs["restore_drill"] = at(1)
        assert sched.tick() == expected
        wait_idle(sched)


def test_a_failing_or_unstartable_job_never_ends_the_loop(tmp_path: Path) -> None:
    settings = docker_box(tmp_path)
    now = [at(1, 12)]

    def broken(cmd: list[str], **kw: object) -> subprocess.Popen[bytes]:
        raise FileNotFoundError("python")

    sched = Scheduler(settings, clock=clock_at(now), popen=broken)
    now[0] = at(1, 12, 3)
    assert sched.tick() == ["monitor"]
    wait_idle(sched)
    now[0] = at(1, 12, 9)
    assert sched.tick() == ["monitor"]  # the loop and the job are both still usable
    wait_idle(sched)
    sched = Scheduler(settings, clock=clock_at(now), popen=Spawner("import sys; sys.exit(3)"))
    sched.last_runs["monitor"] = at(1)
    assert sched.tick() == ["monitor"]
    wait_idle(sched)
    assert sched.tick() == []  # a failed run is a run: no retry loop every 5 seconds


def test_a_job_over_its_time_limit_is_killed(tmp_path: Path) -> None:
    settings = docker_box(tmp_path)
    tiny = Job("monitor", "pyxops.monitor", timeout=0.3, every=timedelta(minutes=5))
    sched = Scheduler(
        settings,
        jobs=[tiny],
        clock=clock_at([at(1, 12)]),
        popen=Spawner("import time; time.sleep(60)"),
    )
    sched.last_runs["monitor"] = at(1)
    started = time.monotonic()
    assert sched.tick() == ["monitor"]
    wait_idle(sched)
    assert time.monotonic() - started < 10


def test_a_second_job_is_not_blocked_by_a_long_one(tmp_path: Path) -> None:
    settings = docker_box(tmp_path)
    slow = Job("restore_drill", "pyxops.drill", timeout=30, every=timedelta(days=7))
    fast = Job("monitor", "pyxops.monitor", timeout=30, every=timedelta(minutes=5))
    sched = Scheduler(
        settings,
        jobs=[slow, fast],
        clock=clock_at([at(1, 12)]),
        popen=Spawner("import time; time.sleep(60)"),
    )
    sched.last_runs.update({"restore_drill": at(1) - timedelta(days=9), "monitor": at(1)})
    assert sched.tick() == ["restore_drill", "monitor"]
    end = time.monotonic() + 5
    while len(sched._procs) < 2 and time.monotonic() < end:
        time.sleep(0.02)
    with sched._lock:
        assert sched._active == {"restore_drill", "monitor"} and len(sched._procs) == 2
    sched.stop.set()
    sched._stop_jobs()
    wait_idle(sched)


def test_sigterm_stops_the_loop_promptly_and_a_cut_short_job_is_run_again(tmp_path: Path) -> None:
    settings = docker_box(tmp_path)
    now = [at(1, 12)]
    sched = Scheduler(settings, clock=clock_at(now), popen=Spawner("import time; time.sleep(60)"))
    now[0] = at(1, 12, 3)
    sched.last_runs["restore_drill"] = at(1, 5)
    loop = threading.Thread(target=sched.run)
    loop.start()
    time.sleep(0.5)  # the monitor job is running
    with sched._lock:
        assert "monitor" in sched._active
    began = time.monotonic()
    sched.stop.set()
    loop.join(timeout=10)
    assert not loop.is_alive() and time.monotonic() - began < 5
    wait_idle(sched)
    # it was cut short: the record does not say it ran, so the next start runs it
    assert sched.last_runs["monitor"] < at(1, 12, 3) - timedelta(days=7)
    saved = settings.state_dir / "scheduler.json"
    assert not saved.exists() or "2026-11-01T12:03" not in saved.read_text()


def test_main_exits_zero_on_sigterm(tmp_path: Path) -> None:
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(REPO / "deployment/ops"),
        "PYX_OPS_DEPLOYMENT": "docker",
        "PYX_OPS_STATE_DIR": str(tmp_path / "state"),
        "PYX_OPS_BACKUP_DIR": str(tmp_path),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "pyxops.scheduler"], env=env, stdout=subprocess.PIPE, text=True
    )
    assert proc.stdout is not None
    assert "scheduler: started" in proc.stdout.readline()
    began = time.monotonic()
    proc.terminate()
    assert proc.wait(timeout=8) == 0
    assert time.monotonic() - began < 3
