"""The web application: route table, middlewares, store access, static files.

Middleware order, outermost first:

1. access log -- one ``proto=WEB`` line per request, written last so it sees the final status;
2. security headers (§3.4) -- on every response, error pages included;
3. error pages -- every failure becomes a fixed page that leaks nothing;
4. ``/live`` answers a visitor without a session 401 rather than a redirect (:mod:`.live`);
5. the session gate -- loads the session, sends an anonymous visitor to the sign-in page
   (:mod:`.sessions`);
6. the request-body limits (:mod:`.bodyguard`) -- byte and field caps checked BEFORE any form is
   parsed, small for the public sign-in forms;
7. Origin / Sec-Fetch-Site / CSRF verification of every non-GET request (:mod:`.security`), with
   the token the session (or, for the sign-in form, the pre-session cookie) supplies.
"""

from __future__ import annotations

from aiohttp import web
from sqlalchemy.orm import Session, sessionmaker

from ...accesslog import web_access_log_middleware
from ...config import Config
from ...eas.notify import NotificationBus
from ...httpguard import HttpAuthGuard
from ...rspamd import RspamdClient
from ..apps import app_routes, app_warmers, dev
from ..apps.admin.gate import AdminGate
from ..apps.context import AppContext
from ..apps.settings.app_passwords import AppPasswordSettings
from ..apps.settings.password import PasswordSettings
from ..apps.settings.two_step import TwoStepSettings
from .auth import SignIn
from .bodyguard import BodyLimits, body_guard
from .components.shell import LIVE_PATH
from .dbwork import DbWork
from .errors import error_middleware
from .live import LiveStreams, signed_out_is_401
from .prefs_routes import PrefRoutes
from .security import RequestVerifier, TokenProvider, security_headers_middleware
from .sessions import PUBLIC_ROUTES, SessionManager
from .static import STATIC_ROUTE, default_static
from .warm import keep_warm_context

DBWORK_KEY = web.AppKey("pyexchangeserver.web.dbwork", DbWork)
BUS_KEY = web.AppKey("pyexchangeserver.web.bus", NotificationBus)
GUARD_KEY = web.AppKey("pyexchangeserver.web.guard", HttpAuthGuard)
CONFIG_KEY = web.AppKey("pyexchangeserver.web.config", Config)
RSPAMD_KEY = web.AppKey("pyexchangeserver.web.rspamd", RspamdClient)
SESSIONS_KEY = web.AppKey("pyexchangeserver.web.sessions", SessionManager)
LIVE_KEY = web.AppKey("pyexchangeserver.web.live", LiveStreams)
ADMIN_GATE_KEY = web.AppKey("pyexchangeserver.web.admin_gate", AdminGate)


def create_web_app(
    factory: sessionmaker[Session],
    read_factory: sessionmaker[Session],
    *,
    bus: NotificationBus,
    guard: HttpAuthGuard,
    rspamd: RspamdClient | None,
    config: Config,
    csrf_token_provider: TokenProvider | None = None,
) -> web.Application:
    """Build the web application (see :func:`pyexchangeserver.web.build_web_app`).

    ``csrf_token_provider`` replaces the session-based CSRF token source; only tests of the
    verifier itself pass one.
    """
    if config.web_origin is None:
        raise ValueError("the web UI needs PYEXCHANGE_WEB_ORIGIN")
    dbwork = DbWork(factory, read_factory)
    sessions = SessionManager(dbwork, config)
    verifier = RequestVerifier(
        config.web_origin, csrf_token_provider or sessions.csrf_token_provider
    )
    limits = BodyLimits.for_config(config)
    signin = SignIn(sessions, dbwork, guard)
    admin_gate = AdminGate(dbwork, config, guard, signin)
    app = web.Application(
        # What aiohttp's own readers (``read()``, ``post()``) accept: the largest form. An upload
        # streams (``request.multipart()``) under the full ``web_max_body_bytes`` and its own count.
        client_max_size=limits.form_bytes,
        middlewares=[
            web_access_log_middleware(guard),
            security_headers_middleware,
            error_middleware,
            signed_out_is_401,
            sessions.middleware,
            body_guard(limits, PUBLIC_ROUTES),
            verifier.middleware,
            admin_gate.middleware,
        ],
    )
    app[DBWORK_KEY] = dbwork
    app[SESSIONS_KEY] = sessions
    app[BUS_KEY] = bus
    app[GUARD_KEY] = guard
    app[CONFIG_KEY] = config
    app[ADMIN_GATE_KEY] = admin_gate
    if rspamd is not None:
        app[RSPAMD_KEY] = rspamd

    static = default_static()  # hashed here, at startup
    app.router.add_get(STATIC_ROUTE, static.handle)
    app.add_routes(signin.routes())
    live = LiveStreams(dbwork, bus, max_streams=config.web_max_streams)
    app[LIVE_KEY] = live
    app.router.add_get(LIVE_PATH, live.handle, allow_head=False)
    app.on_shutdown.append(live.shutdown)  # live streams end first when the listener closes
    app.add_routes(PrefRoutes(dbwork).routes())
    context = AppContext(dbwork, bus, config, rspamd, admin_gate, signin)
    app.add_routes(app_routes(context))
    # Stops with the application, before the database threads close (``cleanup_ctx`` unwinds
    # ahead of the ``on_cleanup`` handlers below).
    app.cleanup_ctx.append(
        keep_warm_context(dbwork, app_warmers(context), interval=config.web_warm_interval)
    )
    app.add_routes(
        TwoStepSettings(
            dbwork, signin, require=config.web_require_totp, origin=config.web_origin
        ).routes()
    )
    app.add_routes(PasswordSettings(dbwork, signin).routes())
    app.add_routes(AppPasswordSettings(dbwork, signin).routes())
    if config.web_dev:
        app.add_routes(dev.routes())

    async def close_dbwork(_app: web.Application) -> None:
        await dbwork.close()

    app.on_cleanup.append(close_dbwork)
    return app
