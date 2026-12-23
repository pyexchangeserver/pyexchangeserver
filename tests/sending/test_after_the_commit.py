"""The meeting fan-out and the OOF reply are composed after their commit.

An organizer's iMIP REQUEST and CANCEL (``meetings.enqueue_invite``) and an out-of-office reply
(``oof.maybe_oof_reply``) were composed INSIDE the write transaction of the request or the delivery
that decided them, from content of any size: an appointment's description, an OOF text (Settings Set
stores either with no cap). The description is written twice into the message, the calendar part is
folded, and the message is read and stored again for every local attendee: 8 MiB of description held
SQLite's one write lock for 12 to 40 s, and every other writer gave up at its 5 s timeout.

Now the transaction decides what it always decided -- who is told, the SEQUENCE, the two marks the
item keeps, whether an OOF reply is due, the loop guards, the once-per-sender record -- and RECORDS
the send as a rule's forward is: an outbound row in the state ``composing`` whose spec
names the item, the method, the SEQUENCE and who is addressed (never the description; the CANCEL of
a whole meeting carries the item as it was cancelled, since the same transaction may remove it), and
a note on the session. The caller that committed composes it right after, in its slot (or waiting
for one on the loop), from the item as it is THEN; the relay's pass and the start-up pass compose
what a crash left. The copies are stored, and the row filled or deleted, in short write
transactions of their own: one copy to a transaction when the message is of a megabyte or more, the
row keeping which are stored.

The tests, in the order of the brief:

1. **the lock**: with the lock probe of ``tests/support/write_lock_probe.py``, no composition runs
inside a write
   transaction on any path that sends an invite, a CANCEL or an OOF reply; other writers are not
   held up by a slow one; the copies of a large message are stored one to a transaction;
2. **what is recorded**: a row naming the item and not its content, the SEQUENCE the transaction
   settled; a session that does not compose after its commit composes inline, as it always did;
3. **the failure semantics of 2-14**: a crash between the commit and the composition delays the
   send until the next pass and never loses or doubles it, on every path; two composers racing
   compose it once; a claimer that lost its claim stores nothing; a fill taken up again stores no
   copy twice;
4. **a meeting changed again before its REQUEST is composed**: what is sent and why it is right;
5. **the OOF**: once per sender with two deliveries racing, the loop guards, the text read when the
   reply is composed;
6. **the inventory** of the other messages composed in a transaction, and what moved: the COUNTER,
   the REPLY, a room's answer; the delegate copies;
7. **the bytes** (``GOLDEN29``, recorded on 2fee556): what each attendee and each OOF recipient is
   sent and what is stored, digested.

Each test says whether it fails on 2fee556.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import logging
import os
import re
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from xml.sax.saxutils import escape

import pytest
import pytest_asyncio
from aiosmtpd.smtp import Envelope
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

import imip_shapes
import one_reading_scenarios as sc
from meeting_fidelity_support import cal_xml
from pyexchangeserver import meetings, oof
from pyexchangeserver.config import Config
from pyexchangeserver.content import imip
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.oxwsitemid import encode_occurrence_id
from pyexchangeserver.ews.soap import build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH
from pyexchangeserver.smtp.inbound import InboundHandler, InboundVerdict
from pyexchangeserver.smtp.outbound import Disposition, OutboundRelay, RecipientOutcome
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    OofReplyLog,
    OofSettings,
    OofState,
    OutboundMessage,
    SpecialFolder,
    UserAddress,
    create_item,
    create_user,
    session_scope,
    set_delegate,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from write_lock_probe import lock_probe, slow_first_large_parse

ALICE, ALICE_ALIAS, BOB, DORA = sc.ALICE, sc.ALICE_ALIAS, sc.BOB, sc.DORA
CAROL, DAN = sc.CAROL, sc.DAN
FRED, GINA = "fred@example.com", "gina@example.com"
MIB = 1024 * 1024

#: A meeting in July 2026; the clock of the meetings module stands before it, so that deleting one
#: is a cancellation and not housekeeping (``meetings.meeting_has_ended``).
START, END = "2026-07-15T14:00:00Z", "2026-07-15T15:00:00Z"
LATER, LATER_END = "2026-07-15T16:00:00Z", "2026-07-15T17:00:00Z"
THE_CLOCK = datetime(2026, 7, 1, tzinfo=UTC)

#: What an external SMTP peer says about itself.
FROM_OUTSIDE: dict[str, Any] = {
    "peer_ip": "203.0.113.9",
    "helo": "relay.remote.example",
    "mail_from": "olivia@remote.example",
}


# --------------------------------------------------------------------------- #
# The world: both servers over one database, and every stamp of an iMIP / OOF message pinned
# --------------------------------------------------------------------------- #


def _pin(monkeypatch: pytest.MonkeyPatch) -> None:
    """The messages carry a Date, a Message-ID, a DTSTAMP and (for a new meeting) a UID that would
    differ from run to run: pinned, the Message-IDs by a counter (a copy for a local attendee and
    the queued one must share theirs, and two messages must not)."""
    # Pin the receiving server's verdict as well. Keep the original MIME bytes of the
    # golden comparisons, including the absence of any new Authentication-Results stamp.
    monkeypatch.setattr(
        "pyexchangeserver.smtp.inbound.authenticate_inbound_verdict",
        lambda message, **kwargs: (message, InboundVerdict(SpecialFolder.INBOX, from_aligned=True)),
    )
    ids = itertools.count(1)
    monkeypatch.setattr(
        imip, "make_msgid", lambda idstring=None, domain=None: f"<imip-{next(ids)}@{domain}>"
    )
    monkeypatch.setattr(imip, "format_datetime", lambda _moment: "Thu, 15 Oct 2026 08:00:00 +0000")
    monkeypatch.setattr(meetings, "_now_compact", lambda: "20261015T080000Z")
    monkeypatch.setattr(meetings, "_now", lambda: THE_CLOCK)
    replies = itertools.count(1)
    monkeypatch.setattr(
        oof, "make_msgid", lambda idstring=None, domain=None: f"<oof-{next(replies)}@{domain}>"
    )
    monkeypatch.setattr(oof, "format_datetime", lambda _moment: "Thu, 15 Oct 2026 08:00:00 +0000")
    uids = itertools.count(1)
    monkeypatch.setattr(meetings, "uuid4", lambda: SimpleNamespace(hex=f"uid-{next(uids)}"))
    shapes = itertools.count(1)
    monkeypatch.setattr(
        imip_shapes, "make_msgid", lambda idstring=None, domain=None: f"<shape-{next(shapes)}@x>"
    )


@pytest_asyncio.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[sc.Env]:
    """A database with Alice (and an alias), Bob, Dora, Fred and Gina, behind the EAS and the EWS
    servers."""
    _pin(monkeypatch)
    with sc.scenario_world(tmp_path, monkeypatch) as (environment, _logs):
        with session_scope(environment.factory) as session:
            for address in (FRED, GINA):
                create_user(
                    session, address, sc.PASSWORD, display_name=address.split("@")[0].title()
                )
        await sc.with_servers(environment)
        try:
            yield environment
        finally:
            assert environment.client is not None
            await environment.client.close()


# --------------------------------------------------------------------------- #
# EWS: meetings
# --------------------------------------------------------------------------- #


async def ews(env: sc.Env, inner: str, *, user: str = ALICE) -> str:
    """One EWS request as ``user``; the response text."""
    assert env.client is not None
    auth = base64.b64encode(f"{user}:{sc.PASSWORD}".encode()).decode()
    response = await env.client.post(
        EWS_PATH,
        data=build_request_envelope(inner).encode("utf-8"),
        headers={"Authorization": f"Basic {auth}", "Content-Type": "text/xml"},
    )
    assert response.status == 200, await response.text()
    return await response.text()


def codes(text: str) -> list[str]:
    return re.findall(r"<m:ResponseCode>([^<]*)</m:ResponseCode>", text)


def item_ref(text: str) -> tuple[str, str]:
    """``(ItemId, ChangeKey)`` of the first item a response names."""
    match = re.search(r'<t:ItemId Id="([^"]+)" ChangeKey="([^"]+)"', text)
    assert match, text[:600]
    return match.group(1), match.group(2)


def long_text(chars: int, line: str = "A line of the meeting notes, with an accent: é.\n") -> str:
    return (line * (chars // len(line) + 1))[:chars]


def meeting_item(
    attendees: list[str],
    *,
    subject: str = "Planning",
    description: str | None = None,
    html: bool = False,
    uid: str | None = "ews-uid-1",
    start: str = START,
    end: str = END,
    recurrence: str | None = None,
    zone: str | None = None,
    all_day: bool | None = None,
    location: str = "Room 1",
) -> str:
    xml = cal_xml(
        subject=subject,
        uid=uid,
        start=start,
        end=end,
        location=location,
        required=attendees,
        resp_req=True,
        recurrence=recurrence,
        zone=zone,
        all_day=all_day,
    )
    if description is not None:
        body = f'<t:Body BodyType="{"HTML" if html else "Text"}">{escape(description)}</t:Body>'
        xml = xml.replace("</t:Subject>", "</t:Subject>" + body, 1)
    return xml


async def create_meeting(
    env: sc.Env, attendees: list[str], *, send: str = "SendToAllAndSaveCopy", **fields: Any
) -> tuple[str, str]:
    """CreateItem of a meeting (``send`` is its SendMeetingInvitations): its ``(ItemId,
    ChangeKey)``."""
    text = await ews(
        env,
        f'<m:CreateItem MessageDisposition="SaveOnly" SendMeetingInvitations="{send}">'
        f"<m:Items>{meeting_item(attendees, **fields)}</m:Items></m:CreateItem>",
    )
    assert codes(text) == ["NoError"], text[:600]
    return item_ref(text)


def set_fields(**fields: str) -> str:
    """The ``t:Updates`` of an UpdateItem that sets these calendar fields (``item:Subject`` ...)."""
    out = []
    for uri, value in fields.items():
        name = uri.split(":")[1]
        element = value if value.startswith("<") else f"<t:{name}>{escape(value)}</t:{name}>"
        out.append(
            f'<t:SetItemField><t:FieldURI FieldURI="{uri}"/>'
            f"<t:CalendarItem>{element}</t:CalendarItem></t:SetItemField>"
        )
    return "".join(out)


async def update_meeting(
    env: sc.Env, item: tuple[str, str], updates: str, *, send: str = "SendToAllAndSaveCopy"
) -> str:
    item_id, key = item
    text = await ews(
        env,
        '<m:UpdateItem ConflictResolution="AlwaysOverwrite" MessageDisposition="SaveOnly" '
        f'SendMeetingInvitationsOrCancellations="{send}"><m:ItemChanges><t:ItemChange>'
        f'<t:ItemId Id="{item_id}" ChangeKey="{key}"/><t:Updates>{updates}</t:Updates>'
        "</t:ItemChange></m:ItemChanges></m:UpdateItem>",
    )
    assert codes(text) == ["NoError"], text[:600]
    return text


async def cancel_calendar_item(
    env: sc.Env, item_id: str, disposition: str = "SendAndSaveCopy"
) -> list[str]:
    text = await ews(
        env,
        f'<m:CreateItem MessageDisposition="{disposition}"><m:Items>'
        f'<t:CancelCalendarItem><t:ReferenceItemId Id="{item_id}"/></t:CancelCalendarItem>'
        "</m:Items></m:CreateItem>",
    )
    return codes(text)


async def delete_meeting(
    env: sc.Env,
    item_id: str,
    *,
    kind: str = "MoveToDeletedItems",
    send: str = "SendToAllAndSaveCopy",
) -> list[str]:
    text = await ews(
        env,
        f'<m:DeleteItem DeleteType="{kind}" SendMeetingCancellations="{send}">'
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:DeleteItem>',
    )
    return codes(text)


# --------------------------------------------------------------------------- #
# EAS: an iPhone's calendar
# --------------------------------------------------------------------------- #


def calendar_fid(env: sc.Env, address: str = ALICE) -> str:
    with env.read_factory() as session:
        folder = folder_by_role(session, sc.mailbox_of(session, address).id, SpecialFolder.CALENDAR)
        assert folder is not None
        return str(folder.fid)


def phone(env: sc.Env) -> Any:
    """Alice's iPhone (a ``test_eas_organizer_meetings.Phone`` over this world), not yet primed."""
    from eas.test_eas_organizer_meetings import Phone

    assert env.client is not None
    return Phone(EasClient(env.client, username=ALICE, password=sc.PASSWORD), calendar_fid(env))


async def primed_phone(env: sc.Env) -> Any:
    handset = phone(env)
    await handset.prime()
    return handset


def phone_meeting(
    subject: str = "Kickoff",
    attendees: tuple[tuple[str, str], ...] = ((BOB, "Bob"), (CAROL, "Carol")),
    **fields: Any,
) -> Element:
    from eas.test_eas_organizer_meetings import meeting_app

    fields.setdefault("start", "20260715T140000Z")
    fields.setdefault("end", "20260715T150000Z")
    return meeting_app(subject, attendees=attendees, **fields)


async def hard_delete(handset: Any, server_id: str) -> None:
    """A Sync Delete with DeletesAsMoves off: the item is removed, not moved to Deleted Items."""
    commands = Element("AirSync", "Commands")
    delete = commands.add(Element("AirSync", "Delete"))
    delete.add(Element("AirSync", "ServerId", text=server_id))
    result = await handset.client.sync(
        handset.fid, handset.key, commands=commands, body_type=1, deletes_as_moves=False
    )
    handset.key = result.find("SyncKey").text  # type: ignore[union-attr]


# --------------------------------------------------------------------------- #
# What was stored and sent
# --------------------------------------------------------------------------- #


def queue(env: sc.Env) -> list[SimpleNamespace]:
    """The outbound rows, oldest first: state, envelope, message, spec."""
    with session_scope(env.factory) as session:
        return [
            SimpleNamespace(
                id=row.id,
                state=str(row.state),
                sender=row.envelope_from,
                to=json.loads(row.envelope_to) if row.envelope_to else None,
                mime=bytes(row.mime_blob or b""),
                attempts=row.attempts,
                error=row.last_error,
                spec=getattr(row, "compose_spec", None),
                mailbox_id=row.mailbox_id,
                device_id=row.device_id,
            )
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]


def composing(env: sc.Env) -> list[SimpleNamespace]:
    return [row for row in queue(env) if row.state == "composing"]


def folder_items(env: sc.Env, address: str, role: SpecialFolder) -> list[SimpleNamespace]:
    """The items of ``address``'s ``role`` folder, oldest first (their MIME and class)."""
    with session_scope(env.factory) as session:
        mailbox = sc.mailbox_of(session, address)
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        return [
            SimpleNamespace(
                id=item.id,
                mid=item.mid,
                cls=item.message_class,
                subject=item.subject,
                mime=bytes(item.mime_blob or b""),
                props={p.prop_key: p.value_text for p in item.properties},
            )
            for item in session.scalars(
                select(Item).where(Item.folder_id == folder.id).order_by(Item.id)
            )
        ]


def meeting_messages(
    env: sc.Env, address: str, role: SpecialFolder = SpecialFolder.INBOX
) -> list[Any]:
    return [i for i in folder_items(env, address, role) if i.cls.startswith("IPM.Schedule.Meeting")]


def appointments(env: sc.Env, address: str) -> list[SimpleNamespace]:
    return [
        i for i in folder_items(env, address, SpecialFolder.CALENDAR) if i.cls == "IPM.Appointment"
    ]


def ical_of(mime: bytes) -> dict[str, str]:
    """``METHOD``, ``SEQUENCE`` and ``SUMMARY`` of the calendar part of a message (unfolded)."""
    message = message_from_bytes(mime)
    for part in message.walk():
        if part.get_content_type() == "text/calendar":
            payload = part.get_payload(decode=True)
            assert isinstance(payload, bytes)
            text = re.sub(r"\r?\n[ \t]", "", payload.decode("utf-8"))
            out = {"METHOD": str(part.get_param("method"))}
            for key in ("SEQUENCE", "SUMMARY", "DESCRIPTION", "LOCATION", "RECURRENCE-ID"):
                found = re.search(rf"^{key}[^:\n]*:(.*)$", text, re.MULTILINE)
                if found:
                    out[key] = found.group(1).rstrip("\r")
            return out
    raise AssertionError("no calendar part")


