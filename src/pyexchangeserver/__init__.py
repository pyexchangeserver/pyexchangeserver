"""pyexchangeserver: a Microsoft Exchange-compatible mail server in Python.

Implements Microsoft Exchange protocols faithfully to the official Open
Specifications — Exchange ActiveSync (MS-AS*), Exchange Web Services (MS-OXWS*),
and POX Autodiscover — over a shared SQLAlchemy/SQLite message store, with SMTP
transport via aiosmtpd. Conformance to the specs (validated against Microsoft's
official Interop Test Suites) is the acceptance bar, so any spec-conformant
client gets full Email/Calendar/Contacts/Notes/Reminders functionality: iOS and
macOS built-in apps, Outlook, Android mail clients, and others.
"""

__version__ = "0.1.3"
