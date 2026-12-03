"""The web UI: a third front end (beside EAS and EWS) over the shared store, in the same process.

Nothing here is imported unless ``PYEXCHANGE_WEB_PORT`` is set (``__main__`` imports
:func:`build_web_app` lazily), and nothing outside this package imports it.
``tests/web/test_import_rules.py`` enforces which modules this package may import.
"""

from __future__ import annotations

from aiohttp import web
from sqlalchemy.orm import Session, sessionmaker

from ..config import Config
from ..eas.notify import NotificationBus
from ..httpguard import HttpAuthGuard
from ..rspamd import RspamdClient
from .core.app import create_web_app


def build_web_app(
    factory: sessionmaker[Session],
    read_factory: sessionmaker[Session],
    *,
    bus: NotificationBus,
    guard: HttpAuthGuard,
    rspamd: RspamdClient | None,
    config: Config,
) -> web.Application:
    """The web UI's aiohttp application.

    ``factory`` writes (``BEGIN IMMEDIATE``, post-commit wake-ups); ``read_factory`` is over the
    read-only engine (``create_read_only_engine(url)``) and serves every pure read.
    ``bus``, ``guard`` and ``rspamd`` are the ones ``__main__`` shares with EAS/EWS/SMTP.
    Served on its own listener; ``config.web_origin`` is required.
    """
    return create_web_app(factory, read_factory, bus=bus, guard=guard, rspamd=rspamd, config=config)
