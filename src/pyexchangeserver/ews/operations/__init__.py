"""EWS operation handlers.

Importing this package registers every operation in :data:`REGISTRY` (each
handler module calls ``@operation`` at import time).
"""

from __future__ import annotations

from . import (  # noqa: F401 - register handlers
    copyfolder,
    copyitem,
    createattachment,
    createfolder,
    createitem,
    delegate,
    deleteattachment,
    deletefolder,
    deleteitem,
    emptyfolder,
    expanddl,
    findfolder,
    finditem,
    getattachment,
    getfolder,
    getinboxrules,
    getitem,
    getrooms,
    getservertimezones,
    getserviceconfiguration,
    getuseravailability,
    getuseroofsettings,
    markallitemsasread,
    markasjunk,
    movefolder,
    moveitem,
    notification,
    resolvenames,
    senditem,
    setuseroofsettings,
    syncfolderhierarchy,
    syncfolderitems,
    updatefolder,
    updateinboxrules,
    updateitem,
    userconfiguration,
)
from .base import (
    PREPARERS,
    REGISTRY,
    STEPPED,
    EwsContext,
    EwsReadContext,
    OperationHandler,
    Preparer,
    mailbox_for,
    operation,
)

__all__ = [
    "PREPARERS",
    "REGISTRY",
    "STEPPED",
    "EwsContext",
    "EwsReadContext",
    "OperationHandler",
    "Preparer",
    "mailbox_for",
    "operation",
]
