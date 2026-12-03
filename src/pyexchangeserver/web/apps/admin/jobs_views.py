"""A job's card (htpy): what it is doing, how far, what it found. Counts and sentences of counts
only (the job runner stores nothing else); everything is escaped like any text."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from htpy import Element, Node, a, div, form, h2, li, p, progress, ul

from ....adminops.jobs import CANCELLED, DONE, FAILED, RUNNING, JobView
from ...core.dates import long_date
from .ui import banner, csrf, submit
from .views import page_head

JOBS_PATH = "/admin/jobs"
STATE_WORDS = {
    RUNNING: "Running",
    DONE: "Finished",
    FAILED: "Failed",
    CANCELLED: "Stopped",
}


def job_path(job_id: str, tail: str = "") -> str:
    return f"{JOBS_PATH}/{job_id}{tail}"


def job_card(job: JobView, *, csrf_token: str, zone: ZoneInfo, clock: str) -> Element:
    started = datetime.fromtimestamp(job.started, UTC)
    return div(
        ".admin-card.admin-job",
        data_state=job.state,
        data_job=job.id,
    )[
        h2[job.title],
        p(".admin-note")[
            f"{STATE_WORDS[job.state]}. Started {long_date(started, zone, clock=clock)}."
        ],
        p[job.message] if job.running else None,
        progress(".admin-progress", value=str(job.done), max=str(job.total))
        if job.running and job.total
        else None,
        banner(job.error, error=True) if job.error else None,
        ul(".admin-facts")[[li[line] for line in job.lines]] if job.lines else None,
        form(method="post", action=job_path(job.id, "/cancel"))[csrf(csrf_token), submit("Stop")]
        if job.running and job.cancellable and not job.cancel_requested
        else None,
        p(".admin-note")["Stopping at the next safe place."]
        if job.running and job.cancel_requested
        else None,
        p(".admin-note")["This job cannot be stopped once started; it only reads."]
        if job.running and not job.cancellable
        else None,
    ]


def job_content(
    job: JobView,
    *,
    csrf_token: str,
    zone: ZoneInfo,
    clock: str,
    back_href: str,
    back_label: str,
    follow_up: Node = None,
) -> Element:
    """The whole job page. While the job runs it asks for itself again every two seconds and the
    reply replaces the page's content (a finished job has no such attribute and stays)."""
    polling: dict[str, str] = (
        {
            "hx_get": job_path(job.id),
            "hx_trigger": "every 2s",
            "hx_target": "this",
            "hx_swap": "outerHTML",
        }
        if job.running
        else {}
    )
    return div(".admin-page", **polling)[
        page_head("Job", "It runs on the server; you can leave this page and come back."),
        job_card(job, csrf_token=csrf_token, zone=zone, clock=clock),
        follow_up,
        a(".button", href=back_href)[back_label],
    ]
