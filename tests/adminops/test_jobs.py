"""The job runner and the work it runs (counts only, one at a time, cancel, audit)."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import jobs
from pyexchangeserver.adminops.audit import Actor
from pyexchangeserver.adminops.jobs import JobBusyError, JobContext, JobResult, JobRunner
from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import Item, create_user, session_scope
from pyexchangeserver.store.models import AdminAudit

ADMIN = Actor(address="boss@x.test", id=7, ip="192.0.2.5")
SUBJECT = "Confidential merger plans"


def _start(
    runner: JobRunner,
    factory: sessionmaker[Session],
    work: jobs.Work,
    *,
    kind: str = "test",
    title: str = "A test job",
    **kw: Any,
) -> jobs.JobView:
    return runner.start(
        factory, factory, work=work, kind=kind, title=title, target="a@x.test", actor=ADMIN, **kw
    )


def _audit(factory: sessionmaker[Session]) -> list[AdminAudit]:
    with session_scope(factory) as s:
        rows = list(s.scalars(select(AdminAudit).order_by(AdminAudit.id)))
        s.expunge_all()
        return rows


def test_one_job_runs_at_a_time_and_each_writes_a_start_and_an_end_audit_row(
    factory: sessionmaker[Session],
) -> None:
    runner, release = JobRunner(), threading.Event()

    def slow(ctx: JobContext) -> JobResult:
        ctx.progress("Working", 1, 4)
        release.wait(10)
        return JobResult(("3 counted.",))

    first = _start(runner, factory, slow)
    with pytest.raises(JobBusyError) as busy:
        _start(runner, factory, slow, title="second")
    assert busy.value.job.id == first.id
    assert [r.action for r in _audit(factory)] == ["job-start"]  # the refused one wrote nothing
    now = runner.get(first.id)
    assert now is not None and now.running and (now.done, now.total) == (1, 4)
    release.set()
    ended = runner.wait(first.id)
    assert ended is not None and ended.state == "done" and ended.lines == ("3 counted.",)
    rows = _audit(factory)
    assert [r.action for r in rows] == ["job-start", "job-end"]
    assert all(r.actor == "boss@x.test" and r.ip == "192.0.2.5" for r in rows)
    assert '"state": "done"' in rows[1].detail and "3 counted" not in rows[1].detail
    again = _start(runner, factory, lambda ctx: JobResult(()))  # free again
    assert runner.wait(again.id) is not None


def test_a_failure_shows_its_type_only_never_its_text(factory: sessionmaker[Session]) -> None:
    runner = JobRunner()

    def broken(ctx: JobContext) -> JobResult:
        raise ValueError(f"row for {SUBJECT} is bad")

    view = _start(runner, factory, broken)
    ended = runner.wait(view.id)
    assert ended is not None and ended.state == "failed" and not ended.ok
    assert "ValueError" in ended.error and SUBJECT not in ended.error
    assert all(SUBJECT not in r.detail for r in _audit(factory))
    assert [r.action for r in _audit(factory)] == ["job-start", "job-end"]


def test_cancel_stops_a_job_at_its_next_check_and_is_ignored_by_one_that_cannot_stop(
    factory: sessionmaker[Session],
) -> None:
    runner, started, hold = JobRunner(), threading.Event(), threading.Event()

    def loop(ctx: JobContext) -> JobResult:
        started.set()
        while True:
            ctx.check()
            hold.wait(0.01)

    view = _start(runner, factory, loop, cancellable=True)
    started.wait(10)
    assert runner.cancel(view.id) is True
    ended = runner.wait(view.id)
    assert ended is not None and ended.state == "cancelled"
    assert runner.cancel(view.id) is False and runner.cancel("nope") is False

    def one_piece(ctx: JobContext) -> JobResult:
        started.clear()
        started.set()
        hold.wait(0.2)
        ctx.check()  # a job that cannot be stopped never raises here
        return JobResult(("read it all.",))

    fixed = _start(runner, factory, one_piece, cancellable=False)
    started.wait(10)
    runner.cancel(fixed.id)
    done = runner.wait(fixed.id)
    assert done is not None and done.state == "done"


def test_a_dry_run_is_found_again_only_for_the_same_kind_and_target_and_while_fresh(
    factory: sessionmaker[Session],
) -> None:
    runner = JobRunner()
    dry = _start(runner, factory, lambda c: JobResult(("x",)), kind="empty-mailbox", target_id=5)
    runner.wait(dry.id)
    good = runner.dry_run_for(dry.id, kind="empty-mailbox", target_id=5)
    assert good is not None and good.params == ()
    assert runner.dry_run_for(dry.id, kind="reparse-mail", target_id=5) is None
    assert runner.dry_run_for(dry.id, kind="empty-mailbox", target_id=6) is None
    assert runner.dry_run_for("0" * 16, kind="empty-mailbox", target_id=5) is None
    late = good.finished + jobs.DRY_RUN_VALID + 1 if good.finished else 0
    assert runner.dry_run_for(dry.id, kind="empty-mailbox", target_id=5, now=late) is None
    applied = _start(
        runner, factory, lambda c: JobResult(()), kind="empty-mailbox", target_id=5, apply=True
    )
    runner.wait(applied.id)
    assert (
        runner.dry_run_for(applied.id, kind="empty-mailbox", target_id=5) is None
    )  # not a dry run


def test_only_the_last_jobs_are_kept(factory: sessionmaker[Session]) -> None:
    runner = JobRunner(keep=3)
    ids = []
    for _ in range(5):
        view = _start(runner, factory, lambda c: JobResult(()))
        runner.wait(view.id)
        ids.append(view.id)
    assert [j.id for j in runner.recent()] == ids[:1:-1]


def _mailbox_with_mail(factory: sessionmaker[Session], count: int = 3) -> int:
    with session_scope(factory) as s:
        user = create_user(s, "a@x.test", "pw")
        s.flush()
        assert user.mailbox is not None
        for number in range(count):
            raw = (
                f"From: someone@elsewhere.invalid\r\nTo: a@x.test\r\nSubject: {SUBJECT}\r\n"
                f"Message-ID: <m{number}@t.invalid>\r\n\r\nthe body of {SUBJECT}\r\n"
            ).encode()
            deliver(s, user.mailbox, raw, hooks=False)
        return user.id


def _items(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as s:
        return s.scalar(select(func.count()).select_from(Item)) or 0


def test_empty_mailbox_dry_run_counts_writes_nothing_and_shows_no_content(
    factory: sessionmaker[Session],
) -> None:
    runner, user_id = JobRunner(), _mailbox_with_mail(factory)
    before = datetime.now(UTC) + timedelta(hours=1)
    dry = _start(runner, factory, jobs.empty_mailbox_work(user_id, before, False))
    ended = runner.wait(dry.id)
    assert ended is not None and ended.state == "done"
    text = " ".join(ended.lines)
    assert "Would remove 3 item(s)" in text and "Nothing was written" in text
    assert SUBJECT not in text and "Inbox" not in text
    assert _items(factory) == 3


def test_empty_mailbox_apply_removes_and_reports_counts_with_progress(
    factory: sessionmaker[Session],
) -> None:
    runner, user_id = JobRunner(), _mailbox_with_mail(factory)
    before = datetime.now(UTC) + timedelta(hours=1)
    run = _start(runner, factory, jobs.empty_mailbox_work(user_id, before, True), apply=True)
    ended = runner.wait(run.id)
    assert ended is not None and ended.state == "done" and _items(factory) == 0
    assert "Removed 3 item(s)" in " ".join(ended.lines) and ended.done == 3
    assert [r.action for r in _audit(factory)] == ["job-start", "job-end"]


def test_reparse_and_repair_all_day_dry_runs_report_counts_only(
    factory: sessionmaker[Session],
) -> None:
    runner, user_id = JobRunner(), _mailbox_with_mail(factory, 2)
    for work in (jobs.reparse_work(user_id, False), jobs.repair_all_day_work(user_id, False)):
        view = _start(runner, factory, work)
        ended = runner.wait(view.id)
        assert ended is not None and ended.state == "done", ended
        assert SUBJECT not in " ".join(ended.lines) and "Nothing was written" in " ".join(
            ended.lines
        )
    assert _items(factory) == 2


def test_a_mailbox_that_does_not_exist_ends_the_job_as_failed(
    factory: sessionmaker[Session],
) -> None:
    runner = JobRunner()
    view = _start(runner, factory, jobs.reparse_work(999, False))
    ended = runner.wait(view.id)
    assert ended is not None and ended.state == "failed"


def test_the_checks_read_and_report_counts(factory: sessionmaker[Session]) -> None:
    runner = JobRunner()
    _mailbox_with_mail(factory, 1)
    for work in (
        jobs.check_folders_work(),
        jobs.check_blobs_work(False),
        jobs.check_blobs_work(True),
    ):
        ended = runner.wait(_start(runner, factory, work).id)
        assert ended is not None and ended.state == "done", ended
        assert ended.lines and SUBJECT not in " ".join(ended.lines)
