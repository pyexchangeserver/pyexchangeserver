"""Two devices on one server: an iPhone speaking EAS and a Mac speaking EWS.

A scenario is "act on device A, let it sync, assert what device
B sees". This module is that vocabulary, so a scenario test reads like the catalogue row::

    async def test_m06_iphone_marks_mail_read(world):
        await world.deliver_mail("Hello")
        (mail,) = await world.iphone.sync("Inbox")      # the phone downloads it
        await world.iphone.set_read("Inbox", mail.server_id, True)
        assert (await world.mac.items("inbox"))[0].is_read   # the Mac's EWS sees it

* :class:`IPhone` -- EAS 16.1 as iOS sends it (``tests/support/apple_clients.py``): Provision,
FolderSync,
  multi-collection priming, then single-collection Syncs. It keeps what a phone keeps: the SyncKey
  of each collection and a local copy of every item it has been told about (``view``), updated by
  every Sync the way a device would -- so "what the phone shows" is ``iphone.view("Inbox")``.
* :class:`Mac` -- EWS as macOS Mail speaks it (``RequestServerVersion Exchange2007_SP1``). The Mac
  is stateless: it asks (FindItem/GetItem), it does not mirror, so each call is "what the Mac would
  show right now".
* :class:`World` -- the shared server plus both devices and the "outside world"
  (:meth:`deliver_mail` stands in for SMTP, the catalogue's ``SRV inject``).

Nothing here is a mock: both devices go through real HTTP to the real handlers, and every response
is schema-validated by the suite-wide hook like any other test's.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import re
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email import message_from_bytes
from email.message import Message
from email.policy import default as default_policy
from pathlib import Path
from xml.etree.ElementTree import Element as XmlElement

from aiohttp import ClientResponse
from aiohttp.test_utils import TestClient
from lxml import html as lxml_html
from sqlalchemy import select

import schema_validation
from apple_clients import (
    EAS_KIND,
    SyncCollection,
    iphone_eas,
    mac_ews,
    provision_ack,
    provision_phase1,
    sync_request,
)
from inprocess_server import Account, InProcessServer
from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.content.wintz import decode_timezone_blob, local_compact, utc_from_local
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH
from pyexchangeserver.rspamd import RspamdClient
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    UserAddress,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from replay.fixtures import apply_fixture

DEFAULT_ADDRESS = "user-a@example.org"
#: The catalogue's second local person (``user-b``), provisioned by ``start_world(also=...)``.
SECOND_ADDRESS = "user-b@example.org"
DEFAULT_MAIL_DATE = "Tue, 21 Jul 2026 09:30:00 +0000"
#: The five collections an iPhone syncs, by the name it shows.
IPHONE_FOLDERS = ("Inbox", "Calendar", "Contacts", "Tasks", "Notes")


class ScenarioError(AssertionError):
    """The server answered in a way no scenario can continue from."""


# --------------------------------------------------------------------------- #
# iPhone (EAS)
# --------------------------------------------------------------------------- #


@dataclass
class EasItem:
    """An item as the phone holds it: its ServerId and the leaf fields of its ApplicationData.

    ``fields`` keeps the FIRST value of a repeated leaf (the first attendee's Email); ``data`` is
    the last ApplicationData the server sent, for what needs the structure (every attendee)."""

    server_id: str
    fields: dict[str, str] = field(default_factory=dict)
    data: Element | None = None

    @property
    def subject(self) -> str | None:
        return self.fields.get("Subject")

    def get(self, tag: str) -> str | None:
        return self.fields.get(tag)

    def exception(self, instance_id: str) -> dict[str, str] | None:
        """The leaf fields of the series' Exception for ``instance_id`` (None: there is none)."""
        holder = self.data.find("Exceptions") if self.data is not None else None
        for node in holder.children if holder is not None else []:
            instance = node.find("InstanceId")
            if instance is not None and instance.text == instance_id:
                return _leaves(node, {})
        return None

    def deleted_occurrences(self) -> list[str]:
        """The InstanceIds of the occurrences the server says are gone from this series."""
        holder = self.data.find("Exceptions") if self.data is not None else None
        gone: list[str] = []
        for exception in holder.children if holder is not None else []:
            instance = exception.find("InstanceId")
            deleted = exception.find("Deleted")
            if instance is not None and instance.text and deleted is not None:
                gone.append(instance.text)
        return gone

    def attendee_statuses(self) -> dict[str, str | None]:
        """Attendee address -> the AttendeeStatus the server sent for them (None: none sent)."""
        holder = self.data.find("Attendees") if self.data is not None else None
        statuses: dict[str, str | None] = {}
        for person in holder.children if holder is not None else []:
            email = person.find("Email")
            status = person.find("AttendeeStatus")
            if email is not None and email.text:
                statuses[email.text] = status.text if status is not None else None
        return statuses


@dataclass
class SyncResult:
    """What one Sync told the phone."""

    added: list[EasItem] = field(default_factory=list)
    changed: list[EasItem] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    #: ClientId -> ServerId of the Adds this phone sent in the same request.
    created: dict[str, str] = field(default_factory=dict)
    #: ClientId -> FileReference of the draft attachments this phone sent in the same request
    #: (``Responses > Add|Change > ApplicationData > Attachments``, [MS-ASEMAIL] 4.4).
    attachments: dict[str, str] = field(default_factory=dict)

    def __iter__(self) -> Iterator[EasItem]:
        """``(mail,) = await iphone.sync("Inbox")`` unpacks the added items."""
        return iter(self.added)


def _text(element: Element | None, what: str) -> str:
    if element is None or element.text is None:
        raise ScenarioError(f"response has no {what}")
    return element.text


def _leaves(element: Element, into: dict[str, str]) -> dict[str, str]:
    for child in element.children:
        if child.children:
            _leaves(child, into)
        elif child.text is not None:
            into.setdefault(child.tag, child.text)
    return into


def _app_data(tags: dict[str, tuple[str, str]]) -> Element:
    """``{"Subject": ("Tasks", "x")}`` -> an ApplicationData element."""
    data = Element("AirSync", "ApplicationData")
    for tag, (namespace, value) in tags.items():
        data.add(Element(namespace, tag, text=value))
    return data


def reminder(title: str, *, importance: str = "1") -> Element:
    """What iOS Reminders sends for a new reminder: Tasks:Subject, Importance, not complete."""
    return _app_data(
        {
            "Subject": ("Tasks", title),
            "Importance": ("Tasks", importance),
            "Complete": ("Tasks", "0"),
        }
    )


def contact(first: str, last: str, email: str | None = None) -> Element:
    fields = {"FirstName": ("Contacts", first), "LastName": ("Contacts", last)}
    if email is not None:
        fields["Email1Address"] = ("Contacts", email)
    return _app_data(fields)


def weekly_occurrences_utc(timezone_blob: str, start_utc: str, weeks: int) -> list[str]:
    """What an EAS client does with a weekly Recurrence: keep the local time of day the first
    occurrence has in the item's TimeZone, step by calendar weeks, convert each back to UTC.

    The oracle for "wall-clock correct after DST" (catalogue C10): a UTC blob gives a constant
    UTC time of day; a London blob gives 09:00Z in summer and 10:00Z after 25 Oct.
    """
    rules = decode_timezone_blob(timezone_blob)
    first_local = datetime.strptime(local_compact(start_utc, rules), "%Y%m%dT%H%M%S")
    return [
        utc_from_local((first_local + timedelta(weeks=week)).strftime("%Y%m%dT%H%M%S"), rules)
        for week in range(weeks)
    ]


def event(subject: str, start: str, end: str, *, uid: str) -> Element:
    """A personal one-off event (compact UTC times, ``20260727T090000Z``)."""
    return _app_data(
        {
            "Subject": ("Calendar", subject),
            "StartTime": ("Calendar", start),
            "EndTime": ("Calendar", end),
            "AllDayEvent": ("Calendar", "0"),
            "BusyStatus": ("Calendar", "2"),
            "UID": ("Calendar", uid),
        }
    )


def meeting(
    subject: str,
    start: str,
    end: str,
    *,
    attendees: Sequence[str] = (),
    location: str | None = None,
    notes: str | None = None,
    reminder: str | None = None,
    busy: str = "2",
    timezone: str | None = None,
    weekly: bool = False,
) -> Element:
    """A meeting as iOS 16.x sends it: a full item with a STRUCTURED location and Attendees.

    Both a new meeting and every Change of it look like this (the whole item is resent); the
    server mails the attendees only for what they could see differ."""
    data = Element("AirSync", "ApplicationData")
    if timezone is not None:
        data.add(Element("Calendar", "Timezone", text=timezone))
    for tag, value in (
        ("AllDayEvent", "0"),
        ("BusyStatus", busy),
        ("Subject", subject),
        ("StartTime", start),
        ("EndTime", end),
        ("Sensitivity", "0"),
    ):
        data.add(Element("Calendar", tag, text=value))
    if reminder is not None:
        data.add(Element("Calendar", "Reminder", text=reminder))
    if location is not None:
        data.add(Element("AirSyncBase", "Location")).add(
            Element("AirSyncBase", "DisplayName", text=location)
        )
    if notes is not None:
        body = data.add(Element("AirSyncBase", "Body"))
        body.add(Element("AirSyncBase", "Type", text="1"))
        body.add(Element("AirSyncBase", "Data", text=notes))
    if weekly:
        recurrence = data.add(Element("Calendar", "Recurrence"))
        for tag, value in (("Type", "1"), ("Interval", "1"), ("DayOfWeek", "2")):  # Mondays
            recurrence.add(Element("Calendar", tag, text=value))
    if attendees:
        people = data.add(Element("Calendar", "Attendees"))
        for address in attendees:
            person = people.add(Element("Calendar", "Attendee"))
            person.add(Element("Calendar", "Email", text=address))
            person.add(Element("Calendar", "Name", text=address.split("@")[0]))
            person.add(Element("Calendar", "AttendeeType", text="1"))
    return data


@dataclass
class OccurrenceEdit:
    """A 16.x one-occurrence Change, as [MS-ASAIRS] 2.2.2.25 words it: ``airsyncbase:InstanceId``
    "is a child element of the airsync:Change element", beside the ServerId, while the
    ApplicationData holds just the changed Calendar fields. (This helper used to put
    the InstanceId INSIDE the ApplicationData -- the one placement the server read -- so no test
    could see the server ignore the real one.) :meth:`IPhone.change` sends it in the right place."""

    instance_id: str
    data: Element


def occurrence_edit(instance_id: str, **fields: str) -> OccurrenceEdit:
    """A 16.x one-occurrence Change: the InstanceId plus the changed Calendar fields."""
    data = Element("AirSync", "ApplicationData")
    for tag, value in fields.items():
        data.add(Element("Calendar", tag, text=value))
    return OccurrenceEdit(instance_id, data)


def draft(
    subject: str,
    body: str,
    *,
    to: str = "Carol Example <carol@remote.example>",
    attachments: Sequence[Element] = (),
) -> Element:
    """A mail draft as iOS 16.x saves it into Drafts: a full snapshot (To, Subject, plain Body),
    plus an ``airsyncbase:Attachments`` holding the given :func:`attachment` /
    :func:`attachment_removal` edits. Every save of the draft, first or later, looks like this."""
    data = Element("AirSync", "ApplicationData")
    data.add(Element("Email", "To", text=to))
    data.add(Element("Email", "Subject", text=subject))
    holder = data.add(Element("AirSyncBase", "Body"))
    holder.add(Element("AirSyncBase", "Type", text="1"))
    holder.add(Element("AirSyncBase", "Data", text=body))
    if attachments:
        container = data.add(Element("AirSyncBase", "Attachments"))
        for edit in attachments:
            container.add(edit)
    return data


def attachment(
    client_id: str,
    name: str,
    content: bytes,
    *,
    content_type: str = "application/octet-stream",
    content_id: str | None = None,
) -> Element:
    """One attachment the phone adds to a draft (``airsyncbase:Add``): its own ClientId, the bytes
    as WBXML OPAQUE and a ContentType. With a ``content_id`` it is an inline image (IsInline)."""
    add = Element("AirSyncBase", "Add")
    add.add(Element("AirSyncBase", "ClientId", text=client_id))
    add.add(Element("AirSyncBase", "Method", text="1"))
    add.add(Element("AirSyncBase", "ContentType", text=content_type))
    if content_id is not None:
        add.add(Element("AirSyncBase", "ContentId", text=content_id))
    add.add(Element("AirSyncBase", "Content", data=content))
    add.add(Element("AirSyncBase", "DisplayName", text=name))
    if content_id is not None:
        add.add(Element("AirSyncBase", "IsInline", text="1"))
    return add


def attachment_removal(file_reference: str) -> Element:
    """The phone removes an attachment it was given a FileReference for (``airsyncbase:Delete``)."""
    delete = Element("AirSyncBase", "Delete")
    delete.add(Element("AirSyncBase", "FileReference", text=file_reference))
    return delete


#: Where Microsoft's vendored ``SyncResponse.xsd`` is behind [MS-ASCMD] 2.2.3.24: the prose lets a
#: Sync ``Responses > Change`` carry an ``ApplicationData`` from protocol 16.0 (it is how the server
#: answers a Change that added an attachment, and "the client only receives responses for ...
#: successful changes that include an attachment being added"), but the XSD's Responses/Change is
#: only Class?, ServerId, InstanceId?, Status (Responses/Add does have ApplicationData).
CHANGE_ACK_XSD_PATH = "Sync/Collections/Collection/Responses/Change/ApplicationData"


def accept_change_ack_xsd_gap() -> None:
    """Consume exactly that one violation (and nothing else) from the running test's schema
    violations, after checking it was raised. Every other violation the test's responses carried
    still fails it at teardown -- unlike ``@pytest.mark.no_schema_validation``."""
    pending = schema_validation.HOOK.pending
    assert any(v.path == CHANGE_ACK_XSD_PATH for v in pending), (
        "expected the vendored XSD to reject Responses/Change/ApplicationData"
    )
    pending[:] = [v for v in pending if v.path != CHANGE_ACK_XSD_PATH]


class IPhone:
    """An iPhone's EAS session. Start it with :meth:`bring_up`."""

    def __init__(self, eas: EasClient) -> None:
        self.eas = eas
        #: DisplayName -> CollectionId, from FolderSync ("Inbox", "Calendar", "Archive", ...).
        self.folders: dict[str, str] = {}
        self._hierarchy_key = "0"
        self._keys: dict[str, str] = {}
        self._view: dict[str, dict[str, EasItem]] = {}
        self._client_ids = itertools.count(1)
        #: ClientId -> FileReference of every draft attachment this phone has had acknowledged.
        self.attachment_refs: dict[str, str] = {}

    # -- bring-up ---------------------------------------------------------------------------

    async def bring_up(self) -> None:
        """Add the account: Provision (two phases), FolderSync, prime the five collections."""
        await self.eas.options()
        first = await self.eas.send("Provision", provision_phase1())
        temporary = _text(_path(first, "Policies", "Policy", "PolicyKey"), "PolicyKey")
        final = await self.eas.send("Provision", provision_ack(temporary))
        self.eas.policy_key = int(
            _text(_path(final, "Policies", "Policy", "PolicyKey"), "PolicyKey")
        )
        await self.refresh_folders()
        priming = [
            SyncCollection(self.folders[name], "0", EAS_KIND[name.lower()])
            for name in IPHONE_FOLDERS
        ]
        response = await self.eas.send("Sync", sync_request(priming))
        self._absorb(response)
        for name in IPHONE_FOLDERS:  # the first real Sync of each: download what is there
            await self.sync(name)

    async def refresh_folders(self) -> None:
        """FolderSync with the stored key: learn folders added/renamed/removed since."""
        response = await self.eas.folder_sync(self._hierarchy_key)
        status = _text(response.find("Status"), "FolderSync Status")
        if status != "1":
            raise ScenarioError(f"FolderSync answered Status {status}")
        self._hierarchy_key = _text(response.find("SyncKey"), "FolderSync SyncKey")
        changes = response.find("Changes")
        for change in changes.children if changes is not None else []:
            if change.tag in ("Add", "Update"):
                self.folders[_text(change.find("DisplayName"), "DisplayName")] = _text(
                    change.find("ServerId"), "ServerId"
                )
            elif change.tag == "Delete":
                gone = _text(change.find("ServerId"), "ServerId")
                self.folders = {n: i for n, i in self.folders.items() if i != gone}

    # -- syncing ----------------------------------------------------------------------------

    def folder_id(self, folder: str) -> str:
        try:
            return self.folders[folder]
        except KeyError:
            raise ScenarioError(
                f"the phone has no folder {folder!r}: {sorted(self.folders)}"
            ) from None

    def view(self, folder: str) -> list[EasItem]:
        """The items the phone currently holds for ``folder``."""
        return list(self._view.get(self.folder_id(folder), {}).values())

    async def sync(self, folder: str, commands: Element | None = None) -> SyncResult:
        """One Sync of ``folder`` (priming it first if the phone has never synced it)."""
        collection_id = self.folder_id(folder)
        kind = EAS_KIND.get(folder.lower(), "Email")
        if collection_id not in self._keys:
            self._absorb(
                await self.eas.send(
                    "Sync", sync_request([SyncCollection(collection_id, "0", kind)])
                )
            )
        request = sync_request(
            [SyncCollection(collection_id, self._keys[collection_id], kind, commands=commands)]
        )
        return self._absorb(await self.eas.send("Sync", request))

    def hold_ping(self, *folders: str, heartbeat: int = 30) -> asyncio.Task[Element]:
        """A Ping over ``folders`` (by the name the phone shows) held open, as the phone keeps
        one: a task that finishes when the server answers (Status 2: something changed)."""
        kinds = [(self.folder_id(name), EAS_KIND.get(name.lower(), "Email")) for name in folders]
        return asyncio.create_task(self.eas.ping(*kinds, heartbeat=heartbeat))

    async def resync(self, folder: str) -> SyncResult:
        """Start ``folder`` over from SyncKey 0, as a re-added account or a Status 3 resync does:
        the phone forgets its copy and the server sends everything it holds again.

        The server does not send back an item the phone has just changed -- unless it did more to
        it than the phone asked (the attendees' answers going back to "not responded", an event
        taking on its meeting identity, a repeating reminder moving to its next date): those are
        echoed on the phone's NEXT Sync (``eas/echo.py``), so a plain ``sync`` shows them."""
        collection_id = self.folder_id(folder)
        self._keys.pop(collection_id, None)
        self._view[collection_id] = {}
        return await self.sync(folder)

    def _absorb(self, response: Element | None) -> SyncResult:
        """Apply a Sync response to the phone's keys and local copy; report what changed."""
        result = SyncResult()
        holder = response.find("Collections") if response is not None else None
        for collection in holder.children if holder is not None else []:
            if collection.tag != "Collection":
                continue
            collection_id = _text(collection.find("CollectionId"), "CollectionId")
            status = _text(collection.find("Status"), "Collection Status")
            if status != "1":
                raise ScenarioError(f"Sync of collection {collection_id} answered Status {status}")
            self._keys[collection_id] = _text(collection.find("SyncKey"), "SyncKey")
            local = self._view.setdefault(collection_id, {})
            commands = collection.find("Commands")
            for command in commands.children if commands is not None else []:
                server_id = _text(command.find("ServerId"), "ServerId")
                if command.tag in ("Delete", "SoftDelete"):
                    local.pop(server_id, None)
                    result.deleted.append(server_id)
                    continue
                data = command.find("ApplicationData")
                fields = _leaves(data, {}) if data is not None else {}
                if command.tag == "Add":
                    local[server_id] = EasItem(server_id, fields, data)
                    result.added.append(local[server_id])
                elif command.tag == "Change":
                    item = local.setdefault(server_id, EasItem(server_id))
                    item.fields.update(fields)
                    item.data = data
                    result.changed.append(item)
            responses = collection.find("Responses")
            for answer in responses.children if responses is not None else []:
                if answer.tag == "Add" and _text(answer.find("Status"), "Add Status") == "1":
                    result.created[_text(answer.find("ClientId"), "ClientId")] = _text(
                        answer.find("ServerId"), "ServerId"
                    )
                if answer.tag in ("Add", "Change"):
                    result.attachments.update(_acknowledged_attachments(answer))
        self.attachment_refs.update(result.attachments)
        return result

    # -- acting -----------------------------------------------------------------------------

    async def add(self, folder: str, data: Element) -> str:
        """Create an item (a new reminder, contact, event, note); returns its ServerId."""
        client_id = f"phone-{next(self._client_ids)}"
        commands = Element("AirSync", "Commands")
        add = commands.add(Element("AirSync", "Add"))
        add.add(Element("AirSync", "ClientId", text=client_id))
        add.add(data)
        result = await self.sync(folder, commands)
        if client_id not in result.created:
            raise ScenarioError(f"the server did not accept the new item: {result}")
        server_id = result.created[client_id]
        self._view[self.folder_id(folder)][server_id] = EasItem(server_id, _leaves(data, {}))
        return server_id

    async def change(
        self, folder: str, server_id: str, data: Element | OccurrenceEdit
    ) -> SyncResult:
        commands = Element("AirSync", "Commands")
        change = commands.add(Element("AirSync", "Change"))
        change.add(Element("AirSync", "ServerId", text=server_id))
        if isinstance(data, OccurrenceEdit):
            change.add(Element("AirSyncBase", "InstanceId", text=data.instance_id))
            data = data.data
        change.add(data)
        return await self.sync(folder, commands)

    async def set_read(self, folder: str, server_id: str, read: bool) -> SyncResult:
        """Mark a mail read/unread -- iOS sends a Change carrying only ``Email:Read``."""
        data = Element("AirSync", "ApplicationData")
        data.add(Element("Email", "Read", text="1" if read else "0"))
        return await self.change(folder, server_id, data)

    async def fetch_attachment(self, file_reference: str) -> bytes:
        """ItemOperations Fetch of an attachment by the FileReference the server gave: its bytes."""
        fetch = await self.eas.fetch_attachment(file_reference)
        status = _text(fetch.find("Status"), "Fetch Status")
        if status != "1":
            raise ScenarioError(f"fetching attachment {file_reference!r} answered Status {status}")
        data = _text(_path(fetch, "Properties", "Data"), "attachment Data")
        return base64.b64decode(data)

    async def delete(
        self, folder: str, server_id: str, *, instance_id: str | None = None
    ) -> SyncResult:
        """Delete an item; with ``instance_id`` (16.x) just that occurrence of a series."""
        commands = Element("AirSync", "Commands")
        delete = commands.add(Element("AirSync", "Delete"))
        delete.add(Element("AirSync", "ServerId", text=server_id))
        if instance_id is not None:
            delete.add(Element("AirSyncBase", "InstanceId", text=instance_id))
        result = await self.sync(folder, commands)
        if instance_id is None:
            self._view[self.folder_id(folder)].pop(server_id, None)
        return result

    async def respond(
        self,
        server_id: str,
        response: int,
        *,
        folder: str = "Inbox",
        instance_id: str | None = None,
    ) -> dict[str, str]:
        """Accept (1) / tentatively accept (2) / decline (3) the meeting request ``server_id``,
        the way iOS does: UserResponse, CollectionId, RequestId and NOTHING else.

        ``instance_id`` (16.x) answers one occurrence of a recurring invite. Returns the
        ``Result`` children by tag (``Status``, ``CalendarId``, ``InstanceId``...)."""
        request = Element("MeetingResponse", "MeetingResponse")
        entry = request.add(Element("MeetingResponse", "Request"))
        entry.add(Element("MeetingResponse", "UserResponse", text=str(response)))
        entry.add(Element("MeetingResponse", "CollectionId", text=self.folder_id(folder)))
        entry.add(Element("MeetingResponse", "RequestId", text=server_id))
        if instance_id is not None:
            entry.add(Element("MeetingResponse", "InstanceId", text=instance_id))
        answer = await self.eas.send("MeetingResponse", request)
        result = answer.find("Result") if answer is not None else None
        if result is None:
            raise ScenarioError("MeetingResponse answered without a Result")
        return {child.tag: child.text or "" for child in result.children}

    async def move(self, server_id: str, source: str, destination: str) -> str:
        """MoveItems; returns the item's new ServerId (its new folder lists it at the next Sync)."""
        request = Element("Move", "MoveItems")
        move = request.add(Element("Move", "Move"))
        move.add(Element("Move", "SrcMsgId", text=server_id))
        move.add(Element("Move", "SrcFldId", text=self.folder_id(source)))
        move.add(Element("Move", "DstFldId", text=self.folder_id(destination)))
        response = await self.eas.send("MoveItems", request)
        answer = response.find("Response") if response is not None else None
        if answer is None or _text(answer.find("Status"), "Move Status") != "3":
            raise ScenarioError(f"MoveItems failed: {answer}")
        self._view.get(self.folder_id(source), {}).pop(server_id, None)
        return _text(answer.find("DstMsgId"), "DstMsgId")


def _acknowledged_attachments(answer: Element) -> dict[str, str]:
    """ClientId -> FileReference from a Responses Add/Change's ApplicationData > Attachments."""
    holder = _path(answer, "ApplicationData", "Attachments")
    acknowledged: dict[str, str] = {}
    for node in holder.children if holder is not None else []:
        if node.tag == "Attachment":
            acknowledged[_text(node.find("ClientId"), "ClientId")] = _text(
                node.find("FileReference"), "FileReference"
            )
    return acknowledged


def _path(element: Element | None, *tags: str) -> Element | None:
    node = element
    for tag in tags:
        node = node.find(tag) if node is not None else None
    return node


# --------------------------------------------------------------------------- #
# Mac (EWS)
# --------------------------------------------------------------------------- #


@dataclass
class EwsAttachment:
    """A file attachment as the Mac reads it (GetItem lists it, GetAttachment returns the bytes)."""

    name: str
    content_type: str
    is_inline: bool
    content_id: str | None
    content: bytes


@dataclass
class EwsItem:
    """An item as the Mac reads it: ids, class, and the direct leaf children of the item element."""

    item_id: str
    change_key: str
    item_class: str
    fields: dict[str, str]
    node: XmlElement

    @property
    def subject(self) -> str | None:
        return self.fields.get("Subject")

    @property
    def is_read(self) -> bool:
        return self.fields.get("IsRead") == "true"

    def deleted_occurrences(self) -> list[str]:
        """The start times (xs:dateTime) of the occurrences removed from this series."""
        return [
            start.text or ""
            for start in self.node.findall(
                f"{{{NS_T}}}DeletedOccurrences/{{{NS_T}}}DeletedOccurrence/{{{NS_T}}}Start"
            )
        ]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _ews_item(node: XmlElement) -> EwsItem:
    item_id = node.find(f"{{{NS_T}}}ItemId")
    if item_id is None:
        raise ScenarioError(f"item without an ItemId: {_local(node.tag)}")
    fields = {_local(c.tag): c.text or "" for c in node if len(c) == 0}
    return EwsItem(
        item_id=item_id.get("Id") or "",
        change_key=item_id.get("ChangeKey") or "",
        item_class=fields.get("ItemClass", ""),
        fields=fields,
        node=node,
    )


def _success(messages: list[XmlElement], what: str) -> list[XmlElement]:
    for message in messages:
        if message.get("ResponseClass") != "Success":
            code = message.findtext(f"{{{NS_M}}}ResponseCode")
            raise ScenarioError(f"EWS {what} failed: {code}")
    return messages


class Mac:
    """macOS Mail/Calendar/Reminders over EWS."""

    def __init__(self, ews: EwsClient) -> None:
        self.ews = ews
        self._folder_ids: dict[str, str] = {}

    async def folder(self, name: str) -> str:
        """A folder reference for EwsClient: a distinguished name (``inbox``, ``tasks``, ...) is
        used as is; anything else is looked up by display name under the mailbox root."""
        if name.islower():
            return name
        if name not in self._folder_ids:
            await self._refresh_folders()
        try:
            return self._folder_ids[name]
        except KeyError:
            raise ScenarioError(
                f"the Mac sees no folder {name!r}: {sorted(self._folder_ids)}"
            ) from None

    async def _refresh_folders(self) -> None:
        messages = _success(await self.ews.find_folder("msgfolderroot", "Deep"), "FindFolder")
        for message in messages:
            for folder in message.iter():
                identifier = folder.find(f"{{{NS_T}}}FolderId")
                display = folder.find(f"{{{NS_T}}}DisplayName")
                if identifier is not None and display is not None:
                    self._folder_ids[display.text or ""] = identifier.get("Id") or ""

    async def create_folder(self, name: str) -> str:
        messages = _success(await self.ews.create_folder("msgfolderroot", name), "CreateFolder")
        identifier = messages[0].find(f".//{{{NS_T}}}FolderId")
        assert identifier is not None
        self._folder_ids[name] = identifier.get("Id") or ""
        return self._folder_ids[name]

    async def items(self, folder: str) -> list[EwsItem]:
        """Everything the Mac would list in ``folder`` (FindItem, all properties)."""
        reference = await self.folder(folder)
        messages = _success(await self.ews.find_item(reference, shape="AllProperties"), "FindItem")
        found: list[EwsItem] = []
        for message in messages:
            items = message.find(f".//{{{NS_T}}}Items")
            found += [_ews_item(node) for node in (items if items is not None else [])]
        return found

    async def item(self, folder: str, subject: str) -> EwsItem:
        """The one item of ``folder`` titled ``subject`` (fails if there is not exactly one)."""
        matches = [i for i in await self.items(folder) if i.subject == subject]
        if len(matches) != 1:
            raise ScenarioError(f"{len(matches)} items titled {subject!r} in {folder!r}")
        return matches[0]

    async def attachments(self, item: EwsItem) -> list[EwsAttachment]:
        """The file attachments of ``item`` as the Mac sees them: GetItem for the list, then
        GetAttachment for each one's bytes (what Mail does when the message is opened)."""
        (message,) = _success(await self.ews.get_item(item.item_id), "GetItem")
        found: list[EwsAttachment] = []
        for node in message.findall(f".//{{{NS_T}}}Attachments/{{{NS_T}}}FileAttachment"):
            identifier = node.find(f"{{{NS_T}}}AttachmentId")
            assert identifier is not None
            (fetched,) = _success(
                await self.ews.get_attachment(identifier.get("Id") or ""), "GetAttachment"
            )
            content = fetched.find(f".//{{{NS_T}}}Content")
            found.append(
                EwsAttachment(
                    name=node.findtext(f"{{{NS_T}}}Name") or "",
                    content_type=node.findtext(f"{{{NS_T}}}ContentType") or "",
                    is_inline=node.findtext(f"{{{NS_T}}}IsInline") == "true",
                    content_id=node.findtext(f"{{{NS_T}}}ContentId"),
                    content=base64.b64decode(content.text or "") if content is not None else b"",
                )
            )
        return found

    async def mark_read(self, item: EwsItem, read: bool) -> None:
        _success(
            await self.ews.update_item(item.item_id, {"message:IsRead": str(read).lower()}),
            "UpdateItem",
        )

    async def move(self, item: EwsItem, destination: str) -> str:
        """MoveItem; returns the item's new id."""
        messages = _success(
            await self.ews.move_item(item.item_id, to_folder=await self.folder(destination)),
            "MoveItem",
        )
        moved = messages[0].find(f".//{{{NS_T}}}ItemId")
        assert moved is not None
        return moved.get("Id") or ""

    async def delete(self, item: EwsItem, *, permanently: bool = True) -> None:
        kind = "HardDelete" if permanently else "MoveToDeletedItems"
        # macOS Calendar always says what becomes of the attendees when it deletes a calendar
        # item (the server refuses a DeleteItem of one that does not:
        # ErrorSendMeetingCancellationsRequired)
        cancellations = "SendToNone" if item.item_class.startswith("IPM.Appointment") else None
        _success(
            await self.ews.delete_item(
                item.item_id, delete_type=kind, send_meeting_cancellations=cancellations
            ),
            "DeleteItem",
        )

    async def create(self, element: str, fields_xml: str, *, header_xml: str = "") -> None:
        """CreateItem of a typed PIM item (``Task``, ``Contact``, ``CalendarItem``).

        ``header_xml`` adds SOAP header elements, e.g. the ``t:TimeZoneContext`` a Mac sends."""
        _success(
            await self.ews.create_pim_item(element, fields_xml, header_xml=header_xml), "CreateItem"
        )


@dataclass
class MacWatch:
    """The Mac's held ``GetStreamingEvents`` connection (how macOS Mail learns of a change at
    once). :meth:`woken` says whether an event of any folder arrived; :meth:`close` ends it."""

    response: ClientResponse
    reader: asyncio.Task[None]
    arrived: asyncio.Event

    async def woken(self, timeout: float = 5.0) -> bool:
        try:
            await asyncio.wait_for(self.arrived.wait(), timeout)
        except TimeoutError:
            return False
        return True

    def close(self) -> None:
        self.reader.cancel()
        self.response.close()


_MAC_EVENT_ELEMENTS = (
    b"CreatedEvent",
    b"ModifiedEvent",
    b"DeletedEvent",
    b"MovedEvent",
    b"NewMailEvent",
)


async def mac_watch(mac: Mac) -> MacWatch:
    """Subscribe the Mac to every folder and hold a ``GetStreamingEvents`` connection open."""
    ews = mac.ews
    subscribed = await ews.call(
        '<m:Subscribe><m:StreamingSubscriptionRequest SubscribeToAllFolders="true"><t:EventTypes>'
        "<t:EventType>CreatedEvent</t:EventType><t:EventType>ModifiedEvent</t:EventType>"
        "<t:EventType>DeletedEvent</t:EventType><t:EventType>MovedEvent</t:EventType>"
        "<t:EventType>NewMailEvent</t:EventType></t:EventTypes>"
        "</m:StreamingSubscriptionRequest></m:Subscribe>"
    )
    subscription = next(e.text for e in subscribed.iter() if e.tag.endswith("SubscriptionId"))
    body = (
        f"<m:GetStreamingEvents><m:SubscriptionIds><t:SubscriptionId>{subscription}"
        "</t:SubscriptionId></m:SubscriptionIds><m:ConnectionTimeout>1</m:ConnectionTimeout>"
        "</m:GetStreamingEvents>"
    )
    response = await ews._http.post(  # noqa: SLF001 - the Mac's own transport, held open
        ews._base_url + EWS_PATH,  # noqa: SLF001
        data=build_request_envelope(body, version=ews._version).encode("utf-8"),  # noqa: SLF001
        headers={"Authorization": ews._auth_header, "Content-Type": "text/xml"},  # noqa: SLF001
    )
    if response.status != 200:
        raise ScenarioError(f"GetStreamingEvents answered HTTP {response.status}")
    arrived = asyncio.Event()

    async def read() -> None:
        received = bytearray()
        async for chunk in response.content.iter_any():
            received.extend(chunk)
            if any(name in received for name in _MAC_EVENT_ELEMENTS):
                arrived.set()

    return MacWatch(response, asyncio.create_task(read()), arrived)


# --------------------------------------------------------------------------- #
# Browser (the web UI)
# --------------------------------------------------------------------------- #

_CSRF_META = re.compile(r'<meta name="csrf-token" content="([0-9a-f]+)">')
_FORM_TOKEN = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')


class LiveTab:
    """One open ``/live`` stream (the page's Server-Sent Events): what a tab is told."""

    def __init__(self, response: ClientResponse) -> None:
        self.response = response
        #: The watermark the stream opened with (``event: watermark``).
        self.watermark = 0

    async def frame(self, timeout: float = 5.0) -> tuple[str, str]:
        """The next frame as ``(event, data)``; a heartbeat comment is ``("heartbeat", "")``."""
        lines: list[str] = []
        while True:
            raw = await asyncio.wait_for(self.response.content.readline(), timeout)
            if raw == b"":
                raise ScenarioError("the live stream ended")
            line = raw.decode().rstrip("\n")
            if line == "":
                break
            lines.append(line)
        if all(line.startswith(":") for line in lines):
            return "heartbeat", ""
        event = next(line[7:] for line in lines if line.startswith("event: "))
        data = next(line[6:] for line in lines if line.startswith("data: "))
        return event, data

    async def changed(self, timeout: float = 5.0) -> int:
        """Wait for the next ``changed`` event; returns the watermark it carries."""
        while True:
            event, data = await self.frame(timeout)
            if event == "changed":
                return int(data)

    def close(self) -> None:
        self.response.close()


@dataclass
class Pane:
    """A live pane as the page rendered it: the URL it re-fetches when the stream says
    "changed" (it carries the watermark as ``since``) and the markup."""

    refresh_url: str
    watermark: int
    tree: lxml_html.HtmlElement

    @property
    def text(self) -> str:
        return self.tree.text_content()


class Browser:
    """The web UI, signed in as one account: a tab that GETs pages, POSTs as the page's script
    does (the CSRF token and Origin a browser sends), holds ``/live`` open and refreshes a pane
    the way ``live.js`` + htmx do (an htmx GET of the pane's own ``hx-get`` URL)."""

    def __init__(self, client: TestClient, origin: str, account: Account) -> None:
        self.client = client
        self.origin = origin
        self.account = account
        self.token = ""

    async def sign_in(self) -> Browser:
        """The real sign-in flow (form, CSRF token, POST), then read the page's CSRF token."""
        form = await (await self.client.get("/signin")).text()
        found = _FORM_TOKEN.search(form)
        assert found, "the sign-in page has no CSRF token"
        response = await self.client.post(
            "/signin",
            data={
                "csrf_token": found.group(1),
                "username": self.account.address,
                "password": self.account.password,
            },
            headers={"Origin": self.origin},
            allow_redirects=False,
        )
        if response.status != 303:
            raise ScenarioError(f"web sign-in answered HTTP {response.status}")
        page = await (await self.client.get("/")).text()
        meta = _CSRF_META.search(page)
        assert meta, "the signed-in page has no csrf-token"
        self.token = meta.group(1)
        return self

    async def get(self, path: str, *, htmx: bool = False) -> ClientResponse:
        headers = {"HX-Request": "true"} if htmx else {}
        return await self.client.get(path, headers=headers, allow_redirects=False)

    async def post(self, path: str, data: object = None, *, htmx: bool = False) -> ClientResponse:
        headers = {"Origin": self.origin, "X-CSRF-Token": self.token}
        if htmx:
            headers["HX-Request"] = "true"
        return await self.client.post(path, data=data or {}, headers=headers, allow_redirects=False)

    async def pane(self, path: str, pane_id: str) -> Pane:
        """GET a page and read the live pane ``pane_id`` out of it."""
        response = await self.get(path)
        if response.status != 200:
            raise ScenarioError(f"GET {path} answered HTTP {response.status}")
        return _pane_of(lxml_html.fromstring(await response.text()), pane_id)

    async def refresh(self, pane: Pane) -> Pane | None:
        """What the pane does on a ``changed`` event: ask its own URL. ``None`` is the ``204``
        (nothing it shows changed); otherwise the pane as re-rendered."""
        response = await self.get(pane.refresh_url, htmx=True)
        if response.status == 204:
            return None
        if response.status != 200:
            raise ScenarioError(f"pane refresh {pane.refresh_url} answered HTTP {response.status}")
        return _pane_of(lxml_html.fromstring(await response.text()), pane.tree.get("id") or "")

    async def open_live(self) -> LiveTab:
        """Open the page's ``/live`` stream and read its first frame (the watermark)."""
        response = await self.client.get("/live", headers={"Accept": "text/event-stream"})
        if response.status != 200:
            raise ScenarioError(f"/live answered HTTP {response.status}")
        tab = LiveTab(response)
        event, data = await tab.frame()
        if event != "watermark":
            raise ScenarioError(f"/live started with {event!r}")
        tab.watermark = int(data)
        return tab


def _pane_of(root: lxml_html.HtmlElement, pane_id: str) -> Pane:
    found = root.xpath(f'//*[@id="{pane_id}"][@data-live-pane]')
    if not found:
        raise ScenarioError(f"no live pane #{pane_id} in the page")
    pane = found[0]
    return Pane(pane.get("hx-get") or "", int(pane.get("data-watermark") or 0), pane)


# --------------------------------------------------------------------------- #
# The world
# --------------------------------------------------------------------------- #


@dataclass
class Mail:
    """An iMIP message the server sent (``World.relayed``) or filed (``World.inbox``)."""

    method: str
    to: list[str]
    subject: str
    ical: str
    headers: Message
    #: The SMTP envelope sender of a relayed message ("" for one filed in a local Inbox).
    envelope_from: str = ""

    def lines(self, prefix: str) -> list[str]:
        return [line for line in self.ical.split("\n") if line.startswith(prefix)]

    def line(self, prefix: str) -> str:
        (found,) = self.lines(prefix)
        return found

    @property
    def sequence(self) -> int:
        """The message's SEQUENCE. A series REQUEST repeats it on every VEVENT it carries (the
        master first, then one per edited occurrence), so the first line is the series'."""
        return int(self.lines("SEQUENCE:")[0].split(":", 1)[1])

    def attendees(self) -> list[str]:
        return [line.rsplit("mailto:", 1)[1] for line in self.lines("ATTENDEE")]


def _mail(blob: bytes, to: list[str], envelope_from: str = "") -> Mail:
    message = message_from_bytes(blob, policy=default_policy)
    part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
    text = part.get_content().replace("\r\n", "\n")
    return Mail(
        method=str(part.get_param("method")),
        to=to,
        subject=str(message["Subject"]),
        ical=re.sub(r"\n[ \t]", "", text),  # RFC 5545 unfold
        headers=message_from_bytes(blob),
        envelope_from=envelope_from,
    )


@dataclass
class World:
    """One server, one mailbox, one iPhone and one Mac signed into it."""

    server: InProcessServer
    address: str
    iphone: IPhone
    mac: Mac
    #: The same Mac account speaking a newer EWS dialect (``Exchange2013_SP1``): zone Ids and
    #: ``StartTimeZone`` definitions instead of the 2007 ``MeetingTimeZone`` the ``mac`` sends.
    mac_2013: Mac
    #: A Mac signed into each ``also`` mailbox of :func:`start_world` (a second local person).
    others: dict[str, Mac] = field(default_factory=dict)
    #: The web UI signed in as the world's account (``start_world(web=True)`` only).
    browser: Browser | None = None
    #: A browser signed into each ``also`` mailbox (``web=True`` only).
    other_browsers: dict[str, Browser] = field(default_factory=dict)
    #: An iPhone added to each ``also`` mailbox (``web=True`` only: the scenarios that answer a
    #: meeting from the second person's phone).
    other_phones: dict[str, IPhone] = field(default_factory=dict)

    def add_alias(self, alias: str, *, of: str | None = None) -> None:
        """``alias`` becomes another address of the mailbox ``of`` (default: the world's)."""
        with session_scope(self.server.factory) as session:
            user = user_by_address(session, of or self.address)
            assert user is not None
            session.add(UserAddress(user_id=user.id, address=alias))

    def relayed(self) -> list[Mail]:
        """Every iMIP message queued for the outside world (remote recipients), oldest first."""
        with session_scope(self.server.factory) as session:
            rows = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)).all()
            return [
                _mail(bytes(row.mime_blob), json.loads(row.envelope_to), row.envelope_from)
                for row in rows
            ]

    def inbox(self, address: str) -> list[Mail]:
        """The iMIP messages filed in a local mailbox's Inbox, oldest first."""
        with session_scope(self.server.factory) as session:
            user = user_by_address(session, address)
            assert user is not None
            mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
            assert mailbox is not None
            inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
            assert inbox is not None
            rows = session.scalars(
                select(Item).where(Item.folder_id == inbox.id).order_by(Item.id)
            ).all()
            return [_mail(bytes(row.mime_blob or b""), [address]) for row in rows]

    def received(self, address: str) -> list[Mail]:
        """Every iMIP message delivered to a local mailbox, oldest first: the ones still in its
        Inbox AND the requests the server retired to Deleted Items when a newer version of the
        meeting arrived -- the log of what the organizer's server sent it, which is what
        the tests that count updates are about. (:meth:`inbox` is what is waiting in the Inbox.)"""
        with session_scope(self.server.factory) as session:
            user = user_by_address(session, address)
            assert user is not None
            mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
            assert mailbox is not None
            folders = [
                folder_by_role(session, mailbox.id, role)
                for role in (SpecialFolder.INBOX, SpecialFolder.DELETED)
            ]
            rows = session.scalars(
                select(Item)
                .where(
                    Item.folder_id.in_([f.id for f in folders if f is not None]),
                    Item.message_class.startswith("IPM.Schedule.Meeting"),
                )
                .order_by(Item.id)
            ).all()
            return [_mail(bytes(row.mime_blob or b""), [address]) for row in rows]

    async def deliver_mail(
        self,
        subject: str,
        *,
        sender: str = "Carol Example <carol@remote.example>",
        body: str = "Hello from the scenario.",
        date: str = DEFAULT_MAIL_DATE,
        read: bool = False,
    ) -> None:
        """Mail arrives from the outside world (SMTP in production)."""
        spec = {
            "kind": "mail",
            "subject": subject,
            "from": sender,
            "body": body,
            "date": date,
            "read": read,
        }
        await apply_fixture(self.server, spec, self.address)

    async def deliver_invite(
        self,
        vcalendar: str,
        *,
        subject: str,
        sender: str = "carol@remote.example",
        sender_name: str = "Carol Example",
    ) -> None:
        """An iMIP invitation arrives from the outside world, carrying the given VCALENDAR
        verbatim, so a scenario controls TZID / VTIMEZONE / RRULE exactly as the sender wrote it."""
        self.deliver_ical(vcalendar, subject=subject, sender=sender, sender_name=sender_name)

    def deliver_ical(
        self,
        vcalendar: str,
        *,
        subject: str,
        sender: str,
        sender_name: str = "",
        method: str = "REQUEST",
        to: str | None = None,
        to_name: str = "",
        folder: SpecialFolder = SpecialFolder.INBOX,
    ) -> None:
        """Any iMIP message from the outside world, into ``to`` (default: the world's mailbox)."""
        recipient = to or self.address
        raw = build_meeting_email(
            organizer=Party(email=sender, name=sender_name),
            attendees=[Party(email=recipient, name=to_name)],
            subject=subject,
            vcalendar=vcalendar,
            method=method,
        )
        with session_scope(self.server.factory) as session:
            user = user_by_address(session, recipient)
            assert user is not None
            mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
            assert mailbox is not None
            deliver(session, mailbox, raw, folder_role=folder)

    def deliver_request(
        self,
        *,
        uid: str,
        summary: str = "Design review",
        start: str = "20260727T090000Z",
        end: str = "20260727T100000Z",
        location: str = "",
        description: str = "",
        sequence: int = 0,
        rrule: str | None = None,
        sender: str = "carol@remote.example",
        sender_name: str = "Carol Example",
        to: str | None = None,
        to_name: str = "",
        recurrence_id: str | None = None,
        dtstamp: str = "20260801T080000Z",
    ) -> None:
        """An organizer in the outside world sends (or re-sends, or updates) an invitation.

        The same ``uid`` with a higher ``sequence`` is an update; the same ``sequence`` again is a
        re-send. ``recurrence_id`` makes it the REQUEST for ONE occurrence of a series.
        ``dtstamp`` is when it was sent."""
        recipient = to or self.address
        vcalendar = build_vcalendar(
            uid=uid,
            dtstamp=dtstamp,
            dtstart=start,
            dtend=end,
            summary=summary,
            organizer=Party(email=sender, name=sender_name),
            attendees=[Party(email=recipient, name=to_name)],
            location=location,
            description=description,
            rrule=rrule,
            sequence=sequence,
            recurrence_id=recurrence_id,
        )
        self.deliver_ical(vcalendar, subject=summary, sender=sender, sender_name=sender_name, to=to)

    def deliver_cancel(
        self,
        *,
        uid: str,
        summary: str = "Design review",
        start: str = "20260727T090000Z",
        end: str = "20260727T100000Z",
        sequence: int = 1,
        sender: str = "carol@remote.example",
        sender_name: str = "Carol Example",
        recurrence_id: str | None = None,
        rrule: str | None = None,
        to: str | None = None,
        mail_subject: str | None = None,
        dtstamp: str = "20260801T080000Z",
    ) -> None:
        """The organizer cancels the meeting -- or, with ``recurrence_id``, ONE occurrence of it.

        ``mail_subject`` is the CANCEL mail's Subject (default "Canceled: <summary>"); the
        VEVENT's SUMMARY is ``summary`` either way."""
        recipient = to or self.address
        vcalendar = build_vcalendar(
            uid=uid,
            dtstamp=dtstamp,
            dtstart=start,
            dtend=end,
            summary=summary,
            organizer=Party(email=sender, name=sender_name),
            attendees=[Party(email=recipient)],
            method="CANCEL",
            sequence=sequence,
            rrule=rrule,
            recurrence_id=recurrence_id,
        )
        self.deliver_ical(
            vcalendar,
            subject=mail_subject if mail_subject is not None else f"Canceled: {summary}",
            sender=sender,
            sender_name=sender_name,
            method="CANCEL",
            to=to,
        )

    def deliver_reply(
        self,
        *,
        uid: str,
        attendee: str,
        partstat: str,
        start: str = "20260727T090000Z",
        end: str = "20260727T100000Z",
        recurrence_id: str | None = None,
        sequence: int = 0,
        to: str | None = None,
    ) -> None:
        """``attendee`` answers the meeting ``uid`` the way a Gmail/Outlook/Apple attendee does:
        an iMIP REPLY carrying their PARTSTAT, into the organizer's mailbox (default: ours)."""
        organizer = to or self.address
        vcalendar = build_vcalendar(
            uid=uid,
            dtstamp="20260801T080000Z",
            dtstart=start,
            dtend=end,
            summary="(reply)",
            organizer=Party(email=organizer),
            attendees=[Party(email=attendee, partstat=partstat)],
            method="REPLY",
            sequence=sequence,
            recurrence_id=recurrence_id,
        )
        self.deliver_ical(
            vcalendar,
            subject=f"{partstat.title()}: (reply)",
            sender=attendee,
            method="REPLY",
            to=organizer,
        )


