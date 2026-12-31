"""``/admin``: the routes of the admin panels. The gate (:mod:`.gate`) stands in front of all of
them; this module only lists what exists.

Every panel of the sidebar (:data:`.views.PANELS`) has a page. A panel nobody has built yet shows
"not built yet"; a bundle that builds one adds its handler to ``built`` in :func:`routes` (and any
further routes beside it), and the placeholder for that slug is then not registered."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from aiohttp import web

from ....adminops import deployment, launch, pushhook
from ....adminops.jobs import JobRunner
from ...core.sessions import request_prefs
from ..context import AppContext
from . import dashboard, health_report, helper_access, model
from .admins import AdminsPanel
from .antispam import AntispamPanel
from .auditlog import AuditPanel
from .backups import BackupsPanel
from .domains import DomainsPanel
from .forwarding import ForwardingPanel
from .gate import HOME_PATH, AdminGate, admin_state
from .health import HealthPanel
from .jobs_panel import JobsPanel
from .logs import LogsPanel
from .pages import admin_page
from .queue_panel import QueuePanel
from .settings_panel import Applier, SettingsPanel
from .user_access import AccessPanel
from .user_maintenance import MaintenancePanel
from .user_sharing import SharingPanel
from .users import UsersPanel
from .views import PANELS, PANELS_BY_SLUG, dashboard_content, not_built_content

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


class AdminRoutes:
    def __init__(self, context: AppContext, gate: AdminGate) -> None:
        self.context = context
        self.gate = gate

    async def home(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        lines, facts = await self.context.dbwork.read(
            lambda s: (model.recent_audit(s), launch.read_facts(s)), key=state.info.id_hash
        )
        config = self.context.config
        report = await health_report.gather(self.context.dbwork, config)
        helper = await helper_access.probe()
        prefs = request_prefs(request)
        content = dashboard_content(
            name=state.info.display_name,
            lines=lines,
            clock=prefs.clock,
            zone=prefs.zone,
            health=dashboard.health_summary(report),
            launch=dashboard.launch_items(
                facts,
                helper.status,
                own_alerts=pushhook.container_problem(config) is None if config.in_docker else None,
            ),
        )
        return admin_page(request, "dashboard", content)

    def placeholder(self, slug: str) -> Handler:
        panel = PANELS_BY_SLUG[slug]

        async def not_built(request: web.Request) -> web.StreamResponse:
            admin_state(request)
            return admin_page(request, slug, not_built_content(panel))

        not_built.__name__ = f"not_built_{slug}"
        return not_built


def routes(context: AppContext) -> list[web.RouteDef]:
    gate = context.admin
    if gate is None:
        return []
    panels = AdminRoutes(context, gate)
    runner = JobRunner()  # one background job at a time, for the whole admin
    users = UsersPanel(context, runner)
    maintenance = MaintenancePanel(context, runner)
    health = HealthPanel(context, runner)
    job_pages = JobsPanel(context, runner)
    access = AccessPanel(context)
    sharing = SharingPanel(context)
    admins = AdminsPanel(context)
    audit_log = AuditPanel(context)
    domains = DomainsPanel(context)
    mail_queue = QueuePanel(context)
    forwarding_panel = ForwardingPanel(context)
    deployment.configure(context.config)
    applier = Applier(context.config)
    settings_panel = SettingsPanel(context, gate, applier)
    antispam = AntispamPanel(context, applier)
    backups = BackupsPanel(context)
    logs = LogsPanel(context)
    #: The panels that have a real handler (slug -> handler); the rest get the placeholder.
    built: dict[str, Handler] = {
        "dashboard": panels.home,
        "users": users.get_list,
        "domains": domains.get_list,
        "health": health.get_page,
        "admins": admins.get_page,
        "audit": audit_log.get_page,
        "queue": mail_queue.get_page,
        "forwarding": forwarding_panel.get_page,
        "settings": settings_panel.get_page,
        "antispam": antispam.get_page,
        "backups": backups.get_page,
        "logs": logs.get_page,
    }
    listed = [
        web.get(panel.path, built.get(panel.slug) or panels.placeholder(panel.slug))
        for panel in PANELS
    ]

    async def trailing_slash(_request: web.Request) -> web.Response:
        """``/admin/`` as people type it: under the gate like every admin path (a non-admin gets the
        404 of an unknown route), then on to the admin."""
        raise web.HTTPSeeOther(HOME_PATH)

    return [
        *gate.routes(),
        web.get(HOME_PATH + "/", trailing_slash),
        *listed,
        *users.routes(),
        *access.routes(),
        *sharing.routes(),
        *maintenance.routes(),
        *health.routes(),
        *job_pages.routes(),
        *domains.routes(),
        *admins.routes(),
        *audit_log.routes(),
        *mail_queue.routes(),
        *forwarding_panel.routes(),
        *settings_panel.routes(),
        *antispam.routes(),
        *backups.routes(),
    ]
