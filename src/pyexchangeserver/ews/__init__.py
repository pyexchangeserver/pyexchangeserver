"""Exchange Web Services (MS-OXWS*): SOAP endpoint, operations, item serializers.

The macOS system apps (Mail/Calendar/Contacts/Notes/Reminders) speak EWS.
Structure mirrors :mod:`pyexchangeserver.eas`: :mod:`.transport` owns the HTTP
endpoint, :mod:`.soap` the envelope mechanics, :mod:`.operations` the handler
registry, :mod:`.folders`/:mod:`.items` the identity schemes (backed by the
:mod:`.oxwsitemid` wire codec), :mod:`.state` the SyncState codec,
:mod:`.serializers` the shared ``t:`` element builders, and :mod:`.client` the
in-process test driver.
"""

from __future__ import annotations

from .transport import EWS_PATH, add_ews_routes, build_ews_app

__all__ = ["EWS_PATH", "add_ews_routes", "build_ews_app"]
