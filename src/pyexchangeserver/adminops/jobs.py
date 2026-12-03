"""Background jobs for the admin panel.

A long tool (emptying or deleting a big mailbox, re-reading mail, the integrity checks) must not
run inside a web request. :class:`JobRunner` runs ONE job at a time, in its own worker thread of
this process; a second ``start`` while one runs is refused (:class:`JobBusyError`). A job has a
state (``running``, ``done``, ``failed``, ``cancelled``), a progress sentence and counts, and when
it ends a list of result lines. The results are kept in memory for the page (the last
:data:`KEEP` jobs) and are gone at a restart; the audit table keeps the two rows every job writes,
one at its start and one at its end.

**Counts only.** Whatever a tool prints may name a subject or a folder; the builders below turn
its totals into sentences of counts and never pass a tool's own lines on. The runner stores
whatever a builder returns, so the rule is the builders'. An exception that ends a job is shown
as its type only (the text of a database error can hold values); the full traceback goes to the
log.

**Cancel.** ``cancel`` raises a flag. A tool is stopped only where it offers a place to look at
the flag: the batch ends of ``empty-mailbox`` and of a delete (the work done stays done; run
again to finish), and the next message that needs a change in ``reparse-mail`` and
``repair-all-day``. The checks of the folders and of the blob store read in one piece and cannot
be stopped; the job says so (``cancellable``).

**Dry run first.** :meth:`JobRunner.dry_run_for` finds a finished dry run of the same kind, target
and parameters, so a caller can refuse an apply that did not follow one.
"""

from __future__ import annotations

import logging
import re
import secrets
import threading
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy.orm import Session, sessionmaker

from ..admin import empty_mailbox, repair_all_day, reparse
from ..store import User, audit_folder_sets, blobstore, session_scope
from . import accounts, audit
from .audit import CLI, Actor

log = logging.getLogger(__name__)

KEEP = 20
#: A dry run is good for applying for this long (seconds).
DRY_RUN_VALID = 3600
RUNNING, DONE, FAILED, CANCELLED = "running", "done", "failed", "cancelled"


class JobBusyError(Exception):
    """A job is already running; ``job`` is its view."""

    def __init__(self, job: JobView) -> None:
        super().__init__(f"Another job is running: {job.title}")
        self.job = job


class JobStoppedError(Exception):
    """Raised inside a tool's progress hook when the operator asked to stop."""


@dataclass(frozen=True)
class JobResult:
    """What a builder returns: sentences of counts, and whether the tool found nothing wrong."""

    lines: tuple[str, ...]
    ok: bool = True


@dataclass(frozen=True)
class JobView:
    """A copy of a job's state, safe to read from any thread."""

    id: str
    kind: str
    title: str
    target: str
    target_id: int
    apply: bool
    params: Hashable
    state: str
    message: str
    done: int
    total: int
    cancellable: bool
    cancel_requested: bool
    started: float
    finished: float | None
    lines: tuple[str, ...]
    ok: bool
    error: str

    @property
    def running(self) -> bool:
        return self.state == RUNNING


@dataclass
class _Job:
    id: str
    kind: str
    title: str
    target: str
    target_id: int
    apply: bool
    params: Hashable
    cancellable: bool
    actor: Actor
    state: str = RUNNING
    message: str = "Starting"
    done: int = 0
    total: int = 0
    cancel: threading.Event = field(default_factory=threading.Event)
    started: float = field(default_factory=time.time)
    finished: float | None = None
    lines: tuple[str, ...] = ()
    ok: bool = True
    error: str = ""
    thread: threading.Thread | None = None

    def view(self) -> JobView:
        return JobView(
            self.id,
            self.kind,
            self.title,
            self.target,
            self.target_id,
            self.apply,
            self.params,
            self.state,
            self.message,
            self.done,
            self.total,
            self.cancellable,
            self.cancel.is_set(),
            self.started,
            self.finished,
            self.lines,
            self.ok,
            self.error,
        )


