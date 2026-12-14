"""The apps. One package each (``mail``, ``calendar``, ``contacts``, ``reminders``, ``notes``,
``settings``), registered ONCE, here, from a fixed list, so the three parallel lanes never edit the
same file. ``README.md`` says who owns what and how to add routes, CSS, JavaScript and dev seed
data.
"""

from __future__ import annotations

from collections.abc import Callable

from aiohttp import web

from .admin.routes import routes as admin_routes
from .calendar.routes import routes as calendar_routes
from .contacts.routes import routes as contacts_routes
from .context import AppContext
from .launcher import routes as launcher_routes
from .mail.routes import routes as mail_routes
from .notes.routes import routes as notes_routes
from .reminders.routes import routes as reminders_routes
from .settings.forwarding import ForwardingSettings
from .settings.routes import SettingsRoutes

RouteBuilder = Callable[[AppContext], list[web.RouteDef]]


def _settings_routes(context: AppContext) -> list[web.RouteDef]:
    return [
        *SettingsRoutes(context.dbwork).routes(),
        *ForwardingSettings(context.dbwork, context.config).routes(),
    ]


#: Every route builder of the web UI, by name, in registration order. Each lane edits only its own
#: package; nothing is added here when an app grows routes.
ROUTE_BUILDERS: tuple[tuple[str, RouteBuilder], ...] = (
    ("launcher", launcher_routes),
    ("mail", mail_routes),
    ("calendar", calendar_routes),
    ("contacts", contacts_routes),
    ("reminders", reminders_routes),
    ("notes", notes_routes),
    ("settings", _settings_routes),
    ("admin", admin_routes),
)


def app_routes(context: AppContext) -> list[web.RouteDef]:
    """The routes of every app, in the order of :data:`ROUTE_BUILDERS`."""
    routes: list[web.RouteDef] = []
    for _name, build in ROUTE_BUILDERS:
        routes += build(context)
    return routes
