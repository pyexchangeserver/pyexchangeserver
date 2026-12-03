"""A synthetic EAS client (the "Layer 2" test driver).

Speaks the real wire protocol — base64 query values, Basic auth, WBXML bodies —
built on the same codec the server uses, so it drives the server end-to-end in
tests without a Windows toolchain. It works against an in-process aiohttp
``TestClient`` or a real server (anything with an async ``post(url, data=,
headers=) -> response`` where the response has ``.status``, ``.read()`` and
``.headers``).
"""

from __future__ import annotations

import base64
from typing import Any
from urllib.parse import quote

from .protocol import COMMAND_NAMES
from .query import EasQuery, build_base64_query
from .transport import EAS_PATH, WBXML_CONTENT_TYPE
from .wbxml import Element, decode, encode


class EasClientError(Exception):
    def __init__(self, status: int, body: bytes) -> None:
        super().__init__(f"EAS request failed: HTTP {status}")
        self.status = status
        self.body = body


class EasClient:
    """Drives the EAS endpoint as a real client would.

    ``http`` is any aiohttp-style client with async ``post(url, data=, headers=)``
    and ``options(url)`` returning a response exposing ``.status``, ``.read()`` and
    ``.headers`` — an in-process ``TestClient`` or a live ``ClientSession``. It is
    typed loosely (``Any``) because aiohttp's client types don't share a single
    checkable interface at this seam.
    """

    def __init__(
        self,
        http: Any,
        *,
        username: str,
        password: str,
        device_id: str = "TestDevice1",
        device_type: str = "TestClient",
        protocol_version: str = "16.1",
        base_url: str = "",
    ) -> None:
        self._http = http
        self._device_id = device_id
        self._device_type = device_type
        self._version = protocol_version
        self._base_url = base_url
        token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        self._auth_header = f"Basic {token}"
        #: Policy key carried in every request's base64 query (None omits the
        #: field). Mutable on purpose — mirrors the Interop suite client's
        #: ChangePolicyKey, so tests can present a stale key mid-session.
        self.policy_key: int | None = None

    async def options(self) -> dict[str, str]:
        """Perform the OPTIONS handshake; return the response headers."""
        response = await self._http.options(self._base_url + EAS_PATH)
        if response.status != 200:
            raise EasClientError(response.status, await response.read())
        return dict(response.headers)

    async def send(
        self,
        command: str,
        request: Element | None,
        *,
        params: dict[str, str] | None = None,
    ) -> Element | None:
        """Send a command; return the decoded WBXML response tree (or None)."""
        if command not in COMMAND_NAMES.values():
            raise ValueError(f"unknown command {command!r}")
        query = build_base64_query(
            EasQuery(
                command=command,
                device_id=self._device_id,
                device_type=self._device_type,
                protocol_version=self._version,
                policy_key=self.policy_key,
                params=params or {},
            )
        )
        url = f"{self._base_url}{EAS_PATH}?{quote(query, safe='')}"
        body = encode(request) if request is not None else b""
        response = await self._http.post(
            url,
            data=body,
            headers={"Authorization": self._auth_header, "Content-Type": WBXML_CONTENT_TYPE},
        )
        payload = await response.read()
        if response.status != 200:
            raise EasClientError(response.status, payload)
        return decode(payload) if payload else None

    async def folder_sync(self, sync_key: str = "0") -> Element:
        """Issue a FolderSync and return the response tree."""
        request = Element("FolderHierarchy", "FolderSync")
        request.add(Element("FolderHierarchy", "SyncKey", text=sync_key))
        response = await self.send("FolderSync", request)
        assert response is not None
        return response

    async def folder_create(
        self,
        sync_key: str | None,
        display_name: str | None,
        *,
        parent_id: str | None = "0",
        folder_type: str | None = "12",
    ) -> Element:
        """Issue a FolderCreate; ``None`` omits that element (malformed-request tests)."""
        request = Element("FolderHierarchy", "FolderCreate")
        if sync_key is not None:
            request.add(Element("FolderHierarchy", "SyncKey", text=sync_key))
        if parent_id is not None:
            request.add(Element("FolderHierarchy", "ParentId", text=parent_id))
        if display_name is not None:
            request.add(Element("FolderHierarchy", "DisplayName", text=display_name))
        if folder_type is not None:
            request.add(Element("FolderHierarchy", "Type", text=folder_type))
        response = await self.send("FolderCreate", request)
        assert response is not None
        return response

    async def folder_delete(self, sync_key: str | None, server_id: str | None) -> Element:
        """Issue a FolderDelete; ``None`` omits that element (malformed-request tests)."""
        request = Element("FolderHierarchy", "FolderDelete")
        if sync_key is not None:
            request.add(Element("FolderHierarchy", "SyncKey", text=sync_key))
        if server_id is not None:
            request.add(Element("FolderHierarchy", "ServerId", text=server_id))
        response = await self.send("FolderDelete", request)
        assert response is not None
        return response

    async def folder_update(
        self,
        sync_key: str | None,
        server_id: str | None,
        display_name: str | None,
        *,
        parent_id: str | None = "0",
        request_status: str | None = None,
    ) -> Element:
        """Issue a FolderUpdate; ``None`` omits that element (malformed-request tests)."""
        request = Element("FolderHierarchy", "FolderUpdate")
        if request_status is not None:
            request.add(Element("FolderHierarchy", "Status", text=request_status))
        if sync_key is not None:
            request.add(Element("FolderHierarchy", "SyncKey", text=sync_key))
        if server_id is not None:
            request.add(Element("FolderHierarchy", "ServerId", text=server_id))
        if parent_id is not None:
            request.add(Element("FolderHierarchy", "ParentId", text=parent_id))
        if display_name is not None:
            request.add(Element("FolderHierarchy", "DisplayName", text=display_name))
        response = await self.send("FolderUpdate", request)
        assert response is not None
        return response

    async def provision_initial(self) -> Element:
        """Phase-1 Provision (download policy); returns the response tree.

        Carries settings:DeviceInformation, which 14.1+ initial requests must
        include or draw Status 165 ([MS-ASPROV] 3.2.5.1.1, MSASCMD_S21_TC03).
        """
        request = Element("Provision", "Provision")
        device_info = request.add(Element("Settings", "DeviceInformation"))
        info_set = device_info.add(Element("Settings", "Set"))
        info_set.add(Element("Settings", "Model", text=self._device_type))
        policy = request.add(Element("Provision", "Policies")).add(Element("Provision", "Policy"))
        policy.add(Element("Provision", "PolicyType", text="MS-EAS-Provisioning-WBXML"))
        response = await self.send("Provision", request)
        assert response is not None
        return response

    async def provision_ack(self, policy_key: str) -> Element:
        """Phase-2 Provision (acknowledge the policy); returns the response tree."""
        request = Element("Provision", "Provision")
        policy = request.add(Element("Provision", "Policies")).add(Element("Provision", "Policy"))
        policy.add(Element("Provision", "PolicyType", text="MS-EAS-Provisioning-WBXML"))
        policy.add(Element("Provision", "PolicyKey", text=policy_key))
        policy.add(Element("Provision", "Status", text="1"))
        response = await self.send("Provision", request)
        assert response is not None
        return response

    async def sync(
        self,
        collection_id: str,
        sync_key: str = "0",
        *,
        window_size: int | None = None,
        body_type: int | None = None,
        truncation_size: int | None = None,
        filter_type: int | None = None,
        commands: Element | None = None,
        get_changes: bool = True,
        deletes_as_moves: bool | None = None,
    ) -> Element:
        """Issue a Sync for one collection; return the response Collection element.

        Asserts the server sent a Collection ack — use :meth:`sync_poll` for a
        command-free poll that may legitimately come back as an empty response
        ([MS-ASCMD] R656/R667: no changes -> headers only, no body).
        """
        result = await self.sync_poll(
            collection_id,
            sync_key,
            window_size=window_size,
            body_type=body_type,
            truncation_size=truncation_size,
            filter_type=filter_type,
            commands=commands,
            get_changes=get_changes,
            deletes_as_moves=deletes_as_moves,
        )
        assert result is not None
        return result

    async def sync_poll(
        self,
        collection_id: str,
        sync_key: str = "0",
        *,
        window_size: int | None = None,
        body_type: int | None = None,
        truncation_size: int | None = None,
        filter_type: int | None = None,
        commands: Element | None = None,
        get_changes: bool = True,
        deletes_as_moves: bool | None = None,
    ) -> Element | None:
        """Issue a Sync; return the Collection element, or None on an empty response."""
        request = Element("AirSync", "Sync")
        collection = request.add(Element("AirSync", "Collections")).add(
            Element("AirSync", "Collection")
        )
        collection.add(Element("AirSync", "SyncKey", text=sync_key))
        collection.add(Element("AirSync", "CollectionId", text=collection_id))
        if deletes_as_moves is not None:
            collection.add(
                Element("AirSync", "DeletesAsMoves", text="1" if deletes_as_moves else "0")
            )
        if sync_key != "0" and get_changes:
            collection.add(Element("AirSync", "GetChanges", text="1"))
        if window_size is not None:
            collection.add(Element("AirSync", "WindowSize", text=str(window_size)))
        if body_type is not None or filter_type is not None:
            options = collection.add(Element("AirSync", "Options"))
            # FilterType leads the Options sequence (AirSync codepage) before the
            # airsyncbase:BodyPreference children.
            if filter_type is not None:
                options.add(Element("AirSync", "FilterType", text=str(filter_type)))
            if body_type == 4:
                # A client that wants the MIME body says so: MIMESupport 2 ("MIME for all
                # messages", [MS-ASCMD] 2.2.3.110) beside the Type 4 preference. Without it the
                # server never sends MIME.
                options.add(Element("AirSync", "MIMESupport", text="2"))
            if body_type is not None:
                pref = options.add(Element("AirSyncBase", "BodyPreference"))
                pref.add(Element("AirSyncBase", "Type", text=str(body_type)))
                if truncation_size is not None:
                    pref.add(Element("AirSyncBase", "TruncationSize", text=str(truncation_size)))
        if commands is not None:
            collection.add(commands)
        response = await self.send("Sync", request)
        if response is None:
            return None
        collection_out = response.find("Collections")
        assert collection_out is not None
        result = collection_out.find("Collection")
        assert result is not None
        return result

    async def get_item_estimate(self, collection_id: str, sync_key: str) -> Element:
        """Issue GetItemEstimate for one collection; return the Response element."""
        request = Element("GetItemEstimate", "GetItemEstimate")
        collection = request.add(Element("GetItemEstimate", "Collections")).add(
            Element("GetItemEstimate", "Collection")
        )
        collection.add(Element("AirSync", "SyncKey", text=sync_key))
        collection.add(Element("GetItemEstimate", "CollectionId", text=collection_id))
        response = await self.send("GetItemEstimate", request)
        assert response is not None
        result = response.find("Response")
        assert result is not None
        return result

    async def fetch_item(
        self, collection_id: str, server_id: str, *, body_type: int = 4
    ) -> Element:
        """ItemOperations Fetch of a full item; return the Fetch response element."""
        request = Element("ItemOperations", "ItemOperations")
        fetch = request.add(Element("ItemOperations", "Fetch"))
        fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
        fetch.add(Element("AirSync", "CollectionId", text=collection_id))
        fetch.add(Element("AirSync", "ServerId", text=server_id))
        options = fetch.add(Element("ItemOperations", "Options"))
        if body_type == 4:
            options.add(Element("AirSync", "MIMESupport", text="2"))  # see sync()
        options.add(Element("AirSyncBase", "BodyPreference")).add(
            Element("AirSyncBase", "Type", text=str(body_type))
        )
        return await self._item_operations_fetch(request)

    async def fetch_attachment(self, file_reference: str) -> Element:
        """ItemOperations Fetch of an attachment; return the Fetch response element."""
        request = Element("ItemOperations", "ItemOperations")
        fetch = request.add(Element("ItemOperations", "Fetch"))
        fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
        fetch.add(Element("AirSyncBase", "FileReference", text=file_reference))
        return await self._item_operations_fetch(request)

    async def _item_operations_fetch(self, request: Element) -> Element:
        response = await self.send("ItemOperations", request)
        assert response is not None
        result = response.find("Response")
        assert result is not None
        fetch = result.find("Fetch")
        assert fetch is not None
        return fetch

    async def sync_add(
        self, collection_id: str, sync_key: str, client_id: str, app_data: Element
    ) -> Element:
        """Sync a single client Add (create a PIM item); return the Collection."""
        commands = Element("AirSync", "Commands")
        add = commands.add(Element("AirSync", "Add"))
        add.add(Element("AirSync", "ClientId", text=client_id))
        add.add(app_data)
        return await self.sync(collection_id, sync_key, commands=commands, body_type=1)

    async def send_mail(
        self,
        mime: bytes,
        *,
        client_id: str,
        save_to_sent: bool = True,
        account_id: str | None = None,
    ) -> Element | None:
        """SendMail with a raw MIME message; returns None on success (empty 200)."""
        request = Element("ComposeMail", "SendMail")
        request.add(Element("ComposeMail", "ClientId", text=client_id))
        if account_id is not None:
            request.add(Element("ComposeMail", "AccountId", text=account_id))
        if save_to_sent:
            request.add(Element("ComposeMail", "SaveInSentItems"))
        request.add(Element("ComposeMail", "Mime", data=mime))
        return await self.send("SendMail", request)

    async def meeting_response(
        self,
        collection_id: str,
        request_id: str,
        user_response: int,
        *,
        send_response: bool = False,
    ) -> Element:
        """Respond to a meeting request (1 accept / 2 tentative / 3 decline)."""
        request = Element("MeetingResponse", "MeetingResponse")
        req = request.add(Element("MeetingResponse", "Request"))
        req.add(Element("MeetingResponse", "UserResponse", text=str(user_response)))
        req.add(Element("MeetingResponse", "CollectionId", text=collection_id))
        req.add(Element("MeetingResponse", "RequestId", text=request_id))
        if send_response:
            req.add(Element("MeetingResponse", "SendResponse"))
        response = await self.send("MeetingResponse", request)
        assert response is not None
        return response

    async def ping(self, *folders: tuple[str, str], heartbeat: int) -> Element:
        """Issue Ping monitoring (fid, class) folders; return the response tree."""
        request = Element("Ping", "Ping")
        request.add(Element("Ping", "HeartbeatInterval", text=str(heartbeat)))
        folders_el = request.add(Element("Ping", "Folders"))
        for fid, folder_class in folders:
            folder = folders_el.add(Element("Ping", "Folder"))
            folder.add(Element("Ping", "Id", text=fid))
            folder.add(Element("Ping", "Class", text=folder_class))
        response = await self.send("Ping", request)
        assert response is not None
        return response

    async def settings(self, *properties: Element) -> Element:
        """Issue a Settings command with the given property elements."""
        request = Element("Settings", "Settings")
        for prop in properties:
            request.add(prop)
        response = await self.send("Settings", request)
        assert response is not None
        return response
