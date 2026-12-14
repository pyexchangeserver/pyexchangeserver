"""Apple-shaped protocol clients for the Layer-1 harness (corpus generator, cross-client scenarios).

The server cannot tell a test from a device except by what is on the wire, so these put the
identifying shape on the wire: an iPhone is EAS **16.1**, base64 query, ``Apple-iPhone17C2/2306.84``
(a captured UA from 2026-07-31), the protocol version and the PolicyKey in
headers as well as in the query; a Mac is EWS with ``RequestServerVersion Exchange2007_SP1`` and
``AppleExchangeWebServices/836.40.1 Mail/16.0``. The request *content* builders mimic what those
clients send for a bring-up. They are synthetic, our model of the devices: what a real Mac and
iPhone sent is in the sanitised recordings of ``tests/device/real/corpus_real/``, which
``tests/device/real/test_replay_real.py`` replays.

``EasClient`` / ``EwsClient`` from ``pyexchangeserver`` do the HTTP; this module only adds headers
(:class:`AppleHttp`) and builds the iOS-style request trees.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from inprocess_server import InProcessServer
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient

IPHONE_UA = "Apple-iPhone17C2/2306.84"
IPHONE_DEVICE_ID = "ApplF9LXQ3TZMN7C"
IPHONE_PROTOCOL = "16.1"
MAC_EWS_UA = "AppleExchangeWebServices/836.40.1 Mail/16.0"
MAC_EWS_VERSION = "Exchange2007_SP1"

#: FolderSync ``Type`` ([MS-ASCMD] 2.2.3.186.3) of the five default folders an iPhone syncs.
EAS_FOLDER_TYPES = {"inbox": "2", "calendar": "8", "contacts": "9", "tasks": "7", "notes": "10"}
#: The Sync ``Class`` / collection kind of each of them.
EAS_KIND = {
    "inbox": "Email",
    "calendar": "Calendar",
    "contacts": "Contacts",
    "tasks": "Tasks",
    "notes": "Notes",
}


class AppleHttp:
    """An aiohttp-style client that adds a device's constant (and live) headers to each request."""

    def __init__(
        self,
        http: Any,
        headers: Mapping[str, str],
        live: Callable[[], Mapping[str, str]] | None = None,
    ) -> None:
        self._http = http
        self._headers = dict(headers)
        self._live = live

    def _merged(self, extra: Mapping[str, str] | None) -> dict[str, str]:
        merged = dict(self._headers)
        if self._live is not None:
            merged.update(self._live())
        merged.update(extra or {})
        return merged

    async def post(
        self, url: Any, *, data: Any = None, headers: Mapping[str, str] | None = None
    ) -> Any:
        return await self._http.post(url, data=data, headers=self._merged(headers))

    async def options(self, url: Any, *, headers: Mapping[str, str] | None = None) -> Any:
        return await self._http.options(url, headers=self._merged(headers))


def iphone_eas(
    server: InProcessServer, address: str, *, device_id: str = IPHONE_DEVICE_ID
) -> EasClient:
    """An iPhone-shaped EAS client (16.1; sends ``X-MS-PolicyKey`` once provisioned)."""
    account = server.account(address)

    def live() -> dict[str, str]:
        key = client.policy_key
        return {"X-MS-PolicyKey": str(key)} if key else {}

    http = AppleHttp(
        server.http(),
        {"User-Agent": IPHONE_UA, "MS-ASProtocolVersion": IPHONE_PROTOCOL, "Accept": "*/*"},
        live,
    )
    client = EasClient(
        http,
        username=account.address,
        password=account.password,
        device_id=device_id,
        device_type="iPhone",
        protocol_version=IPHONE_PROTOCOL,
    )
    return client


def mac_ews(server: InProcessServer, address: str, *, version: str = MAC_EWS_VERSION) -> EwsClient:
    """A macOS-Mail-shaped EWS client (``RequestServerVersion Exchange2007_SP1``)."""
    account = server.account(address)
    http = AppleHttp(server.http(), {"User-Agent": MAC_EWS_UA})
    return EwsClient(http, username=account.address, password=account.password, version=version)


# --------------------------------------------------------------------------- #
# iOS-style EAS request trees
# --------------------------------------------------------------------------- #


def provision_phase1(model: str = "iPhone17,2") -> Element:
    """Provision: DeviceInformation + a request for the provisioning policy."""
    request = Element("Provision", "Provision")
    info = request.add(Element("Settings", "DeviceInformation")).add(Element("Settings", "Set"))
    info.add(Element("Settings", "Model", text=model))
    info.add(Element("Settings", "FriendlyName", text="iPhone"))
    info.add(Element("Settings", "OS", text="iOS 26.5.2"))
    info.add(Element("Settings", "OSLanguage", text="en-us"))
    info.add(Element("Settings", "UserAgent", text=IPHONE_UA))
    policy = request.add(Element("Provision", "Policies")).add(Element("Provision", "Policy"))
    policy.add(Element("Provision", "PolicyType", text="MS-EAS-Provisioning-WBXML"))
    return request


