"""``/admin/users/{id}/maintenance``: empty-mailbox, reparse-mail, repair-all-day as background
jobs, each a dry run first.

A dry run starts a job and sends the browser to its page. Applying names that dry run
(``dry_run`` = its job id): the server finds it again, checks it finished clean for the same
account and kind within the hour, and runs the apply with the dry run's own parameters, so a form
cannot apply what was never counted. Apply is ``@sensitive``; emptying also needs the address
typed exactly."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from aiohttp import web
from sqlalchemy.orm import Session

from ....adminops import accounts, jobs
from ....adminops.jobs import JobBusyError, JobRunner
from ....store import User
from ...core.render import redirect
from ..context import AppContext
from . import user_maintenance_views as views
from .gate import admin_state, sensitive
from .jobs_panel import APPLIES, busy_message
from .jobs_views import job_path
from .pages import admin_page
from .ui import notice_for
from .users import actor_of, text, user_id_of
from .users_views import USERS_PATH

BAD_TIME = "Type the time like 2026-10-16 12:00 (UTC)."


def _who(session: Session, user_id: int) -> tuple[str, bool] | None:
    user = session.get(User, user_id)
    return None if user is None else (user.primary_address, user.mailbox is not None)


class MaintenancePanel:
    def __init__(self, context: AppContext, runner: JobRunner) -> None:
        self.dbwork = context.dbwork
        self.runner = runner

    async def _page(
        self,
        request: web.Request,
        user_id: int,
        *,
        error: str | None = None,
        values: dict[str, str] | None = None,
        status: int = 200,
    ) -> web.StreamResponse:
        state = admin_state(request)
        detail = await self.dbwork.read(accounts.user_detail, user_id, key="admin-users")
        if detail is None:
            raise web.HTTPNotFound
        content = views.maintenance_content(
            detail=detail,
            csrf_token=state.info.csrf_token,
            now=datetime.now(UTC),
            jobs=self.runner.recent(),
            notice=notice_for(request.query.get("notice", "")),
            error=error,
            values=values,
        )
        return admin_page(request, "users", content, title="Maintenance", status=status)

    async def get_page(self, request: web.Request) -> web.StreamResponse:
        return await self._page(request, user_id_of(request))

    async def _launch(
        self, request: web.Request, user_id: int, error_values: dict[str, str], **spec: Any
    ) -> web.StreamResponse:
        try:
            view = await self.dbwork.settle(
                lambda factory, read_factory: self.runner.start(
                    factory,
                    read_factory,
                    target_id=user_id,
                    **spec,  # type: ignore[arg-type]
                ),
                key="admin-jobs",
            )
        except JobBusyError as busy:
            return await self._page(
                request, user_id, error=busy_message(busy), values=error_values, status=422
            )
        return redirect(request, job_path(view.id))

    async def _target(self, request: web.Request, user_id: int) -> str:
        who = await self.dbwork.read(_who, user_id, key="admin-users")
        if who is None or not who[1]:
            raise web.HTTPNotFound
        return who[0]

    def _work(self, kind: str, user_id: int, apply: bool, params: object) -> jobs.Work:
        if kind == "empty-mailbox":
            assert isinstance(params, str)
            return jobs.empty_mailbox_work(user_id, jobs.parse_when(params), apply)
        if kind == "reparse-mail":
            return jobs.reparse_work(user_id, apply)
        return jobs.repair_all_day_work(user_id, apply)

    async def post_dry_run(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        user_id = user_id_of(request)
        kind = request.match_info.get("kind", "")
        if kind not in APPLIES:
            raise web.HTTPNotFound
        form = await request.post()
        address = await self._target(request, user_id)
        params = ""
        values: dict[str, str] = {}
        if kind == "empty-mailbox":
            params = text(form, "before", 40)
            values = {"before": params}
            try:
                params = jobs.parse_when(params).isoformat()
            except ValueError:
                return await self._page(request, user_id, error=BAD_TIME, values=values, status=422)
        return await self._launch(
            request,
            user_id,
            values,
            kind=kind,
            title=f"Dry run: {views_title(kind)} for {address}",
            target=address,
            apply=False,
            params=params,
            cancellable=kind != "empty-mailbox",
            actor=actor_of(state),
            work=self._work(kind, user_id, False, params),
        )

    async def post_apply(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        user_id = user_id_of(request)
        kind = request.match_info.get("kind", "")
        if kind not in APPLIES:
            raise web.HTTPNotFound
        form = await request.post()
        address = await self._target(request, user_id)
        dry = self.runner.dry_run_for(text(form, "dry_run", 16), kind=kind, target_id=user_id)
        if dry is None:
            return await self._page(
                request,
                user_id,
                error="Run the dry run first (it may be too old): the numbers it shows are "
                "what gets applied.",
                status=422,
            )
        if kind == "empty-mailbox" and text(form, "confirm_address", 400) != address:
            return await self._page(
                request,
                user_id,
                error="The address you typed is not the account's address, letter for letter.",
                status=422,
            )
        return await self._launch(
            request,
            user_id,
            {},
            kind=kind,
            title=f"{views_title(kind)} for {address}",
            target=address,
            apply=True,
            params=dry.params,
            cancellable=True,
            actor=actor_of(state),
            work=self._work(kind, user_id, True, dry.params),
        )

    def routes(self) -> list[web.RouteDef]:
        base = f"{USERS_PATH}/{{user_id}}/maintenance"
        return [
            web.get(base, self.get_page),
            web.post(f"{base}/{{kind}}/dry-run", self.post_dry_run),
            web.post(f"{base}/{{kind}}/apply", sensitive(self.post_apply)),
        ]


TITLES = {
    "empty-mailbox": "Empty the mailbox",
    "reparse-mail": "Read received mail again",
    "repair-all-day": "Repair all-day events",
}


def views_title(kind: str) -> str:
    return TITLES[kind]
