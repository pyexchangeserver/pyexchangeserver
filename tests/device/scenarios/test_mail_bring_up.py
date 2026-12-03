"""macOS 27 Mail 844 adds the account: the bring-up it sends over EWS.

On 2026-10-13 macOS 27.0.1 Mail (``AppleExchangeWebServices/844_Mail/3901.100.1.1.12``) crashed on
every launch before it synced a message, while the same account's Calendar/Contacts/Reminders
agents were fine. The access log showed, in order::

    GetFolder (Exchange2007_SP1)           IdOnly, one distinguished folder   (twice)
    GetFolder (Exchange2007_SP1)           a batch of distinguished folders, err=ErrorFolderNotFound
    Subscribe (Exchange2010_SP2)
    SyncFolderHierarchy (Exchange2007_SP1) no SyncFolderId, Default shape
    GetStreamingEvents                     dropped by the client after 1-2 s; no SyncFolderItems

This replays that shape against the in-process server and pins what the server can answer
today: every standard Exchange2007_SP1 distinguished folder that real Exchange always has resolves
(the Journal did not -- it is now created the first time its owner asks, m2-01), the hierarchy
holds only folder classes real Exchange serves, the ids agree between the two ways of learning a
folder, every response is schema-valid, and the server shrugs off the client vanishing
mid-stream. It runs the Mac as Mail 844 (not the older 836 every other scenario uses) because the
shape on the wire is the point.

What is NOT pinned is the cause of the crash: no device has been re-run since. The Finder
("searchfolders", generic class "IPF") stays in the hierarchy; whether a real client minds is
unknown.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any
from xml.etree.ElementTree import Element

import pytest

import pyexchangeserver.ews.operations.notification as notif_ops
import schema_validation
from apple_clients import MAC_EWS_VERSION, AppleHttp
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH
from scenarios.devices import World

MAIL_844_UA = "AppleExchangeWebServices/844_Mail/3901.100.1.1.12"
SUBSCRIBE_VERSION = "Exchange2010_SP2"

#: The Exchange2007_SP1 ``DistinguishedFolderIdNameType`` values this server answers with a folder
#: ([MS-OXWSCDATA] 2.2.5.10). ``publicfoldersroot`` and ``voicemail`` are in the same enumeration
#: but real Exchange answers them only when public folders / Unified Messaging are set up, so
#: they are deliberately not asked here (left alone).
STANDARD_NAMES = (
    "msgfolderroot",
    "root",
    "inbox",
    "drafts",
    "sentitems",
    "deleteditems",
    "outbox",
    "junkemail",
    "calendar",
    "contacts",
    "tasks",
    "notes",
    "journal",
    "searchfolders",
)

#: name -> (the typed element EWS serializes it as, its FolderClass). The roots and the Finder are
#: left out: the roots answer with the store's IPM_SUBTREE, and the Finder's generic class is
#: tolerated below.
EXPECTED_GET_FOLDER: dict[str, tuple[str, str]] = {
    "inbox": ("Folder", "IPF.Note"),
    "drafts": ("Folder", "IPF.Note"),
    "sentitems": ("Folder", "IPF.Note"),
    "deleteditems": ("Folder", "IPF.Note"),
    "outbox": ("Folder", "IPF.Note"),
    "junkemail": ("Folder", "IPF.Note"),
    "calendar": ("CalendarFolder", "IPF.Appointment"),
    "contacts": ("ContactsFolder", "IPF.Contact"),
    "tasks": ("TasksFolder", "IPF.Task"),
    "notes": ("Folder", "IPF.StickyNote"),
    "journal": ("Folder", "IPF.Journal"),
}

#: The FolderClass values real Exchange serves for the default folders of a personal mailbox
#: ([MS-OXWSFOLD] 2.2.4: IPF.Appointment, IPF.Contact, IPF.Journal, IPF.Note, IPF.StickyNote,
#: IPF.Task).
REAL_EXCHANGE_CLASSES = frozenset(
    {"IPF.Note", "IPF.Appointment", "IPF.Contact", "IPF.Task", "IPF.StickyNote", "IPF.Journal"}
)

#: The folders the hierarchy must carry, by display name.
STANDARD_DISPLAY_NAMES = frozenset(
    {
        "Inbox",
        "Drafts",
        "Deleted Items",
        "Sent Items",
        "Outbox",
        "Junk Email",
        "Calendar",
        "Contacts",
        "Tasks",
        "Notes",
        "Journal",
    }
)

#: m3c-01: the provisioned Sync Issues family also shows in the IPM hierarchy (the Journal is
#: already among STANDARD_DISPLAY_NAMES); Sync Issues' children hang off Sync Issues.
SYNC_ISSUES_FAMILY = frozenset({"Sync Issues", "Conflicts", "Local Failures", "Server Failures"})
SYNC_ISSUES_CHILDREN = frozenset({"Conflicts", "Local Failures", "Server Failures"})

MAIL_FOLDERS = ("inbox", "drafts", "sentitems", "deleteditems", "junkemail", "outbox")


class RecordingHttp:
    """Hands every EWS response body to the test, so each one can be schema-checked by name."""

    def __init__(self, http: Any) -> None:
        self._http = http
        self.payloads: list[bytes] = []

    async def post(
        self, url: Any, *, data: Any = None, headers: Mapping[str, str] | None = None
    ) -> Any:
        response = await self._http.post(url, data=data, headers=headers)
        self.payloads.append(await response.read())  # aiohttp caches the body for the caller
        return response

    async def options(self, url: Any, *, headers: Mapping[str, str] | None = None) -> Any:
        return await self._http.options(url, headers=headers)


class Mail844:
    """What Mail 844 sends, in the order it sends it."""

    def __init__(self, world: World) -> None:
        account = world.server.account(world.address)
        self.address = account.address
        self.password = account.password
        self.apple = AppleHttp(world.server.http(), {"User-Agent": MAIL_844_UA})
        self.recorded = RecordingHttp(self.apple)
        self.ews = self._client(MAC_EWS_VERSION)
        self.ews_2010 = self._client(SUBSCRIBE_VERSION)

    def _client(self, version: str) -> EwsClient:
        return EwsClient(
            self.recorded, username=self.address, password=self.password, version=version
        )

    async def get_folder(self, *names: str, shape: str) -> list[Element]:
        ids = "".join(f'<t:DistinguishedFolderId Id="{name}"/>' for name in names)
        response = await self.ews.call(
            "<m:GetFolder>"
            f"<m:FolderShape><t:BaseShape>{shape}</t:BaseShape></m:FolderShape>"
            f"<m:FolderIds>{ids}</m:FolderIds>"
            "</m:GetFolder>"
        )
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}GetFolderResponseMessage")

    async def subscribe(self, *names: str) -> str:
        ids = "".join(f'<t:DistinguishedFolderId Id="{name}"/>' for name in names)
        events = "".join(
            f"<t:EventType>{kind}</t:EventType>"
            for kind in (
                "CopiedEvent",
                "CreatedEvent",
                "DeletedEvent",
                "ModifiedEvent",
                "MovedEvent",
                "NewMailEvent",
            )
        )
        response = await self.ews_2010.call(
            "<m:Subscribe><m:StreamingSubscriptionRequest>"
            f"<t:FolderIds>{ids}</t:FolderIds><t:EventTypes>{events}</t:EventTypes>"
            "</m:StreamingSubscriptionRequest></m:Subscribe>"
        )
        message = response.find(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}SubscribeResponseMessage")
        assert message is not None and message.get("ResponseClass") == "Success"
        identifier = message.findtext(f"{{{NS_M}}}SubscriptionId")
        assert identifier
        return identifier

    async def start_streaming(self, subscription_id: str) -> Any:
        """GetStreamingEvents as Mail sends it: a long-lived chunked POST (not read to the end)."""
        body = (
            "<m:GetStreamingEvents>"
            f"<m:SubscriptionIds><t:SubscriptionId>{subscription_id}</t:SubscriptionId>"
            "</m:SubscriptionIds><m:ConnectionTimeout>1</m:ConnectionTimeout></m:GetStreamingEvents>"
        )
        envelope = build_request_envelope(body, version=SUBSCRIBE_VERSION)
        auth = self.ews_2010._auth_header  # noqa: SLF001 - the client already holds the Basic token
        return await self.apple.post(
            EWS_PATH,
            data=envelope.encode("utf-8"),
            headers={"Authorization": auth, "Content-Type": "text/xml; charset=utf-8"},
        )


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _only_folder(message: Element) -> Element:
    folders = message.find(f"{{{NS_M}}}Folders")
    assert folders is not None and len(folders) == 1
    return folders[0]


def _folder_id(folder: Element) -> str:
    identifier = folder.find(_t("FolderId"))
    assert identifier is not None and identifier.get("Id")
    return identifier.get("Id") or ""


def _violations(payload: bytes) -> list[schema_validation.Violation]:
    """Schema violations of one response, minus the debts ``tests/schemas/known_violations.py``
    records on purpose (the same filter the automatic per-test check applies)."""
    return [
        v
        for v in schema_validation.validate_ews(payload)
        if schema_validation.match_known(v) is None
    ]


def _assert_schema_valid(mail: Mail844) -> None:
    assert mail.recorded.payloads, "nothing was recorded"
    for payload in mail.recorded.payloads:
        assert _violations(payload) == []


# --------------------------------------------------------------------------------------------- #


async def test_mail_844_bring_up_sequence(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(notif_ops, "STREAMING_POLL_INTERVAL", 0.05)
    monkeypatch.setattr(notif_ops, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 3.0)
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.folders")
    mail = Mail844(world)

    # 1 + 2. The same IdOnly single GetFolder, twice.
    first = await mail.get_folder("msgfolderroot", shape="IdOnly")
    again = await mail.get_folder("msgfolderroot", shape="IdOnly")
    (root_message,) = first
    assert root_message.get("ResponseClass") == "Success"
    root_id = _folder_id(_only_folder(root_message))
    assert _folder_id(_only_folder(again[0])) == root_id

    # 3. The batch of standard folders: every one resolves, in request order, as the class real
    #    Exchange gives it. (The batch used to fail on `journal`; m2-01 creates it on first ask.)
    batch = await mail.get_folder(*STANDARD_NAMES, shape="Default")
    assert len(batch) == len(STANDARD_NAMES)
    resolved: dict[str, Element] = {}
    for name, message in zip(STANDARD_NAMES, batch, strict=True):
        code = message.findtext(f"{{{NS_M}}}ResponseCode")
        assert (message.get("ResponseClass"), code) == ("Success", "NoError"), name
        resolved[name] = _only_folder(message)
    for name, (element, folder_class) in EXPECTED_GET_FOLDER.items():
        folder = resolved[name]
        assert folder.tag == _t(element), name
        assert folder.findtext(_t("FolderClass")) == folder_class, name
    assert _folder_id(resolved["msgfolderroot"]) == root_id
    assert not [r for r in caplog.records if "distinguished folder not found" in r.getMessage()]

    # 4. Subscribe (a newer dialect), to the mail folders.
    subscription_id = await mail.subscribe(*MAIL_FOLDERS)

    # 5. SyncFolderHierarchy: no SyncFolderId, Default shape, from zero.
    (hierarchy,) = await mail.ews.sync_folder_hierarchy()
    assert hierarchy.get("ResponseClass") == "Success"
    changes = hierarchy.find(f"{{{NS_M}}}Changes")
    assert changes is not None
    assert [change.tag for change in changes] == [_t("Create")] * len(changes)
    listed: dict[str, Element] = {}
    for change in changes:
        folder = change[0]
        listed[folder.findtext(_t("DisplayName")) or ""] = folder

    # Only classes real Exchange serves -- with ONE known exception, the Finder: it stays
    # in this list under the generic class "IPF" because pre-existing tests pin it there. If it
    # is ever removed (or classless, as on Exchange) this still holds.
    outside = {
        name: folder.findtext(_t("FolderClass"))
        for name, folder in listed.items()
        if folder.findtext(_t("FolderClass")) not in REAL_EXCHANGE_CLASSES
        and folder.find(_t("FolderClass")) is not None
    }
    assert outside in ({}, {"Finder": "IPF"}), outside
    assert set(listed) >= STANDARD_DISPLAY_NAMES | SYNC_ISSUES_FAMILY
    assert set(listed) - STANDARD_DISPLAY_NAMES - SYNC_ISSUES_FAMILY <= {"Finder"}

    # The two ways of learning a folder agree: GetFolder's FolderId is the hierarchy's, and every
    # folder hangs off the root GetFolder(msgfolderroot) returned (which the list never contains).
    for name, (_element, _class) in EXPECTED_GET_FOLDER.items():
        assert _folder_id(resolved[name]) == _folder_id(
            listed[resolved[name].findtext(_t("DisplayName")) or ""]
        ), name
    sync_issues_id = _folder_id(listed["Sync Issues"])
    for name, folder in listed.items():
        parent = folder.find(_t("ParentFolderId"))
        expected_parent = sync_issues_id if name in SYNC_ISSUES_CHILDREN else root_id
        assert parent is not None and parent.get("Id") == expected_parent, name
        assert _folder_id(folder) != root_id, name

    # 6. GetStreamingEvents starts, answers, and the client vanishes (Mail dying) -- the server
    #    neither errors nor stops serving.
    response = await mail.start_streaming(subscription_id)
    assert response.status == 200
    first_chunk = await asyncio.wait_for(response.content.readany(), timeout=10.0)
    assert _violations(first_chunk) == []
    assert b'ResponseClass="Success"' in first_chunk
    response.close()  # the connection drops
    await asyncio.sleep(0.2)
    (still,) = await mail.get_folder("inbox", shape="IdOnly")
    assert still.get("ResponseClass") == "Success"

    _assert_schema_valid(mail)


async def test_a_name_the_server_cannot_answer_fails_alone_and_is_named_in_the_log(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """One unresolvable name in Mail's batch must not take the others with it, and the log says
    which it was -- the line nobody could write on 2026-10-13."""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.folders")
    mail = Mail844(world)
    names = ("inbox", "archiveroot", "calendar")
    messages = await mail.get_folder(*names, shape="IdOnly")
    assert [m.findtext(f"{{{NS_M}}}ResponseCode") for m in messages] == [
        "NoError",
        "ErrorFolderNotFound",
        "NoError",
    ]
    lines = [r.getMessage() for r in caplog.records if r.name == "pyexchangeserver.ews.folders"]
    assert lines == [
        "distinguished folder not found: name=archiveroot op=GetFolder "
        f"user={world.address} ua={MAIL_844_UA}"
    ]
    _assert_schema_valid(mail)


async def test_adding_mail_844_does_not_change_what_the_iphone_sees(world: World) -> None:
    """The Journal is EWS-only: the phone's FolderSync lists exactly the folders it always did."""
    before = dict(world.iphone.folders)
    mail = Mail844(world)
    await mail.get_folder(*STANDARD_NAMES, shape="IdOnly")
    await mail.ews.sync_folder_hierarchy()
    await world.iphone.refresh_folders()
    assert world.iphone.folders == before
    assert "Journal" not in world.iphone.folders and "Finder" not in world.iphone.folders
    # m3c-01: nor the other provisioned standard folders (Sync Issues family, Recoverable Items).
    for name in (*SYNC_ISSUES_FAMILY, "Recoverable Items", "Deletions"):
        assert name not in world.iphone.folders, name
    assert {"Inbox", "Calendar", "Contacts", "Tasks", "Notes"} <= set(world.iphone.folders)