@asynccontextmanager
async def start_world(
    directory: Path,
    address: str = DEFAULT_ADDRESS,
    *,
    also: Sequence[str] = (),
    rspamd: RspamdClient | None = None,
    web: bool = False,
) -> AsyncIterator[World]:
    """A fresh server with ``address`` provisioned and the iPhone already added to it.

    ``also`` provisions more local mailboxes (the catalogue's ``user-b``), each with a Mac.
    ``rspamd`` is a content spam filter the user's Junk moves are taught to (catalogue M10).
    ``web`` serves the web UI too and signs a :class:`Browser` into every mailbox (and adds an
    iPhone to each ``also`` mailbox)."""
    accounts = [Account(address), *(Account(other) for other in also)]
    async with InProcessServer(directory, accounts, rspamd=rspamd, web=web) as server:
        iphone = IPhone(iphone_eas(server, address))
        await iphone.bring_up()
        world = World(
            server,
            address,
            iphone,
            Mac(mac_ews(server, address)),
            Mac(mac_ews(server, address, version="Exchange2013_SP1")),
            {other: Mac(mac_ews(server, other)) for other in also},
        )
        if web:
            assert server.web_origin is not None
            world.browser = await Browser(
                server.web_http(), server.web_origin, server.account(address)
            ).sign_in()
            for other in also:
                world.other_browsers[other] = await Browser(
                    server.web_http(), server.web_origin, server.account(other)
                ).sign_in()
                phone = IPhone(iphone_eas(server, other))
                await phone.bring_up()
                world.other_phones[other] = phone
        yield world


