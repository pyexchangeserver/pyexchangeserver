"""Server-side events a transcript can carry: ``{"fixture": {"kind": "mail", ...}}`` lines.

A fixture builds mailbox content the way the real world would, not by poking at the store: mail and
invitations arrive through :func:`pyexchangeserver.delivery.deliver` (what SMTP delivery calls), and
events/contacts/tasks/notes are created with an EAS ``Sync`` Add from a dedicated fixture device (a
second phone, so the replayed device's own sync state is untouched).

Kinds (every spec may name a ``mailbox``; the default is the transcript's first mailbox):

``mail``     ``subject``, ``body``, ``from``, ``date`` (RFC 2822), ``folder`` (role; default inbox),
             ``read`` (bool), ``message_id``, ``html`` (optional HTML alternative)
``invite``   ``uid``, ``summary``, ``organizer`` (``Name <addr>``), ``start`` / ``end`` (compact UTC
             ``20260720T160000Z``), ``location``, ``dtstamp``, ``sequence``, ``method``
``event``    ``subject``, ``start``, ``end``, ``location``, ``uid``
``contact``  ``first``, ``last``, ``email``, ``phone``, ``company``
``task``     ``subject``, ``due`` (``20260801T090000``)
``note``     ``subject``, ``body``

All values are fixed in the spec -- no clocks, no random ids -- so a regenerated corpus is stable.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from inprocess_server import InProcessServer
from pyexchangeserver.content.imip import Party, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Mailbox,
    SpecialFolder,
    session_scope,
    update_item,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

FIXTURE_DEVICE = "ReplayFixtureDevice"


class FixtureError(ValueError):
    """A fixture spec that cannot be applied."""


def _required(spec: dict[str, Any], *names: str) -> None:
    missing = [name for name in names if name not in spec]
    if missing:
        raise FixtureError(f"fixture {spec.get('kind')!r} needs {', '.join(missing)}")


def build_mail(spec: dict[str, Any], mailbox: str) -> bytes:
    _required(spec, "subject", "from", "date")
    message = EmailMessage()
    message["From"] = spec["from"]
    message["To"] = mailbox
    message["Subject"] = spec["subject"]
    message["Date"] = spec["date"]
    _, sender = parseaddr(spec["from"])
    domain = sender.split("@", 1)[1] if "@" in sender else "fixtures.example"
    slug = re.sub(r"\W+", "-", spec["subject"]).strip("-").lower()[:40]
    message["Message-ID"] = spec.get("message_id") or f"<fixture-{slug}@{domain}>"
    message.set_content(spec.get("body", spec["subject"]))
    if spec.get("html"):
        message.add_alternative(spec["html"], subtype="html")
    return message.as_bytes()


def build_invite(spec: dict[str, Any], mailbox: str) -> bytes:
    _required(spec, "uid", "summary", "organizer", "start", "end")
    name, address = parseaddr(spec["organizer"])
    organizer = Party(email=address, name=name)
    attendee = Party(email=mailbox, name="")
    method = spec.get("method", "REQUEST")
    if method == "REPLY":
        # An answer to a meeting the mailbox owner organised: the sender is the attendee.
        organizer, attendee = (
            Party(email=mailbox, name=""),
            Party(email=address, name=name, partstat=spec.get("partstat", "ACCEPTED")),
        )
    vcalendar = build_vcalendar(
        uid=spec["uid"],
        dtstamp=spec.get("dtstamp", "20260709T120000Z"),
        dtstart=spec["start"],
        dtend=spec["end"],
        summary=spec["summary"],
        organizer=organizer,
        attendees=[attendee],
        location=spec.get("location", ""),
        sequence=int(spec.get("sequence", 0)),
        method=method,
    )
    message = EmailMessage()
    message["From"] = spec["organizer"]
    message["To"] = mailbox
    message["Subject"] = spec["summary"]
    message["Date"] = spec.get("date", "Thu, 09 Jul 2026 12:00:00 +0000")
    domain = address.split("@", 1)[1] if "@" in address else "fixtures.example"
    message["Message-ID"] = spec.get("message_id") or f"<invite-{spec['uid']}@{domain}>"
    message.set_content(f"Meeting request: {spec['summary']}")
    message.add_alternative(vcalendar, subtype="calendar", params={"method": method})
    return message.as_bytes()


def _mailbox_row(session: Session, address: str) -> Mailbox:
    user = user_by_address(session, address)
    box = None
    if user is not None:
        box = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    if box is None:
        raise FixtureError(f"no mailbox for {address}")
    return box


def _deliver(server: InProcessServer, mailbox: str, raw: bytes, spec: dict[str, Any]) -> None:
    role = SpecialFolder(spec.get("folder", "inbox"))
    received: datetime | None = None
    if spec.get("date"):
        received = parsedate_to_datetime(spec["date"])
    with session_scope(server.factory) as session:
        item = deliver(
            session, _mailbox_row(session, mailbox), raw, folder_role=role, received_at=received
        )
        if spec.get("read"):
            update_item(session, item, is_read=True)


def _collection_id(server: InProcessServer, mailbox: str, role: SpecialFolder) -> str:
    with session_scope(server.factory) as session:
        folder = folder_by_role(session, _mailbox_row(session, mailbox).id, role)
        if folder is None:
            raise FixtureError(f"{mailbox} has no {role.value} folder")
        return str(folder.fid)


def _text(element: Element | None, what: str) -> str:
    if element is None or element.text is None:
        raise FixtureError(f"fixture Sync response lacks {what}")
    return element.text


async def _sync_add(
    server: InProcessServer, mailbox: str, role: SpecialFolder, client_id: str, data: Element
) -> None:
    account = server.account(mailbox)
    eas = EasClient(
        server.http(),
        username=account.address,
        password=account.password,
        device_id=FIXTURE_DEVICE,
        device_type="Fixture",
    )
    collection_id = _collection_id(server, mailbox, role)
    first = await eas.sync(collection_id, "0")
    key = _text(first.find("SyncKey"), "SyncKey")
    result = await eas.sync_add(collection_id, key, client_id, data)
    status = _text(result.find("Status"), "Status")
    if status != "1":
        raise FixtureError(f"fixture Sync Add into {role.value} answered Status {status}")


def _app_data(namespace: str, fields: list[tuple[str, str | None]]) -> Element:
    data = Element("AirSync", "ApplicationData")
    for tag, value in fields:
        if value is not None:
            data.add(Element(namespace, tag, text=value))
    return data


async def _apply_event(server: InProcessServer, mailbox: str, spec: dict[str, Any]) -> None:
    _required(spec, "subject", "start", "end")
    data = _app_data(
        "Calendar",
        [
            ("Subject", spec["subject"]),
            ("StartTime", spec["start"]),
            ("EndTime", spec["end"]),
            ("Location", spec.get("location")),
            ("BusyStatus", "2"),
            ("AllDayEvent", "0"),
            ("UID", spec.get("uid", f"fixture-{spec['subject']}")),
        ],
    )
    await _sync_add(server, mailbox, SpecialFolder.CALENDAR, f"fx-event-{spec['subject']}", data)


async def _apply_contact(server: InProcessServer, mailbox: str, spec: dict[str, Any]) -> None:
    _required(spec, "first", "last")
    data = _app_data(
        "Contacts",
        [
            ("CompanyName", spec.get("company")),
            ("Email1Address", spec.get("email")),
            ("FirstName", spec["first"]),
            ("LastName", spec["last"]),
            ("MobilePhoneNumber", spec.get("phone")),
        ],
    )
    await _sync_add(server, mailbox, SpecialFolder.CONTACTS, f"fx-contact-{spec['last']}", data)


async def _apply_task(server: InProcessServer, mailbox: str, spec: dict[str, Any]) -> None:
    _required(spec, "subject")
    data = _app_data(
        "Tasks",
        [("Subject", spec["subject"]), ("DueDate", spec.get("due")), ("Complete", "0")],
    )
    await _sync_add(server, mailbox, SpecialFolder.TASKS, f"fx-task-{spec['subject']}", data)


async def _apply_note(server: InProcessServer, mailbox: str, spec: dict[str, Any]) -> None:
    _required(spec, "subject")
    data = Element("AirSync", "ApplicationData")
    data.add(Element("Notes", "Subject", text=spec["subject"]))
    body = data.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "Data", text=spec.get("body", "")))
    await _sync_add(server, mailbox, SpecialFolder.NOTES, f"fx-note-{spec['subject']}", data)


async def apply_fixture(
    server: InProcessServer, spec: dict[str, Any], default_mailbox: str
) -> None:
    """Apply one fixture spec to the server (see the module docstring for the kinds)."""
    mailbox = str(spec.get("mailbox") or default_mailbox).lower()
    kind = spec["kind"]
    if kind == "mail":
        _deliver(server, mailbox, build_mail(spec, mailbox), spec)
    elif kind == "invite":
        _deliver(server, mailbox, build_invite(spec, mailbox), spec)
    elif kind in _PIM:
        await _PIM[kind](server, mailbox, spec)
    else:
        raise FixtureError(f"unknown fixture kind {kind!r}")


_PIM: dict[str, Callable[[InProcessServer, str, dict[str, Any]], Awaitable[None]]] = {
    "event": _apply_event,
    "contact": _apply_contact,
    "task": _apply_task,
    "note": _apply_note,
}
