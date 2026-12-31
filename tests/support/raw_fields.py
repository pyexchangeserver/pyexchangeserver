"""The header fields of a message as its bytes have them, for tests of what goes out.

``email`` and the server's own reader decode encoded words, so to them ``<a@b.example>`` and
``=?utf-8?q?=3Ca=40b=2Eexample=3E?=`` are one Message-ID. Other people's mail programs find an id in
the first alone. A test of an id that is written compares it with :func:`raw_fields`: the text of
the field with its folds undone and nothing decoded.
"""

from __future__ import annotations

import re

#: Message-IDs in the shape and length of the large services: none fits on a line of 78 characters.
MICROSOFT_365_ID = (
    "<DB9PR08MB6732C1D2E3F405162738495A6B7C2@DB9PR08MB6732.eurprd08.prod.outlook.example>"
)
AMAZON_SES_ID = (
    "<0100018c1a2b3c4d-5e6f7a8b-9c0d-4e1f-a2b3-c4d5e6f7a8b9-000000@eu-west-1.amazonses.example>"
)
#: Desktop Outlook's for a sender whose address has a dot before the ``@`` (mary.jones@...): the
#: standard library's strict reader ends it at the second one.
OUTLOOK_ID = "<001601ca0e9b$e4b53100$ae1f9300$@jones@remote.example>"


def raw_fields(raw: bytes, name: str) -> list[str]:
    """The text of every ``name`` field in the header block of ``raw``, in order."""
    return _fields(re.split(rb"\r?\n\r?\n", raw, maxsplit=1)[0], name)


def raw_part_fields(raw: bytes, name: str) -> list[str]:
    """The text of every ``name`` field in ``raw``, those of its parts and of the messages in it
    too (whatever begins a line with the name and a colon)."""
    return _fields(raw, name)


def _fields(text: bytes, name: str) -> list[str]:
    unfolded = re.sub(rb"\r?\n(?=[ \t])", b"", text)
    pattern = rb"(?mi)^" + re.escape(name.encode()) + rb":[ \t]*(.*?)[ \t]*\r?$"
    return [value.decode("latin-1") for value in re.findall(pattern, unfolded)]