# --------------------------------------------------------------------------- #
# Bundle E (cross-client field fidelity): card / note builders, a raw UpdateItem helper, and
# readers for the list-valued fields.
# --------------------------------------------------------------------------- #

#: The [MS-ASCNTC] tags that live on the Contacts2 code page; every other contact tag is Contacts.
_CONTACTS2_TAGS = frozenset(
    {
        "AccountName",
        "CompanyMainPhone",
        "CustomerId",
        "GovernmentId",
        "IMAddress",
        "IMAddress2",
        "IMAddress3",
        "ManagerName",
        "MMS",
        "NickName",
    }
)


def _container(namespace: str, tag: str, child_tag: str, values: Sequence[str]) -> Element:
    holder = Element(namespace, tag)
    for value in values:
        holder.add(Element(namespace, child_tag, text=value))
    return holder


def card(
    fields: dict[str, str],
    *,
    children: Sequence[str] = (),
    categories: Sequence[str] = (),
) -> Element:
    """A contact as iOS sends it: scalar [MS-ASCNTC] tags (``FirstName``, ``Spouse``, the Contacts2
    ``NickName`` ...) plus the ``Children`` / ``Categories`` containers."""
    data = Element("AirSync", "ApplicationData")
    for tag, value in fields.items():
        namespace = "Contacts2" if tag in _CONTACTS2_TAGS else "Contacts"
        data.add(Element(namespace, tag, text=value))
    if children:
        data.add(_container("Contacts", "Children", "Child", children))
    if categories:
        data.add(_container("Contacts", "Categories", "Category", categories))
    return data


