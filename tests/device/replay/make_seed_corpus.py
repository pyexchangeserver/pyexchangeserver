"""Regenerate the seed replay corpus (``tests/device/replay/corpus/*.jsonl``).

    PYTHONPATH=tests/support:tests/device uv run python -m replay.make_seed_corpus [--out DIR]

Drives a fresh in-process server with Apple-shaped requests while **capture mode is on** for the
test mailbox, so each transcript's request/response lines are literally what
``PYEXCHANGE_CAPTURE_MAILBOXES`` writes -- the format a real recording will have. The script adds
what a recording cannot hold: a ``transcript`` metadata line saying the file is synthetic and what
it mirrors, ``fixture`` lines for the server-side events (mail arriving, the starting mailbox), the
unauthenticated OPTIONS probe, and ``replay`` expectations on the steps that matter.

The output is byte-stable for a given server: the random parts (SyncKey nonce, PolicyKey) are
pinned, timestamps are normalised, fixtures use fixed dates. If a regeneration changes the files
without a server change, something started leaking nondeterminism.

SYNTHETIC: no real Apple capture was available. The request shapes follow the documented behaviour
of the clients (sources in each file's metadata); replace the files with real recordings once
Layer 2 (recordings from real devices) runs.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import itertools
import json
import random
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock
from xml.sax.saxutils import quoteattr

from apple_clients import (
    EAS_FOLDER_TYPES,
    EAS_KIND,
    IPHONE_PROTOCOL,
    IPHONE_UA,
    MAC_EWS_UA,
    MAC_EWS_VERSION,
    SyncCollection,
    gal_search_request,
    iphone_eas,
    mac_ews,
    meeting_response_request,
    ping_request,
    provision_ack,
    provision_phase1,
    sync_request,
)
from inprocess_server import Account, CaptureSetup, InProcessServer
from pyexchangeserver import delivery, meetings
from pyexchangeserver.eas import synckey
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands import provision
from pyexchangeserver.eas.transport import EAS_PATH
from pyexchangeserver.eas.wbxml import Element, decode, encode
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations import notification
from pyexchangeserver.ews.soap import NS_M
from pyexchangeserver.store import models
from pyexchangeserver.trafficcapture import eas_to_xml
from replay.fixtures import FIXTURE_DEVICE, apply_fixture
from replay.runner import replay
from replay.transcript import CORPUS_DIR, load_transcript

MAILBOX = "user-a@example.org"
BASE_TS = "2026-07-31T10:00:00"
#: What the server's wall-clock calendar stamps (AppointmentReplyTime, DtStamp) read here.
PINNED_NOW_COMPACT = "20260731T100000Z"
DOC_DEV_LOGS = "the 2026-07-31 iPhone meeting-accept capture"
DOC_PLAN = "the replay harness capture mode (PYEXCHANGE_CAPTURE_MAILBOXES)"

#: Starting mailbox shared by the bring-up transcripts: two mails, one event, contact, task, note.
STARTING_MAILBOX: list[dict[str, Any]] = [
    {
        "kind": "mail",
        "subject": "Welcome to your new mailbox",
        "from": "Carol Example <carol@remote.example>",
        "date": "Tue, 21 Jul 2026 09:30:00 +0000",
        "body": "Hello from the replay corpus.",
    },
    {
        "kind": "mail",
        "subject": "Quarterly planning notes",
        "from": "Dave Example <dave@remote.example>",
        "date": "Wed, 22 Jul 2026 14:05:00 +0000",
        "body": "Notes attached below.",
        "html": "<html><body><p>Notes attached <b>below</b>.</p></body></html>",
        "read": True,
    },
    {
        "kind": "event",
        "subject": "Team standup",
        "start": "20260727T090000Z",
        "end": "20260727T093000Z",
        "location": "Room 1",
        "uid": "replay-corpus-event-1",
    },
    {
        "kind": "contact",
        "first": "Erin",
        "last": "Example",
        "email": "erin@remote.example",
        "phone": "+15551234567",
    },
    {"kind": "task", "subject": "Buy milk", "due": "20260801T090000"},
    {"kind": "note", "subject": "Shopping list", "body": "milk, eggs"},
]

INVITE: dict[str, Any] = {
    "kind": "invite",
    "uid": "replay-invite-1",
    "summary": "Design review",
    "organizer": "Carol Example <carol@remote.example>",
    "start": "20260804T160000Z",
    "end": "20260804T170000Z",
    "location": "Zoom",
    "dtstamp": "20260731T090000Z",
    "date": "Fri, 31 Jul 2026 09:00:00 +0000",
}


# --------------------------------------------------------------------------- #
# Determinism: pin the random parts of the server for the duration of a generation
# --------------------------------------------------------------------------- #


@contextmanager
def pinned_randomness() -> Iterator[None]:
    """Mailbox epochs, SyncKey nonces, subscription ids and PolicyKeys are random per mint; pin them
    so a regenerated corpus does not churn."""
    counter = itertools.count(1)

    class _Uuid:
        def __init__(self) -> None:
            self.hex = f"{next(counter):032x}"

        def __str__(self) -> str:
            return self.hex

    keys = itertools.count(1000001)
    state = random.getstate()
    random.seed(20260731)  # the MIME boundary of server-built messages comes from `random`
    with contextlib.ExitStack() as stack:
        stack.callback(random.setstate, state)
        for module in (synckey, models, delivery, meetings, notification):
            stack.enter_context(mock.patch.object(module, "uuid4", _Uuid))
        stack.enter_context(
            mock.patch.object(provision, "_new_policy_key", lambda: str(next(keys)))
        )
        # Wall-clock stamps the server writes into calendar items (AppointmentReplyTime, DtStamp).
        for module in (meetings, delivery):
            stack.enter_context(
                mock.patch.object(module, "_now_compact", lambda: PINNED_NOW_COMPACT)
            )
        yield


# --------------------------------------------------------------------------- #
# The recorder: capture-mode output plus the extra lines
# --------------------------------------------------------------------------- #


class Recorder:
    """Drives one server with capture ON and assembles the transcript lines."""

    def __init__(self, server: InProcessServer, capture_dir: Path) -> None:
        self.server = server
        self.capture_dir = capture_dir
        #: ``(captured records before it, JSON object)`` for lines capture mode does not write.
        self.extra: list[tuple[int, dict[str, Any]]] = []
        self.expectations: dict[int, dict[str, Any]] = {}

    def _captured(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for path in sorted(self.capture_dir.glob("*.jsonl")):
            records += [json.loads(line) for line in path.read_text("utf-8").splitlines()]
        # The fixture device's Sync Adds (replay.fixtures) are set-up, not the phone's session.
        return [r for r in records if (r.get("eas") or {}).get("device_id") != FIXTURE_DEVICE]

    async def count(self) -> int:
        await self.server.flush_capture()
        return len(self._captured())

    async def fixture(self, spec: dict[str, Any]) -> None:
        self.extra.append((await self.count(), {"fixture": spec}))
        await apply_fixture(self.server, spec, MAILBOX)

    async def options(self, eas: EasClient, user_agent: str) -> None:
        headers = await eas.options()
        wanted = ("MS-Server-ActiveSync", "MS-ASProtocolVersions", "MS-ASProtocolCommands")
        record = {
            "v": 1,
            "ts": "",
            "mailbox": MAILBOX,
            "proto": "EAS",
            "method": "OPTIONS",
            "path": EAS_PATH,
            "query": "",
            "status": 200,
            "duration_ms": 0,
            "user_agent": user_agent,
            "request_headers": {"User-Agent": user_agent},
            "response_headers": {k: v for k, v in headers.items() if k in wanted},
            "streamed": False,
            "request": {"size": 0},
            "response": {"size": 0},
        }
        self.extra.append((await self.count(), record))

    async def expect(self, *xpaths: dict[str, Any]) -> None:
        """Attach ``replay.xpath`` expectations to the request issued last."""
        number = await self.count()
        self.expectations.setdefault(number - 1, {}).setdefault("xpath", []).extend(xpaths)

    async def lines(self, meta: dict[str, Any]) -> list[str]:
        await self.server.flush_capture()
        captured = self._captured()
        merged: list[dict[str, Any]] = [{"transcript": meta}]
        pending = sorted(self.extra, key=lambda pair: pair[0])
        for index in range(len(captured) + 1):
            while pending and pending[0][0] == index:
                merged.append(pending.pop(0)[1])
            if index < len(captured):
                merged.append(captured[index])
                if index in self.expectations:
                    merged[-1]["replay"] = self.expectations[index]
        out: list[str] = []
        stamp = 0
        for record in merged:
            if "v" in record:
                scrub_volatile(record)
                stamp += 1
                record["ts"] = f"{BASE_TS}.{stamp:03d}+00:00"
                record["duration_ms"] = 0
            out.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
        return out


#: Server-stamped wall-clock values in a recorded EAS response. They differ on every run and mean
#: nothing to the replay, so the generator pins them: the one edit made to captured bytes.
VOLATILE_EAS_TAGS = {"LastModifiedDate": "20260731T100000Z", "DtStamp": "20260731T100000Z"}


def scrub_volatile(record: dict[str, Any]) -> None:
    """Replace the wall-clock stamps of an EAS response (see :data:`VOLATILE_EAS_TAGS`)."""
    body = record.get("response") or {}
    raw = body.get("wbxml_b64")
    if record.get("proto") != "EAS" or not raw:
        return
    tree = decode(base64.b64decode(raw))
    changed = False
    stack = [tree]
    while stack:
        element = stack.pop()
        fixed = VOLATILE_EAS_TAGS.get(element.tag)
        if fixed is not None and element.text and element.text != fixed:
            element.text, changed = fixed, True
        stack.extend(element.children)
    if changed:
        wire = encode(tree)
        body["wbxml_b64"] = base64.b64encode(wire).decode("ascii")
        body["xml"] = eas_to_xml(tree)[0]
        body["size"] = len(wire)


def _text(element: Element | None) -> str:
    assert element is not None and element.text is not None
    return element.text


def _dig(element: Element, *tags: str) -> Element | None:
    node: Element | None = element
    for tag in tags:
        node = node.find(tag) if node is not None else None
    return node


def _collections(response: Element | None) -> dict[str, Element]:
    """``CollectionId -> Collection`` of a Sync response."""
    assert response is not None
    holder = response.find("Collections")
    assert holder is not None
    return {_text(c.find("CollectionId")): c for c in holder.children if c.tag == "Collection"}


# --------------------------------------------------------------------------- #
# iOS flows
# --------------------------------------------------------------------------- #


async def ios_provision_and_folders(rec: Recorder, eas: EasClient) -> dict[str, str]:
    """OPTIONS -> Provision x2 -> FolderSync; returns the role -> CollectionId map."""
    await rec.options(eas, IPHONE_UA)
    first = await eas.send("Provision", provision_phase1())
    assert first is not None
    temporary = _text(_dig(first, "Policies", "Policy", "PolicyKey"))
    await rec.expect({"path": "//Provision:Policy/Provision:PolicyKey", "matches": "^[0-9]+$"})
    final = await eas.send("Provision", provision_ack(temporary))
    assert final is not None
    eas.policy_key = int(_text(_dig(final, "Policies", "Policy", "PolicyKey")))
    hierarchy = await eas.folder_sync("0")
    folders: dict[str, str] = {}
    changes = hierarchy.find("Changes")
    assert changes is not None
    for add in changes.children:
        if add.tag != "Add":
            continue
        for role, folder_type in EAS_FOLDER_TYPES.items():
            if _text(add.find("Type")) == folder_type:
                folders[role] = _text(add.find("ServerId"))
    assert set(folders) == set(EAS_FOLDER_TYPES), folders
    await rec.expect(
        *(
            {
                "path": f"//FolderHierarchy:Add[FolderHierarchy:Type='{code}']"
                "/FolderHierarchy:DisplayName",
                "equals": name,
            }
            for code, name in (
                ("2", "Inbox"),
                ("8", "Calendar"),
                ("9", "Contacts"),
                ("7", "Tasks"),
                ("10", "Notes"),
            )
        )
    )
    return folders


async def ios_sync_all(
    eas: EasClient, folders: dict[str, str], roles: list[str], keys: dict[str, str]
) -> Element | None:
    """One multi-collection Sync of ``roles`` with their current keys; updates ``keys``."""
    collections = [
        SyncCollection(folders[role], keys.get(folders[role], "0"), EAS_KIND[role])
        for role in roles
    ]
    response = await eas.send("Sync", sync_request(collections))
    if response is not None:
        for collection_id, collection in _collections(response).items():
            keys[collection_id] = _text(collection.find("SyncKey"))
    return response


async def build_ios_bringup(rec: Recorder) -> dict[str, Any]:
    for spec in STARTING_MAILBOX:
        await rec.fixture(spec)
    eas = iphone_eas(rec.server, MAILBOX)
    folders = await ios_provision_and_folders(rec, eas)
    roles = ["inbox", "calendar", "contacts", "tasks", "notes"]
    keys: dict[str, str] = {}
    await ios_sync_all(eas, folders, roles, keys)  # priming: SyncKey 0 for all five
    await rec.expect({"path": "//AirSync:Collection/AirSync:Status", "equals": "1"})
    await ios_sync_all(eas, folders, roles, keys)  # the actual items
    await rec.expect(
        {"path": "//Email:Subject[.='Welcome to your new mailbox']", "exists": True},
        {"path": "//Email:Subject[.='Quarterly planning notes']", "exists": True},
        {"path": "//Calendar:Subject[.='Team standup']", "exists": True},
        {"path": "//Contacts:LastName[.='Example']", "exists": True},
        {"path": "//Tasks:Subject[.='Buy milk']", "exists": True},
        {"path": "//Notes:Subject[.='Shopping list']", "exists": True},
    )
    await ios_sync_all(eas, folders, roles, keys)  # nothing new: an empty answer
    # Heartbeat 1 s (an iPhone asks 900) so generating does not wait a quarter of an hour; the
    # replay clamps any heartbeat anyway.
    ping = ping_request([(folders[r], EAS_KIND[r]) for r in roles], heartbeat=1)
    await eas.send("Ping", ping)
    await rec.expect({"path": "//Ping:Status", "equals": "1"})
    return {
        "name": "ios_eas_bringup",
        "synthetic": True,
        "mirrors": (
            f"iOS 26 Mail/Calendar/Contacts/Reminders/Notes account bring-up over EAS "
            f"{IPHONE_PROTOCOL}, UA {IPHONE_UA}: OPTIONS, two-phase Provision, FolderSync, one "
            "multi-collection priming Sync, the data Sync, a Sync with nothing new, Ping"
        ),
        "sources": [DOC_PLAN, DOC_DEV_LOGS],
        "description": (
            "Synthetic: generated by tests/device/replay/make_seed_corpus.py "
            "against the in-process "
            "server with capture mode on; request shapes imitate an iPhone, they are not a real "
            "capture. FilterType is 0 and the Ping heartbeat 1 so the file does not age."
        ),
    }


async def build_ios_meeting_response(rec: Recorder) -> dict[str, Any]:
    eas = iphone_eas(rec.server, MAILBOX)
    folders = await ios_provision_and_folders(rec, eas)
    roles = ["inbox", "calendar"]
    keys: dict[str, str] = {}
    await ios_sync_all(eas, folders, roles, keys)  # priming
    await rec.fixture(INVITE)  # the external organizer's invite arrives while the phone is idle
    inbox = folders["inbox"]
    await eas.send("Ping", ping_request([(inbox, "Email"), (folders["calendar"], "Calendar")], 1))
    await rec.expect(
        {"path": "//Ping:Status", "equals": "2"}, {"path": "//Ping:Folder", "exists": True}
    )
    response = await ios_sync_all(eas, folders, roles, keys)
    # 16.x shape ([MS-ASEMAIL] 2.2.2.48): airsyncbase:Location and calendar:UID inside the block,
    # in place of email:Location and email:GlobalObjId.
    await rec.expect(
        {
            "path": "//Email:MeetingRequest/AirSyncBase:Location/AirSyncBase:DisplayName",
            "equals": "Zoom",
        },
        {"path": "//Email:MeetingRequest/Calendar:UID", "equals": "replay-invite-1"},
        {"path": "//Email:MeetingRequest/Email:GlobalObjId", "exists": False},
        {"path": "//Email:MeetingRequest/Email2:MeetingMessageType", "equals": "1"},
    )
    inbox_collection = _collections(response)[inbox]
    commands = inbox_collection.find("Commands")
    assert commands is not None
    request_id = ""
    for add in commands.children:
        data = add.find("ApplicationData")
        if add.tag == "Add" and data is not None and data.find("MeetingRequest") is not None:
            request_id = _text(add.find("ServerId"))
    assert request_id, "the invite did not reach the inbox"
    # The captured request, byte for byte in shape: UserResponse, CollectionId, RequestId only.
    await eas.send("MeetingResponse", meeting_response_request(inbox, request_id, 1))
    await rec.expect(
        {"path": "//MeetingResponse:Result/MeetingResponse:Status", "equals": "1"},
        {"path": "//MeetingResponse:CalendarId", "exists": True},
    )
    await ios_sync_all(eas, folders, roles, keys)
    # An answered request leaves the Inbox (it moves to Deleted Items), so the phone's next
    # Sync of the Inbox is told to Delete it; before that it was only marked read.
    await rec.expect(
        {"path": "//AirSync:Commands/AirSync:Delete/AirSync:ServerId", "equals": request_id},
    )
    return {
        "name": "ios_eas_meeting_response",
        "synthetic": True,
        "mirrors": (
            "The iPhone MeetingResponse captured on 2026-07-31 "
            f"(iOS 26.5.2, EAS {IPHONE_PROTOCOL}, UA {IPHONE_UA}): UserResponse, CollectionId "
            "and RequestId only -- never "
            "SendResponse -- inside a push flow: an external invite arrives, Ping wakes the "
            "phone, Sync shows the MeetingRequest, the user accepts, Sync deletes it from the Inbox"
        ),
        "sources": [DOC_DEV_LOGS],
        "description": (
            "Synthetic: the MeetingResponse request has the captured shape (the same elements in "
            "the same order, no SendResponse); the ids differ and so may the WBXML framing (the "
            "capture was 27 bytes, this one is 26). The surrounding flow is a plausible iOS "
            "session. The invite is delivered by a fixture line, the way SMTP would."
        ),
    }


#: The directory user the phone's owner is typing the address of in ``ios_eas_gal_search``.
GAL_TARGET = "pat@livetest.example"


async def build_ios_gal_search(rec: Recorder) -> dict[str, Any]:
    eas = iphone_eas(rec.server, MAILBOX)
    await ios_provision_and_folders(rec, eas)
    # A recipient being typed in Mail: one Search per keystroke burst, every one Range 0-100.
    for typed in ("pa", "pat@l", "pat@liv"):
        await eas.send("Search", gal_search_request(typed))
        await rec.expect(
            {"path": "/Search:Search/Search:Status", "equals": "1"},
            {"path": "//Search:Response/Search:Store/Search:Status", "equals": "1"},
            {"path": "//Search:Result/Search:Properties/GAL:EmailAddress", "equals": GAL_TARGET},
            {"path": "//Search:Store/Search:Range", "equals": "0-0"},
            {"path": "//Search:Store/Search:Total", "equals": "1"},
        )
    # Nothing in the directory by that name: the single empty Result, still Status 1.
    await eas.send("Search", gal_search_request("zq"))
    await rec.expect({"path": "//Search:Response/Search:Store/Search:Status", "equals": "1"})
    return {
        "name": "ios_eas_gal_search",
        "synthetic": True,
        "mirrors": (
            "The iPhone's recipient autocomplete captured on 2026-10-15 (iOS 26, EAS "
            f"{IPHONE_PROTOCOL}, UA Apple-iPhone17C2/2401.446): Search on the GAL store, the "
            "typed text as the Query and Options > Range 0-100 (101 entries -- iOS always asks "
            "for that), sent again as the user types"
        ),
        "sources": [
            "[MS-ASCMD] 2.2.3.143.3 (Range), 2.2.3.177.13 (Search Status 12)",
        ],
        "description": (
            "Synthetic: generated by tests/device/replay/make_seed_corpus.py "
            "with capture mode on; the "
            "Search request has the captured shape (Name, Query, Options>Range 0-100), the typed "
            "strings and the directory user are made up. The server used to answer every one of "
            "these with Store Status 12 (a Range wider than 100 was refused); it must answer them."
        ),
        "mailboxes": [GAL_TARGET],
    }


# --------------------------------------------------------------------------- #
# macOS EWS flow
# --------------------------------------------------------------------------- #

DISTINGUISHED = (
    "msgfolderroot",
    "inbox",
    "drafts",
    "sentitems",
    "deleteditems",
    "junkemail",
    "calendar",
    "contacts",
    "tasks",
    "notes",
)
FOLDER_PROPS = (
    "folder:DisplayName",
    "folder:FolderClass",
    "folder:TotalCount",
    "folder:UnreadCount",
)
ITEM_PROPS = ("item:ItemClass", "item:Subject", "item:DateTimeReceived", "message:IsRead")


def _additional(uris: tuple[str, ...]) -> str:
    fields = "".join(f"<t:FieldURI FieldURI={quoteattr(uri)}/>" for uri in uris)
    return f"<t:AdditionalProperties>{fields}</t:AdditionalProperties>"


async def _call(ews: EwsClient, body: str) -> Any:
    return await ews.call(body)


def _find(node: Any, path: str) -> list[Any]:
    namespaces = {"m": NS_M, "t": "http://schemas.microsoft.com/exchange/services/2006/types"}
    return node.findall(path, namespaces)


async def build_macos_ews_bringup(rec: Recorder) -> dict[str, Any]:
    for spec in STARTING_MAILBOX:
        await rec.fixture(spec)
    ews = mac_ews(rec.server, MAILBOX)
    ids = "".join(f'<t:DistinguishedFolderId Id="{name}"/>' for name in DISTINGUISHED)
    await ews.call(
        "<m:GetFolder><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape>"
        f"{_additional(FOLDER_PROPS)}</m:FolderShape><m:FolderIds>{ids}</m:FolderIds></m:GetFolder>"
    )
    await rec.expect(
        {
            "path": "//m:GetFolderResponseMessage[@ResponseClass='Success']",
            "count": len(DISTINGUISHED),
        },
        {"path": "//t:Folder[t:DisplayName='Inbox']/t:TotalCount", "equals": "2"},
    )
    # Default, not IdOnly+AdditionalProperties: SyncFolderHierarchy honours only the BaseShape today
    # (GetFolder honours AdditionalProperties), so the names would not come back.
    shape = "<m:FolderShape><t:BaseShape>Default</t:BaseShape></m:FolderShape>"
    hierarchy = await ews.call(f"<m:SyncFolderHierarchy>{shape}</m:SyncFolderHierarchy>")
    await rec.expect({"path": "//t:Create/*[t:DisplayName='Calendar']", "exists": True})
    state = _find(hierarchy, ".//m:SyncState")[0].text or ""
    await ews.call(
        f"<m:SyncFolderHierarchy>{shape}<m:SyncState>{state}</m:SyncState></m:SyncFolderHierarchy>"
    )
    folder_ids: dict[str, str] = {}
    for create in _find(hierarchy, ".//{*}Create"):
        folder = create[0]
        name = next((c.text for c in folder if c.tag.endswith("}DisplayName")), "")
        identifier = next(c.get("Id") for c in folder if c.tag.endswith("}FolderId"))
        folder_ids[name or ""] = identifier or ""
    item_shape = (
        f"<m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>{_additional(ITEM_PROPS)}</m:ItemShape>"
    )

    async def sync_items(folder: str, sync_state: str = "") -> Any:
        state_xml = f"<m:SyncState>{sync_state}</m:SyncState>" if sync_state else ""
        return await ews.call(
            f"<m:SyncFolderItems>{item_shape}<m:SyncFolderId>"
            f'<t:FolderId Id="{folder_ids[folder]}"/></m:SyncFolderId>{state_xml}'
            "<m:MaxChangesReturned>100</m:MaxChangesReturned></m:SyncFolderItems>"
        )

    inbox = await sync_items("Inbox")
    # SyncFolderItems answers with ids only (it does not apply AdditionalProperties today); the
    # subjects come back from GetItem below.
    await rec.expect({"path": "//t:Create/t:Message/t:ItemId", "count": 2})
    item_ids = [m.get("Id") for m in _find(inbox, ".//{*}Create/{*}Message/{*}ItemId")]
    assert len(item_ids) == 2, item_ids
    ids_xml = "".join(f'<t:ItemId Id="{identifier}"/>' for identifier in item_ids)
    await ews.call(
        "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>"
        "<t:IncludeMimeContent>true</t:IncludeMimeContent>"
        f"{_additional(ITEM_PROPS)}</m:ItemShape><m:ItemIds>{ids_xml}</m:ItemIds></m:GetItem>"
    )
    await rec.expect(
        {"path": "//t:MimeContent", "count": 2},
        {"path": "//t:Message[t:Subject='Welcome to your new mailbox']", "exists": True},
        {"path": "//t:Message[t:Subject='Quarterly planning notes']/t:IsRead", "equals": "true"},
    )
    inbox_state = _find(inbox, ".//m:SyncState")[0].text or ""
    await sync_items("Inbox", inbox_state)
    await rec.expect({"path": "//t:Create", "count": 0})
    await sync_items("Calendar")
    await rec.expect({"path": "//t:Create/t:CalendarItem/t:ItemId", "count": 1})
    await sync_items("Contacts")
    await rec.expect({"path": "//t:Create/t:Contact/t:ItemId", "count": 1})
    return {
        "name": "macos_ews_bringup",
        "synthetic": True,
        "mirrors": (
            f"macOS Mail account bring-up over EWS, UA {MAC_EWS_UA}, RequestServerVersion "
            f"{MAC_EWS_VERSION}: GetFolder of the distinguished folders, SyncFolderHierarchy "
            "(primed, then with its state), SyncFolderItems per folder, GetItem with MIME content"
        ),
        "sources": [
            DOC_PLAN,
            "the AppleExchangeWebServices/836.40.1 sightings",
        ],
        "description": (
            "Synthetic: generated by tests/device/replay/make_seed_corpus.py "
            "against the in-process "
            "server with capture mode on; the operations and shapes imitate Mac Mail, they are "
            "not a real capture."
        ),
    }


# --------------------------------------------------------------------------- #
# Driver
# --------------------------------------------------------------------------- #

BUILDERS = {
    "ios_eas_bringup": build_ios_bringup,
    "ios_eas_meeting_response": build_ios_meeting_response,
    "ios_eas_gal_search": build_ios_gal_search,
    "macos_ews_bringup": build_macos_ews_bringup,
}


#: Directory users a transcript needs besides the captured mailbox (also in its ``mailboxes``).
EXTRA_ACCOUNTS: dict[str, tuple[str, ...]] = {"ios_eas_gal_search": (GAL_TARGET,)}


async def generate_one(name: str, scratch: Path) -> list[str]:
    capture_dir = scratch / "captures"
    setup = CaptureSetup(mailboxes=(MAILBOX,), directory=capture_dir)
    accounts = [Account(MAILBOX), *(Account(a) for a in EXTRA_ACCOUNTS.get(name, ()))]
    async with InProcessServer(scratch / "server", accounts, capture=setup) as server:
        recorder = Recorder(server, capture_dir)
        meta = await BUILDERS[name](recorder)
        return await recorder.lines(meta)


async def generate(out_dir: Path, names: list[str] | None = None) -> list[Path]:
    """(Re)write the seed transcripts into ``out_dir``; returns the files written."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name in names or list(BUILDERS):
        with tempfile.TemporaryDirectory(prefix="replay-seed-") as scratch, pinned_randomness():
            lines = await generate_one(name, Path(scratch))
        path = out_dir / f"{name}.jsonl"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.append(path)
    return written


async def verify(paths: list[Path]) -> list[str]:
    """Replay the freshly written files; returns the failure reports (empty = all replay clean)."""
    failures: list[str] = []
    for path in paths:
        with tempfile.TemporaryDirectory(prefix="replay-verify-") as scratch:
            report = await replay(load_transcript(path), Path(scratch))
        if not report.ok:
            failures.append(report.format_failure())
    return failures


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--out", type=Path, default=CORPUS_DIR, help="output directory")
    parser.add_argument("--no-verify", action="store_true", help="skip replaying what was written")
    parser.add_argument(
        "names", nargs="*", choices=list(BUILDERS), help="transcripts (default all)"
    )
    args = parser.parse_args()
    written = asyncio.run(generate(args.out, list(args.names) or None))
    for path in written:
        print(f"wrote {path}")
    if not args.no_verify:
        failures = asyncio.run(verify(written))
        if failures:
            raise SystemExit("\n".join(failures))
        print("verified: every transcript replays clean")


if __name__ == "__main__":
    main()