def methods(rows: list[Any]) -> list[tuple[str, str, str]]:
    """``(METHOD, SEQUENCE, SUMMARY)`` of each message, in order."""
    out = []
    for row in rows:
        data = ical_of(row.mime)
        out.append((data["METHOD"], data.get("SEQUENCE", "?"), data.get("SUMMARY", "?")))
    return out


# --------------------------------------------------------------------------- #
# SMTP in, OOF settings, the relay
# --------------------------------------------------------------------------- #


async def smtp_in(
    env: sc.Env,
    raw: bytes,
    *,
    rcpts: tuple[str, ...] = (ALICE,),
    mail_from: str = "olivia@remote.example",
) -> list[str]:
    """Mail from outside, through the SMTP handler as a peer delivers it (RCPT, then DATA); the
    replies."""
    handler = InboundHandler(
        env.factory,
        read_factory=env.read_factory,
        config=Config(
            inbound_auth_enabled=True, srs_secret=sc.SRS_SECRET, srs_domain=sc.SRS_DOMAIN
        ),
    )
    envelope = Envelope()
    envelope.mail_from = mail_from
    envelope.rcpt_tos = []
    envelope.content = raw
    session = sc.smtp_session()
    replies = [str(await handler.handle_RCPT(None, session, envelope, a, [])) for a in rcpts]
    replies.append(str(await handler.handle_DATA(None, session, envelope)))
    return replies


def enable_oof(
    env: sc.Env,
    address: str = ALICE,
    *,
    internal: str = "I am away (internal).\n",
    external: str = "I am away (external).\n",
    audience: str = "all",
    internal_enabled: bool = True,
    state: OofState = OofState.ENABLED,
    start: datetime | None = None,
    end: datetime | None = None,
    internal_type: str = "TEXT",
    external_type: str = "TEXT",
    activation_id: int = 1,
) -> None:
    with session_scope(env.factory) as session:
        owner = user_by_address(session, address)
        assert owner is not None
        session.add(
            OofSettings(
                user_id=owner.id,
                state=state,
                start_utc=start,
                end_utc=end,
                internal_reply=internal,
                external_reply=external,
                internal_enabled=internal_enabled,
                internal_body_type=internal_type,
                external_body_type=external_type,
                external_audience=audience,
                activation_id=activation_id,
            )
        )


def add_contact(env: sc.Env, owner: str, email: str) -> None:
    with session_scope(env.factory) as session:
        mailbox = sc.mailbox_of(session, owner)
        folder = folder_by_role(session, mailbox.id, SpecialFolder.CONTACTS)
        assert folder is not None
        create_item(
            session,
            folder=folder,
            message_class="IPM.Contact",
            subject="Contact",
            properties=[
                ItemProperty(
                    prop_key="eas:Contacts:Email1Address", prop_type=0x1F, value_text=email
                )
            ],
        )


def note_from(
    sender: str = CAROL,
    to: str = ALICE,
    *,
    subject: str = "A question",
    message_id: str | None = "<orig-1@remote.example>",
    headers: dict[str, str] | None = None,
    body: str = "Hello there",
) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    if message_id is not None:
        message["Message-ID"] = message_id
    for name, value in (headers or {}).items():
        message[name] = value
    message.set_content(body)
    return message.as_bytes()


class Sink:
    """A relay sender that keeps what it is given and accepts it."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, list[str], bytes]] = []

    async def __call__(
        self, mail_from: str, recipients: list[str], data: bytes
    ) -> dict[str, RecipientOutcome]:
        self.sent.append((mail_from, list(recipients), bytes(data)))
        return {r: RecipientOutcome(Disposition.ACCEPTED) for r in recipients}


def relay_of(env: sc.Env, sink: Sink) -> OutboundRelay:
    return OutboundRelay(env.factory, sink, read_factory=env.read_factory, batch_size=50)


def make_due(env: sc.Env, row_id: int | None = None) -> None:
    """Age the grace of the ``composing`` rows (or one) away, as ten seconds do."""
    with session_scope(env.factory) as session:
        statement = update(OutboundMessage).where(OutboundMessage.state == "composing")
        if row_id is not None:
            statement = statement.where(OutboundMessage.id == row_id)
        session.execute(statement.values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1)))


async def relay_pass(env: sc.Env, sink: Sink) -> int:
    """The start-up pass (a relay's first, which composes the rows nobody composed and sends what
    is queued), with the grace of the recorded rows run out."""
    make_due(env)
    return await relay_of(env, sink).process_once()


@contextmanager
def nobody_composes(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The process stops between a commit and the composing that follows it: the transports'
    composing step does nothing (and the notes on the session die with it)."""
    from pyexchangeserver import pendingsend

    def nothing(*_args: Any, **_kwargs: Any) -> Iterator[Any]:
        return
        yield  # (a generator, as the transports run it with ``yield from``)

    with monkeypatch.context() as patch:
        patch.setattr(pendingsend, "compose_pending_sends_steps", nothing)
        patch.setattr("pyexchangeserver.smtp.auth.compose_pending_sends_steps", nothing)
        yield


# --------------------------------------------------------------------------- #
# 7. The bytes: digests of what is stored and sent (GOLDEN29), recorded on 2fee556
# --------------------------------------------------------------------------- #
#
# Each shape is run in a fresh world over HTTP (or SMTP), and what it stored and sent is boiled down
# to a dump that does not depend on the clock, the ids or the order the items of a mailbox were made
# in (``dump29``: a message composed after the transaction that decided it is stored after what
# that transaction stored, so the order of the ids is not the order of the code before), and
# digested. The digests are those of 2fee556: its dumps, normalized the same way.
#
# ``PYX_GOLDEN_DIR=<dir>`` records instead of asserting: each scenario's dump is written to
# ``<dir>/<path>--<shape>.json`` and its digest appended to ``<dir>/golden.txt``. Run on a ``git
# archive`` of 2fee556 with this file copied into its ``tests/`` and
# ``PYTHONPATH=<archive>/src:<archive>/tests`` it is how ``GOLDEN29`` was made; run on any version,
# it gives the dumps to compare when a digest differs.

GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")

Runner = Callable[[sc.Env], Awaitable[list[str]]]


def dump29(factory: sessionmaker[Session]) -> dict[str, Any]:
    """What ``one_reading_scenarios.dump_world`` says, with the items of a mailbox in the order of
    their content and not of their ids: a message composed after the transaction that decided it is
    stored after what that transaction stored (the Sent copy before the OOF reply that the send's
    local delivery drew; the second meeting of a request before the first one's copies)."""
    dump = sc.dump_world(factory)
    boxes: dict[str, list[Any]] = {}
    for item in dump["items"]:
        boxes.setdefault(item["mailbox"], []).append(item)
    dump["items"] = [
        item
        for box in sorted(boxes)
        for item in sorted(boxes[box], key=lambda i: json.dumps(i, sort_keys=True, default=str))
    ]
    return dump


WEEKLY = (
    "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
    "<t:DaysOfWeek>Wednesday</t:DaysOfWeek></t:WeeklyRecurrence>"
    "<t:NumberedRecurrence><t:StartDate>2026-07-15Z</t:StartDate>"
    "<t:NumberOfOccurrences>6</t:NumberOfOccurrences></t:NumberedRecurrence></t:Recurrence>"
)
LONDON = (
    '<t:MeetingTimeZone TimeZoneName="GMT Standard Time"><t:BaseOffset>PT0S</t:BaseOffset>'
    "<t:Standard><t:Offset>PT0S</t:Offset><t:RelativeYearlyRecurrence>"
    "<t:DaysOfWeek>Sunday</t:DaysOfWeek><t:DayOfWeekIndex>Last</t:DayOfWeekIndex>"
    "<t:Month>October</t:Month></t:RelativeYearlyRecurrence></t:Standard>"
    "<t:Daylight><t:Offset>-PT1H</t:Offset><t:RelativeYearlyRecurrence>"
    "<t:DaysOfWeek>Sunday</t:DaysOfWeek><t:DayOfWeekIndex>Last</t:DayOfWeekIndex>"
    "<t:Month>March</t:Month></t:RelativeYearlyRecurrence></t:Daylight></t:MeetingTimeZone>"
)


async def occurrence_id(env: sc.Env, master_id: str, index: int = 2) -> str:
    """The ItemId of the ``index``-th occurrence of the series ``master_id`` (GetItem names it)."""
    text = await ews(
        env,
        "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape><m:ItemIds>"
        f'<t:OccurrenceItemId RecurringMasterId="{master_id}" InstanceIndex="{index}"/>'
        "</m:ItemIds></m:GetItem>",
    )
    return item_ref(text)[0]


def answers(text: list[str]) -> list[str]:
    return [",".join(text)]


# EWS ------------------------------------------------------------------------------------------


async def _ews_create_with_a_copy(env: sc.Env) -> list[str]:
    await create_meeting(env, [BOB, CAROL], description="Please read the notes first.\n")
    return ["created"]


async def _ews_create_send_only_to_four(env: sc.Env) -> list[str]:
    await create_meeting(env, [BOB, DORA, CAROL, DAN], send="SendOnlyToAll")
    return ["created"]


async def _ews_create_for_local_attendees_only(env: sc.Env) -> list[str]:
    await create_meeting(env, [BOB, DORA, FRED], description="Local only.\n")
    return ["created"]


async def _ews_create_for_remote_attendees_only(env: sc.Env) -> list[str]:
    await create_meeting(env, [CAROL, DAN], send="SendOnlyToAll")
    return ["created"]


async def _ews_create_saved_then_sent_by_an_update(env: sc.Env) -> list[str]:
    item = await create_meeting(env, [BOB, CAROL], send="SendToNone")
    await update_meeting(env, item, set_fields(**{"item:Subject": "Planning, now sent"}))
    return ["created", "sent"]


async def _ews_create_with_nobody_to_tell(env: sc.Env) -> list[str]:
    await create_meeting(env, [])
    return ["created"]


async def _ews_create_with_the_organizer_and_the_alias_listed(env: sc.Env) -> list[str]:
    await create_meeting(env, [ALICE, ALICE_ALIAS, BOB, CAROL])
    return ["created"]


async def _ews_create_in_a_zone_all_day(env: sc.Env) -> list[str]:
    await create_meeting(env, [BOB, CAROL], zone=LONDON, subject="In London")
    await create_meeting(
        env,
        [BOB, CAROL],
        all_day=True,
        uid="ews-uid-2",
        subject="All day",
        start="2026-07-16T00:00:00Z",
        end="2026-07-17T00:00:00Z",
    )
    return ["created", "created"]


async def _ews_create_with_an_html_description(env: sc.Env) -> list[str]:
    html = (
        "<html><body><p>Agenda: <b>one</b> &amp; two</p><ul><li>a</li><li>b</li></ul></body></html>"
    )
    await create_meeting(env, [BOB, CAROL], description=html, html=True)
    return ["created"]


async def _ews_create_with_a_description_over_a_megabyte(env: sc.Env) -> list[str]:
    await create_meeting(env, [BOB, DORA, CAROL], description=long_text(1_300_000))
    return ["created"]


ROOM = "room1@example.com"


def add_room(env: sc.Env, address: str = ROOM) -> None:
    """A bookable room on this server (it answers an invitation the moment it is delivered)."""
    with session_scope(env.factory) as session:
        create_user(session, address, sc.PASSWORD, display_name="Room One", mailbox_type="Room")


async def _ews_create_with_a_room(env: sc.Env) -> list[str]:
    add_room(env)
    await create_meeting(env, [BOB, ROOM, CAROL], description="Board meeting.\n")
    return ["created"]


async def _ews_create_for_a_room_that_is_taken(env: sc.Env) -> list[str]:
    add_room(env)
    await create_meeting(env, [ROOM], uid="room-a", subject="First", description="One.\n")
    await create_meeting(env, [ROOM, BOB], uid="room-b", subject="Second", description="Two.\n")
    return ["created", "created"]


async def _ews_update_the_subject(env: sc.Env) -> list[str]:
    item = await create_meeting(env, [BOB, CAROL], description="Notes.\n")
    await update_meeting(env, item, set_fields(**{"item:Subject": "Planning (renamed)"}))
    return ["created", "updated"]


async def _ews_update_that_moves_the_meeting(env: sc.Env) -> list[str]:
    item = await create_meeting(env, [BOB, DORA, CAROL])
    updates = set_fields(**{"calendar:Start": LATER, "calendar:End": LATER_END})
    await update_meeting(env, item, updates)
    return ["created", "moved"]


async def _ews_update_that_changes_nothing_anybody_sees(env: sc.Env) -> list[str]:
    item = await create_meeting(env, [BOB, CAROL])
    await update_meeting(env, item, set_fields(**{"calendar:LegacyFreeBusyStatus": "Free"}))
    return ["created", "nothing"]


async def _ews_update_that_adds_and_removes_attendees(env: sc.Env) -> list[str]:
    item = await create_meeting(env, [BOB, CAROL])
    people = (
        "<t:RequiredAttendees>"
        + "".join(
            f"<t:Attendee><t:Mailbox><t:EmailAddress>{a}</t:EmailAddress></t:Mailbox></t:Attendee>"
            for a in (BOB, DORA, DAN)
        )
        + "</t:RequiredAttendees>"
    )
    await update_meeting(
        env,
        item,
        set_fields(**{"calendar:RequiredAttendees": people}),
        send="SendToChangedAndSaveCopy",
    )
    return ["created", "changed"]


async def _ews_update_that_sends_only_to_the_changed(env: sc.Env) -> list[str]:
    item = await create_meeting(env, [BOB, CAROL])
    people = (
        "<t:RequiredAttendees>"
        + "".join(
            f"<t:Attendee><t:Mailbox><t:EmailAddress>{a}</t:EmailAddress></t:Mailbox></t:Attendee>"
            for a in (BOB, CAROL, DORA)
        )
        + "</t:RequiredAttendees>"
    )
    await update_meeting(
        env, item, set_fields(**{"calendar:RequiredAttendees": people}), send="SendOnlyToChanged"
    )
    return ["created", "added"]


async def _ews_two_updates_in_a_row(env: sc.Env) -> list[str]:
    item = await create_meeting(env, [BOB, CAROL])
    await update_meeting(env, item, set_fields(**{"item:Subject": "First rename"}))
    await update_meeting(env, item, set_fields(**{"calendar:Location": "Room 9"}))
    return ["created", "renamed", "relocated"]


async def _ews_cancel_calendar_item(env: sc.Env) -> list[str]:
    item_id, _key = await create_meeting(env, [BOB, DORA, CAROL], description="Notes.\n")
    return answers(await cancel_calendar_item(env, item_id))


async def _ews_cancel_calendar_item_send_only(env: sc.Env) -> list[str]:
    item_id, _key = await create_meeting(env, [BOB, CAROL])
    return answers(await cancel_calendar_item(env, item_id, "SendOnly"))


async def _ews_delete_into_deleted_items_with_cancellations(env: sc.Env) -> list[str]:
    item_id, _key = await create_meeting(env, [BOB, CAROL])
    return answers(await delete_meeting(env, item_id))


async def _ews_hard_delete_with_cancellations(env: sc.Env) -> list[str]:
    item_id, _key = await create_meeting(env, [BOB, DORA, CAROL], description="Notes.\n")
    return answers(await delete_meeting(env, item_id, kind="HardDelete"))


async def _ews_hard_delete_without_cancellations(env: sc.Env) -> list[str]:
    item_id, _key = await create_meeting(env, [BOB, CAROL])
    return answers(await delete_meeting(env, item_id, kind="HardDelete", send="SendToNone"))


async def _ews_hard_delete_of_a_meeting_never_sent(env: sc.Env) -> list[str]:
    item_id, _key = await create_meeting(env, [BOB, CAROL], send="SendToNone")
    return answers(await delete_meeting(env, item_id, kind="HardDelete"))


