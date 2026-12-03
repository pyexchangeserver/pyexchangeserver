"""``/admin/health``: the integrity checks as read-only background jobs.

check-folders and check-blobs read through the read-only engine, so they cannot write whatever
they find. The page is a small section the Health bundle (f4) extends with the in-process checks."""

from __future__ import annotations

from aiohttp import web

from ....adminops import jobs
from ....adminops.jobs import JobBusyError, JobRunner
from ...core.render import redirect
from ...core.sessions import request_prefs
from ..context import AppContext
from . import health_report
from . import health_views as views
from .gate import admin_state
from .jobs_panel import busy_message
from .jobs_views import job_path
from .pages import admin_page
from .users import actor_of, text


class HealthPanel:
    def __init__(self, context: AppContext, runner: JobRunner) -> None:
        self.dbwork = context.dbwork
        self.config = context.config
        self.runner = runner

    async def get_page(self, request: web.Request, *, error: str | None = None, status: int = 200):  # noqa: ANN201
        state = admin_state(request)
        prefs = request_prefs(request)
        checks = [j for j in self.runner.recent() if j.kind.startswith("check-")][:3]
        report = await health_report.gather(self.dbwork, self.config)
        content = views.health_content(
            csrf_token=state.info.csrf_token,
            report=report,
            jobs=checks,
            zone=prefs.zone,
            clock=prefs.clock,
            error=error,
        )
        return admin_page(request, "health", content, status=status)

    async def _check(
        self, request: web.Request, kind: str, title: str, work: jobs.Work, params: object = ()
    ) -> web.StreamResponse:
        state = admin_state(request)
        try:
            view = await self.dbwork.settle(
                lambda factory, read_factory: self.runner.start(
                    factory,
                    read_factory,
                    kind=kind,
                    title=title,
                    params=params,  # type: ignore[arg-type]
                    actor=actor_of(state),
                    work=work,
                ),
                key="admin-jobs",
            )
        except JobBusyError as busy:
            return await self.get_page(request, error=busy_message(busy), status=422)
        return redirect(request, job_path(view.id))

    async def post_folders(self, request: web.Request) -> web.StreamResponse:
        await request.post()
        return await self._check(
            request, "check-folders", "Check the default folders", jobs.check_folders_work()
        )

    async def post_blobs(self, request: web.Request) -> web.StreamResponse:
        form = await request.post()
        deep = text(form, "deep", 8) != ""
        title = "Check the stored messages (deep)" if deep else "Check the stored messages"
        return await self._check(request, "check-blobs", title, jobs.check_blobs_work(deep), deep)

    def routes(self) -> list[web.RouteDef]:
        base = views.HEALTH_PATH
        return [
            web.post(f"{base}/check-folders", self.post_folders),
            web.post(f"{base}/check-blobs", self.post_blobs),
        ]