class JobContext:
    """What a job's work function is handed: the two session factories and its progress."""

    def __init__(
        self,
        runner: JobRunner,
        job: _Job,
        factory: sessionmaker[Session],
        read_factory: sessionmaker[Session],
    ) -> None:
        self._runner, self._job = runner, job
        self.factory, self.read_factory = factory, read_factory

    def progress(self, message: str, done: int | None = None, total: int | None = None) -> None:
        with self._runner.lock:
            self._job.message = message[:200]
            if done is not None:
                self._job.done = done
            if total is not None:
                self._job.total = total

    def check(self) -> None:
        """A place where the job may be stopped: raises :class:`JobStoppedError` when asked."""
        if self._job.cancellable and self._job.cancel.is_set():
            raise JobStoppedError


Work = Callable[[JobContext], JobResult]


class JobRunner:
    """One job at a time, in a worker thread; see the module."""

    def __init__(self, *, keep: int = KEEP) -> None:
        self.lock = threading.Lock()
        self._jobs: list[_Job] = []
        self._keep = keep

    # -- starting ---------------------------------------------------------------------------

    def start(
        self,
        factory: sessionmaker[Session],
        read_factory: sessionmaker[Session],
        *,
        kind: str,
        title: str,
        target: str = "",
        target_id: int = 0,
        apply: bool = False,
        params: Hashable = (),
        cancellable: bool = False,
        actor: Actor = CLI,
        work: Work,
    ) -> JobView:
        """Write the start audit row and run ``work`` in a new thread. :class:`JobBusyError` when a
        job is running (nothing is written then)."""
        job = _Job(
            secrets.token_hex(8), kind, title, target, target_id, apply, params, cancellable, actor
        )
        with self.lock:
            running = next((j for j in self._jobs if j.state == RUNNING), None)
            if running is not None:
                raise JobBusyError(running.view())
            self._jobs.append(job)
            del self._jobs[: -self._keep]
        try:
            self._audit(factory, job, "job-start", {"kind": kind, "apply": apply, "job": job.id})
        except Exception:
            with self.lock:
                self._jobs.remove(job)
            raise
        job.thread = threading.Thread(
            target=self._run, args=(job, work, factory, read_factory), name=f"admin-job-{kind}"
        )
        job.thread.daemon = True
        job.thread.start()
        return job.view()

    def _audit(
        self, factory: sessionmaker[Session], job: _Job, action: str, detail: dict[str, object]
    ) -> None:
        with session_scope(factory) as session:
            audit.record(
                session,
                action=action,
                actor=job.actor.address,
                actor_id=job.actor.id,
                ip=job.actor.ip,
                target=job.target,
                detail=detail,
            )

    def _run(
        self,
        job: _Job,
        work: Work,
        factory: sessionmaker[Session],
        read_factory: sessionmaker[Session],
    ) -> None:
        state, lines, ok, error = DONE, (), True, ""
        try:
            result = work(JobContext(self, job, factory, read_factory))
            lines, ok = result.lines, result.ok
        except JobStoppedError:
            state = CANCELLED
            lines = ("Stopped when you asked. What was done stays done; run it again to finish.",)
        except Exception as exc:  # the type only: its text can hold values
            log.exception("admin job %s (%s) failed", job.id, job.kind)
            state, error, ok = (
                FAILED,
                f"The job stopped with an error ({type(exc).__name__}).",
                False,
            )
        with self.lock:
            job.state, job.lines, job.ok, job.error = state, lines, ok, error
            job.finished = time.time()
            job.message = {DONE: "Finished", CANCELLED: "Stopped", FAILED: "Failed"}[state]
        try:
            self._audit(
                factory,
                job,
                "job-end",
                {"kind": job.kind, "apply": job.apply, "job": job.id, "state": state, "ok": ok},
            )
        except Exception:
            log.exception("admin job %s: the end audit row was not written", job.id)

    # -- reading ----------------------------------------------------------------------------

    def get(self, job_id: str) -> JobView | None:
        with self.lock:
            return next((j.view() for j in self._jobs if j.id == job_id), None)

    def recent(self) -> list[JobView]:
        with self.lock:
            return [j.view() for j in reversed(self._jobs)]

    def current(self) -> JobView | None:
        with self.lock:
            return next((j.view() for j in self._jobs if j.state == RUNNING), None)

    def cancel(self, job_id: str) -> bool:
        """Ask a running job to stop; ``False`` when there is no such running job."""
        with self.lock:
            job = next((j for j in self._jobs if j.id == job_id and j.state == RUNNING), None)
            if job is None:
                return False
            job.cancel.set()
            return True

    def dry_run_for(
        self, job_id: str, *, kind: str, target_id: int, now: float | None = None
    ) -> JobView | None:
        """The finished, clean dry run ``job_id`` when it is of this kind and target and still
        fresh, else ``None``. The caller applies with that job's own ``params``."""
        view = self.get(job_id)
        if view is None or view.apply or view.state != DONE or not view.ok:
            return None
        if view.kind != kind or view.target_id != target_id or view.finished is None:
            return None
        return view if (now or time.time()) - view.finished <= DRY_RUN_VALID else None

    def wait(self, job_id: str, timeout: float = 30.0) -> JobView | None:
        """Block until the job's thread ends (tests and callers that must wait)."""
        with self.lock:
            job = next((j for j in self._jobs if j.id == job_id), None)
        if job is not None and job.thread is not None:
            job.thread.join(timeout)
        return self.get(job_id)


