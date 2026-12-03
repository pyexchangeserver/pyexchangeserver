"""EAS command handlers.

Importing this package registers every command in :data:`REGISTRY` (each handler
module calls ``@command`` at import time).
"""

from __future__ import annotations

from . import (  # noqa: F401 - register handlers
    find,
    folderops,
    foldersync,
    getitemestimate,
    itemoperations,
    meetingresponse,
    moveitems,
    provision,
    resolverecipients,
    search,
    sendmail,
    settings,
    sync,
)
from .base import PREPARERS, REGISTRY, CommandHandler, EasContext, Preparer, ReadContext, command

__all__ = [
    "PREPARERS",
    "REGISTRY",
    "CommandHandler",
    "EasContext",
    "Preparer",
    "ReadContext",
    "command",
]