def tagged_reminder(title: str, categories: Sequence[str]) -> Element:
    """A reminder carrying a Tasks:Categories container (a tagged reminder)."""
    data = reminder(title)
    data.add(_container("Tasks", "Categories", "Category", categories))
    return data


def note(subject: str, body: str, *, categories: Sequence[str] = ()) -> Element:
    """A note as iOS Notes sends it: Subject, a plain-text Body and the Categories container."""
    data = Element("AirSync", "ApplicationData")
    data.add(Element("Notes", "Subject", text=subject))
    holder = data.add(Element("AirSyncBase", "Body"))
    holder.add(Element("AirSyncBase", "Type", text="1"))
    holder.add(Element("AirSyncBase", "Data", text=body))
    data.add(Element("Notes", "MessageClass", text="IPM.StickyNote"))
    if categories:
        data.add(_container("Notes", "Categories", "Category", categories))
    return data


def eas_fields(item: EasItem) -> dict[str, str]:
    """The leaf fields of the LAST ApplicationData the server sent for the item.

    ``EasItem.fields`` only ever accumulates (a field a Change dropped stays in it); this is what
    the phone now holds."""
    return _leaves(item.data, {}) if item.data is not None else dict(item.fields)


def eas_strings(item: EasItem, container: str) -> list[str]:
    """The text of every child of the item's ``container`` (Categories, Children): [] if absent."""
    holder = item.data.find(container) if item.data is not None else None
    return [child.text or "" for child in holder.children] if holder is not None else []