def provision_ack(policy_key: str) -> Element:
    """Provision phase 2: acknowledge the policy that was downloaded."""
    request = Element("Provision", "Provision")
    policy = request.add(Element("Provision", "Policies")).add(Element("Provision", "Policy"))
    policy.add(Element("Provision", "PolicyType", text="MS-EAS-Provisioning-WBXML"))
    policy.add(Element("Provision", "PolicyKey", text=policy_key))
    policy.add(Element("Provision", "Status", text="1"))
    return request


@dataclass
class SyncCollection:
    """One ``Collection`` of an iOS Sync request."""

    collection_id: str
    sync_key: str = "0"
    kind: str = "Email"  # Email | Calendar | Contacts | Tasks | Notes
    commands: Element | None = None
    window_size: int = 100


def _options(kind: str) -> Element:
    """Per-class Options. ``FilterType`` stays 0 (everything): the replay corpus must not depend
    on today's date (a real device's "last week" window would empty the mailbox as time passes)."""
    options = Element("AirSync", "Options")
    options.add(Element("AirSync", "FilterType", text="0"))
    if kind == "Email":
        # The real iPhone states Conflict 0 (the client wins) in its email Options only; Calendar,
        # Contacts, Tasks and Notes carry none (captured).
        options.add(Element("AirSync", "Conflict", text="0"))
    preference = options.add(Element("AirSyncBase", "BodyPreference"))
    preference.add(Element("AirSyncBase", "Type", text="2" if kind == "Email" else "1"))
    if kind == "Email":
        preference.add(Element("AirSyncBase", "TruncationSize", text="51200"))
    return options


def sync_request(collections: Sequence[SyncCollection]) -> Element:
    """A multi-collection Sync like iOS sends: priming (key 0) is bare, later ones fetch changes."""
    request = Element("AirSync", "Sync")
    holder = request.add(Element("AirSync", "Collections"))
    for item in collections:
        collection = holder.add(Element("AirSync", "Collection"))
        collection.add(Element("AirSync", "SyncKey", text=item.sync_key))
        collection.add(Element("AirSync", "CollectionId", text=item.collection_id))
        if item.sync_key != "0":
            if item.kind == "Email":
                collection.add(Element("AirSync", "DeletesAsMoves", text="1"))
            collection.add(Element("AirSync", "GetChanges", text="1"))
            collection.add(Element("AirSync", "WindowSize", text=str(item.window_size)))
            collection.add(_options(item.kind))
            if item.commands is not None:
                collection.add(item.commands)
    return request


def ping_request(folders: Sequence[tuple[str, str]], heartbeat: int = 900) -> Element:
    """Ping the given ``(collection id, class)`` folders (iOS asks for 900 s)."""
    request = Element("Ping", "Ping")
    request.add(Element("Ping", "HeartbeatInterval", text=str(heartbeat)))
    holder = request.add(Element("Ping", "Folders"))
    for folder_id, folder_class in folders:
        folder = holder.add(Element("Ping", "Folder"))
        folder.add(Element("Ping", "Id", text=folder_id))
        folder.add(Element("Ping", "Class", text=folder_class))
    return request


def meeting_response_request(collection_id: str, request_id: str, user_response: int) -> Element:
    """The captured iPhone MeetingResponse: UserResponse, CollectionId, RequestId -- and nothing
    else (in particular no ``SendResponse``; captured 2026-07-31)."""
    request = Element("MeetingResponse", "MeetingResponse")
    entry = request.add(Element("MeetingResponse", "Request"))
    entry.add(Element("MeetingResponse", "UserResponse", text=str(user_response)))
    entry.add(Element("MeetingResponse", "CollectionId", text=collection_id))
    entry.add(Element("MeetingResponse", "RequestId", text=request_id))
    return request


def gal_search_request(query: str, range_: str = "0-100") -> Element:
    """The iPhone's recipient autocomplete (live capture 2026-10-15, iOS 26): Search on the GAL
    store, the text typed so far as the Query, ``Options > Range`` of ``0-100`` -- 101 entries; iOS
    always asks for that, and it must be answered (not Status 12)."""
    request = Element("Search", "Search")
    store = request.add(Element("Search", "Store"))
    store.add(Element("Search", "Name", text="GAL"))
    store.add(Element("Search", "Query", text=query))
    store.add(Element("Search", "Options")).add(Element("Search", "Range", text=range_))
    return request