# ---------------------------------------------------------------------------------------------
# What the jobs do
# ---------------------------------------------------------------------------------------------

_REMOVED = re.compile(r"removed (\d+)/(\d+) items")


def parse_when(text: str) -> datetime:
    """An ISO date or date-time (a space may stand for the ``T``); no zone means UTC."""
    when = datetime.fromisoformat(text.strip().replace(" ", "T", 1))
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def _mailbox(factory: sessionmaker[Session], user_id: int) -> tuple[int, str]:
    with session_scope(factory) as session:
        user = session.get(User, user_id)
        if user is None or user.mailbox is None:
            raise accounts.AccountError("That account has no mailbox.")
        return user.mailbox.id, user.primary_address


def _progress_of(ctx: JobContext) -> Callable[[str], None]:
    """The hook for tools that say ``removed A/B items``: progress, and a place to stop."""

    def hook(line: str) -> None:
        found = _REMOVED.search(line)
        if found:
            ctx.progress(line.strip(), int(found.group(1)), int(found.group(2)))
        else:
            ctx.progress(line.strip())
        ctx.check()

    return hook


def empty_mailbox_work(user_id: int, before: datetime, apply: bool) -> Work:
    def work(ctx: JobContext) -> JobResult:
        mailbox_id, _address = _mailbox(ctx.factory, user_id)
        with session_scope(ctx.factory) as session:
            plan = empty_mailbox.plan_empty(session, mailbox_id, before)
        kinds = {
            k: sum(n for (_p, kk), n in plan.items.items() if kk == k) for k in empty_mailbox.KINDS
        }
        by_kind = ", ".join(f"{k} {n}" for k, n in kinds.items() if n) or "none"
        verb = "removed" if apply else "would remove"
        if not apply:
            return JobResult(
                (
                    f"Would remove {len(plan.item_ids)} item(s): {by_kind}.",
                    f"Would remove {len(plan.folder_ids)} empty folder(s) the person made and "
                    f"{plan.queued_outbound} message(s) still waiting to be sent.",
                    f"{plan.survivors} item(s) newer than the cut-off stay.",
                    "Nothing was written.",
                )
            )
        ctx.progress("Removing", 0, len(plan.item_ids))
        done = empty_mailbox.empty_mailbox(
            ctx.factory, mailbox_id, before, progress=_progress_of(ctx)
        )
        lines = [
            f"{verb.capitalize()} {done.removed_items} item(s), {done.removed_folders} folder(s) "
            f"and {done.removed_outbound} message(s) waiting to be sent."
        ]
        if done.new_epoch:
            lines.append("Their phones and computers start syncing again from the beginning.")
        return JobResult(tuple(lines))

    return work


