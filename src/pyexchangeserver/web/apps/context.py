"""What an app's route builder is given: the shared pieces of the web application."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...config import Config
from ...eas.notify import NotificationBus
from ...rspamd import RspamdClient
from ..core.dbwork import DbWork

if TYPE_CHECKING:
    from ..core.auth import SignIn
    from .admin.gate import AdminGate


@dataclass(frozen=True, slots=True)
class AppContext:
    """Built once by ``create_web_app`` and handed to every app's ``routes(context)``."""

    dbwork: DbWork
    bus: NotificationBus
    config: Config
    rspamd: RspamdClient | None
    #: The admin gate (its middleware is installed by ``create_web_app``); ``None`` leaves the
    #: admin routes unregistered.
    admin: AdminGate | None = None
    #: The sign-in handler, for a page that asks for the password again in the request that
    #: changes something (the rules editor); ``None`` makes such a page refuse the change.
    signin: SignIn | None = None