def ews_strings(item: EwsItem, container: str) -> list[str]:
    """The ``t:String`` values of the item's ``container`` (Categories, Children): [] if absent."""
    holder = item.node.find(f"{{{NS_T}}}{container}")
    return [child.text or "" for child in holder] if holder is not None else []


def ews_entries(item: EwsItem, container: str) -> dict[str, str]:
    """The ``Key -> text`` of a dictionary container (PhoneNumbers, ImAddresses) on the item."""
    holder = item.node.find(f"{{{NS_T}}}{container}")
    return (
        {entry.get("Key", ""): entry.text or "" for entry in holder} if holder is not None else {}
    )


def eas_text(item: EasItem, *path: str) -> str | None:
    """The text at ``path`` below the item's ApplicationData (``("Body", "Data")``), or None."""
    node: Element | None = item.data
    for tag in path:
        node = node.find(tag) if node is not None else None
    return node.text if node is not None else None


def eas_attendees(item: EasItem) -> dict[str, tuple[str | None, str | None]]:
    """address -> (AttendeeType, AttendeeStatus) of the item's Attendees, as the phone gets them."""
    holder = item.data.find("Attendees") if item.data is not None else None
    people: dict[str, tuple[str | None, str | None]] = {}
    for person in holder.children if holder is not None else []:
        email, kind, status = (
            person.find("Email"),
            person.find("AttendeeType"),
            person.find("AttendeeStatus"),
        )
        if email is not None and email.text:
            people[email.text] = (
                kind.text if kind is not None else None,
                status.text if status is not None else None,
            )
    return people


