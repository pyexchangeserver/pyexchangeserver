"""MIME for items that are not mail: a vCard, a VTODO, a message wrapper ([MS-OXWSCORE] 2.2.4.24).

``t:MimeContent`` is "the native MIME stream of an object", and Exchange 2010 SP3 and later
answers it for every item type ([MS-OXWSCORE] R23091: contacts, tasks, distribution lists,
appointments, posts), not only mail. A mailbox here keeps the raw MIME of mail only, so for the
other types it is *produced on demand* from the stored item: the standard interchange text of
the type (RFC 6350 vCard for a contact or a list, RFC 5545 VTODO for a task, the existing
iCalendar writer for an appointment) inside an RFC 5322 message that names the item. Pure
functions over plain values; :mod:`pyexchangeserver.ews.itemmime` reads the item and calls them.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime

from .headerguard import DEFAULT_POLICY
from .mime import format_address

#: Folding width of an iCalendar / vCard content line (RFC 5545 3.1, RFC 6350 3.2), in octets.
_FOLD = 75


def _text(value: str) -> str:
    """A TEXT value (RFC 5545 3.3.11 / RFC 6350 3.4): backslash, comma, semicolon, newline."""
    return (
        value.replace("\\", "\\\\")
        .replace(";", r"\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def _fold(line: str) -> str:
    """One content line folded at 75 octets, never inside a multi-byte character."""
    data = line.encode("utf-8")
    if len(data) <= _FOLD:
        return line
    pieces: list[str] = []
    limit = _FOLD
    while data:
        cut = min(limit, len(data))
        while cut < len(data) and (data[cut] & 0xC0) == 0x80:
            cut -= 1
        pieces.append(data[:cut].decode("utf-8"))
        data = data[cut:]
        limit = _FOLD - 1  # a continuation line starts with one space
    return "\r\n ".join(pieces)


def _lines(lines: Sequence[str]) -> str:
    return "".join(f"{_fold(line)}\r\n" for line in lines)


def build_vcard(
    *,
    uid: str,
    display_name: str,
    family: str = "",
    given: str = "",
    middle: str = "",
    prefix: str = "",
    suffix: str = "",
    nickname: str = "",
    organization: str = "",
    department: str = "",
    title: str = "",
    emails: Sequence[str] = (),
    phones: Sequence[tuple[str, str]] = (),
    addresses: Sequence[tuple[str, Sequence[str]]] = (),
    url: str = "",
    birthday: str = "",
    anniversary: str = "",
    note: str = "",
    impp: Sequence[str] = (),
) -> str:
    """A vCard 3.0 (RFC 2426) for a contact.

    ``phones`` are ``(TYPE, number)``; ``addresses`` are ``(TYPE, (street, city, region, postal,
    country))`` and land in ADR (the two leading post-office-box / extended fields empty).
    ``birthday`` / ``anniversary`` are ``YYYY-MM-DD``.
    """
    lines = [
        "BEGIN:VCARD",
        "VERSION:3.0",
        "PRODID:-//pyexchangeserver//EN",
        f"UID:{_text(uid)}",
        f"FN:{_text(display_name)}",
        "N:" + ";".join(_text(part) for part in (family, given, middle, prefix, suffix)),
    ]
    if nickname:
        lines.append(f"NICKNAME:{_text(nickname)}")
    if organization or department:
        lines.append(
            "ORG:"
            + ";".join(
                _text(p) for p in (organization, department) if department or p == organization
            )
        )
    if title:
        lines.append(f"TITLE:{_text(title)}")
    lines += [f"EMAIL;TYPE=INTERNET:{_text(address)}" for address in emails]
    lines += [f"TEL;TYPE={kind}:{_text(number)}" for kind, number in phones]
    for kind, (street, city, region, postal, country) in addresses:
        fields = ("", "", street, city, region, postal, country)
        lines.append(f"ADR;TYPE={kind}:" + ";".join(_text(f) for f in fields))
    if url:
        lines.append(f"URL:{_text(url)}")
    if birthday:
        lines.append(f"BDAY:{birthday}")
    if anniversary:
        lines.append(f"X-ANNIVERSARY:{anniversary}")
    lines += [f"X-IMPP:{_text(address)}" for address in impp]
    if note:
        lines.append(f"NOTE:{_text(note)}")
    lines.append("END:VCARD")
    return _lines(lines)


def build_vcard_group(*, uid: str, name: str, members: Sequence[tuple[str, str]]) -> str:
    """A vCard 4.0 (RFC 6350 6.1.4 ``KIND:group``) for a distribution list.

    ``members`` are ``(display name, address)``; each is a ``MEMBER:mailto:`` line, which is how
    RFC 6350 names the people of a group.
    """
    lines = [
        "BEGIN:VCARD",
        "VERSION:4.0",
        "PRODID:-//pyexchangeserver//EN",
        "KIND:group",
        f"UID:{_text(uid)}",
        f"FN:{_text(name)}",
    ]
    lines += [f"MEMBER:mailto:{address}" for _display, address in members]
    lines.append("END:VCARD")
    return _lines(lines)


def build_vtodo(
    *,
    uid: str,
    dtstamp: str,
    summary: str,
    description: str = "",
    start: str = "",
    due: str = "",
    completed: str = "",
    percent: int = 0,
    status: str = "NEEDS-ACTION",
    priority: int = 0,
    rrule: str = "",
) -> str:
    """A VCALENDAR holding one VTODO (RFC 5545 3.6.2) for a task.

    Instants are compact UTC (``20261021T230000Z``); empty ones are left out. ``priority`` is the
    RFC 5545 number (1 high, 5 normal, 9 low, 0 none).
    """
    lines = [
        "BEGIN:VCALENDAR",
        "PRODID:-//pyexchangeserver//EN",
        "VERSION:2.0",
        "BEGIN:VTODO",
        f"UID:{_text(uid)}",
        f"DTSTAMP:{dtstamp}",
        f"SUMMARY:{_text(summary)}",
    ]
    if description:
        lines.append(f"DESCRIPTION:{_text(description)}")
    if start:
        lines.append(f"DTSTART:{start}")
    if due:
        lines.append(f"DUE:{due}")
    if completed:
        lines.append(f"COMPLETED:{completed}")
    lines.append(f"PERCENT-COMPLETE:{percent}")
    lines.append(f"STATUS:{status}")
    if priority:
        lines.append(f"PRIORITY:{priority}")
    if rrule:
        lines.append(f"RRULE:{rrule}")
    lines += ["END:VTODO", "END:VCALENDAR"]
    return _lines(lines)


def wrap_message(
    *,
    sender: tuple[str, str],
    recipients: Sequence[tuple[str, str]] = (),
    subject: str,
    when: datetime,
    message_id: str,
    text: str,
    alternative: tuple[str, str, dict[str, str]] | None = None,
    message_class_header: str | None = None,
) -> bytes:
    """An RFC 5322 message: ``text`` as text/plain and, when given, ``alternative`` as the item's
    own part ``(subtype, content, params)`` (``text/calendar; method=...``, ``text/vcard``).

    Date and Message-ID are the caller's (derived from the stored item), so asking twice for the
    same item returns the same bytes.
    """
    message = EmailMessage(policy=DEFAULT_POLICY)
    sender_name, sender_address = sender
    if sender_address:
        message["From"] = format_address(sender_name, sender_address)
    if recipients:
        message["To"] = ", ".join(format_address(*party) for party in recipients)
    message["Subject"] = subject
    message["Date"] = format_datetime(when if when.tzinfo else when.replace(tzinfo=UTC))
    message["Message-ID"] = message_id
    message.set_content(text)
    if alternative is not None:
        subtype, content, params = alternative
        message.add_alternative(content, subtype=subtype, params=params)
        # The part boundary is random by default; derive it so the same item is the same bytes.
        message.set_boundary("=_pyx_" + hashlib.sha1(message_id.encode()).hexdigest()[:24])
    if message_class_header is not None:
        message["Content-Class"] = message_class_header
    return message.as_bytes()
