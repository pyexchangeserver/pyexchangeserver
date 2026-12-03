"""``/admin/jobs/{id}``: the page of one background job, and its Stop button.

The runner is :class:`adminops.jobs.JobRunner`; this module only shows it. The page asks for
itself every two seconds while the job runs. After a finished dry run the page carries the form
that applies it (the apply is ``@sensitive`` and checks the dry run again on the server)."""

from __future__ import annotations

import re

from aiohttp import web
from htpy import Node, div, form, h2, input, p

from ....adminops.jobs import DONE, JobBusyError, JobRunner, JobView
from ...core.render import redirect
from ...core.sessions import request_prefs
from ..context import AppContext
from . import jobs_views
from .gate import admin_state, polled
from .pages import admin_page
from .ui import csrf, submit, text_field
from .users_views import USERS_PATH, user_path

HEALTH_PATH = "/admin/health"
JOB_ID = re.compile(r"^[0-9a-f]{16}$")
#: Kinds that have a dry run and then an apply, and the sentence on the button.
APPLIES = {
    "empty-mailbox": "Delete for good",
    "reparse-mail": "Apply the changes",
    "repair-all-day": "Apply the repair",
}
BUSY = "Another job is running ({title}). Wait for it to finish, or stop it, then try again."


def busy_message(error: JobBusyError) -> str:
    return BUSY.format(title=error.job.title)


def back_of(job: JobView) -> tuple[str, str]:
    if job.kind == "delete-user":
        return USERS_PATH, "Back to the users"
    if job.target_id:
        return user_path(job.target_id, "/maintenance"), "Back to the account"
    return HEALTH_PATH, "Back to Health"


def follow_up(job: JobView, csrf_token: str) -> Node:
    """The apply form under a clean, finished dry run (the server checks it again on POST)."""
    if job.apply or job.state != DONE or not job.ok or job.kind not in APPLIES:
        return None
    return form(
        ".admin-card.admin-form.admin-danger",
        method="post",
        action=user_path(job.target_id, f"/maintenance/{job.kind}/apply"),
    )[
        h2["Do it for real"],
        csrf(csrf_token),
        input(type="hidden", name="dry_run", value=job.id),
        p["The numbers above are what will change. Nothing has been written yet."],
        text_field(
            "confirm_address",
            "Type the address to confirm",
            "",
            hint=f"Exactly: {job.target}",
            required=True,
            maxlength=320,
        )
        if job.kind == "empty-mailbox"
        else None,
        div(".admin-actions")[submit(APPLIES[job.kind], danger=True)],
    ]


class JobsPanel:
    def __init__(self, context: AppContext, runner: JobRunner) -> None:
        self.runner = runner
        self.dbwork = context.dbwork

    def job_or_404(self, request: web.Request) -> JobView:
        raw = request.match_info.get("job_id", "")
        job = self.runner.get(raw) if JOB_ID.match(raw) else None
        if job is None:
            raise web.HTTPNotFound
        return job

    async def get_page(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        job = self.job_or_404(request)
        prefs = request_prefs(request)
        back_href, back_label = back_of(job)
        content = jobs_views.job_content(
            job,
            csrf_token=state.info.csrf_token,
            zone=prefs.zone,
            clock=prefs.clock,
            back_href=back_href,
            back_label=back_label,
            follow_up=follow_up(job, state.info.csrf_token),
        )
        panel = "health" if job.kind.startswith("check-") else "users"
        return admin_page(request, panel, content, title="Job")

    async def post_cancel(self, request: web.Request) -> web.StreamResponse:
        admin_state(request)
        job = self.job_or_404(request)
        await request.post()
        self.runner.cancel(job.id)
        return redirect(request, jobs_views.job_path(job.id))

    def routes(self) -> list[web.RouteDef]:
        base = jobs_views.JOBS_PATH
        return [
            web.get(f"{base}/{{job_id}}", polled(self.get_page)),
            web.post(f"{base}/{{job_id}}/cancel", self.post_cancel),
        ]