def ews_attendees(item: EwsItem) -> dict[str, dict[str, str | None]]:
    """list name (``RequiredAttendees`` ...) -> address -> ResponseType (None: none served)."""
    lists: dict[str, dict[str, str | None]] = {}
    for holder in item.node:
        name = _local(holder.tag)
        if name not in ("RequiredAttendees", "OptionalAttendees", "Resources"):
            continue
        lists[name] = {
            attendee.findtext(f"{{{NS_T}}}Mailbox/{{{NS_T}}}EmailAddress") or "": attendee.findtext(
                f"{{{NS_T}}}ResponseType"
            )
            for attendee in holder
        }
    return lists


def set_field(uri: str, value_xml: str, *, element: str = "Contact") -> str:
    """A t:SetItemField for the FieldURI ``uri`` whose value is ``value_xml`` (the typed
    element's child, e.g. ``<t:Nickname>G</t:Nickname>``)."""
    return (
        f'<t:SetItemField><t:FieldURI FieldURI="{uri}"/>'
        f"<t:{element}>{value_xml}</t:{element}></t:SetItemField>"
    )


def set_indexed(uri: str, index: str, value_xml: str, *, element: str = "Contact") -> str:
    """A t:SetItemField for one dictionary entry (``contacts:PhoneNumber`` / ``MobilePhone``)."""
    return (
        f'<t:SetItemField><t:IndexedFieldURI FieldURI="{uri}" FieldIndex="{index}"/>'
        f"<t:{element}>{value_xml}</t:{element}></t:SetItemField>"
    )


