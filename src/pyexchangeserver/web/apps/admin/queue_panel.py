"""``/admin/queue``: the outbound queue. Retry and remove are sensitive actions
and go through :mod:`pyexchangeserver.adminops.queue`, which keeps the relay's own claim on a row
(see its docstring). The page never reads a message."""

from __future__ import annotations

from aiohttp import web
from sqlalchemy.orm import Session

from ....adminops import queue
from ....adminops.audit import Actor
from ...core.render import redirect
from ...core.sessions import request_prefs
from ..context import AppContext
from . import queue_views as views
from .gate import admin_state, sensitive
from .pages import admin_page
from .ui import notice_for
from .users import actor_of


def _act(session: Session, act: str, message_id: int, actor: Actor) -> str | None:
    """Run retry or remove; the refusal's words, or ``None`` when it was done."""
    try:
        (queue.retry if act == "retry" else queue.remove)(session, message_id, actor=actor)
    except queue.QueueError as refusal:
        return str(refusal)
    return None


class QueuePanel:
    def __init__(self, context: AppContext) -> None:
        self.dbwork = context.dbwork

    async def _page(
        self, request: web.Request, state: str, number: int, *, error: str | None = None
    ) -> web.StreamResponse:
        admin = admin_state(request)
        prefs = request_prefs(request)
        page = await self.dbwork.read(
            lambda s: queue.list_queue(
                s, state=state, limit=queue.PAGE_SIZE, offset=(number - 1) * queue.PAGE_SIZE
            ),
            key="admin-queue",
        )
        shown = page.rows[0].state if page.rows else (state if state in queue.STATES else "queued")
        content = views.queue_content(
            page=page,
            state=shown,
            number=number,
            per_page=queue.PAGE_SIZE,
            csrf_token=admin.info.csrf_token,
            zone=prefs.zone,
            clock=prefs.clock,
            notice=notice_for(request.query.get("notice", "")),
            error=error,
        )
        return admin_page(request, "queue", content, status=422 if error else 200)

    @staticmethod
    def _state(value: str) -> str:
        return value if value in queue.STATES else "queued"

    async def get_page(self, request: web.Request) -> web.StreamResponse:
        raw = request.query.get("page", "1")
        number = max(1, int(raw)) if raw.isascii() and raw.isdigit() and len(raw) < 7 else 1
        return await self._page(request, self._state(request.query.get("state", "")), number)

    async def _change(self, request: web.Request, act: str) -> web.StreamResponse:
        state = admin_state(request)
        raw = request.match_info.get("message_id", "")
        if not raw.isascii() or not raw.isdigit() or len(raw) > 12:
            raise web.HTTPNotFound
        form = await request.post()
        shown = self._state(str(form.get("state", ""))[:16])
        who = actor_of(state)
        refusal = await self.dbwork.write(lambda s: _act(s, act, int(raw), who), key="admin-queue")
        if refusal is not None:
            return await self._page(request, shown, 1, error=refusal)
        notice = "queue-retried" if act == "retry" else "queue-removed"
        return redirect(request, f"{views.QUEUE_PATH}?state={shown}&notice={notice}")

    async def post_retry(self, request: web.Request) -> web.StreamResponse:
        return await self._change(request, "retry")

    async def post_remove(self, request: web.Request) -> web.StreamResponse:
        return await self._change(request, "remove")

    def routes(self) -> list[web.RouteDef]:
        base = views.QUEUE_PATH
        return [
            web.post(f"{base}/{{message_id}}/retry", sensitive(self.post_retry)),
            web.post(f"{base}/{{message_id}}/remove", sensitive(self.post_remove)),
        ]