async def _ews_delete_a_cancelled_meeting_again(env: sc.Env) -> list[str]:
    item_id, _key = await create_meeting(env, [BOB, CAROL])
    first = await cancel_calendar_item(env, item_id)
    return [*answers(first), *answers(await delete_meeting(env, item_id, kind="HardDelete"))]


async def _ews_series_edit_one_occurrence(env: sc.Env) -> list[str]:
    master, key = await create_meeting(env, [BOB, CAROL], recurrence=WEEKLY, subject="Weekly")
    second = await occurrence_id(env, master)
    await update_meeting(env, (second, key), set_fields(**{"item:Subject": "Weekly (this once)"}))
    return ["created", "edited"]


async def _ews_series_delete_one_occurrence(env: sc.Env) -> list[str]:
    master, _key = await create_meeting(
        env, [BOB, DORA, CAROL], recurrence=WEEKLY, subject="Weekly"
    )
    second = await occurrence_id(env, master)
    return answers(await delete_meeting(env, second))


async def _ews_series_update_restates_the_edited_occurrences(env: sc.Env) -> list[str]:
    master, key = await create_meeting(env, [BOB, CAROL], recurrence=WEEKLY, subject="Weekly")
    second = await occurrence_id(env, master)
    await update_meeting(env, (second, key), set_fields(**{"item:Subject": "Weekly (this once)"}))
    await update_meeting(env, (master, key), set_fields(**{"calendar:Location": "Room 7"}))
    return ["created", "edited", "series updated"]


async def _ews_series_cancelled(env: sc.Env) -> list[str]:
    master, _key = await create_meeting(env, [BOB, CAROL], recurrence=WEEKLY, subject="Weekly")
    return answers(await delete_meeting(env, master, kind="HardDelete"))


async def _ews_two_meetings_in_one_request(env: sc.Env) -> list[str]:
    text = await ews(
        env,
        '<m:CreateItem MessageDisposition="SaveOnly" SendMeetingInvitations="SendToAllAndSaveCopy">'
        "<m:Items>"
        + meeting_item([BOB, CAROL], subject="First", uid="ews-a")
        + meeting_item([DORA, DAN], subject="Second", uid="ews-b")
        + "</m:Items></m:CreateItem>",
    )
    return answers(codes(text))


async def _ews_a_meeting_and_a_delete_in_one_request(env: sc.Env) -> list[str]:
    first, _key = await create_meeting(env, [BOB, CAROL], subject="Old", uid="ews-old")
    text = await ews(
        env,
        '<m:CreateItem MessageDisposition="SaveOnly" SendMeetingInvitations="SendToAllAndSaveCopy">'
        "<m:Items>" + meeting_item([DORA, DAN], subject="New", uid="ews-new") + "</m:Items>"
        "</m:CreateItem>",
    )
    return [*answers(codes(text)), *answers(await delete_meeting(env, first, kind="HardDelete"))]


def _an_invitation_to_alice(
    env: sc.Env, organizer: tuple[str, str], *, uid: str = "inv-29", **calendar: Any
) -> SimpleNamespace:
    """An invitation of ``organizer`` to Alice, filed in her Inbox as inbound SMTP files it (the
    meeting request, and the tentative copy in her calendar); its ids."""
    raw = imip_shapes.outlook_mail(
        ALICE,
        sender=organizer[0],
        sender_name=organizer[1],
        summary="Design review",
        uid=uid,
        organizer=organizer,
        location="Room 1",
        start="20260713T090000",
        end="20260713T093000",
        **calendar,
    )
    request = imip_shapes.deliver_raw(env.factory, ALICE, raw)
    return SimpleNamespace(
        item_id=encode_item_id(request.mailbox_id, request.mid),
        mailbox_id=request.mailbox_id,
        mid=request.mid,
    )


def _propose(item_id: str, *, disposition: str = "SendAndSaveCopy") -> str:
    return (
        f'<m:CreateItem MessageDisposition="{disposition}"><m:Items>'
        f'<t:ProposeNewTime><t:ReferenceItemId Id="{item_id}"/>'
        "<t:ProposedStart>2026-07-20T10:00:00Z</t:ProposedStart>"
        "<t:ProposedEnd>2026-07-20T11:00:00Z</t:ProposedEnd></t:ProposeNewTime>"
        "</m:Items></m:CreateItem>"
    )


async def _ews_propose_a_new_time_to_a_remote_organizer(env: sc.Env) -> list[str]:
    invitation = _an_invitation_to_alice(env, (CAROL, "Carol"))
    return answers(codes(await ews(env, _propose(invitation.item_id))))


async def _ews_propose_a_new_time_to_a_local_organizer(env: sc.Env) -> list[str]:
    invitation = _an_invitation_to_alice(env, (BOB, "Bob"))
    return answers(codes(await ews(env, _propose(invitation.item_id))))


async def _ews_propose_a_new_time_sent_only(env: sc.Env) -> list[str]:
    invitation = _an_invitation_to_alice(env, (CAROL, "Carol"))
    return answers(codes(await ews(env, _propose(invitation.item_id, disposition="SendOnly"))))


async def _ews_propose_a_new_time_for_one_occurrence(env: sc.Env) -> list[str]:
    invitation = _an_invitation_to_alice(env, (BOB, "Bob"), rrule="FREQ=WEEKLY;BYDAY=MO")
    with session_scope(env.factory) as session:
        copy = session.scalar(
            select(Item).where(
                Item.mailbox_id == invitation.mailbox_id, Item.message_class == "IPM.Appointment"
            )
        )
        assert copy is not None
        third = int(datetime(2026, 7, 27, 8, 0, tzinfo=UTC).timestamp())
        occurrence = encode_occurrence_id(copy.mailbox_id, copy.mid, third)
    return answers(codes(await ews(env, _propose(occurrence))))


# EAS ------------------------------------------------------------------------------------------


