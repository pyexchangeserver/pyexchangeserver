"""``/admin/users``: the Users panel.

A handler reads the form, calls :mod:`users_model` through ``dbwork`` and answers with a page
(a refusal, status 422, with what was typed kept - never a password) or a redirect to the page
that shows the result (``?notice=<code>`` picks one of the fixed sentences in :mod:`.ui`).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aiohttp import web

from ....adminops import accounts, aliases, jobs, passwords
from ....adminops.audit import Actor
from ....adminops.domains import mail_domain_names
from ....adminops.jobs import JobBusyError, JobRunner
from ....security import hash_password
from ...core.render import redirect
from ..context import AppContext
from . import users_model, users_views
from .gate import AdminState, admin_state, sensitive
from .jobs_panel import busy_message
from .jobs_views import job_path
from .pages import admin_page
from .ui import joined_address, notice_for

PER_PAGE = accounts.PAGE_SIZE
MAX_FIELD = 2048


def actor_of(state: AdminState) -> Actor:
    return Actor(address=state.info.address, id=state.info.user_id, ip=state.ip)


def text(form: Mapping[str, Any], name: str, limit: int = MAX_FIELD) -> str:
    """One form field as text (never a file, never longer than ``limit``)."""
    value = form.get(name)
    return value[:limit] if isinstance(value, str) else ""


def user_id_of(request: web.Request) -> int:
    raw = request.match_info.get("user_id", "")
    if not raw.isascii() or not raw.isdigit() or len(raw) > 12:
        raise web.HTTPNotFound
    return int(raw)


class UsersPanel:
    def __init__(self, context: AppContext, runner: JobRunner) -> None:
        self.dbwork = context.dbwork
        self.config = context.config
        self.runner = runner

    # -- the list --------------------------------------------------------------------------

    async def get_list(self, request: web.Request) -> web.StreamResponse:
        admin_state(request)
        q = request.query.get("q", "")[:200]
        state = request.query.get("state", "all")
        kind = request.query.get("kind", "all")
        page = request.query.get("page", "1")
        number = int(page) if page.isascii() and page.isdigit() and len(page) < 7 else 1
        number = max(1, number)
        rows, total = await self.dbwork.read(
            lambda s: accounts.list_users(
                s, query=q, state=state, kind=kind, limit=PER_PAGE, offset=(number - 1) * PER_PAGE
            ),
            key="admin-users",
        )
        content = users_views.users_content(
            rows=rows,
            total=total,
            q=q,
            state=state,
            kind=kind,
            page=number,
            per_page=PER_PAGE,
            notice=notice_for(request.query.get("notice", "")),
        )
        return admin_page(request, "users", content)

    # -- a new account ---------------------------------------------------------------------

    async def _new_page(
        self, request: web.Request, values: dict[str, str], error: str | None, status: int = 200
    ) -> web.StreamResponse:
        state = admin_state(request)
        domains = await self.dbwork.read(mail_domain_names, key="admin-users")
        content = users_views.new_content(
            domains=domains,
            csrf_token=state.info.csrf_token,
            values=values,
            error=error,
            policy_hint=(
                f"At least {passwords.MIN_LENGTH} characters, not part of the address, not a "
                "common password. 'Make a password for me' fills in a strong one: read it out to "
                "the person, it is not shown again."
            ),
        )
        return admin_page(request, "users", content, title="New account", status=status)

    async def get_new(self, request: web.Request) -> web.StreamResponse:
        return await self._new_page(request, {}, None)

    async def post_create(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        form = await request.post()
        fields = {
            name: text(form, name)
            for name in ("kind", "display_name", "given_name", "surname", "password")
        }
        fields["address"] = joined_address(form, "address")
        if "generate" in form:
            fields["password"] = passwords.generate()
            return await self._new_page(request, fields, None)
        outcome = await self.dbwork.write(
            lambda s: users_model.create(s, actor=actor_of(state), **fields),
            key="admin-users",
        )
        if not outcome.ok:
            fields["password"] = ""
            return await self._new_page(request, fields, outcome.message, status=422)
        return redirect(request, f"{users_views.user_path(outcome.user_id)}?notice=created")

    # -- one account -----------------------------------------------------------------------

    async def _detail_page(
        self,
        request: web.Request,
        user_id: int,
        *,
        notice: str | None = None,
        error: str | None = None,
        values: dict[str, str] | None = None,
        status: int = 200,
        warning: str | None = None,
        error_link: tuple[str, str] | None = None,
    ) -> web.StreamResponse:
        state = admin_state(request)
        detail = await self.dbwork.read(accounts.user_detail, user_id, key="admin-users")
        if detail is None:
            raise web.HTTPNotFound
        domains = await self.dbwork.read(mail_domain_names, key="admin-users")
        content = users_views.detail_content(
            detail=detail,
            domains=domains,
            viewer_id=state.info.user_id,
            csrf_token=state.info.csrf_token,
            notice=notice,
            error=error,
            values=values,
            warning=warning,
            error_link=error_link,
        )
        return admin_page(request, "users", content, title=detail.row.address, status=status)

    async def get_detail(self, request: web.Request) -> web.StreamResponse:
        notice = notice_for(request.query.get("notice", ""))
        return await self._detail_page(request, user_id_of(request), notice=notice)

    async def post_names(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        user_id = user_id_of(request)
        form = await request.post()
        fields = {n: text(form, n) for n in ("display_name", "given_name", "surname")}
        outcome = await self.dbwork.write(
            lambda s: users_model.edit_names(s, user_id, actor=actor_of(state), **fields),
            key="admin-users",
        )
        if not outcome.ok:
            return await self._detail_page(
                request, user_id, error=outcome.message, values=fields, status=422
            )
        return redirect(request, f"{users_views.user_path(user_id)}?notice=names")

    async def post_password(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        user_id = user_id_of(request)
        form = await request.post()
        typed = text(form, "new_password", 1025)
        if "generate" in form:
            return await self._detail_page(
                request, user_id, values={"new_password": passwords.generate()}
            )
        detail = await self.dbwork.read(accounts.user_detail, user_id, key="admin-users")
        if detail is None:
            raise web.HTTPNotFound
        try:
            accounts.check_password(typed, detail.row.address)
        except accounts.AccountError as error:
            return await self._detail_page(request, user_id, error=str(error), status=422)
        new_hash = await self.dbwork.compute(hash_password, typed, key="admin-users")
        outcome = await self.dbwork.write(
            lambda s: users_model.reset_password(
                s, user_id, actor=actor_of(state), new_hash=new_hash
            ),
            key="admin-users",
        )
        if not outcome.ok:
            return await self._detail_page(request, user_id, error=outcome.message, status=422)
        return redirect(request, f"{users_views.user_path(user_id)}?notice=password")

    async def _set_active(self, request: web.Request, active: bool) -> web.StreamResponse:
        state = admin_state(request)
        user_id = user_id_of(request)
        await request.post()
        outcome = await self.dbwork.write(
            lambda s: users_model.set_active(s, user_id, actor=actor_of(state), active=active),
            key="admin-users",
        )
        if not outcome.ok:
            return await self._detail_page(request, user_id, error=outcome.message, status=422)
        code = "enabled" if active else "disabled"
        return redirect(request, f"{users_views.user_path(user_id)}?notice={code}")

    async def post_disable(self, request: web.Request) -> web.StreamResponse:
        return await self._set_active(request, False)

    async def post_enable(self, request: web.Request) -> web.StreamResponse:
        return await self._set_active(request, True)

    async def post_delete(self, request: web.Request) -> web.StreamResponse:
        """Check the delete is allowed now (a refusal answers at once), then run it as a job: a
        big mailbox takes minutes. The page of the job shows the progress and then what was
        removed."""
        state = admin_state(request)
        user_id = user_id_of(request)
        form = await request.post()
        typed = text(form, "confirm_address", 400)
        actor = actor_of(state)
        refusal = await self.dbwork.read(
            lambda s: users_model.delete_refusal(s, user_id, typed, actor), key="admin-users"
        )
        if refusal is not None:
            return await self._detail_page(request, user_id, error=refusal, status=422)
        try:
            view = await self.dbwork.settle(
                lambda factory, read_factory: self.runner.start(
                    factory,
                    read_factory,
                    kind="delete-user",
                    title=f"Delete the account {typed}",
                    target=typed,
                    target_id=user_id,
                    cancellable=True,
                    actor=actor,
                    work=jobs.delete_user_work(user_id, typed, actor),
                ),
                key="admin-jobs",
            )
        except JobBusyError as busy:
            return await self._detail_page(request, user_id, error=busy_message(busy), status=422)
        return redirect(request, job_path(view.id))

    async def post_alias_add(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        user_id = user_id_of(request)
        form = await request.post()
        typed = joined_address(form, "alias")
        outcome = await self.dbwork.write(
            lambda s: users_model.alias_add(s, user_id, typed, actor=actor_of(state)),
            key="admin-users",
        )
        if not outcome.ok:
            return await self._detail_page(
                request,
                user_id,
                error=outcome.message,
                values={"alias": typed},
                status=422,
                error_link=("/admin/domains", "Add the domain") if outcome.domain else None,
            )
        # DNS is asked after the commit: the alias stands whatever the answer is.
        warning = await self.dbwork.compute(
            aliases.mx_warning,
            self.config,
            outcome.owner,
            outcome.message,
            key="admin-users",
        )
        return await self._detail_page(
            request,
            user_id,
            notice=notice_for("alias-added"),
            warning=f"Check your DNS: {warning}." if warning else None,
        )

    async def post_alias_remove(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        user_id = user_id_of(request)
        form = await request.post()
        typed = text(form, "alias", 400)
        outcome = await self.dbwork.write(
            lambda s: users_model.alias_remove(s, user_id, typed, actor=actor_of(state)),
            key="admin-users",
        )
        if not outcome.ok:
            return await self._detail_page(request, user_id, error=outcome.message, status=422)
        return redirect(request, f"{users_views.user_path(user_id)}?notice=alias-removed")

    def routes(self) -> list[web.RouteDef]:
        base = users_views.USERS_PATH
        return [
            web.get(f"{base}/new", self.get_new),
            web.post(base, sensitive(self.post_create)),
            web.get(f"{base}/{{user_id}}", self.get_detail),
            web.post(f"{base}/{{user_id}}/names", self.post_names),
            web.post(f"{base}/{{user_id}}/aliases", sensitive(self.post_alias_add)),
            web.post(f"{base}/{{user_id}}/aliases/remove", sensitive(self.post_alias_remove)),
            web.post(f"{base}/{{user_id}}/password", sensitive(self.post_password)),
            web.post(f"{base}/{{user_id}}/disable", sensitive(self.post_disable)),
            web.post(f"{base}/{{user_id}}/enable", sensitive(self.post_enable)),
            web.post(f"{base}/{{user_id}}/delete", sensitive(self.post_delete)),
        ]


__all__ = ["UsersPanel", "actor_of", "text"]