def delete_field(uri: str) -> str:
    return f'<t:DeleteItemField><t:FieldURI FieldURI="{uri}"/></t:DeleteItemField>'


async def mac_update(mac: Mac, item: EwsItem, *updates: str, send: str | None = None) -> XmlElement:
    """UpdateItem ``item`` with the given t:SetItemField / t:DeleteItemField directives, as one
    ItemChange carrying the item's current ChangeKey. Returns the response message, whatever its
    class (a scenario that expects a rejection asserts on it; :func:`mac_update_ok` insists)."""
    change_key = await mac.ews._current_change_key(item.item_id, "ItemId", mac.ews.get_item)
    send_attr = f' SendMeetingInvitationsOrCancellations="{send}"' if send else ""
    response = await mac.ews.call(
        f'<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly"{send_attr}>'
        f'<m:ItemChanges><t:ItemChange><t:ItemId Id="{item.item_id}" ChangeKey="{change_key}"/>'
        f"<t:Updates>{''.join(updates)}</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")
    return message


async def mac_update_ok(
    mac: Mac, item: EwsItem, *updates: str, send: str | None = None
) -> XmlElement:
    message = await mac_update(mac, item, *updates, send=send)
    _success([message], "UpdateItem")
    return message


# --------------------------------------------------------------------------- #
# Bundle E (cross-client field fidelity) builders. Kept together at the end of the module, apart
# from the vocabulary above, so work on the same file in parallel merges without conflicts.
# --------------------------------------------------------------------------- #


def repeating_reminder(
    title: str,
    repeat: dict[str, str],
    *,
    due: str | None = None,
    complete_on: str | None = None,
) -> Element:
    """A reminder with a Repeat: ``repeat`` are the children of Tasks:Recurrence, in the order a
    phone sends them (``{"Type": "1", "Start": ..., "DayOfWeek": "2", "Regenerate": "1"}``).
    ``complete_on`` (a DateCompleted) makes it the full item of a phone ticking the reminder off."""
    tags = {
        "Subject": ("Tasks", title),
        "Importance": ("Tasks", "1"),
        "Complete": ("Tasks", "0" if complete_on is None else "1"),
    }
    if complete_on is not None:
        tags["DateCompleted"] = ("Tasks", complete_on)
    if due is not None:
        tags["DueDate"] = ("Tasks", due)
    data = _app_data(tags)
    recurrence = data.add(Element("Tasks", "Recurrence"))
    for tag, value in repeat.items():
        recurrence.add(Element("Tasks", tag, text=value))
    return data


def repeat_of(item: EasItem) -> dict[str, str] | None:
    """The children of Tasks:Recurrence as the server served them, in served order (None: the
    task does not repeat)."""
    recurrence = item.data.find("Recurrence") if item.data is not None else None
    if recurrence is None:
        return None
    return {child.tag: child.text or "" for child in recurrence.children}