async def _eas_add_a_meeting(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    await handset.add(phone_meeting(notes="Bring the figures.\n"))
    return ["added"]


async def _eas_add_for_local_attendees_only(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    await handset.add(phone_meeting(attendees=((BOB, "Bob"), (DORA, "Dora"), (FRED, "Fred"))))
    return ["added"]


async def _eas_add_for_remote_attendees_only(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    await handset.add(phone_meeting(attendees=((CAROL, "Carol"), (DAN, "Dan"))))
    return ["added"]


async def _eas_add_a_meeting_with_html_notes(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    await handset.add(
        phone_meeting(notes="<html><body><p>Agenda <b>one</b></p></body></html>", notes_html=True)
    )
    return ["added"]


async def _eas_add_a_series_in_a_zone(env: sc.Env) -> list[str]:
    from pyexchangeserver.eas.dataclasses.timezone import encode_timezone

    handset = await primed_phone(env)
    zone = encode_timezone("Europe/London", year=2026)
    await handset.add(phone_meeting("Weekly", recurrence=True, timezone=zone))
    return ["added"]


async def _eas_add_a_plain_appointment_then_give_it_guests(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    server_id = await handset.add(phone_meeting("Lunch", attendees=()))
    await handset.change(
        server_id, phone_meeting("Lunch", attendees=((BOB, "Bob"), (CAROL, "Carol")))
    )
    return ["added", "guests"]


async def _eas_change_that_moves_the_meeting(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    server_id = await handset.add(
        phone_meeting(attendees=((BOB, "Bob"), (DORA, "Dora"), (CAROL, "Carol")))
    )
    await handset.change(
        server_id,
        phone_meeting(
            "Kickoff moved",
            attendees=((BOB, "Bob"), (DORA, "Dora"), (CAROL, "Carol")),
            start="20260715T160000Z",
            end="20260715T170000Z",
        ),
    )
    return ["added", "moved"]


async def _eas_change_that_adds_and_removes_attendees(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    server_id = await handset.add(phone_meeting())
    await handset.change(
        server_id, phone_meeting(attendees=((BOB, "Bob"), (DORA, "Dora"), (DAN, "Dan")))
    )
    return ["added", "changed"]


async def _eas_change_that_mails_nobody(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    server_id = await handset.add(phone_meeting())
    await handset.change(server_id, phone_meeting(reminder="30"))
    return ["added", "reminder"]


async def _eas_delete_into_deleted_items(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    server_id = await handset.add(
        phone_meeting(attendees=((BOB, "Bob"), (DORA, "Dora"), (CAROL, "Carol")))
    )
    await handset.delete(server_id)
    return ["added", "deleted"]


async def _eas_hard_delete(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    server_id = await handset.add(
        phone_meeting(notes="Notes.\n", attendees=((BOB, "Bob"), (DORA, "Dora"), (CAROL, "Carol")))
    )
    await hard_delete(handset, server_id)
    return ["added", "removed"]


async def _eas_delete_an_appointment_with_nobody_to_tell(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    server_id = await handset.add(phone_meeting("Lunch", attendees=()))
    await handset.delete(server_id)
    return ["added", "deleted"]


async def _eas_change_one_occurrence(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    server_id = await handset.add(phone_meeting("Weekly", recurrence=True))
    await handset.change_occurrence(server_id, "20260720T140000Z", Subject="Weekly (this once)")
    return ["added", "occurrence edited"]


async def _eas_delete_one_occurrence(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    server_id = await handset.add(
        phone_meeting(
            "Weekly", recurrence=True, attendees=((BOB, "Bob"), (DORA, "Dora"), (CAROL, "Carol"))
        )
    )
    await handset.delete(server_id, "20260720T140000Z")
    return ["added", "occurrence deleted"]


async def _eas_two_meetings_in_one_command(env: sc.Env) -> list[str]:
    handset = await primed_phone(env)
    commands = Element("AirSync", "Commands")
    for number, (name, attendees) in enumerate(
        (("First", ((BOB, "Bob"), (CAROL, "Carol"))), ("Second", ((DORA, "Dora"), (DAN, "Dan")))), 1
    ):
        add = commands.add(Element("AirSync", "Add"))
        add.add(Element("AirSync", "ClientId", text=f"cli-{number}"))
        add.add(phone_meeting(name, attendees=attendees))
    await handset._commands(commands)
    return ["added two"]


# SMTP and OOF ---------------------------------------------------------------------------------


async def _oof_an_external_sender(env: sc.Env) -> list[str]:
    enable_oof(env)
    return await smtp_in(env, note_from(CAROL))


async def _oof_a_local_sender(env: sc.Env) -> list[str]:
    enable_oof(env)
    return await smtp_in(
        env, note_from(BOB, subject="Local question", message_id="<orig-2@example.com>")
    )


async def _oof_html_texts(env: sc.Env) -> list[str]:
    enable_oof(
        env,
        internal="<p>Away <b>internal</b></p>",
        external="<p>Away <b>external</b> é</p>",
        internal_type="HTML",
        external_type="HTML",
    )
    return [
        *await smtp_in(env, note_from(CAROL)),
        *await smtp_in(env, note_from(BOB, message_id="<o3@example.com>")),
    ]


async def _oof_the_same_sender_twice(env: sc.Env) -> list[str]:
    enable_oof(env)
    first = await smtp_in(env, note_from(CAROL, message_id="<a@remote.example>"))
    second = await smtp_in(env, note_from(CAROL, message_id="<b@remote.example>", subject="Again"))
    return [*first, *second]


async def _oof_two_senders(env: sc.Env) -> list[str]:
    enable_oof(env)
    first = await smtp_in(env, note_from(CAROL))
    second = await smtp_in(env, note_from(DAN, message_id="<b@remote.example>"))
    third = await smtp_in(env, note_from(BOB, message_id="<c@example.com>"))
    return [*first, *second, *third]


async def _oof_internal_off(env: sc.Env) -> list[str]:
    enable_oof(env, internal_enabled=False)
    return [
        *await smtp_in(env, note_from(BOB, message_id="<c@example.com>")),
        *await smtp_in(env, note_from(CAROL)),
    ]


async def _oof_external_audience_none(env: sc.Env) -> list[str]:
    enable_oof(env, audience="none")
    return [
        *await smtp_in(env, note_from(CAROL)),
        *await smtp_in(env, note_from(BOB, message_id="<c@example.com>")),
    ]


async def _oof_external_audience_known(env: sc.Env) -> list[str]:
    enable_oof(env, audience="known")
    add_contact(env, ALICE, CAROL)
    return [
        *await smtp_in(env, note_from(CAROL)),
        *await smtp_in(env, note_from(DAN, message_id="<d@remote.example>")),
    ]


async def _oof_blank_text(env: sc.Env) -> list[str]:
    enable_oof(env, external="  \n", internal="")
    return [
        *await smtp_in(env, note_from(CAROL)),
        *await smtp_in(env, note_from(BOB, message_id="<c@example.com>")),
    ]


async def _oof_disabled(env: sc.Env) -> list[str]:
    enable_oof(env, state=OofState.DISABLED)
    return await smtp_in(env, note_from(CAROL))


async def _oof_scheduled_inside_and_outside(env: sc.Env) -> list[str]:
    now = datetime.now(UTC)
    enable_oof(
        env, state=OofState.SCHEDULED, start=now - timedelta(days=1), end=now + timedelta(days=1)
    )
    enable_oof(
        env,
        BOB,
        state=OofState.SCHEDULED,
        start=now + timedelta(days=1),
        end=now + timedelta(days=2),
    )
    return [
        *await smtp_in(env, note_from(CAROL)),
        *await smtp_in(env, note_from(CAROL, to=BOB), rcpts=(BOB,)),
    ]


async def _oof_to_the_owners_alias(env: sc.Env) -> list[str]:
    enable_oof(env)
    return await smtp_in(env, note_from(CAROL, to=ALICE_ALIAS), rcpts=(ALICE_ALIAS,))


async def _oof_reply_to_a_message_with_8_bit_subject(env: sc.Env) -> list[str]:
    enable_oof(env)
    return await smtp_in(env, note_from(CAROL, subject="Ünïcödé — ☃ question"))


async def _oof_a_message_without_a_message_id(env: sc.Env) -> list[str]:
    enable_oof(env)
    return await smtp_in(env, note_from(CAROL, message_id=None))


async def _oof_to_two_recipients_who_are_both_away(env: sc.Env) -> list[str]:
    enable_oof(env)
    enable_oof(env, BOB, external="Bob is away (external).\n", internal="Bob is away (internal).\n")
    return await smtp_in(env, note_from(CAROL, to=f"{ALICE}, {BOB}"), rcpts=(ALICE, BOB))


SUPPRESSED: dict[str, dict[str, str]] = {
    "auto-submitted": {"Auto-Submitted": "auto-generated"},
    "bulk precedence": {"Precedence": "bulk"},
    "list id": {"List-Id": "<list.remote.example>"},
    "suppress header": {"X-Auto-Response-Suppress": "DR, OOF"},
}


def _report() -> bytes:
    message = EmailMessage()
    message["From"] = "mailer-daemon@remote.example"
    message["To"] = ALICE
    message["Subject"] = "Delivery status notification"
    message["Message-ID"] = "<dsn-1@remote.example>"
    message["Date"] = "Mon, 26 Oct 2026 08:00:00 +0000"
    message.set_content("Your message could not be delivered.")
    message.add_attachment(
        "Reporting-MTA: dns; remote.example\n", subtype="delivery-status", disposition="inline"
    )
    raw = message.as_bytes()
    return raw.replace(b"multipart/mixed", b"multipart/report; report-type=delivery-status", 1)


async def _oof_messages_that_must_not_be_answered(env: sc.Env) -> list[str]:
    enable_oof(env)
    out = []
    for number, headers in enumerate(SUPPRESSED.values()):
        out += await smtp_in(
            env, note_from(CAROL, message_id=f"<g{number}@remote.example>", headers=headers)
        )
    out += await smtp_in(env, _report())
    out += await smtp_in(env, note_from(CAROL, message_id="<null@remote.example>"), mail_from="")
    out += await smtp_in(
        env, note_from("postmaster@remote.example", message_id="<pm@remote.example>")
    )
    invitation = imip_shapes.outlook_mail(
        ALICE, sender=CAROL, sender_name="Carol", uid="oof-cal-1", method="REQUEST"
    )
    out += await smtp_in(env, invitation)
    return out


async def _oof_alongside_a_rule_that_forwards(env: sc.Env) -> list[str]:
    enable_oof(env)
    sc.add_rule(env, ALICE, "forward", DAN)
    return await smtp_in(env, note_from(CAROL))


async def _oof_a_message_that_asks_for_a_receipt(env: sc.Env) -> list[str]:
    enable_oof(env)
    headers = {"Disposition-Notification-To": CAROL, "Return-Receipt-To": CAROL}
    return await smtp_in(env, note_from(CAROL, headers=headers))


async def _oof_after_a_local_send_by_eas(env: sc.Env) -> list[str]:
    enable_oof(env, BOB, internal="Bob is away (internal).\n", external="Bob is away (external).\n")
    raw = note_from(ALICE, to=BOB, subject="From Alice by phone", message_id=None)
    return [str(await sc.eas_sendmail(env, raw))]


async def _oof_after_a_local_send_by_ews(env: sc.Env) -> list[str]:
    enable_oof(env, BOB, internal="Bob is away (internal).\n", external="Bob is away (external).\n")
    raw = note_from(ALICE, to=BOB, subject="From Alice by EWS", message_id=None)
    return [str(await sc.ews_createitem(env, raw, disposition="SendAndSaveCopy"))]


SCENARIOS_29: dict[str, dict[str, Runner]] = {
    "ews_meeting_29": {
        "create with a copy for the organizer": _ews_create_with_a_copy,
        "create send only to four": _ews_create_send_only_to_four,
        "create for local attendees only": _ews_create_for_local_attendees_only,
        "create for remote attendees only": _ews_create_for_remote_attendees_only,
        "create saved then sent by an update": _ews_create_saved_then_sent_by_an_update,
        "create with nobody to tell": _ews_create_with_nobody_to_tell,
        "create with the organizer and the alias listed": (
            _ews_create_with_the_organizer_and_the_alias_listed
        ),
        "create in a zone, and all day": _ews_create_in_a_zone_all_day,
        "create with an html description": _ews_create_with_an_html_description,
        "create with a description over a megabyte": (
            _ews_create_with_a_description_over_a_megabyte
        ),
        "create with a room": _ews_create_with_a_room,
        "create for a room that is taken": _ews_create_for_a_room_that_is_taken,
        "update the subject": _ews_update_the_subject,
        "update that moves the meeting": _ews_update_that_moves_the_meeting,
        "update that changes nothing anybody sees": _ews_update_that_changes_nothing_anybody_sees,
        "update that adds and removes attendees": _ews_update_that_adds_and_removes_attendees,
        "update that sends only to the changed": _ews_update_that_sends_only_to_the_changed,
        "two updates in a row": _ews_two_updates_in_a_row,
        "cancel calendar item": _ews_cancel_calendar_item,
        "cancel calendar item send only": _ews_cancel_calendar_item_send_only,
        "delete into deleted items with cancellations": (
            _ews_delete_into_deleted_items_with_cancellations
        ),
        "hard delete with cancellations": _ews_hard_delete_with_cancellations,
        "hard delete without cancellations": _ews_hard_delete_without_cancellations,
        "hard delete of a meeting never sent": _ews_hard_delete_of_a_meeting_never_sent,
        "delete a cancelled meeting again": _ews_delete_a_cancelled_meeting_again,
        "series: edit one occurrence": _ews_series_edit_one_occurrence,
        "series: delete one occurrence": _ews_series_delete_one_occurrence,
        "series: update restates the edited occurrences": (
            _ews_series_update_restates_the_edited_occurrences
        ),
        "series: cancelled": _ews_series_cancelled,
        "two meetings in one request": _ews_two_meetings_in_one_request,
        "a meeting and a delete in one request": _ews_a_meeting_and_a_delete_in_one_request,
        "propose a new time to a remote organizer": _ews_propose_a_new_time_to_a_remote_organizer,
        "propose a new time to a local organizer": _ews_propose_a_new_time_to_a_local_organizer,
        "propose a new time, sent only": _ews_propose_a_new_time_sent_only,
        "propose a new time for one occurrence": _ews_propose_a_new_time_for_one_occurrence,
    },
    "eas_meeting_29": {
        "add a meeting": _eas_add_a_meeting,
        "add for local attendees only": _eas_add_for_local_attendees_only,
        "add for remote attendees only": _eas_add_for_remote_attendees_only,
        "add a meeting with html notes": _eas_add_a_meeting_with_html_notes,
        "add a series in a zone": _eas_add_a_series_in_a_zone,
        "add a plain appointment then give it guests": (
            _eas_add_a_plain_appointment_then_give_it_guests
        ),
        "change that moves the meeting": _eas_change_that_moves_the_meeting,
        "change that adds and removes attendees": _eas_change_that_adds_and_removes_attendees,
        "change that mails nobody": _eas_change_that_mails_nobody,
        "delete into deleted items": _eas_delete_into_deleted_items,
        "hard delete": _eas_hard_delete,
        "delete an appointment with nobody to tell": _eas_delete_an_appointment_with_nobody_to_tell,
        "change one occurrence": _eas_change_one_occurrence,
        "delete one occurrence": _eas_delete_one_occurrence,
        "two meetings in one command": _eas_two_meetings_in_one_command,
    },
    "oof_29": {
        "an external sender": _oof_an_external_sender,
        "a local sender": _oof_a_local_sender,
        "html texts": _oof_html_texts,
        "the same sender twice": _oof_the_same_sender_twice,
        "two senders": _oof_two_senders,
        "internal off": _oof_internal_off,
        "external audience none": _oof_external_audience_none,
        "external audience known": _oof_external_audience_known,
        "blank text": _oof_blank_text,
        "disabled": _oof_disabled,
        "scheduled inside and outside": _oof_scheduled_inside_and_outside,
        "to the owner's alias": _oof_to_the_owners_alias,
        "a subject with 8-bit characters": _oof_reply_to_a_message_with_8_bit_subject,
        "a message without a message id": _oof_a_message_without_a_message_id,
        "to two recipients who are both away": _oof_to_two_recipients_who_are_both_away,
        "messages that must not be answered": _oof_messages_that_must_not_be_answered,
        "alongside a rule that forwards": _oof_alongside_a_rule_that_forwards,
        "a message that asks for a receipt": _oof_a_message_that_asks_for_a_receipt,
        "after a local send by EAS": _oof_after_a_local_send_by_eas,
        "after a local send by EWS": _oof_after_a_local_send_by_ews,
    },
}

CASES_29 = [(path, shape) for path, shapes in SCENARIOS_29.items() for shape in shapes]


async def run_case_29(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """One scenario in a fresh world: its answers, the refusals logged, and the dump."""
    _pin(monkeypatch)
    with sc.scenario_world(tmp_path, monkeypatch) as (environment, logs):
        with session_scope(environment.factory) as session:
            for address in (FRED, GINA):
                create_user(
                    session, address, sc.PASSWORD, display_name=address.split("@")[0].title()
                )
        try:
            await sc.with_servers(environment)
            result_answers = await SCENARIOS_29[path][shape](environment)
        finally:
            if environment.client is not None:
                await environment.client.close()
        await asyncio.sleep(0)
        return {"answers": result_answers, "logs": sorted(logs), **dump29(environment.factory)}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


#: (path, shape) -> the digest of the dump of the code before the item (2fee556), recorded twice.
#: The 49 scenarios that store a calendar item were recorded again on fc2b107: a calendar item is
#: stored read since the read-flag fix (Exchange stores them so), and that is the only difference
#: from their 2fee556 dumps (is_read on the IPM.Appointment rows).
#: "series: update restates the edited occurrences" was recorded again when a message about a whole
#: series began to be stored with the version of each day it names: ``_instance_seq`` and
#: ``_instance_stamp`` on the organizer's Sent copy, on the guest's mail and in the guest's calendar
#: are the only difference.
GOLDEN29: dict[tuple[str, str], str] = {
    ("eas_meeting_29", "add a meeting"): "61d2b4c66b459acee0c62c8f",
    ("eas_meeting_29", "add a meeting with html notes"): "6d757450b347581bd4fc5b3a",
    ("eas_meeting_29", "add a plain appointment then give it guests"): "406eef9954ba2af16020066b",
    ("eas_meeting_29", "add a series in a zone"): "584bb762d57caad4934a382c",
    ("eas_meeting_29", "add for local attendees only"): "3d517c7c423990e0c3c62bf0",
    ("eas_meeting_29", "add for remote attendees only"): "ac81d24b17b3ebe3c7bbf91c",
    ("eas_meeting_29", "change one occurrence"): "531ddd1cc15f6f8d90194788",
    ("eas_meeting_29", "change that adds and removes attendees"): "f8559f19f14fd02f659d8aca",
    ("eas_meeting_29", "change that mails nobody"): "ec2221127b819dae5cb2ea78",
    ("eas_meeting_29", "change that moves the meeting"): "0d71995f4647e02394f96df8",
    ("eas_meeting_29", "delete an appointment with nobody to tell"): "c97112ac8944b3c972e0d1f6",
    ("eas_meeting_29", "delete into deleted items"): "49200e6afe73cca02171e768",
    ("eas_meeting_29", "delete one occurrence"): "1db4ec8df8a0f6f4a3eeca55",
    ("eas_meeting_29", "hard delete"): "c72ac6725f8c673744fb68fe",
    ("eas_meeting_29", "two meetings in one command"): "d398dc36cdf237f74e97ef9d",
    ("ews_meeting_29", "a meeting and a delete in one request"): "8a141054dc30aa620fd16345",
    ("ews_meeting_29", "cancel calendar item"): "5d5939537bf17120003c1c52",
    ("ews_meeting_29", "cancel calendar item send only"): "2d786776afeab9d816e67197",
    ("ews_meeting_29", "create for a room that is taken"): "646633719e562c1983b19b89",
    ("ews_meeting_29", "create for local attendees only"): "b99eb8b6a877bf7fa393dddd",
    ("ews_meeting_29", "create for remote attendees only"): "e6edad2037a241f02f9fb804",
    ("ews_meeting_29", "create in a zone, and all day"): "a748d5e545bda0f1a300c993",
    ("ews_meeting_29", "create saved then sent by an update"): "33bffe8aca02128bc7c4579b",
    ("ews_meeting_29", "create send only to four"): "c4b5df04f248ae507fc092b3",
    ("ews_meeting_29", "create with a copy for the organizer"): "f6eca61c13cbb97a505d9b5f",
    ("ews_meeting_29", "create with a description over a megabyte"): "fe5f85ce7ac19c5b90f1b796",
    ("ews_meeting_29", "create with a room"): "71cb72b8f9652599ab35e553",
    ("ews_meeting_29", "create with an html description"): "49da977721b0cc5e5abd87dc",
    ("ews_meeting_29", "create with nobody to tell"): "faa15687035f26ee1667cd88",
    (
        "ews_meeting_29",
        "create with the organizer and the alias listed",
    ): "7c8e42c8a5f93b9000352700",
    ("ews_meeting_29", "delete a cancelled meeting again"): "5d9c929fa7b30ccd6df0976c",
    ("ews_meeting_29", "delete into deleted items with cancellations"): "98dbf9a972f6ad836d1f4eec",
    ("ews_meeting_29", "hard delete of a meeting never sent"): "c82c0c5601c7cc6105dbe77c",
    ("ews_meeting_29", "hard delete with cancellations"): "f6bd1aeae86b850427bddd1d",
    ("ews_meeting_29", "hard delete without cancellations"): "8c99b5f5b32d8ef7c1510fb1",
    ("ews_meeting_29", "propose a new time for one occurrence"): "e85ffe606082ac1cef420f01",
    ("ews_meeting_29", "propose a new time to a local organizer"): "cde307031cb20410a1e945e6",
    ("ews_meeting_29", "propose a new time to a remote organizer"): "e1d8b50c6e5ad36d21bcf3ca",
    ("ews_meeting_29", "propose a new time, sent only"): "e1d8b50c6e5ad36d21bcf3ca",
    ("ews_meeting_29", "series: cancelled"): "f63527b9f2b008fdb524f948",
    ("ews_meeting_29", "series: delete one occurrence"): "15d8d2e4c0ed0ca91b78c7c1",
    ("ews_meeting_29", "series: edit one occurrence"): "5077c771db66ae595e29debe",
    (
        "ews_meeting_29",
        "series: update restates the edited occurrences",
    ): "71d5fc17d5563632e3b834a4",
    ("ews_meeting_29", "two meetings in one request"): "ffa596f774b429bfbdb020a8",
    ("ews_meeting_29", "two updates in a row"): "ed5c0809bd18ff5e5048aeff",
    ("ews_meeting_29", "update that adds and removes attendees"): "0371fdd4c1c6e47103fb7027",
    ("ews_meeting_29", "update that changes nothing anybody sees"): "eadfc851c8f29914d88f2f0d",
    ("ews_meeting_29", "update that moves the meeting"): "f5f7994a0df0f4a51bde1f7b",
    ("ews_meeting_29", "update that sends only to the changed"): "40f3517ad9fc4f4a970b0c97",
    ("ews_meeting_29", "update the subject"): "9fabffa253e544842ec74e6b",
    ("oof_29", "a local sender"): "ea575533cf14a29a12289d8d",
    ("oof_29", "a message that asks for a receipt"): "3778c2aefd4445b9311a1720",
    ("oof_29", "a message without a message id"): "1a87df968eb27d23137ff696",
    ("oof_29", "a subject with 8-bit characters"): "213b38c2f6d6d20e3fee0530",
    ("oof_29", "after a local send by EAS"): "0d0d2bc5151d54d985c3fb70",
    ("oof_29", "after a local send by EWS"): "4120ffb0d348e2838a8607da",
    ("oof_29", "alongside a rule that forwards"): "d6c6eeb76201c9e75c879fa8",
    ("oof_29", "an external sender"): "639c66a1d11834e7bc8aa22c",
    ("oof_29", "blank text"): "b1640cb211c794ebef0e8a51",
    ("oof_29", "disabled"): "766fe4f1981bb0adbdd7b343",
    ("oof_29", "external audience known"): "3e3ce18c4e44c852c207036d",
    ("oof_29", "external audience none"): "df3e8b3979f5faf23f34d76d",
    ("oof_29", "html texts"): "c41f7a3a75cd710a44fc5706",
    ("oof_29", "internal off"): "cb5b77c157caf25586dd7ea8",
    ("oof_29", "messages that must not be answered"): "e723092a5ebbb2bba0957fc4",
    ("oof_29", "scheduled inside and outside"): "7b9aee5cd674a41dfb15951b",
    ("oof_29", "the same sender twice"): "320a2fe614497c79ad1d4759",
    ("oof_29", "to the owner's alias"): "e01233f7ad60655b3dbdb133",
    ("oof_29", "to two recipients who are both away"): "f5a44094cdce45e40cc953b8",
    ("oof_29", "two senders"): "f06a6a141f58f905f549e4b5",
}


@pytest.mark.parametrize(
    ("path", "shape"), CASES_29, ids=[f"{path}: {shape}" for path, shape in CASES_29]
)
async def test_what_is_stored_and_sent_is_what_the_code_before_stored_and_sent(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every scenario of ``SCENARIOS_29``: the invitations and cancellations sent to local and
    remote attendees, the OOF replies queued or delivered, the rows of every copy (item,
    recipients, properties), the queue, the answers the client got, digested. The digests are those
    of the code before the item. (Passes on 2fee556, where they were recorded: it is the code after
    that is held to them, and it fails on the first byte, row or answer that differs.)"""
    result = await run_case_29(path, shape, tmp_path, monkeypatch)
    digest = sc.digest(result)
    if GOLDEN_DIR:
        out = Path(GOLDEN_DIR)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{_slug(path)}--{_slug(shape)}.json").write_text(
            json.dumps(result, indent=1, sort_keys=True, default=str), encoding="utf-8"
        )
        with open(out / "golden.txt", "a", encoding="utf-8") as table:
            table.write(f"{path}|{shape}|{digest}\n")
        return
    assert GOLDEN29, "the digests of the code before the item have not been recorded"
    assert digest == GOLDEN29[(path, shape)], f"{path} / {shape}: {digest}"


def test_every_scenario_has_its_digest_and_every_digest_its_scenario() -> None:
    """A shape added without being recorded on the code before the item fails here, and so does a
    digest whose scenario is gone. (Passes on 2fee556: the table is complete there too.)"""
    assert set(GOLDEN29) == set(CASES_29)


# --------------------------------------------------------------------------- #
# 1. The lock: nothing is composed inside a write transaction
# --------------------------------------------------------------------------- #

#: A description (or an OOF text) of this many characters makes a message of more than 1.4 MB: far
#: over the probe's 256 KiB, and it takes seconds under a lock where a small one takes milliseconds.
BIG = 700_000


async def _phone_with_a_big_meeting(env: sc.Env, **fields: Any) -> tuple[Any, str]:
    handset = await primed_phone(env)
    server_id = await handset.add(
        phone_meeting(
            attendees=((BOB, "Bob"), (DORA, "Dora"), (CAROL, "Carol")),
            notes=long_text(BIG),
            **fields,
        )
    )
    return handset, server_id


async def door_ews_create(env: sc.Env) -> Any:
    with lock_probe() as probe:
        await create_meeting(env, [BOB, DORA, CAROL], description=long_text(BIG))
    return probe


async def door_ews_update(env: sc.Env) -> Any:
    item = await create_meeting(env, [BOB, CAROL], description=long_text(BIG))
    with lock_probe() as probe:
        await update_meeting(env, item, set_fields(**{"item:Subject": "Planning, renamed"}))
    return probe


async def door_ews_update_that_removes_an_attendee(env: sc.Env) -> Any:
    item = await create_meeting(env, [BOB, DORA, CAROL], description=long_text(BIG))
    people = (
        "<t:RequiredAttendees>"
        + "".join(
            f"<t:Attendee><t:Mailbox><t:EmailAddress>{a}</t:EmailAddress></t:Mailbox></t:Attendee>"
            for a in (BOB, CAROL)
        )
        + "</t:RequiredAttendees>"
    )
    with lock_probe() as probe:
        await update_meeting(env, item, set_fields(**{"calendar:RequiredAttendees": people}))
    return probe


async def door_ews_series_occurrence_edit(env: sc.Env) -> Any:
    master, key = await create_meeting(
        env, [BOB, CAROL], recurrence=WEEKLY, subject="Weekly", description=long_text(BIG)
    )
    second = await occurrence_id(env, master)
    with lock_probe() as probe:
        await update_meeting(env, (second, key), set_fields(**{"item:Subject": "Weekly, once"}))
    return probe


async def door_eas_add(env: sc.Env) -> Any:
    handset = await primed_phone(env)
    with lock_probe() as probe:
        await handset.add(
            phone_meeting(
                attendees=((BOB, "Bob"), (DORA, "Dora"), (CAROL, "Carol")), notes=long_text(BIG)
            )
        )
    return probe


async def door_eas_change(env: sc.Env) -> Any:
    handset, server_id = await _phone_with_a_big_meeting(env)
    with lock_probe() as probe:
        await handset.change(
            server_id,
            phone_meeting(
                "Kickoff moved",
                attendees=((BOB, "Bob"), (DORA, "Dora"), (CAROL, "Carol")),
                notes=long_text(BIG),
                start="20260715T160000Z",
                end="20260715T170000Z",
            ),
        )
    return probe


async def door_eas_occurrence_edit(env: sc.Env) -> Any:
    handset, server_id = await _phone_with_a_big_meeting(env, recurrence=True)
    with lock_probe() as probe:
        await handset.change_occurrence(server_id, "20260720T140000Z", Subject="Once")
    return probe


async def door_ews_cancel(env: sc.Env) -> Any:
    item_id, _key = await create_meeting(env, [BOB, DORA, CAROL], description=long_text(BIG))
    with lock_probe() as probe:
        assert await cancel_calendar_item(env, item_id) == ["NoError"]
    return probe


async def door_ews_delete_soft(env: sc.Env) -> Any:
    item_id, _key = await create_meeting(env, [BOB, DORA, CAROL], description=long_text(BIG))
    with lock_probe() as probe:
        assert await delete_meeting(env, item_id) == ["NoError"]
    return probe


async def door_ews_delete_hard(env: sc.Env) -> Any:
    item_id, _key = await create_meeting(env, [BOB, DORA, CAROL], description=long_text(BIG))
    with lock_probe() as probe:
        assert await delete_meeting(env, item_id, kind="HardDelete") == ["NoError"]
    return probe


async def door_ews_delete_one_occurrence(env: sc.Env) -> Any:
    master, _key = await create_meeting(
        env, [BOB, CAROL], recurrence=WEEKLY, subject="Weekly", description=long_text(BIG)
    )
    second = await occurrence_id(env, master)
    with lock_probe() as probe:
        assert await delete_meeting(env, second) == ["NoError"]
    return probe


async def door_eas_delete_soft(env: sc.Env) -> Any:
    handset, server_id = await _phone_with_a_big_meeting(env)
    with lock_probe() as probe:
        await handset.delete(server_id)
    return probe


async def door_eas_delete_hard(env: sc.Env) -> Any:
    handset, server_id = await _phone_with_a_big_meeting(env)
    with lock_probe() as probe:
        await hard_delete(handset, server_id)
    return probe


async def door_eas_delete_one_occurrence(env: sc.Env) -> Any:
    handset, server_id = await _phone_with_a_big_meeting(env, recurrence=True)
    with lock_probe() as probe:
        await handset.delete(server_id, "20260720T140000Z")
    return probe


async def door_oof_external_sender(env: sc.Env) -> Any:
    enable_oof(env, internal=long_text(BIG), external=long_text(BIG))
    with lock_probe() as probe:
        await smtp_in(env, note_from(CAROL))
    return probe


async def door_oof_local_sender(env: sc.Env) -> Any:
    enable_oof(env, internal=long_text(BIG), external=long_text(BIG))
    with lock_probe() as probe:
        await smtp_in(env, note_from(BOB, message_id="<local-1@example.com>"))
    return probe


async def door_oof_after_a_send_by_eas(env: sc.Env) -> Any:
    enable_oof(env, BOB, internal=long_text(BIG), external=long_text(BIG))
    raw = note_from(ALICE, to=BOB, subject="By phone", message_id=None)
    with lock_probe() as probe:
        await sc.eas_sendmail(env, raw)
    return probe


async def door_oof_after_a_send_by_ews(env: sc.Env) -> Any:
    enable_oof(env, BOB, internal=long_text(BIG), external=long_text(BIG))
    raw = note_from(ALICE, to=BOB, subject="By EWS", message_id=None)
    with lock_probe() as probe:
        await sc.ews_createitem(env, raw, disposition="SendAndSaveCopy")
    return probe


DOORS: dict[str, Callable[[sc.Env], Awaitable[Any]]] = {
    "ews create": door_ews_create,
    "ews update": door_ews_update,
    "ews update that removes an attendee": door_ews_update_that_removes_an_attendee,
    "ews edit of one occurrence": door_ews_series_occurrence_edit,
    "eas add": door_eas_add,
    "eas change": door_eas_change,
    "eas edit of one occurrence": door_eas_occurrence_edit,
    "ews cancel": door_ews_cancel,
    "ews delete into deleted items": door_ews_delete_soft,
    "ews hard delete": door_ews_delete_hard,
    "ews delete of one occurrence": door_ews_delete_one_occurrence,
    "eas delete into deleted items": door_eas_delete_soft,
    "eas hard delete": door_eas_delete_hard,
    "eas delete of one occurrence": door_eas_delete_one_occurrence,
    "oof to an external sender": door_oof_external_sender,
    "oof to a local sender": door_oof_local_sender,
    "oof after a send by eas": door_oof_after_a_send_by_eas,
    "oof after a send by ews": door_oof_after_a_send_by_ews,
}


@pytest.mark.parametrize("door", list(DOORS))
async def test_nothing_is_composed_inside_a_write_transaction(env: sc.Env, door: str) -> None:
    """Every path that sends an invitation, a CANCEL or an OOF reply, with 700 000 characters of
    description or OOF text: no large parse, serialization or decode runs while the thread that
    runs it holds the write lock, and the probe did see the message composed, after the commit.
    (Fails on 2fee556: the message was made and read inside the transaction.)"""
    probe = await DOORS[door](env)
    probe.assert_nothing_inside_lock()
    outside = [op for op in probe.serializations() if not op.in_write_transaction]
    assert outside, "the probe did not see the message composed at all"


@pytest.mark.parametrize("door", ["ews create", "eas hard delete", "oof to a local sender"])
async def test_the_message_is_sent_and_stored_all_the_same(env: sc.Env, door: str) -> None:
    """The doors above do send: the local attendees and the local sender hold the message, and the
    remote ones are queued for the relay, when the request has answered. (Passes on 2fee556.)"""
    await DOORS[door](env)
    if door.startswith("oof"):
        assert [m.subject for m in folder_items(env, BOB, SpecialFolder.INBOX)] == [
            "Automatic reply: A question"
        ]
        return
    assert len(meeting_messages(env, BOB)) >= 1 and len(meeting_messages(env, DORA)) >= 1
    assert [r.state for r in queue(env)] != [] and all(r.state == "queued" for r in queue(env)), (
        queue(env)
    )


@pytest.mark.parametrize("door", ["ews create", "oof to a local sender"])
async def test_other_writers_are_not_held_up_by_a_slow_composition(env: sc.Env, door: str) -> None:
    """The first large parse of the message (the reading of the copy a local attendee, or the local
    sender of the mail, stores) sleeps 4 s. While it does, a direct write from another thread goes
    through at once (inside 2 s: the box the suite runs on may be loaded, and the writer only has to
    be clear of a sleep that long). Before the item the sleep was inside the lock. (Fails on
    2fee556: the writer waited for the lock the parse held.)"""
    enable_oof(env, internal=long_text(BIG), external=long_text(BIG))

    async def send() -> Any:
        if door == "ews create":
            return await create_meeting(env, [BOB, DORA, CAROL], description=long_text(BIG))
        return await smtp_in(env, note_from(BOB, message_id="<slow-1@example.com>"))

    with slow_first_large_parse(4.0) as slow:
        sending = asyncio.create_task(send())
        await _until(lambda: slow.fired, "the large parse to start")
        began = time.monotonic()
        await asyncio.to_thread(_direct_write, env)
        waited = time.monotonic() - began
        still_composing = not sending.done()
        await sending
    assert still_composing, "the writer finished after the message was composed"
    assert waited < 2.0, f"another writer waited {waited:.1f} s"


def _direct_write(env: sc.Env) -> str:
    """Another writer: a row added by a thread of its own, which needs the write lock."""
    with session_scope(env.factory) as session:
        dora = user_by_address(session, DORA)
        assert dora is not None
        session.add(UserAddress(user_id=dora.id, address="dora.two@example.com"))
    return "written"


async def _until(condition: Callable[[], bool], what: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


def _checked_out(engine: Any) -> int:
    return int(engine.pool.checkedout())


@pytest.mark.parametrize("what", ["a meeting message", "an OOF reply"])
async def test_no_connection_is_held_while_the_message_is_composed(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """The message is made after the commit and before its copies are stored: while it is, neither
    engine has a connection checked out (no write transaction, and the read snapshot that gave the
    content is closed). (Fails on 2fee556: the write engine had one.)"""
    write, read = env.factory.kw["bind"], env.read_factory.kw["bind"]
    seen: list[tuple[int, int]] = []
    target, name = (
        (meetings, "build_meeting_email")
        if what == "a meeting message"
        else (oof, "build_oof_reply")
    )
    original = getattr(target, name)

    def look(*args: Any, **kwargs: Any) -> bytes:
        seen.append((_checked_out(write), _checked_out(read)))
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, look)
    if what == "a meeting message":
        await create_meeting(env, [BOB, CAROL], description=long_text(2000))
    else:
        enable_oof(env)
        await smtp_in(env, note_from(CAROL))
    assert seen == [(0, 0)], "(write engine, read engine), once"


# --------------------------------------------------------------------------- #
# 2. What a transaction records
# --------------------------------------------------------------------------- #

MARK = "needle-in-the-description-4f9a1"


def _an_unsent_meeting(session: Session) -> tuple[Mailbox, Item]:
    mailbox = sc.mailbox_of(session, ALICE)
    item = session.scalar(
        select(Item).where(Item.mailbox_id == mailbox.id, Item.message_class == "IPM.Appointment")
    )
    assert item is not None
    return mailbox, item


async def test_a_session_that_composes_after_its_commit_records_the_invitation(
    env: sc.Env,
) -> None:
    """The caller says it composes after its commit (``compose_after_commit``): ``enqueue_invite``
    adds one ``composing`` row, naming the item, the method, the SEQUENCE and who is addressed, and
    never the description; the attendees have nothing until the caller composes. (Fails on 2fee556:
    there is nothing to say, the message is made and stored there and then.)"""
    from pyexchangeserver.pendingsend import compose_after_commit, compose_pending_sends

    await create_meeting(env, [BOB, CAROL], send="SendToNone", description=f"{MARK}\n")
    with session_scope(env.factory) as session:
        mailbox, item = _an_unsent_meeting(session)
        compose_after_commit(session)
        meetings.enqueue_invite(session, mailbox, item, save_copy=True)
        session.flush()
        (row,) = session.scalars(select(OutboundMessage)).all()
        assert str(row.state) == "composing" and row.mime_blob == b"" and row.envelope_to == "[]"
        assert MARK not in (row.compose_spec or "")
        spec = json.loads(row.compose_spec or "")
        assert spec["action"] == "meetingRequest" and spec["item"] == item.id
        assert spec["recipients"] == [BOB, CAROL]
        assert spec["detail"]["sequence"] == 0 and spec["detail"]["save_copy"] is True
        assert spec["detail"]["method"] == "REQUEST" and spec["detail"]["item"] is None
    assert meeting_messages(env, BOB) == [] and folder_items(env, ALICE, SpecialFolder.SENT) == []
    await asyncio.to_thread(compose_pending_sends, env.factory, session)
    assert methods(meeting_messages(env, BOB)) == [("REQUEST", "0", "Planning")]
    assert methods(folder_items(env, ALICE, SpecialFolder.SENT)) == [("REQUEST", "0", "Planning")]
    (done,) = queue(env)
    assert done.state == "queued" and done.to == [CAROL] and done.sender == ALICE


async def test_a_session_that_does_not_compose_after_its_commit_composes_where_it_decides(
    env: sc.Env,
) -> None:
    """A test, or a script, that calls the engine on a session of its own gets what it always got:
    the message is composed, its copies stored and the remote ones queued in the transaction, and
    no ``composing`` row is left for the relay. (Passes on 2fee556.)"""
    await create_meeting(env, [BOB, CAROL], send="SendToNone")
    with session_scope(env.factory) as session:
        mailbox, item = _an_unsent_meeting(session)
        meetings.enqueue_invite(session, mailbox, item)
    assert methods(meeting_messages(env, BOB)) == [("REQUEST", "0", "Planning")]
    (row,) = queue(env)
    assert row.state == "queued" and row.to == [CAROL] and row.spec is None


async def test_the_cancel_of_a_whole_meeting_carries_the_item_because_the_transaction_may_remove_it(
    env: sc.Env,
) -> None:
    """The one spec that holds the description: a CANCEL of the whole meeting, because the same
    transaction may be the one that removes the item (a hard delete), and there would be nothing to
    read after the commit. The row that is filled keeps no snapshot. (Fails on 2fee556: nothing is
    recorded.)"""
    from pyexchangeserver.pendingsend import compose_after_commit, compose_pending_sends

    item_ref_ = await create_meeting(env, [BOB, CAROL], description=f"{MARK}\n")
    with session_scope(env.factory) as session:
        mailbox, item = _an_unsent_meeting(session)
        compose_after_commit(session)
        meetings.cancel_meeting(session, mailbox, item)
        session.flush()
        rows = [r for r in session.scalars(select(OutboundMessage)) if str(r.state) == "composing"]
        (row,) = rows
        spec = json.loads(row.compose_spec or "")
        assert spec["action"] == "meetingCancel" and spec["detail"]["sequence"] == 1
        assert MARK in spec["detail"]["item"]["body"]
    await asyncio.to_thread(compose_pending_sends, env.factory, session)
    cancels = [r for r in queue(env) if r.state == "queued"]
    assert methods(cancels) == [("REQUEST", "0", "Planning"), ("CANCEL", "1", "Planning")]
    assert MARK not in (cancels[-1].spec or ""), "the filled row keeps no snapshot"
    del item_ref_


async def test_a_cancel_of_some_attendees_after_an_edit_names_them_and_reads_the_item(
    env: sc.Env,
) -> None:
    """The CANCEL to whoever an update removed carries their names (they are no longer on the item)
    and no snapshot: the item stays. (Fails on 2fee556: nothing is recorded.)"""
    from pyexchangeserver.pendingsend import compose_after_commit

    await create_meeting(env, [BOB, CAROL, DAN], description=f"{MARK}\n")
    with session_scope(env.factory) as session:
        mailbox, item = _an_unsent_meeting(session)
        compose_after_commit(session)
        meetings.bump_sequence(item)
        meetings.enqueue_invite(
            session,
            mailbox,
            item,
            method="CANCEL",
            recipients=[imip.Party(email=DAN, name="Dan")],
        )
        session.flush()
        (row,) = [
            r for r in session.scalars(select(OutboundMessage)) if str(r.state) == "composing"
        ]
        spec = json.loads(row.compose_spec or "")
    assert (
        spec["recipients"] == [DAN]
        and spec["detail"]["attendees"] == [[DAN, "Dan", None]]
        or (spec["detail"]["attendees"][0][0] == DAN)
    )
    assert spec["detail"]["item"] is None and MARK not in (row.compose_spec or "")


async def test_the_sequence_is_the_one_the_transaction_settled(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A REQUEST recorded at SEQUENCE 1 is composed with SEQUENCE 1 although the item says 2 by then
    (another change bumped it), and with the item's title as it is then. (Fails on 2fee556: the
    sequence was read where the message was made, and nothing is composed later.)"""
    item = await create_meeting(env, [BOB, CAROL])
    with nobody_composes(monkeypatch):
        await update_meeting(env, item, set_fields(**{"item:Subject": "First rename"}))
    (row,) = composing(env)
    assert json.loads(row.spec or "")["detail"]["sequence"] == 1
    with session_scope(env.factory) as session:
        _mailbox, meeting = _an_unsent_meeting(session)
        meetings.bump_sequence(meeting)
        meeting.subject = "Second rename"
    sink = Sink()
    await relay_pass(env, sink)
    relayed = [
        (ical_of(data)["METHOD"], ical_of(data)["SEQUENCE"], ical_of(data)["SUMMARY"])
        for _from, _to, data in sink.sent
    ]
    assert relayed == [("REQUEST", "0", "Planning"), ("REQUEST", "1", "Second rename")]


# --------------------------------------------------------------------------- #
# 3. The failure semantics: delayed by a crash, never lost, never doubled
# --------------------------------------------------------------------------- #


async def _meeting_by(env: sc.Env, via: str) -> None:
    if via == "ews":
        await create_meeting(env, [BOB, CAROL], description="Notes.\n")
        return
    handset = await primed_phone(env)
    await handset.add(phone_meeting(notes="Notes.\n"))


@pytest.mark.parametrize("via", ["ews", "eas"])
async def test_a_crash_between_the_commit_and_the_composition_delays_the_invitations(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    """The process stops after the request's commit: the meeting is stored, nobody has been told,
    and the row waits. The start-up pass (a relay's first) composes it: the local attendee gets it,
    the remote one is relayed, once; a pass after that sends nothing more. (Fails on 2fee556: the
    invitations are made in the request's transaction, and nothing is left to compose.)"""
    with nobody_composes(monkeypatch):
        await _meeting_by(env, via)
    assert len(composing(env)) == 1, queue(env)
    assert meeting_messages(env, BOB) == [], "nobody has been told"
    sink = Sink()
    await relay_pass(env, sink)
    assert methods(meeting_messages(env, BOB)) == [
        ("REQUEST", "0", "Planning" if via == "ews" else "Kickoff")
    ]
    assert [(f, t) for f, t, _ in sink.sent] == [(ALICE, [CAROL])]
    await relay_pass(env, sink)
    assert len(sink.sent) == 1 and len(meeting_messages(env, BOB)) == 1
    assert [r.state for r in queue(env)] == ["sent"]


@pytest.mark.parametrize("kind", ["hard delete", "cancel"])
async def test_a_crash_after_a_cancel_loses_nothing_even_when_the_item_is_gone(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The CANCEL of a meeting is recorded with the item as it was cancelled, so the pass that
    composes it after a crash finds what to say although the transaction removed the item (a hard
    delete) or the user did since. Bob and Carol are cancelled once. (Fails on 2fee556: the CANCEL
    is made, delivered and queued in the request's transaction, nothing is left to compose.)"""
    item_id, _key = await create_meeting(env, [BOB, CAROL], description=f"{MARK}\n")
    with nobody_composes(monkeypatch):
        if kind == "hard delete":
            await delete_meeting(env, item_id, kind="HardDelete")
        else:
            await cancel_calendar_item(env, item_id)
    assert [json.loads(r.spec or "")["action"] for r in composing(env)] == ["meetingCancel"]
    if kind == "hard delete":
        with session_scope(env.factory) as session:
            mailbox = sc.mailbox_of(session, ALICE)
            assert (
                session.scalar(
                    select(Item).where(
                        Item.mailbox_id == mailbox.id, Item.message_class == "IPM.Appointment"
                    )
                )
                is None
            ), "the item is gone"
    sink = Sink()
    await relay_pass(env, sink)
    bob = meeting_messages(env, BOB, SpecialFolder.INBOX)
    assert ("CANCEL", "1", "Planning") in methods(bob)
    cancel = next(m for m in bob if ical_of(m.mime)["METHOD"] == "CANCEL")
    assert MARK in ical_of(cancel.mime)["DESCRIPTION"]
    relayed = [ical_of(data)["METHOD"] for _f, to, data in sink.sent if to == [CAROL]]
    assert relayed.count("CANCEL") == 1


@pytest.mark.parametrize("door", list(DOORS))
async def test_a_crash_after_any_path_delays_its_messages_and_the_next_pass_sends_them_once(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    """Every path that sends an invitation, a CANCEL or an OOF reply (the doors of the lock tests,
    with 3 000 characters of text), with the process stopped after each commit: the rows wait, the
    first pass composes every one of them (none is left; none fails, but the REQUEST of a meeting
    that the same door then hard-deleted: its source is gone, and the row says so), a second pass
    sends and stores nothing more, and no message is relayed twice. (Fails on 2fee556: the
    messages are made in the requests' transactions, and nothing waits.)"""
    monkeypatch.setitem(globals(), "BIG", 3000)  # (the doors read the module's BIG when they run)
    with nobody_composes(monkeypatch):
        await DOORS[door](env)
    waiting = composing(env)
    assert waiting, "nothing was left for the pass"
    sink = Sink()
    await relay_pass(env, sink)
    failed = [r for r in queue(env) if r.state == "failed"]
    assert composing(env) == [], queue(env)
    assert [r.error for r in failed] == (
        ["the source message is gone"] if "hard delete" in door else []
    ), queue(env)
    kept = (len(sink.sent), len(everything_stored(env)))
    await relay_pass(env, sink)
    assert (len(sink.sent), len(everything_stored(env))) == kept
    keys = [(tuple(to), data) for _f, to, data in sink.sent]
    assert len(set(keys)) == len(keys), "a message was relayed twice"


def everything_stored(env: sc.Env) -> list[tuple[str, int]]:
    """``(address, item id)`` of every item in the Inbox and Deleted Items folders of the people of
    these tests: what a second pass must not add to."""
    return [
        (address, item.id)
        for address in (ALICE, BOB, DORA, FRED)
        for role in (SpecialFolder.INBOX, SpecialFolder.DELETED, SpecialFolder.SENT)
        for item in folder_items(env, address, role)
    ]


async def test_a_meeting_changed_again_over_eas_is_sent_as_it_is_under_each_sequence(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The phone adds a meeting and changes it twice, and nothing is composed until the first pass:
    Bob's copy is the meeting as it is (the last title, SEQUENCE 2), and Carol is relayed the three
    messages, each under the SEQUENCE its own change settled. (Fails on 2fee556: each change
    composed its own message in its transaction.)"""
    handset = await primed_phone(env)
    with nobody_composes(monkeypatch):
        server_id = await handset.add(phone_meeting("Kickoff"))
        await handset.change(server_id, phone_meeting("Kickoff renamed"))
        await handset.change(server_id, phone_meeting("Kickoff renamed again"))
    assert len(composing(env)) == 3
    sink = Sink()
    await relay_pass(env, sink)
    relayed = [(ical_of(d)["SEQUENCE"], ical_of(d)["SUMMARY"]) for _f, _to, d in sink.sent]
    assert relayed == [(str(sequence), "Kickoff renamed again") for sequence in range(3)]
    (copy,) = appointments(env, BOB)
    assert copy.subject == "Kickoff renamed again" and copy.props["eas:Calendar:Sequence"] == "2"


@pytest.mark.parametrize(("chars", "together"), [(2_000, True), (BIG, False)])
async def test_the_copies_of_a_message_share_a_transaction_only_while_it_is_small(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, chars: int, together: bool
) -> None:
    """The Sent copy and the three local attendees' copies of a meeting message are stored in one
    write transaction when the message is small (a description of 2 000 characters), as they always
    were, and one to a transaction when it is of megabytes (700 000 characters): the lock is held
    for one copy at a time. (Fails on 2fee556 for the large message: all four in the one
    transaction of the request.)"""
    turns = itertools.count(1)
    labels: list[int] = []
    original = meetings.store_delivery

    def spy(session: Session, *args: Any, **kwargs: Any) -> Any:
        labels.append(session.info.setdefault("test.turn", next(turns)))
        return original(session, *args, **kwargs)

    monkeypatch.setattr(meetings, "store_delivery", spy)
    await create_meeting(env, [BOB, DORA, FRED, CAROL], description=long_text(chars))
    assert len(labels) == 4, "the Sent copy and three attendees"
    assert (len(set(labels)) == 1) is together, labels


async def test_a_claimer_that_lost_its_claim_while_it_composed_stores_nothing(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lease of a claim ran out while the message was composed and the relay took the row over
    (its ``attempts`` moved on): the claimer stores no copy and queues nothing, and the pass that
    holds the row does it, once. (Fails on 2fee556: nothing is recorded.)"""
    original = meetings.compose_recorded_invite

    def composed_too_slowly(*args: Any) -> Any:
        composed = original(*args)
        with session_scope(env.factory) as session:
            session.execute(
                update(OutboundMessage)
                .where(OutboundMessage.state == "composing")
                .values(attempts=OutboundMessage.attempts + 1)
            )
        return composed

    monkeypatch.setattr(meetings, "compose_recorded_invite", composed_too_slowly)
    await create_meeting(env, [BOB, CAROL])
    assert meeting_messages(env, BOB) == [] and folder_items(env, ALICE, SpecialFolder.SENT) == []
    (row,) = composing(env)
    assert row.attempts == 2
    monkeypatch.setattr(meetings, "compose_recorded_invite", original)
    make_due(env)
    sink = Sink()
    await relay_pass(env, sink)
    assert len(meeting_messages(env, BOB)) == 1 and len(sink.sent) == 1


async def test_a_fill_that_is_taken_up_again_stores_no_copy_twice(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The third copy of a message of megabytes meets a busy database: the Sent copy and Bob's
    stand (the row says so), the row is let go for later, and the relay's next pass composes the
    message again and stores the copies that are not stored -- Dora's and Fred's -- and relays it
    to Carol. Everybody has one copy, and Carol is relayed one message. (Fails on 2fee556: all the
    copies were stored in the request's one transaction.)"""
    from sqlalchemy.exc import OperationalError

    calls = itertools.count(1)
    original = meetings.store_delivery

    def busy_once(session: Session, *args: Any, **kwargs: Any) -> Any:
        if next(calls) == 3:
            raise OperationalError("INSERT", {}, Exception("database is locked"))
        return original(session, *args, **kwargs)

    monkeypatch.setattr(meetings, "store_delivery", busy_once)
    await create_meeting(env, [BOB, DORA, FRED, CAROL], description=long_text(BIG))
    (row,) = composing(env)
    assert row.to == ["#sent", BOB], "what is stored so far, on the row"
    assert len(meeting_messages(env, BOB)) == 1 and meeting_messages(env, DORA) == []
    sink = Sink()
    await relay_pass(env, sink)
    for address in (BOB, DORA, FRED):
        assert len(meeting_messages(env, address)) == 1, address
    assert len(folder_items(env, ALICE, SpecialFolder.SENT)) == 1
    assert [(to, ical_of(d)["METHOD"]) for _f, to, d in sink.sent] == [([CAROL], "REQUEST")]
    assert composing(env) == []


async def test_a_crash_after_an_oof_decision_delays_the_reply_and_it_is_sent_once(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delivery committed, with the once-per-sender record written, and the process stopped
    before the reply was composed: the next pass composes it and the sender is answered once, not
    again by a second pass or by a second message. (Fails on 2fee556: the reply is made in the
    delivery's transaction.)"""
    enable_oof(env)
    with nobody_composes(monkeypatch):
        await smtp_in(env, note_from(CAROL))
    (row,) = composing(env)
    assert json.loads(row.spec or "")["action"] == "oofReply"
    with session_scope(env.factory) as session:
        assert len(session.scalars(select(OofReplyLog)).all()) == 1, "the record is the delivery's"
    sink = Sink()
    await relay_pass(env, sink)
    await relay_pass(env, sink)
    assert [(f, to) for f, to, _ in sink.sent] == [(ALICE, [CAROL])]
    await smtp_in(env, note_from(CAROL, message_id="<again@remote.example>"))
    await relay_pass(env, sink)
    assert len(sink.sent) == 1, "a second message from the same sender draws no second reply"


async def test_the_caller_and_the_relay_racing_for_a_recorded_invitation_compose_it_once(
    env: sc.Env,
) -> None:
    """The delivery's caller and a relay pass both reach a recorded row: one UPDATE with the state
    in its WHERE claims it, and only the winner composes. (Fails on 2fee556: no such row.)"""
    from pyexchangeserver.pendingsend import (
        compose_after_commit,
        compose_pending_sends,
        compose_stored_send,
    )

    await create_meeting(env, [BOB, DORA, CAROL], send="SendToNone")
    with session_scope(env.factory) as session:
        mailbox, item = _an_unsent_meeting(session)
        compose_after_commit(session)
        meetings.enqueue_invite(session, mailbox, item)
    (row,) = composing(env)
    make_due(env)
    barrier = threading.Barrier(2)

    def caller() -> None:
        barrier.wait()
        compose_pending_sends(env.factory, session)

    def pass_() -> bool:
        barrier.wait()
        return compose_stored_send(env.factory, env.read_factory, row.id)

    results = await asyncio.gather(asyncio.to_thread(caller), asyncio.to_thread(pass_))
    assert results[0] is None
    assert len(meeting_messages(env, BOB)) == 1 and len(meeting_messages(env, DORA)) == 1
    done = queue(env)
    assert [r.state for r in done] == ["queued"] and done[0].to == [CAROL]


async def test_a_message_that_cannot_be_composed_ends_its_row_and_the_request_still_answers(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The composing raises after the commit: the meeting is saved and the answer is the request's,
    the row ends ``failed`` with the reason, and nobody is told. (Fails on 2fee556: the exception is
    raised in the request's transaction, which rolls back, and the answer is a fault.)"""

    def refuse(**_kwargs: Any) -> bytes:
        raise ValueError("a message that cannot be made")

    monkeypatch.setattr(meetings, "build_meeting_email", refuse)
    caplog.set_level(logging.ERROR)
    codes_ = await ews(
        env,
        '<m:CreateItem MessageDisposition="SaveOnly" SendMeetingInvitations="SendToAllAndSaveCopy">'
        f"<m:Items>{meeting_item([BOB, CAROL])}</m:Items></m:CreateItem>",
    )
    assert codes(codes_) == ["NoError"]
    (row,) = queue(env)
    assert row.state == "failed" and "ValueError" in (row.error or "")
    assert meeting_messages(env, BOB) == [] and len(appointments(env, ALICE)) == 1


async def test_a_meeting_removed_before_its_request_is_composed_sends_nothing_and_says_why(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The meeting is hard-deleted between the commit and the composition of its REQUEST: the item
    is gone, so the row ends ``failed`` ("the meeting is gone") and sends nothing; the CANCEL the
    delete recorded carries the item and is sent. (Fails on 2fee556: nothing is recorded.)"""
    with nobody_composes(monkeypatch):
        item_id, _key = await create_meeting(env, [BOB, CAROL])
        await delete_meeting(env, item_id, kind="HardDelete")
    sink = Sink()
    await relay_pass(env, sink)
    states = {r.id: (r.state, r.error) for r in queue(env)}
    request_row, cancel_row = sorted(states)
    assert states[request_row][0] == "failed" and "gone" in (states[request_row][1] or "")
    assert states[cancel_row][0] in ("queued", "sent")
    assert [ical_of(m.mime)["METHOD"] for m in meeting_messages(env, BOB)] == ["CANCEL"]


# --------------------------------------------------------------------------- #
# 4. A meeting changed again before its REQUEST is composed
# --------------------------------------------------------------------------- #


async def _three_versions_uncomposed(env: sc.Env, monkeypatch: pytest.MonkeyPatch) -> None:
    with nobody_composes(monkeypatch):
        item = await create_meeting(env, [BOB, CAROL], subject="Planning")
        await update_meeting(env, item, set_fields(**{"item:Subject": "First rename"}))
        await update_meeting(env, item, set_fields(**{"item:Subject": "Second rename"}))


async def test_a_meeting_changed_again_is_sent_as_it_is_under_the_sequence_each_change_settled(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three versions are recorded and none composed (the process stopped, or the second change
    came in the milliseconds between a commit and its composition). Each REQUEST is composed from
    the item as it is NOW, under the SEQUENCE its own transaction settled: the attendees get
    SEQUENCE 0, 1 and 2, all saying "Second rename", the last of them the news. Bob's copy of the
    meeting ends as the meeting is, and Carol is relayed three. Why it is right: an attendee's
    client applies a REQUEST by its SEQUENCE and ignores one older than what it holds, so the only
    thing a message that says more than its number promised can do is repeat the next one.
    (Fails on 2fee556: each change composed its own message inside its transaction.)"""
    await _three_versions_uncomposed(env, monkeypatch)
    assert len(composing(env)) == 3
    sink = Sink()
    await relay_pass(env, sink)
    relayed = [(ical_of(d)["SEQUENCE"], ical_of(d)["SUMMARY"]) for _f, _t, d in sink.sent]
    assert relayed == [("0", "Second rename"), ("1", "Second rename"), ("2", "Second rename")]
    (copy,) = appointments(env, BOB)
    assert copy.subject == "Second rename" and copy.props["eas:Calendar:Sequence"] == "2"
    assert len(meeting_messages(env, BOB, SpecialFolder.INBOX)) == 1, "the older ones were retired"


async def test_requests_composed_in_the_wrong_order_leave_the_attendee_at_the_newest(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest REQUEST is composed and delivered first, the oldest last (two claimers, a retry):
    an attendee's copy keeps the newest meeting, because the older SEQUENCE is filed and not
    applied. (Fails on 2fee556: nothing is recorded.)"""
    from pyexchangeserver.pendingsend import compose_stored_send

    await _three_versions_uncomposed(env, monkeypatch)
    waiting = composing(env)
    assert len(waiting) == 3, "the three versions are recorded and none is composed"
    make_due(env)
    for row in reversed(waiting):
        assert await asyncio.to_thread(compose_stored_send, env.factory, env.read_factory, row.id)
    (copy,) = appointments(env, BOB)
    assert copy.subject == "Second rename" and copy.props["eas:Calendar:Sequence"] == "2"
    assert [r.state for r in queue(env)] == ["queued", "queued", "queued"]


async def test_the_attendee_added_by_a_later_change_is_not_mailed_the_earlier_request_twice(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first REQUEST was addressed to Bob and Carol when it was decided, so Dora, added by the
    second change, gets the second one alone: the people a message is addressed to are those its
    transaction chose, and the ATTENDEE lines are the meeting's. (Fails on 2fee556: nothing is
    recorded.)"""
    with nobody_composes(monkeypatch):
        item = await create_meeting(env, [BOB, CAROL])
        people = (
            "<t:RequiredAttendees>"
            + "".join(
                f"<t:Attendee><t:Mailbox><t:EmailAddress>{a}</t:EmailAddress></t:Mailbox></t:Attendee>"
                for a in (BOB, CAROL, DORA)
            )
            + "</t:RequiredAttendees>"
        )
        await update_meeting(env, item, set_fields(**{"calendar:RequiredAttendees": people}))
    assert len(composing(env)) == 2, "both versions are recorded and none is composed"
    sink = Sink()
    await relay_pass(env, sink)
    bob = [
        *meeting_messages(env, BOB, SpecialFolder.INBOX),
        *meeting_messages(env, BOB, SpecialFolder.DELETED),
    ]
    assert sorted(ical_of(m.mime)["SEQUENCE"] for m in bob) == ["0", "1"]
    (dora,) = meeting_messages(env, DORA)
    assert ical_of(dora.mime)["SEQUENCE"] == "1"


def _guests(*addresses: str) -> str:
    return (
        "<t:RequiredAttendees>"
        + "".join(
            f"<t:Attendee><t:Mailbox><t:EmailAddress>{a}</t:EmailAddress></t:Mailbox></t:Attendee>"
            for a in addresses
        )
        + "</t:RequiredAttendees>"
    )


async def test_a_request_is_not_sent_to_somebody_a_later_change_took_off_the_meeting(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bob and Carol are invited, and then Bob is taken off the meeting, before the first REQUEST is
    composed. The change recorded Bob's CANCEL, and the first REQUEST, composed after it (here the
    CANCEL first, as two claimers may), is addressed to Carol alone: it would put Bob back on a
    meeting he is not on, and name him in no ATTENDEE line. Bob has the CANCEL and no REQUEST;
    Carol is relayed both REQUESTs, which carry the meeting as it is. (Fails on 2fee556: nothing is
    recorded; there the REQUEST was composed first, in its own transaction.)"""
    from pyexchangeserver.pendingsend import compose_stored_send

    with nobody_composes(monkeypatch):
        item = await create_meeting(env, [BOB, CAROL])
        await update_meeting(
            env, item, set_fields(**{"calendar:RequiredAttendees": _guests(CAROL)})
        )
    rows = composing(env)
    assert [json.loads(r.spec or "")["action"] for r in rows] == [
        "meetingRequest",
        "meetingRequest",
        "meetingCancel",
    ]
    make_due(env)
    sink = Sink()
    for row in reversed(rows):
        assert await asyncio.to_thread(compose_stored_send, env.factory, env.read_factory, row.id)
    assert methods(meeting_messages(env, BOB)) == [("CANCEL", "1", "Planning")]
    await relay_pass(env, sink)
    relayed = [(to, ical_of(d)["METHOD"], ical_of(d)["SEQUENCE"]) for _f, to, d in sink.sent]
    assert sorted(relayed) == [([CAROL], "REQUEST", "0"), ([CAROL], "REQUEST", "1")]


async def test_a_request_for_people_who_are_all_off_the_meeting_by_then_sends_nothing(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Everybody the first REQUEST was recorded for was taken off the meeting before it was
    composed: the row ends ``failed`` with the reason and sends nothing, and the CANCEL the change
    recorded is the only message those people have. (Fails on 2fee556: nothing is recorded.)"""
    with nobody_composes(monkeypatch):
        item = await create_meeting(env, [BOB, CAROL])
        await update_meeting(env, item, set_fields(**{"calendar:RequiredAttendees": _guests(DORA)}))
    first = composing(env)[0].id
    sink = Sink()
    await relay_pass(env, sink)
    outcome = {r.id: (r.state, r.error or "") for r in queue(env)}
    assert outcome[first][0] == "failed" and "taken off the meeting" in outcome[first][1]
    assert methods(meeting_messages(env, BOB)) == [("CANCEL", "1", "Planning")]
    assert [ical_of(d)["METHOD"] for _f, to, d in sink.sent if to == [CAROL]] == ["CANCEL"]


# --------------------------------------------------------------------------- #
# 4b. The copies a meeting message stores fire their recipients' hooks
# --------------------------------------------------------------------------- #
#
# The copy for a local attendee is a delivery with its hooks: a room's answer is one (the attendee's
# rules do not fire on a meeting message, nor does an OOF reply: ``rules.engine.maybe_apply_rules``
# and guard 7 of ``oof._suppresses_auto_reply``). What the hooks record is composed once the fill
# that stored the copy has committed, by the claimer that filled it -- as it was by the request that
# made the meeting, before the item.


async def test_a_rooms_answer_is_composed_after_the_commit_that_stored_the_invitation(
    env: sc.Env,
) -> None:
    """A room books itself and answers the moment an invitation is delivered to it, and the answer
    says the title and the place of the meeting, whose organizer chose them: a place of 700 000
    characters is a message of 1.4 MB. The room's REPLY is recorded in the fill of the REQUEST and
    composed after it, and the organizer has it in her Inbox when the page has answered; nothing
    is composed or parsed inside a write transaction. (Fails on 2fee556: the answer was composed in
    the request's transaction.)"""
    add_room(env)
    place = long_text(BIG).replace("\n", " ")
    with lock_probe() as probe:
        await create_meeting(env, [ROOM, BOB], location=place)
    probe.assert_nothing_inside_lock()
    assert composing(env) == [], queue(env)
    (answer,) = meeting_messages(env, ALICE)
    said = ical_of(answer.mime)
    assert said["METHOD"] == "REPLY" and len(said["LOCATION"]) >= len(place)
    assert len(appointments(env, ROOM)) == 1, "the room booked itself"


# --------------------------------------------------------------------------- #
# 5. The OOF reply
# --------------------------------------------------------------------------- #


async def test_two_deliveries_racing_from_one_sender_draw_one_reply(env: sc.Env) -> None:
    """Two messages from the same sender are delivered at once to a mailbox with OOF on, each
    through a handler of its own: whichever takes the write lock second finds the once-per-sender
    record the first wrote in its transaction, and decides on no reply. One reply is composed and
    queued, and one record is kept. (Passes on 2fee556: the record and the reply were one
    transaction; after, the record is the delivery's and the reply is composed after it.)"""
    enable_oof(env)
    barrier = threading.Barrier(2)

    def deliver_one(number: int) -> str:
        handler = InboundHandler(
            env.factory, read_factory=env.read_factory, config=Config(inbound_auth_enabled=True)
        )
        barrier.wait()
        keys = handler._deliver(
            [ALICE], note_from(CAROL, message_id=f"<race-{number}@remote.example>"), **FROM_OUTSIDE
        )
        return str(len(keys))

    await asyncio.gather(asyncio.to_thread(deliver_one, 1), asyncio.to_thread(deliver_one, 2))
    with session_scope(env.factory) as session:
        assert len(session.scalars(select(OofReplyLog)).all()) == 1
    replies = [r for r in queue(env) if r.state == "queued"]
    assert len(replies) == 1 and replies[0].to == [CAROL] and not composing(env)
    assert len(folder_items(env, ALICE, SpecialFolder.INBOX)) == 2


async def test_the_decision_and_the_record_are_the_deliverys_and_the_reply_is_not(
    env: sc.Env,
) -> None:
    """On a session that composes after its commit, ``maybe_oof_reply`` writes the once-per-sender
    record and records the send, and composes and stores nothing: the row names the sender, the
    delivered message's subject and Message-ID and which text the reply carries, and not the text.
    (Fails on 2fee556: the reply is made there.)"""
    from pyexchangeserver.pendingsend import compose_after_commit

    enable_oof(env, external=f"{MARK} away.\n")
    with session_scope(env.factory) as session:
        compose_after_commit(session)
        mailbox = sc.mailbox_of(session, ALICE)
        raw = note_from(CAROL, subject="About the figures")
        item = deliver(session, mailbox, raw)
        session.flush()
        assert len(session.scalars(select(OofReplyLog)).all()) == 1
        (row,) = session.scalars(select(OutboundMessage)).all()
        assert str(row.state) == "composing" and row.mime_blob == b""
        assert MARK not in (row.compose_spec or "")
        spec = json.loads(row.compose_spec or "")
        assert spec["action"] == "oofReply" and spec["recipients"] == [CAROL]
        assert spec["item"] == item.id
        assert spec["detail"] == {
            "internal": False,
            "subject": "About the figures",
            "message_id": "<orig-1@remote.example>",
        }


@pytest.mark.parametrize("guard", list(SUPPRESSED) + ["report", "null reverse-path", "list owner"])
async def test_the_loop_guards_decide_in_the_delivery_and_record_nothing(
    env: sc.Env, guard: str
) -> None:
    """Mail that is automatic, bulk, list traffic, a report, from the null sender or from a system
    address draws no reply: no row is recorded and no once-per-sender record is written (the guards
    come before it). A plain note from Carol after it does: one reply, one record. (Passes on
    2fee556: the guards decide there as they do here.)"""
    enable_oof(env)
    if guard in SUPPRESSED:
        answers_ = await smtp_in(env, note_from(CAROL, headers=SUPPRESSED[guard]))
    elif guard == "report":
        answers_ = await smtp_in(env, _report())
    elif guard == "null reverse-path":
        answers_ = await smtp_in(env, note_from(CAROL), mail_from="")
    else:
        answers_ = await smtp_in(
            env, note_from("postmaster@remote.example", message_id="<pm@remote.example>")
        )
    assert answers_[-1].startswith("250"), answers_
    assert queue(env) == []
    with session_scope(env.factory) as session:
        assert session.scalars(select(OofReplyLog)).all() == []
    await smtp_in(env, note_from(CAROL, message_id="<control@remote.example>"))
    (reply,) = queue(env)
    assert reply.to == [CAROL]
    with session_scope(env.factory) as session:
        assert len(session.scalars(select(OofReplyLog)).all()) == 1


async def test_a_message_that_asks_for_a_receipt_draws_the_reply_and_no_receipt(
    env: sc.Env,
) -> None:
    """The server never sends a read receipt or a "deleted without being read" notice for
    received mail. A message that asks for one (Disposition-Notification-To, Return-Receipt-To)
    to a mailbox with OOF on draws the OOF reply, which asks for none, and nothing else.
    (Passes on 2fee556.)"""
    enable_oof(env)
    headers = {"Disposition-Notification-To": CAROL, "Return-Receipt-To": CAROL}
    await smtp_in(env, note_from(CAROL, headers=headers))
    (reply,) = queue(env)
    message = message_from_bytes(reply.mime)
    assert reply.to == [CAROL] and message["Auto-Submitted"] == "auto-replied"
    assert message["Disposition-Notification-To"] is None and message["Return-Receipt-To"] is None
    assert message["X-Auto-Response-Suppress"] == "All"


async def test_the_text_is_read_when_the_reply_is_composed(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user changes the away message between the delivery's commit and the composing of its
    reply: the reply carries the text as it is then (the decision was the delivery's, the text is
    the reply's). The internal text goes to a local sender and the external text to anyone else.
    (Fails on 2fee556: the reply carried the text of the moment of the delivery.)"""
    enable_oof(env, internal="Old internal.\n", external="Old external.\n")
    with nobody_composes(monkeypatch):
        await smtp_in(env, note_from(CAROL))
        await smtp_in(env, note_from(BOB, message_id="<b@example.com>"))
    with session_scope(env.factory) as session:
        settings = session.get(OofSettings, sc.mailbox_of(session, ALICE).owner_user_id)
        assert settings is not None
        settings.internal_reply, settings.external_reply = "New internal.\n", "New external.\n"
    sink = Sink()
    await relay_pass(env, sink)
    assert b"New external." in sink.sent[0][2] or b"New%20external" in sink.sent[0][2]
    (reply,) = folder_items(env, BOB, SpecialFolder.INBOX)
    assert b"New internal." in reply.mime


@pytest.mark.parametrize("change", ["blank", "removed"])
async def test_a_reply_whose_text_is_blank_or_gone_when_it_is_composed_sends_nothing(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The text was blanked, or the settings removed, after the delivery decided on a reply: the row
    ends ``failed`` with the reason and nothing is sent, as a blank text never sent anything.
    (Fails on 2fee556: nothing is recorded.)"""
    enable_oof(env)
    with nobody_composes(monkeypatch):
        await smtp_in(env, note_from(CAROL))
    with session_scope(env.factory) as session:
        settings = session.get(OofSettings, sc.mailbox_of(session, ALICE).owner_user_id)
        assert settings is not None
        if change == "blank":
            settings.external_reply = "   \n"
        else:
            session.delete(settings)
    sink = Sink()
    await relay_pass(env, sink)
    (row,) = queue(env)
    assert row.state == "failed" and sink.sent == []
    assert ("empty" if change == "blank" else "gone") in (row.error or "")


# --------------------------------------------------------------------------- #
# 6. A large message waits for its slot after the commit, on the loop
# --------------------------------------------------------------------------- #

SMALL_LARGE = 30_000


@pytest.mark.parametrize("what", ["ews meeting", "oof reply"])
async def test_a_large_message_is_composed_inside_a_large_message_slot(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """The message of a description (or an OOF text) of 40 000 characters, with the large size
    lowered to 30 000: while it is composed after the commit the thread is inside a slot, and the
    keeper holds one. (Fails on 2fee556: it was composed in the transaction, outside any slot.)"""
    from pyexchangeserver.smtp import submission

    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", SMALL_LARGE)
    seen: list[tuple[bool, int]] = []
    target, name = (
        (meetings, "build_meeting_email") if what == "ews meeting" else (oof, "build_oof_reply")
    )
    original = getattr(target, name)

    def look(*args: Any, **kwargs: Any) -> bytes:
        seen.append((submission.inside_a_slot(), submission._keeper._held))  # noqa: SLF001
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, look)
    if what == "ews meeting":
        await create_meeting(env, [BOB, CAROL], description=long_text(40_000))
    else:
        enable_oof(env, external=long_text(40_000))
        await smtp_in(env, note_from(CAROL))
    assert seen == [(True, 1)]
    assert submission._keeper._held == 0  # noqa: SLF001


# --------------------------------------------------------------------------- #
# 7. The inventory: what else a write transaction composed from content of any size
# --------------------------------------------------------------------------- #
#
# Every server-generated message that was composed inside a write transaction from content of any
# size (the brief's list, and a search of the code for the others), what its content can reach (an
# HTTP request is capped at 64 MiB, an inbound message at 32 MiB at the MX and 48 MiB submitted; the
# texts stored are not capped) and what became of it:
#
# * the meeting REQUEST / CANCEL and the OOF reply (above): MOVED. An appointment's description and
#   an OOF text have no cap.
# * the COUNTER of a ProposeNewTime (``meetings.enqueue_counter``): MOVED. It says the title and the
#   place of an invitation, which the ORGANIZER chose: an inbound LOCATION line is stored as long as
#   the message that carried it, and nothing shortens it.
# * the REPLY of a meeting response (``meetings.enqueue_reply``): the responder's comment was
#   moved earlier; the title and the place it says, the organizer's too, are moved here. A
#   REPLY that is mailed and filed nowhere -- a room's, the web's, EAS's, EWS's SendOnly, one with
#   no text, one whose meeting changed between the phases -- is RECORDED and composed after the
#   commit; one with a copy to file (EWS SendAndSaveCopy: the item is in the answer) is PREPARED
#   before the transaction, as one with a text is, when the title and the place come to 64 KiB
#   (``meetings.LARGE_REPLY_FACTS``). Still composed in the transaction, logged: a REPLY with a
#   copy to file whose meeting changed between the phases; and read there, a prepared REPLY whose
#   organizer was given a mailbox between them.
# * the resource booking's REPLY (``meetings.auto_accept_resource``): that REPLY, recorded in the
#   delivery of the invitation to the room and composed after the commit.
# * the delegate copies of a meeting message (``delivery._fan_out_meeting_message``): not composed;
#   the delivery's own reading stored again for each delegate. Bound: the message (32 MiB at the
#   MX, 64 MiB over HTTP) times the delegates; a copy costs 0.13 to 0.35 s of the lock at 8 MiB.
# * a calendar's forward (EAS SmartForward of an appointment, EWS ForwardItem): its iCalendar is
#   made in the READ phase and the message in the COMPUTE phase.
# * drafts made to MIME from fields (EAS Sync Add / Change of a draft, EWS UpdateItem of a draft's
#   body, the web's save): the client's own message, the item the answer names, stored in the
#   transaction. NOT MOVED: it is no send to decide and compose later but a store that needs its
#   READ / COMPUTE / COMMIT phases (the web's editor takes 100 000 characters; a phone or a Mac any
#   size, up to 64 MiB); 1.0 to 2.1 s of the lock at 8 MiB.


def _a_big_invitation(
    env: sc.Env, organizer: tuple[str, str], *, place: int = 0, title: str = "Design review"
) -> SimpleNamespace:
    """An invitation of ``organizer`` to Alice with a LOCATION of ``place`` characters, filed in her
    Inbox as inbound SMTP files it; its ids."""
    party = imip.Party(email=organizer[0], name=organizer[1])
    vcalendar = imip.build_vcalendar(
        uid="inv-big",
        dtstamp="20261101T080000Z",
        dtstart="20260713T080000Z",
        dtend="20260713T083000Z",
        summary=title,
        organizer=party,
        attendees=[imip.Party(email=ALICE, name="Alice")],
        location=long_text(place).replace("\n", " ") if place else "Room 1",
        method="REQUEST",
        sequence=0,
    )
    raw = imip.build_meeting_email(
        organizer=party,
        attendees=[imip.Party(email=ALICE, name="Alice")],
        subject=title,
        vcalendar=vcalendar,
        method="REQUEST",
    )
    request = imip_shapes.deliver_raw(env.factory, ALICE, raw)
    return SimpleNamespace(item_id=encode_item_id(request.mailbox_id, request.mid), mid=request.mid)


def folder_fid(env: sc.Env, role: SpecialFolder, address: str = ALICE) -> str:
    with env.read_factory() as session:
        folder = folder_by_role(session, sc.mailbox_of(session, address).id, role)
        assert folder is not None
        return str(folder.fid)


async def _answer_with_no_comment(env: sc.Env, invitation: SimpleNamespace, how: str) -> None:
    """Alice accepts the invitation and writes nothing to its organizer (EAS MeetingResponse, or
    EWS AcceptItem, sent and not filed or sent with a copy in Sent Items): the REPLY is made of the
    invitation alone."""
    if how == "eas":
        assert env.client is not None
        phone_ = EasClient(env.client, username=ALICE, password=sc.PASSWORD, device_id="phone-1")
        await phone_.meeting_response(
            folder_fid(env, SpecialFolder.INBOX), str(invitation.mid), 1, send_response=True
        )
        return
    disposition = "SendAndSaveCopy" if how == "ews copy" else "SendOnly"
    text = await ews(
        env,
        f'<m:CreateItem MessageDisposition="{disposition}"><m:Items>'
        f'<t:AcceptItem><t:ReferenceItemId Id="{invitation.item_id}"/></t:AcceptItem>'
        "</m:Items></m:CreateItem>",
    )
    assert codes(text) == ["NoError"], text[:400]


@pytest.mark.parametrize("how", ["eas", "ews", "ews copy"])
async def test_an_answer_with_no_comment_to_a_place_of_any_length_is_composed_off_the_lock(
    env: sc.Env, how: str
) -> None:
    """Alice accepts an invitation whose LOCATION is 700 000 characters and writes nothing: the
    REPLY is made of the title and the place alone, which its organizer chose, and nothing bounds
    them. The read step of the command sees them large (``meetings.LARGE_REPLY_FACTS``) and has
    the REPLY prepared before the transaction, as a REPLY with a comment is, whether
    the answer files a copy of it (EWS SendAndSaveCopy) or not (EAS; EWS SendOnly): nothing is
    composed or parsed under the write lock, the organizer is relayed one REPLY by the time the
    answer is given, and the copy is in Sent Items. (Fails on 2fee556: composed in the
    transaction.)"""
    invitation = _a_big_invitation(env, (CAROL, "Carol"), place=BIG)
    with lock_probe() as probe:
        await _answer_with_no_comment(env, invitation, how)
    probe.assert_nothing_inside_lock()
    assert [op for op in probe.serializations() if not op.in_write_transaction]
    (sent,) = [r for r in queue(env) if r.state == "queued"]
    assert ical_of(sent.mime)["METHOD"] == "REPLY" and sent.to == [CAROL]
    assert composing(env) == []
    filed = folder_items(env, ALICE, SpecialFolder.SENT)
    assert len(filed) == (1 if how == "ews copy" else 0)


async def test_a_crash_after_an_answer_delays_the_reply_and_it_is_sent_once(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer committed, with the REPLY recorded as the facts it says (the title, the place and
    the comment: the invitation may leave the Inbox in the same transaction) and the process
    stopped: the next pass composes the REPLY and the organizer is sent one, not two by a second
    pass. (Fails on 2fee556: nothing is recorded.)"""
    invitation = _a_big_invitation(env, (CAROL, "Carol"), place=2000, title="The title")
    with nobody_composes(monkeypatch):
        await _answer_with_no_comment(env, invitation, "ews")
    (row,) = composing(env)
    spec = json.loads(row.spec or "")
    assert spec["action"] == "meetingReply" and spec["recipients"] == [CAROL]
    assert spec["detail"]["comment"] == "" and spec["detail"]["facts"]["summary"] == "The title"
    sink = Sink()
    await relay_pass(env, sink)
    await relay_pass(env, sink)
    assert [(f, to) for f, to, _ in sink.sent] == [(ALICE, [CAROL])]
    assert ical_of(sink.sent[0][2])["METHOD"] == "REPLY" and not composing(env)


async def test_a_delegates_copy_is_the_deliverys_reading_stored_again_and_nothing_composed(
    env: sc.Env,
) -> None:
    """A meeting REQUEST of 700 000 characters delivered to Alice, who has two delegates that are
    sent copies of her meeting messages: each copy is stored from the delivery's own reading, the
    message is read once for all three, and nothing is composed, parsed or serialized under the
    write lock. (Passes on 2fee556: a delegate's copy was never composed.)"""
    with session_scope(env.factory) as session:
        owner = sc.mailbox_of(session, ALICE)
        for address in (BOB, DORA):
            grantee = user_by_address(session, address)
            assert grantee is not None
            set_delegate(session, owner, grantee, receive_copies_of_meeting_messages=True)
    carol = imip.Party(email=CAROL, name="Carol")
    alice = imip.Party(email=ALICE, name="Alice")
    vcalendar = imip.build_vcalendar(
        uid="delegated-1",
        dtstamp="20261101T080000Z",
        dtstart="20260713T080000Z",
        dtend="20260713T083000Z",
        summary="Planning",
        organizer=carol,
        attendees=[alice],
        location="Room 1",
        description=long_text(BIG),
        method="REQUEST",
        sequence=0,
    )
    raw = imip.build_meeting_email(
        organizer=carol,
        attendees=[alice],
        subject="Planning",
        vcalendar=vcalendar,
        method="REQUEST",
    )
    with lock_probe() as probe:
        await smtp_in(env, raw, mail_from=CAROL)
    probe.assert_nothing_inside_lock()
    probe.assert_whole_parses(1)
    assert len(meeting_messages(env, BOB)) == 1 and len(meeting_messages(env, DORA)) == 1
    assert queue(env) == []


@pytest.mark.parametrize("organizer", [(CAROL, "Carol"), (BOB, "Bob")], ids=["remote", "local"])
async def test_a_new_time_proposal_with_a_place_of_any_length_is_composed_after_the_commit(
    env: sc.Env, organizer: tuple[str, str]
) -> None:
    """ProposeNewTime on an invitation whose LOCATION is 700 000 characters (its organizer chose
    it, and nothing shortened it when it came in): the COUNTER is composed after the transaction
    that records the proposal, and the organizer is sent it (a local one has it in his Inbox, a
    remote one is queued). (Fails on 2fee556: composed, read and stored inside the transaction.)"""
    invitation = _a_big_invitation(env, organizer, place=BIG)
    with lock_probe() as probe:
        assert codes(await ews(env, _propose(invitation.item_id))) == ["NoError"]
    probe.assert_nothing_inside_lock()
    assert [op for op in probe.serializations() if not op.in_write_transaction]
    if organizer[0] == BOB:
        (counter,) = meeting_messages(env, BOB)
        assert ical_of(counter.mime)["METHOD"] == "COUNTER"
    else:
        (sent,) = [r for r in queue(env) if r.state == "queued"]
        assert ical_of(sent.mime)["METHOD"] == "COUNTER" and sent.to == [CAROL]


async def test_a_crash_after_a_new_time_proposal_delays_the_counter_and_it_is_sent_once(
    env: sc.Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proposal's row says what the COUNTER says (the invitation leaves the Inbox in the same
    transaction, so it is not read again): the pass that finds it after a crash composes it, and
    the organizer is sent one. (Fails on 2fee556: nothing is recorded.)"""
    invitation = _a_big_invitation(env, (CAROL, "Carol"), place=2000, title="The title")
    with nobody_composes(monkeypatch):
        assert codes(await ews(env, _propose(invitation.item_id))) == ["NoError"]
    (row,) = composing(env)
    spec = json.loads(row.spec or "")
    assert spec["action"] == "meetingCounter" and spec["recipients"] == [CAROL]
    facts = spec["detail"]["facts"]
    assert facts["summary"] == "The title" and len(facts["location"]) == 2000
    assert "comment" not in spec["detail"], "a COUNTER has no comment; a REPLY has one"
    sink = Sink()
    await relay_pass(env, sink)
    await relay_pass(env, sink)
    assert [(f, to) for f, to, _ in sink.sent] == [(ALICE, [CAROL])]
    assert ical_of(sink.sent[0][2])["METHOD"] == "COUNTER"
    assert not composing(env)


def test_every_producer_of_an_outbound_row_is_accounted_for() -> None:
    """Outside ``pendingsend`` (which records the rows a send waits in), the code makes outbound
    rows in these places and no others: a new one has to be classified here -- composed after a
    commit, or from content with a small bound -- before it is added to the list. The inventory
    above says what each is. (Passes on 2fee556: the places are the same.)"""
    import ast

    source = Path(meetings.__file__).parent
    found: dict[str, int] = {}
    for path in sorted(source.rglob("*.py")):
        if path.name == "pendingsend.py":
            continue
        count = sum(
            1
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Call)
            and getattr(node.func, "id", getattr(node.func, "attr", "")) == "OutboundMessage"
        )
        if count:
            found[str(path.relative_to(source))] = count
    assert found == {
        "meetings.py": 2,  # a REQUEST / CANCEL for remote attendees; a REPLY / COUNTER
        "oof.py": 1,  # an OOF reply to an external sender
        # a held ("send later") message's row: no content of its own (the message is the Outbox
        # item), in the state ``scheduled`` that the relay never reads; the hold is bounded in
        # count and bytes, and the send at its time is a send like any other (prepare_send)
        "scheduledsend.py": 1,
        "smtp/inbound.py": 1,  # the SRS relay of a bounce
        "smtp/submission.py": 1,  # a client's send
    }