def reparse_work(user_id: int, apply: bool) -> Work:
    def work(ctx: JobContext) -> JobResult:
        mailbox_id, _address = _mailbox(ctx.factory, user_id)
        seen = 0

        def report(line: str) -> None:
            nonlocal seen
            if not line.startswith(" "):  # one line per message that needs a change
                seen += 1
                ctx.progress(f"{seen} message(s) need a change so far", seen)
            ctx.check()

        options = reparse.Options(apply=apply)
        totals = reparse.reparse_mailbox(ctx.factory, mailbox_id, options, report)
        verb = "Changed" if apply else "Would change"
        lines = [
            f"{totals.scanned} message(s) read, {totals.unchanged} already right, "
            f"{verb.lower()} {totals.changed}.",
            f"Attachment rows: {totals.added} added, {totals.updated} updated, "
            f"{totals.removed} removed; {totals.bodies} body/preview rewritten.",
        ]
        if sum(totals.skipped.values()):
            lines.append(f"{sum(totals.skipped.values())} message(s) were skipped.")
        if totals.errors or totals.raced:
            lines.append(
                f"{totals.errors} could not be written, {totals.raced} changed meanwhile: "
                "run it again."
            )
        if totals.stopped_at_limit:
            lines.append(f"Stopped at {options.limit} changed messages; run it again for the rest.")
        if not apply:
            lines.append("Nothing was written.")
        return JobResult(tuple(lines), ok=not totals.errors)

    return work


def repair_all_day_work(user_id: int, apply: bool) -> Work:
    def work(ctx: JobContext) -> JobResult:
        mailbox_id, _address = _mailbox(ctx.factory, user_id)
        seen = 0

        def report(_line: str) -> None:
            nonlocal seen
            seen += 1
            ctx.progress(f"{seen} event(s) need repair so far", seen)
            ctx.check()

        options = repair_all_day.Options(apply=apply)
        totals = repair_all_day.repair_mailbox(ctx.factory, mailbox_id, options, report=report)
        repaired = totals.changed if apply else len(totals.planned)
        lines = [
            f"{totals.scanned} all-day event(s) looked at, {totals.already_dates} already right, "
            f"{repaired} {'repaired' if apply else 'would be repaired'}."
        ]
        if totals.left_alone:
            lines.append(
                f"{len(totals.left_alone)} event(s) were left alone because they need a look by "
                "hand (the command line lists them)."
            )
        if totals.conflicts:
            lines.append(f"{totals.conflicts} changed while it ran: run it again.")
        if not apply:
            lines.append("Nothing was written.")
        return JobResult(tuple(lines), ok=not totals.errors)

    return work


def delete_user_work(user_id: int, confirm_address: str, actor: Actor) -> Work:
    """Run :func:`accounts.delete_user` (the logic stays there) with progress and a stop between
    its batches. The result lines are its own sentences of counts."""

    def work(ctx: JobContext) -> JobResult:
        hook = _progress_of(ctx)
        result = accounts.delete_user(
            ctx.factory, user_id, confirm_address=confirm_address, actor=actor, progress=hook
        )
        return JobResult((f"{result.address} was deleted.", *result.sentences()))

    return work


def check_folders_work() -> Work:
    def work(ctx: JobContext) -> JobResult:
        ctx.progress("Checking every mailbox's default folders")
        report = audit_folder_sets(ctx.read_factory, log_errors=False)
        if not report:
            return JobResult(("Every mailbox has its default folders.",))
        return JobResult(
            (
                f"{len(report)} mailbox(es) have a damaged default folder set.",
                *(f"{address}: {len(problems)} problem(s)" for address, problems in report.items()),
            ),
            ok=False,
        )

    return work


def check_blobs_work(deep: bool) -> Work:
    def work(ctx: JobContext) -> JobResult:
        ctx.progress("Reading every blob and every count" if deep else "Checking the counts")
        with ctx.read_factory() as session:
            report = blobstore.audit(session, deep=deep)
        return JobResult(tuple(report.lines()), ok=report.ok)

    return work


__all__ = [
    "KEEP",
    "JobBusyError",
    "JobStoppedError",
    "JobContext",
    "JobResult",
    "JobRunner",
    "JobView",
    "check_blobs_work",
    "check_folders_work",
    "delete_user_work",
    "empty_mailbox_work",
    "parse_when",
    "repair_all_day_work",
    "reparse_work",
]