async def deliver_message(world: World, raw: bytes) -> None:
    """Mail the scenario wrote byte for byte (its own headers: Reply-To, a long To list...) arrives
    in the world's mailbox from the outside, as SMTP would hand it over."""
    with session_scope(world.server.factory) as session:
        user = user_by_address(session, world.address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        deliver(session, mailbox, raw)


async def set_contact_photo(mac: Mac, contact_item: EwsItem, photo_b64: str) -> str:
    """The Mac sets (or replaces) a contact's photo, as macOS Contacts does: CreateAttachment of an
    ``IsContactPhoto`` FileAttachment on the contact. Returns the response code (``NoError``, or
    the error: a rejected photo is a result a scenario asserts on, not an exception)."""
    body = (
        "<m:CreateAttachment>"
        f'<m:ParentItemId Id="{contact_item.item_id}"/>'
        "<m:Attachments><t:FileAttachment>"
        "<t:Name>ContactPicture.jpg</t:Name><t:ContentType>image/jpeg</t:ContentType>"
        "<t:IsContactPhoto>true</t:IsContactPhoto>"
        f"<t:Content>{photo_b64}</t:Content>"
        "</t:FileAttachment></m:Attachments></m:CreateAttachment>"
    )
    response = await mac.ews.call(body)
    message = response.find(f".//{{{NS_M}}}CreateAttachmentResponseMessage")
    assert message is not None
    return message.findtext(f"{{{NS_M}}}ResponseCode") or ""


# --------------------------------------------------------------------------- #
# Bundle F (recurrence) builders. Kept together at the end of the module, apart from the
# vocabulary above, so work on the same file in parallel merges without conflicts.
# --------------------------------------------------------------------------- #


def recurring_event(
    subject: str,
    start: str,
    end: str,
    *,
    uid: str,
    recurrence: dict[str, str],
    timezone: str | None = None,
) -> Element:
    """A recurring personal event as iOS sends it: UTC instants, the device's TimeZone blob and a
    Recurrence whose children are ``recurrence`` (``{"Type": "1", "Interval": "1", "DayOfWeek": ...,
    "Until": ...}``), in the order given."""
    data = Element("AirSync", "ApplicationData")
    if timezone is not None:
        data.add(Element("Calendar", "Timezone", text=timezone))
    for tag, value in (
        ("AllDayEvent", "0"),
        ("BusyStatus", "2"),
        ("Subject", subject),
        ("StartTime", start),
        ("EndTime", end),
        ("UID", uid),
        ("Sensitivity", "0"),
    ):
        data.add(Element("Calendar", tag, text=value))
    holder = data.add(Element("Calendar", "Recurrence"))
    for tag, value in recurrence.items():
        holder.add(Element("Calendar", tag, text=value))
    return data


def recurrence_of(item: EasItem) -> dict[str, str] | None:
    """The children of Calendar:Recurrence as the server served them (None: not recurring)."""
    holder = item.data.find("Recurrence") if item.data is not None else None
    if holder is None:
        return None
    return {child.tag: child.text or "" for child in holder.children}


def occurrence_infos(item: EwsItem, container: str) -> list[dict[str, str]]:
    """The ``t:Occurrence`` rows of ``ModifiedOccurrences`` (or the single ``FirstOccurrence`` /
    ``LastOccurrence`` element named by ``container``) as ``{Id, Start, End, OriginalStart}``."""
    holder = item.node.find(f"{{{NS_T}}}{container}")
    if holder is None:
        return []
    rows = [holder] if container in ("FirstOccurrence", "LastOccurrence") else list(holder)
    infos: list[dict[str, str]] = []
    for row in rows:
        item_id = row.find(f"{{{NS_T}}}ItemId")
        infos.append(
            {
                "Id": (item_id.get("Id") or "") if item_id is not None else "",
                "Start": row.findtext(f"{{{NS_T}}}Start") or "",
                "End": row.findtext(f"{{{NS_T}}}End") or "",
                "OriginalStart": row.findtext(f"{{{NS_T}}}OriginalStart") or "",
            }
        )
    return infos


def _occurrence_reference(master: EwsItem, index: int, change_key: str | None = None) -> str:
    key = f' ChangeKey="{change_key}"' if change_key else ""
    return (
        f'<t:OccurrenceItemId RecurringMasterId="{master.item_id}" InstanceIndex="{index}"{key}/>'
    )


async def mac_occurrence(mac: Mac, master: EwsItem, index: int) -> XmlElement:
    """GetItem of the ``index``-th (1-based) occurrence of a series: the response MESSAGE (a
    scenario about a refusal asserts on its ResponseCode; :func:`occurrence_item` reads a hit)."""
    response = await mac.ews.call(
        "<m:GetItem><m:ItemShape><t:BaseShape>AllProperties</t:BaseShape></m:ItemShape>"
        f"<m:ItemIds>{_occurrence_reference(master, index)}</m:ItemIds></m:GetItem>"
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}GetItemResponseMessage")
    return message


def response_code(message: XmlElement) -> str:
    return message.findtext(f"{{{NS_M}}}ResponseCode") or ""


def occurrence_item(message: XmlElement) -> EwsItem:
    """The CalendarItem a successful occurrence GetItem returned."""
    _success([message], "GetItem of an occurrence")
    node = message.find(f"{{{NS_M}}}Items/{{{NS_T}}}CalendarItem")
    if node is None:
        raise ScenarioError("no CalendarItem in the response")
    return _ews_item(node)


async def mac_edit_occurrence(
    mac: Mac, master: EwsItem, index: int, *updates: str, send: str | None = None
) -> XmlElement:
    """UpdateItem addressed to one occurrence (the master's current ChangeKey attached)."""
    change_key = await mac.ews._current_change_key(master.item_id, "ItemId", mac.ews.get_item)
    send_attr = f' SendMeetingInvitationsOrCancellations="{send}"' if send else ""
    response = await mac.ews.call(
        f'<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly"{send_attr}>'
        f"<m:ItemChanges><t:ItemChange>{_occurrence_reference(master, index, change_key)}"
        f"<t:Updates>{''.join(updates)}</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")
    return message


async def mac_delete_occurrence(
    mac: Mac, master: EwsItem, index: int, *, cancellations: str = "SendToNone"
) -> XmlElement:
    """DeleteItem addressed to one occurrence; ``cancellations`` is SendMeetingCancellations
    (macOS Calendar always sends one: none, unless the scenario says otherwise)."""
    attr = f' SendMeetingCancellations="{cancellations}"' if cancellations else ""
    response = await mac.ews.call(
        f'<m:DeleteItem DeleteType="MoveToDeletedItems"{attr}>'
        f"<m:ItemIds>{_occurrence_reference(master, index)}</m:ItemIds></m:DeleteItem>"
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}DeleteItemResponseMessage")
    return message


async def mac_availability(
    mac: Mac, address: str, start: str, end: str, *, interval: int = 30
) -> tuple[list[tuple[str, str, str]], str]:
    """What the Mac's availability panel gets for ``address`` over ``[start, end)`` (xs:dateTime
    strings): the CalendarEvent rows ``(Start, End, BusyType)`` and the MergedFreeBusy digits."""
    (response,) = await mac.ews.get_user_availability(
        address, start=start, end=end, view="FreeBusyMerged", interval=interval
    )
    view = response.find(f"{{{NS_M}}}FreeBusyView")
    if view is None:
        raise ScenarioError("no FreeBusyView in the availability response")
    rows = [
        (
            event.findtext(f"{{{NS_T}}}StartTime") or "",
            event.findtext(f"{{{NS_T}}}EndTime") or "",
            event.findtext(f"{{{NS_T}}}BusyType") or "",
        )
        for event in view.findall(f"{{{NS_T}}}CalendarEventArray/{{{NS_T}}}CalendarEvent")
    ]
    return rows, view.findtext(f"{{{NS_T}}}MergedFreeBusy") or ""


async def iphone_resolve(
    phone: IPhone,
    to: Sequence[str],
    *,
    start: str | None = None,
    end: str | None = None,
) -> list[dict[str, str]]:
    """ResolveRecipients as the iPhone's attendee picker sends it (Availability when ``start``
    is given). One dict per ``To``: ``{To, Status, Address, Name, Type, AvailabilityStatus,
    MergedFreeBusy}`` for its first recipient (absent keys when there is none)."""
    request = Element("ResolveRecipients", "ResolveRecipients")
    for text in to:
        request.add(Element("ResolveRecipients", "To", text=text))
    if start is not None:
        options = request.add(Element("ResolveRecipients", "Options"))
        window = options.add(Element("ResolveRecipients", "Availability"))
        window.add(Element("ResolveRecipients", "StartTime", text=start))
        if end is not None:
            window.add(Element("ResolveRecipients", "EndTime", text=end))
    answer = await phone.eas.send("ResolveRecipients", request)
    if answer is None or _text(answer.find("Status"), "ResolveRecipients Status") != "1":
        raise ScenarioError("ResolveRecipients did not answer Status 1")
    results: list[dict[str, str]] = []
    for response in answer.children:
        if response.tag != "Response":
            continue
        row = {
            "To": _text(response.find("To"), "To"),
            "Status": _text(response.find("Status"), "Status"),
        }
        recipient = response.find("Recipient")
        if recipient is not None:
            row["Address"] = _text(recipient.find("EmailAddress"), "EmailAddress")
            row["Name"] = _text(recipient.find("DisplayName"), "DisplayName")
            row["Type"] = _text(recipient.find("Type"), "Type")
            availability = recipient.find("Availability")
            if availability is not None:
                row["AvailabilityStatus"] = _text(
                    availability.find("Status"), "Availability Status"
                )
                merged = availability.find("MergedFreeBusy")
                if merged is not None and merged.text is not None:
                    row["MergedFreeBusy"] = merged.text
        results.append(row)
    return results
