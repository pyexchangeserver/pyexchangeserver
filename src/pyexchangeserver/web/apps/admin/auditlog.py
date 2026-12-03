"""``/admin/audit``: the Audit log panel: filter by action, actor and date, check
the hash chain and show the result, export CSV. Read only: nothing here changes state."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from aiohttp import web

from ....adminops import anchor
from ....adminops.audit import Filter
from ...core.sessions import request_prefs
from ..context import AppContext
from . import auditlog_views, helper_access, model
from .gate import admin_state
from .pages import admin_page
from .users import text

PER_PAGE = 50
DATES_MESSAGE = "Dates are written like 2026-11-06. The date filters were ignored."


def parse_day(value: str) -> datetime | None:
    """``YYYY-MM-DD`` as midnight UTC, or ``None`` (empty or not a date)."""
    if len(value) != 10 or not value.isascii():
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        return None


def filter_from(query: dict[str, str]) -> tuple[Filter, bool]:
    """The filter the query names, and whether a date was given that is not a date."""
    since_text, until_text = query.get("since", ""), query.get("until", "")
    since, until = parse_day(since_text), parse_day(until_text)
    bad = bool((since_text and since is None) or (until_text and until is None))
    if bad:
        since = until = None
    if until is not None:
        until += timedelta(days=1)  # "until" counts the whole day
    return Filter(
        action=query.get("action", ""), actor=query.get("actor", ""), since=since, until=until
    ), bad


def _query(request: web.Request) -> dict[str, str]:
    return {
        "action": text(request.query, "action", 64),
        "actor": text(request.query, "actor", 100),
        "since": text(request.query, "since", 10),
        "until": text(request.query, "until", 10),
    }


class AuditPanel:
    def __init__(self, context: AppContext) -> None:
        self.dbwork = context.dbwork

    async def get_page(self, request: web.Request) -> web.StreamResponse:
        admin_state(request)
        values = _query(request)
        wanted, bad_date = filter_from(values)
        raw_page = request.query.get("page", "1")
        page = (
            int(raw_page) if raw_page.isascii() and raw_page.isdigit() and len(raw_page) < 7 else 1
        )
        page = max(1, page)
        rows, total, actions = await self.dbwork.read(
            model.audit_page, wanted, PER_PAGE, (page - 1) * PER_PAGE, key="admin-audit"
        )
        verification = None
        anchors_read = False
        if request.query.get("verify"):
            # The anchors are kept by the helper, outside the database the chain lives in.
            anchors = await anchor.fetch(helper_access.helper_client())
            anchors_read = anchors is not None
            verification = await self.dbwork.read(
                model.audit_verify, anchors or (), key="admin-audit"
            )
        prefs = request_prefs(request)
        content = auditlog_views.audit_content(
            rows=rows,
            total=total,
            actions=actions,
            values=values,
            page=page,
            per_page=PER_PAGE,
            zone=prefs.zone,
            clock=prefs.clock,
            verification=verification,
            anchors_read=anchors_read,
            error=DATES_MESSAGE if bad_date else None,
        )
        return admin_page(request, "audit", content)

    async def get_export(self, request: web.Request) -> web.StreamResponse:
        admin_state(request)
        wanted, _bad = filter_from(_query(request))
        body = await self.dbwork.read(model.audit_csv, wanted, key="admin-audit")
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        return web.Response(
            text=body,
            content_type="text/csv",
            charset="utf-8",
            headers={"Content-Disposition": f'attachment; filename="audit-{stamp}.csv"'},
        )

    def routes(self) -> list[web.RouteDef]:
        return [web.get(auditlog_views.EXPORT_PATH, self.get_export)]
