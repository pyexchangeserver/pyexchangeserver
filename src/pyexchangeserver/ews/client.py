"""A synthetic EWS client (the "Layer 2" test driver).

Speaks the real wire protocol — SOAP 1.1 envelopes, Basic auth, the two
Exchange namespaces — so it drives the server end-to-end in tests without a
macOS client, mirroring :class:`pyexchangeserver.eas.client.EasClient`. It
works against an in-process aiohttp ``TestClient`` or a real server (anything
with an async ``post(url, data=, headers=) -> response`` where the response has
``.status``, ``.read()`` and ``.headers``).
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
from typing import Any
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape, quoteattr

from defusedxml import ElementTree as SafeET

from .folders import DISTINGUISHED_ROLE_BY_NAME, UNBACKED_DISTINGUISHED_NAMES
from .soap import NS_M, NS_T, build_request_envelope, first_child
from .transport import EWS_PATH


class EwsClientError(Exception):
    def __init__(self, status: int, body: bytes) -> None:
        super().__init__(f"EWS request failed: HTTP {status}")
        self.status = status
        self.body = body


class EwsClient:
    """Drives the EWS endpoint as a real client would.

    ``http`` is any aiohttp-style client with async ``post(url, data=, headers=)``
    and ``options(url)`` returning a response exposing ``.status``, ``.read()``
    and ``.headers`` — an in-process ``TestClient`` or a live ``ClientSession``.
    It is typed loosely (``Any``) because aiohttp's client types don't share a
    single checkable interface at this seam.
    """

    def __init__(
        self,
        http: Any,
        *,
        username: str,
        password: str,
        version: str = "Exchange2013_SP1",
        base_url: str = "",
    ) -> None:
        self._http = http
        self._version = version
        self._base_url = base_url
        token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        self._auth_header = f"Basic {token}"

    async def options(self) -> dict[str, str]:
        """Probe the endpoint with OPTIONS; return the response headers."""
        response = await self._http.options(self._base_url + EWS_PATH)
        if response.status != 200:
            raise EwsClientError(response.status, await response.read())
        return dict(response.headers)

    async def call(self, body_xml: str, *, header_xml: str = "") -> Element:
        """POST an ``m:*`` request fragment; return the response body's first child.

        The fragment is wrapped in the request envelope (which declares the
        ``m:``/``t:`` prefixes); the returned element is the ``m:*Response``
        operation element parsed from the response envelope. ``header_xml`` adds extra
        SOAP header elements (for example a ``t:TimeZoneContext``).
        """
        envelope = build_request_envelope(body_xml, version=self._version, header_xml=header_xml)
        response = await self._http.post(
            self._base_url + EWS_PATH,
            data=envelope.encode("utf-8"),
            headers={
                "Authorization": self._auth_header,
                "Content-Type": 'text/xml; charset="utf-8"',
            },
        )
        payload = await response.read()
        if response.status != 200:
            raise EwsClientError(response.status, payload)
        root = SafeET.fromstring(payload)
        body = first_child(root, "Body")
        operation = next(iter(body), None) if body is not None else None
        if operation is None:
            raise EwsClientError(response.status, payload)
        return operation

    async def get_folder(self, *ids: str, shape: str = "Default") -> list[Element]:
        """Issue a GetFolder; return the ``m:GetFolderResponseMessage`` elements.

        Each id is either a distinguished folder name (``"inbox"``, ...) or an
        opaque FolderId string from an earlier response; the two are told apart
        by membership in the known distinguished-name set.
        """
        parts = [self._folder_ref(value) for value in ids]
        body_xml = (
            "<m:GetFolder>"
            f"<m:FolderShape><t:BaseShape>{shape}</t:BaseShape></m:FolderShape>"
            f"<m:FolderIds>{''.join(parts)}</m:FolderIds>"
            "</m:GetFolder>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}GetFolderResponseMessage")

    def _folder_ref(self, value: str) -> str:
        """A t:DistinguishedFolderId/t:FolderId element for a folder reference."""
        if (
            value.lower() in DISTINGUISHED_ROLE_BY_NAME
            or value.lower() in UNBACKED_DISTINGUISHED_NAMES
        ):
            return f"<t:DistinguishedFolderId Id={quoteattr(value)}/>"
        return f"<t:FolderId Id={quoteattr(value)}/>"

    async def create_folder(
        self, parent: str, display_name: str, folder_class: str | None = None
    ) -> list[Element]:
        """Issue a CreateFolder for one t:Folder; return its response messages.

        ``parent`` is a distinguished name or opaque FolderId (resolved as in
        :meth:`get_folder`). ``folder_class`` emits an explicit t:FolderClass
        (which precedes t:DisplayName in the BaseFolderType sequence); absent,
        the server defaults the class from the element type (IPF.Note).
        """
        class_xml = f"<t:FolderClass>{escape(folder_class)}</t:FolderClass>" if folder_class else ""
        body_xml = (
            "<m:CreateFolder>"
            f"<m:ParentFolderId>{self._folder_ref(parent)}</m:ParentFolderId>"
            f"<m:Folders><t:Folder>{class_xml}"
            f"<t:DisplayName>{escape(display_name)}</t:DisplayName>"
            "</t:Folder></m:Folders>"
            "</m:CreateFolder>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateFolderResponseMessage")

    async def delete_folder(
        self, *folder_ids: str, delete_type: str = "HardDelete"
    ) -> list[Element]:
        """Issue a DeleteFolder; return the ``m:DeleteFolderResponseMessage`` elements."""
        ids = "".join(self._folder_ref(value) for value in folder_ids)
        body_xml = (
            f"<m:DeleteFolder DeleteType={quoteattr(delete_type)}>"
            f"<m:FolderIds>{ids}</m:FolderIds>"
            "</m:DeleteFolder>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}DeleteFolderResponseMessage")

    async def empty_folder(
        self, *folder_ids: str, delete_type: str = "HardDelete", delete_subfolders: bool = False
    ) -> list[Element]:
        """Issue an EmptyFolder; return the ``m:EmptyFolderResponseMessage`` elements.

        Each folder id is a distinguished name or opaque FolderId (resolved as
        in :meth:`get_folder`). ``delete_subfolders`` maps to the
        DeleteSubFolders attribute — the server also removes the folder's
        subfolder subtrees.
        """
        ids = "".join(self._folder_ref(value) for value in folder_ids)
        sub = "true" if delete_subfolders else "false"
        body_xml = (
            f'<m:EmptyFolder DeleteType={quoteattr(delete_type)} DeleteSubFolders="{sub}">'
            f"<m:FolderIds>{ids}</m:FolderIds>"
            "</m:EmptyFolder>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}EmptyFolderResponseMessage")

    async def _current_change_key(self, id_value, tag_local, fetch) -> str | None:  # type: ignore[no-untyped-def]
        """The current ChangeKey of an item/folder, via an IdOnly fetch (so a strict
        client always sends the up-to-date optimistic-concurrency stamp)."""
        for message in await fetch(id_value, shape="IdOnly"):
            found = message.find(f".//{{{NS_T}}}{tag_local}")
            if found is not None and found.get("ChangeKey"):
                return found.get("ChangeKey")
        return None

    async def update_folder(self, folder_id: str, *, display_name: str) -> list[Element]:
        """Issue an UpdateFolder renaming one folder; return its response messages.

        The single t:FolderChange sets folder:DisplayName — the one folder
        field the server maps.
        """
        change_key = await self._current_change_key(folder_id, "FolderId", self.get_folder)
        ck_attr = f" ChangeKey={quoteattr(change_key)}" if change_key else ""
        body_xml = (
            "<m:UpdateFolder><m:FolderChanges><t:FolderChange>"
            f"<t:FolderId Id={quoteattr(folder_id)}{ck_attr}/>"
            '<t:Updates><t:SetFolderField><t:FieldURI FieldURI="folder:DisplayName"/>'
            f"<t:Folder><t:DisplayName>{escape(display_name)}</t:DisplayName></t:Folder>"
            "</t:SetFolderField></t:Updates>"
            "</t:FolderChange></m:FolderChanges></m:UpdateFolder>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateFolderResponseMessage")

    async def move_folder(self, *folder_ids: str, to_folder: str) -> list[Element]:
        """Issue a MoveFolder; return the ``m:MoveFolderResponseMessage`` elements.

        ``to_folder`` is a distinguished name or opaque FolderId (resolved as
        in :meth:`get_folder`).
        """
        ids = "".join(self._folder_ref(value) for value in folder_ids)
        body_xml = (
            "<m:MoveFolder>"
            f"<m:ToFolderId>{self._folder_ref(to_folder)}</m:ToFolderId>"
            f"<m:FolderIds>{ids}</m:FolderIds>"
            "</m:MoveFolder>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}MoveFolderResponseMessage")

    async def copy_folder(self, *folder_ids: str, to_folder: str) -> list[Element]:
        """Issue a CopyFolder; return the ``m:CopyFolderResponseMessage`` elements.

        ``to_folder`` is a distinguished name or opaque FolderId (resolved as
        in :meth:`get_folder`).
        """
        ids = "".join(self._folder_ref(value) for value in folder_ids)
        body_xml = (
            "<m:CopyFolder>"
            f"<m:ToFolderId>{self._folder_ref(to_folder)}</m:ToFolderId>"
            f"<m:FolderIds>{ids}</m:FolderIds>"
            "</m:CopyFolder>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CopyFolderResponseMessage")

    async def find_folder(
        self, parent: str, traversal: str = "Shallow", *, shape: str = "Default"
    ) -> list[Element]:
        """Issue a FindFolder over one parent; return its response messages.

        ``parent`` is a distinguished name or opaque FolderId (resolved as in
        :meth:`get_folder`).
        """
        body_xml = (
            f"<m:FindFolder Traversal={quoteattr(traversal)}>"
            f"<m:FolderShape><t:BaseShape>{shape}</t:BaseShape></m:FolderShape>"
            f"<m:ParentFolderIds>{self._folder_ref(parent)}</m:ParentFolderIds>"
            "</m:FindFolder>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}FindFolderResponseMessage")

    async def find_item(
        self,
        parent: str,
        *,
        shape: str = "Default",
        max_entries: int | None = None,
        offset: int = 0,
        base_point: str = "Beginning",
        query_string: str | None = None,
        sort_order: Sequence[tuple[str, str]] | None = None,
        contacts_view: dict[str, str] | None = None,
    ) -> list[Element]:
        """Issue a Shallow FindItem over one parent; return its response messages.

        ``parent`` is a distinguished name or opaque FolderId (resolved as in
        :meth:`get_folder`). ``max_entries``/``offset``/``base_point`` emit an
        m:IndexedPageItemView; with ``max_entries``/``offset`` defaulted and a
        Beginning base point no view is sent and the server returns its first page
        (at most ``FIND_COUNT_LIMIT`` items, ``IncludesLastItemInRange`` false when
        the folder goes on). ``query_string`` emits an m:QueryString (the AQS/KQL server-side
        filter). ``sort_order`` is a sequence of
        ``(FieldURI, "Ascending"|"Descending")`` emitted as m:SortOrder/t:FieldOrder.
        ``contacts_view`` is a mapping of m:ContactsView attributes (e.g.
        ``{"MaxEntriesReturned": "10", "InitialName": "a"}``).
        """
        view = ""
        if max_entries is not None or offset or base_point != "Beginning":
            max_attr = f' MaxEntriesReturned="{max_entries}"' if max_entries is not None else ""
            view = f'<m:IndexedPageItemView{max_attr} Offset="{offset}" BasePoint="{base_point}"/>'
        if contacts_view is not None:
            attrs = "".join(f' {name}="{escape(value)}"' for name, value in contacts_view.items())
            view += f"<m:ContactsView{attrs}/>"
        sort = ""
        if sort_order:
            orders = "".join(
                f'<t:FieldOrder Order="{order}"><t:FieldURI FieldURI="{uri}"/></t:FieldOrder>'
                for uri, order in sort_order
            )
            sort = f"<m:SortOrder>{orders}</m:SortOrder>"
        query = ""
        if query_string is not None:
            query = f"<m:QueryString>{escape(query_string)}</m:QueryString>"
        body_xml = (
            '<m:FindItem Traversal="Shallow">'
            f"<m:ItemShape><t:BaseShape>{shape}</t:BaseShape></m:ItemShape>"
            f"{view}"
            f"{sort}"
            f"<m:ParentFolderIds>{self._folder_ref(parent)}</m:ParentFolderIds>"
            f"{query}"
            "</m:FindItem>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}FindItemResponseMessage")

    async def get_item(
        self,
        *item_ids: str,
        shape: str = "Default",
        include_mime: bool = False,
        body_type: str | None = None,
    ) -> list[Element]:
        """Issue a GetItem; return the ``m:GetItemResponseMessage`` elements.

        Each id is an opaque ItemId string from an earlier response. ItemShape
        children follow the ItemResponseShapeType sequence: BaseShape,
        IncludeMimeContent, BodyType.
        """
        ids = "".join(f"<t:ItemId Id={quoteattr(value)}/>" for value in item_ids)
        mime_xml = "<t:IncludeMimeContent>true</t:IncludeMimeContent>" if include_mime else ""
        body_xml = f"<t:BodyType>{escape(body_type)}</t:BodyType>" if body_type else ""
        body_xml_request = (
            "<m:GetItem>"
            f"<m:ItemShape><t:BaseShape>{shape}</t:BaseShape>{mime_xml}{body_xml}</m:ItemShape>"
            f"<m:ItemIds>{ids}</m:ItemIds>"
            "</m:GetItem>"
        )
        response = await self.call(body_xml_request)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}GetItemResponseMessage")

    async def create_item(
        self,
        message_disposition: str,
        *,
        mime: bytes | None = None,
        subject: str | None = None,
        body: str | None = None,
        to: Sequence[str] | None = None,
        cc: Sequence[str] | None = None,
        bcc: Sequence[str] | None = None,
        saved_folder: str | None = None,
    ) -> list[Element]:
        """Issue a CreateItem carrying one t:Message; return its response messages.

        ``mime`` sends ready-made RFC 5322 bytes as t:MimeContent; otherwise
        the message is described by ``subject``/``body`` (Text)/``to``/``cc``/
        ``bcc``. ``saved_folder`` is a distinguished name or opaque FolderId for
        m:SavedItemFolderId (resolved as in :meth:`get_folder`).
        """

        def _boxes(tag: str, addresses: Sequence[str]) -> str:
            boxes = "".join(
                f"<t:Mailbox><t:EmailAddress>{escape(address)}</t:EmailAddress></t:Mailbox>"
                for address in addresses
            )
            return f"<t:{tag}>{boxes}</t:{tag}>"

        parts: list[str] = []
        if mime is not None:
            parts.append(f"<t:MimeContent>{base64.b64encode(mime).decode('ascii')}</t:MimeContent>")
        if subject is not None:
            parts.append(f"<t:Subject>{escape(subject)}</t:Subject>")
        if body is not None:
            parts.append(f'<t:Body BodyType="Text">{escape(body)}</t:Body>')
        # ToRecipients/CcRecipients/BccRecipients follow the MessageType sequence.
        if to:
            parts.append(_boxes("ToRecipients", to))
        if cc:
            parts.append(_boxes("CcRecipients", cc))
        if bcc:
            parts.append(_boxes("BccRecipients", bcc))
        saved_xml = ""
        if saved_folder is not None:
            ref = self._folder_ref(saved_folder)
            saved_xml = f"<m:SavedItemFolderId>{ref}</m:SavedItemFolderId>"
        body_xml = (
            f"<m:CreateItem MessageDisposition={quoteattr(message_disposition)}>"
            f"{saved_xml}<m:Items><t:Message>{''.join(parts)}</t:Message></m:Items>"
            "</m:CreateItem>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")

    async def create_pim_item(
        self,
        element: str,
        fields_xml: str,
        *,
        saved_folder: str | None = None,
        header_xml: str = "",
    ) -> list[Element]:
        """Issue a CreateItem carrying one typed PIM item; return its response messages.

        ``element`` is the typed element's local name (``"Contact"``, ``"Task"``,
        ``"CalendarItem"``) and ``fields_xml`` its ready-made ``t:``-prefixed
        children (values escaped by the caller). ``saved_folder`` is a
        distinguished name or opaque FolderId for m:SavedItemFolderId (resolved
        as in :meth:`get_folder`); absent, the server saves into the class's
        well-known folder. ``header_xml`` adds SOAP header elements (a ``t:TimeZoneContext``).
        """
        saved_xml = ""
        if saved_folder is not None:
            ref = self._folder_ref(saved_folder)
            saved_xml = f"<m:SavedItemFolderId>{ref}</m:SavedItemFolderId>"
        body_xml = (
            "<m:CreateItem>"
            f"{saved_xml}<m:Items><t:{element}>{fields_xml}</t:{element}></m:Items>"
            "</m:CreateItem>"
        )
        response = await self.call(body_xml, header_xml=header_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")

    async def create_calendar_meeting(
        self,
        subject: str,
        start: str,
        end: str,
        *,
        required: Sequence[str] = (),
        optional: Sequence[str] = (),
        resources: Sequence[str] = (),
        location: str | None = None,
        allow_new_time_proposal: bool | None = None,
        send_meeting_invitations: str = "SendToAllAndSaveCopy",
        recurrence_xml: str = "",
        zone_xml: str = "",
        zone_id_xml: str = "",
        header_xml: str = "",
        all_day: bool = False,
    ) -> list[Element]:
        """Issue a CreateItem for one t:CalendarItem with attendees.

        ``start``/``end`` are xs:dateTime strings; ``required``/``optional``/
        ``resources`` are SMTP addresses for t:RequiredAttendees/
        t:OptionalAttendees/t:Resources (a resource is a bookable room —
        [MS-OXWSMTGS] §2.2.4.3). ``allow_new_time_proposal`` sets
        t:AllowNewTimeProposal (absent leaves it unset — the server default of
        allowed). ``send_meeting_invitations`` sets the SendMeetingInvitations
        attribute — with a send value the server queues the iMIP REQUEST; SendToNone saves a
        meeting that is not sent yet (IsMeeting true, MeetingRequestWasSent false), and an
        item with no attendees stays a personal appointment.
        ``recurrence_xml`` is a ready-made ``t:Recurrence``; ``zone_xml`` ready-made
        ``t:MeetingTimeZone`` / ``t:StartTimeZone`` / ``t:EndTimeZone`` elements (they sit
        between Recurrence and AllowNewTimeProposal in the schema sequence) and
        ``zone_id_xml`` ready-made ``t:StartTimeZoneId`` / ``t:EndTimeZoneId`` (after it);
        ``header_xml`` adds SOAP header elements (a ``t:TimeZoneContext``); ``all_day`` sets
        ``t:IsAllDayEvent`` (``start`` / ``end`` are then the instants of local midnight).
        """
        parts = [
            f"<t:Subject>{escape(subject)}</t:Subject>",
            f"<t:Start>{escape(start)}</t:Start>",
            f"<t:End>{escape(end)}</t:End>",
        ]
        if all_day:
            parts.append("<t:IsAllDayEvent>true</t:IsAllDayEvent>")
        if location is not None:
            parts.append(f"<t:Location>{escape(location)}</t:Location>")
        # Required/Optional/Resources follow this order in the CalendarItemType schema.
        for tag, addresses in (
            ("RequiredAttendees", required),
            ("OptionalAttendees", optional),
            ("Resources", resources),
        ):
            if addresses:
                boxes = "".join(
                    "<t:Attendee><t:Mailbox>"
                    f"<t:EmailAddress>{escape(address)}</t:EmailAddress>"
                    "</t:Mailbox></t:Attendee>"
                    for address in addresses
                )
                parts.append(f"<t:{tag}>{boxes}</t:{tag}>")
        # Recurrence and the zone elements follow the attendee lists, then
        # AllowNewTimeProposal, then the zone Ids (CalendarItemType sequence).
        parts.append(recurrence_xml)
        parts.append(zone_xml)
        if allow_new_time_proposal is not None:
            flag = "true" if allow_new_time_proposal else "false"
            parts.append(f"<t:AllowNewTimeProposal>{flag}</t:AllowNewTimeProposal>")
        parts.append(zone_id_xml)
        body_xml = (
            f"<m:CreateItem SendMeetingInvitations={quoteattr(send_meeting_invitations)}>"
            f"<m:Items><t:CalendarItem>{''.join(parts)}</t:CalendarItem></m:Items>"
            "</m:CreateItem>"
        )
        response = await self.call(body_xml, header_xml=header_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")

    async def _meeting_response_object(
        self,
        element: str,
        reference_item_id: str,
        *,
        proposed_start: str | None = None,
        proposed_end: str | None = None,
    ) -> list[Element]:
        """Issue a CreateItem carrying one meeting response object ([MS-OXWSMTGS]).

        ``proposed_start``/``proposed_end`` add t:ProposedStart/t:ProposedEnd —
        the real-client new-time-proposal ride-along on an RSVP verb.
        """
        proposed = ""
        if proposed_start is not None:
            proposed += f"<t:ProposedStart>{escape(proposed_start)}</t:ProposedStart>"
        if proposed_end is not None:
            proposed += f"<t:ProposedEnd>{escape(proposed_end)}</t:ProposedEnd>"
        body_xml = (
            '<m:CreateItem MessageDisposition="SendAndSaveCopy">'
            f"<m:Items><t:{element}>"
            f"<t:ReferenceItemId Id={quoteattr(reference_item_id)}/>{proposed}"
            f"</t:{element}></m:Items>"
            "</m:CreateItem>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")

    async def accept_item(
        self,
        reference_item_id: str,
        *,
        tentative: bool = False,
        proposed_start: str | None = None,
        proposed_end: str | None = None,
    ) -> list[Element]:
        """Accept (or tentatively accept) a stored meeting request by ItemId.

        The server queues the iMIP REPLY to the organizer and returns the
        materialised t:CalendarItem's ItemId in the response's m:Items. Passing
        ``proposed_start``/``proposed_end`` also threads an iMIP COUNTER (the
        Outlook new-time-proposal flow).
        """
        element = "TentativelyAcceptItem" if tentative else "AcceptItem"
        return await self._meeting_response_object(
            element, reference_item_id, proposed_start=proposed_start, proposed_end=proposed_end
        )

    async def decline_item(
        self,
        reference_item_id: str,
        *,
        proposed_start: str | None = None,
        proposed_end: str | None = None,
    ) -> list[Element]:
        """Decline a stored meeting request by ItemId (queues the REPLY; no item)."""
        return await self._meeting_response_object(
            "DeclineItem",
            reference_item_id,
            proposed_start=proposed_start,
            proposed_end=proposed_end,
        )

    async def propose_new_time(
        self, reference_item_id: str, proposed_start: str, proposed_end: str
    ) -> list[Element]:
        """Propose a new meeting time for a stored request by ItemId ([MS-OXWSMTGS]).

        Carries t:ProposedStart/t:ProposedEnd (xs:dateTime); the server threads an
        iMIP COUNTER to the organizer and returns no item.
        """
        body_xml = (
            '<m:CreateItem MessageDisposition="SendAndSaveCopy">'
            "<m:Items><t:ProposeNewTime>"
            f"<t:ReferenceItemId Id={quoteattr(reference_item_id)}/>"
            f"<t:ProposedStart>{escape(proposed_start)}</t:ProposedStart>"
            f"<t:ProposedEnd>{escape(proposed_end)}</t:ProposedEnd>"
            "</t:ProposeNewTime></m:Items>"
            "</m:CreateItem>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")

    async def cancel_calendar_item(self, reference_item_id: str) -> list[Element]:
        """Cancel one's own meeting by ItemId (queues the CANCEL, marks it cancelled)."""
        return await self._meeting_response_object("CancelCalendarItem", reference_item_id)

    async def delete_item(
        self,
        *item_ids: str,
        delete_type: str = "MoveToDeletedItems",
        send_meeting_cancellations: str | None = None,
    ) -> list[Element]:
        """Issue a DeleteItem; return the ``m:DeleteItemResponseMessage`` elements.

        ``send_meeting_cancellations`` (SendToNone / SendOnlyToAll /
        SendToAllAndSaveCopy) emits the SendMeetingCancellations attribute —
        with a send value the server queues the iMIP CANCEL before deleting an
        organizer's meeting.
        """
        cancel_attr = ""
        if send_meeting_cancellations is not None:
            cancel_attr = f" SendMeetingCancellations={quoteattr(send_meeting_cancellations)}"
        ids = "".join(f"<t:ItemId Id={quoteattr(value)}/>" for value in item_ids)
        body_xml = (
            f"<m:DeleteItem DeleteType={quoteattr(delete_type)}{cancel_attr}>"
            f"<m:ItemIds>{ids}</m:ItemIds>"
            "</m:DeleteItem>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}DeleteItemResponseMessage")

    async def move_item(self, *item_ids: str, to_folder: str) -> list[Element]:
        """Issue a MoveItem; return the ``m:MoveItemResponseMessage`` elements.

        ``to_folder`` is a distinguished name or opaque FolderId (resolved as
        in :meth:`get_folder`).
        """
        ids = "".join(f"<t:ItemId Id={quoteattr(value)}/>" for value in item_ids)
        body_xml = (
            "<m:MoveItem>"
            f"<m:ToFolderId>{self._folder_ref(to_folder)}</m:ToFolderId>"
            f"<m:ItemIds>{ids}</m:ItemIds>"
            "</m:MoveItem>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}MoveItemResponseMessage")

    async def copy_item(self, *item_ids: str, to_folder: str) -> list[Element]:
        """Issue a CopyItem; return the ``m:CopyItemResponseMessage`` elements.

        ``to_folder`` is a distinguished name or opaque FolderId (resolved as
        in :meth:`get_folder`). Each success carries the copy's new ItemId.
        """
        ids = "".join(f"<t:ItemId Id={quoteattr(value)}/>" for value in item_ids)
        body_xml = (
            "<m:CopyItem>"
            f"<m:ToFolderId>{self._folder_ref(to_folder)}</m:ToFolderId>"
            f"<m:ItemIds>{ids}</m:ItemIds>"
            "</m:CopyItem>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CopyItemResponseMessage")

    async def update_item(
        self,
        item_id: str,
        set_fields: dict[str, str],
        delete_fields: Sequence[str] = (),
        *,
        append_body: str | None = None,
        change_key: str | None = None,
        send_meeting_invitations_or_cancellations: str | None = None,
        set_xml: dict[str, str] | None = None,
        header_xml: str = "",
    ) -> list[Element]:
        """Issue an UpdateItem with one t:ItemChange; return its response messages.

        ``set_fields`` maps a FieldURI to its string value (for example
        ``{"message:IsRead": "true"}``); values are wrapped in a t:Message
        child named after the FieldURI's local part (item:Body gets
        ``BodyType="Text"``). ``delete_fields`` lists FieldURIs to emit as
        t:DeleteItemField. ``append_body`` emits a t:AppendToItemField on
        item:Body carrying the given Text (the append surface the CORE
        update-success cases use). ``send_meeting_invitations_or_cancellations``
        emits the like-named attribute — with a send value the server re-queues
        the updated iMIP REQUEST for an organizer's meeting. ``set_xml`` maps a FieldURI to a
        ready-made value element (``<t:StartTimeZone Id="..."/>``) emitted inside a
        t:CalendarItem SetItemField — the structured values ``set_fields`` cannot express;
        ``header_xml`` adds SOAP header elements (a ``t:TimeZoneContext``).
        """
        updates: list[str] = []
        for field_uri, value in set_fields.items():
            local = field_uri.rsplit(":", 1)[-1]
            if local == "Body":
                value_xml = f'<t:Body BodyType="Text">{escape(value)}</t:Body>'
            else:
                value_xml = f"<t:{local}>{escape(value)}</t:{local}>"
            updates.append(
                f"<t:SetItemField><t:FieldURI FieldURI={quoteattr(field_uri)}/>"
                f"<t:Message>{value_xml}</t:Message></t:SetItemField>"
            )
        for field_uri, value_xml in (set_xml or {}).items():
            updates.append(
                f"<t:SetItemField><t:FieldURI FieldURI={quoteattr(field_uri)}/>"
                f"<t:CalendarItem>{value_xml}</t:CalendarItem></t:SetItemField>"
            )
        if append_body is not None:
            updates.append(
                '<t:AppendToItemField><t:FieldURI FieldURI="item:Body"/>'
                f'<t:Message><t:Body BodyType="Text">{escape(append_body)}</t:Body></t:Message>'
                "</t:AppendToItemField>"
            )
        updates.extend(
            f"<t:DeleteItemField><t:FieldURI FieldURI={quoteattr(field_uri)}/></t:DeleteItemField>"
            for field_uri in delete_fields
        )
        # Strict ChangeKey concurrency: a real client tracks the current key, so
        # unless a (possibly stale, for conflict tests) key is passed explicitly,
        # fetch the item's current one first.
        if change_key is None:
            change_key = await self._current_change_key(item_id, "ItemId", self.get_item)
        send_attr = ""
        if send_meeting_invitations_or_cancellations is not None:
            value = quoteattr(send_meeting_invitations_or_cancellations)
            send_attr = f" SendMeetingInvitationsOrCancellations={value}"
        body_xml = (
            '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly"'
            f"{send_attr}>"
            "<m:ItemChanges><t:ItemChange>"
            f"<t:ItemId Id={quoteattr(item_id)}"
            + (f" ChangeKey={quoteattr(change_key)}" if change_key is not None else "")
            + "/>"
            f"<t:Updates>{''.join(updates)}</t:Updates>"
            "</t:ItemChange></m:ItemChanges>"
            "</m:UpdateItem>"
        )
        response = await self.call(body_xml, header_xml=header_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")

    async def send_item(self, *item_ids: str, save_to_sent: bool = False) -> list[Element]:
        """Issue a SendItem; return the ``m:SendItemResponseMessage`` elements.

        ``save_to_sent`` maps to the SaveItemToFolder attribute (the server
        files the copy into Sent Items; no m:SavedItemFolderId is sent).
        """
        ids = "".join(f"<t:ItemId Id={quoteattr(value)}/>" for value in item_ids)
        save = "true" if save_to_sent else "false"
        body_xml = (
            f'<m:SendItem SaveItemToFolder="{save}"><m:ItemIds>{ids}</m:ItemIds></m:SendItem>'
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}SendItemResponseMessage")

    async def mark_all_read(self, *folder_ids: str, read: bool = True) -> list[Element]:
        """Issue a MarkAllItemsAsRead; return its response-message elements.

        Each folder id is a distinguished name or opaque FolderId (resolved as
        in :meth:`get_folder`). Elements follow the MarkAllItemsAsRead sequence:
        ReadFlag, SuppressReadReceipts, FolderIds.
        """
        flag = "true" if read else "false"
        ids = "".join(self._folder_ref(value) for value in folder_ids)
        body_xml = (
            "<m:MarkAllItemsAsRead>"
            f"<m:ReadFlag>{flag}</m:ReadFlag>"
            "<m:SuppressReadReceipts>true</m:SuppressReadReceipts>"
            f"<m:FolderIds>{ids}</m:FolderIds>"
            "</m:MarkAllItemsAsRead>"
        )
        response = await self.call(body_xml)
        return response.findall(
            f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}MarkAllItemsAsReadResponseMessage"
        )

    async def mark_as_junk(
        self, *item_ids: str, is_junk: bool = True, move: bool = True
    ) -> list[Element]:
        """Issue a MarkAsJunk; return the ``m:MarkAsJunkResponseMessage`` elements.

        ``move`` maps to the MoveItem attribute: the server moves each item to
        Junk Email (``is_junk``) or back to the Inbox (not ``is_junk``).
        """
        junk = "true" if is_junk else "false"
        move_attr = "true" if move else "false"
        ids = "".join(f"<t:ItemId Id={quoteattr(value)}/>" for value in item_ids)
        body_xml = (
            f'<m:MarkAsJunk IsJunk="{junk}" MoveItem="{move_attr}">'
            f"<m:ItemIds>{ids}</m:ItemIds>"
            "</m:MarkAsJunk>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}MarkAsJunkResponseMessage")

    async def get_attachment(self, *attachment_ids: str) -> list[Element]:
        """Issue a GetAttachment; return the ``m:GetAttachmentResponseMessage`` elements.

        Each id is an opaque AttachmentId string from an earlier response
        (a GetItem's t:Attachments block or a CreateAttachment).
        """
        ids = "".join(f"<t:AttachmentId Id={quoteattr(value)}/>" for value in attachment_ids)
        body_xml = f"<m:GetAttachment><m:AttachmentIds>{ids}</m:AttachmentIds></m:GetAttachment>"
        response = await self.call(body_xml)
        return response.findall(
            f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}GetAttachmentResponseMessage"
        )

    async def create_attachment(
        self,
        parent_item_id: str,
        name: str,
        content_type: str,
        content: bytes,
        *,
        content_id: str | None = None,
        content_location: str | None = None,
    ) -> list[Element]:
        """Issue a CreateAttachment with one t:FileAttachment; return its response messages.

        ``parent_item_id`` is an opaque ItemId string; ``content`` is the raw
        bytes, base64-encoded into t:Content on the wire. ``content_id`` and
        ``content_location`` emit the like-named optional AttachmentType
        elements (they precede Content in the schema sequence).
        """
        encoded = base64.b64encode(content).decode("ascii")
        optional = ""
        if content_id is not None:
            optional += f"<t:ContentId>{escape(content_id)}</t:ContentId>"
        if content_location is not None:
            optional += f"<t:ContentLocation>{escape(content_location)}</t:ContentLocation>"
        body_xml = (
            "<m:CreateAttachment>"
            f"<m:ParentItemId Id={quoteattr(parent_item_id)}/>"
            "<m:Attachments><t:FileAttachment>"
            f"<t:Name>{escape(name)}</t:Name>"
            f"<t:ContentType>{escape(content_type)}</t:ContentType>"
            f"{optional}"
            f"<t:Content>{encoded}</t:Content>"
            "</t:FileAttachment></m:Attachments>"
            "</m:CreateAttachment>"
        )
        response = await self.call(body_xml)
        return response.findall(
            f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateAttachmentResponseMessage"
        )

    async def delete_attachment(self, *attachment_ids: str) -> list[Element]:
        """Issue a DeleteAttachment; return the ``m:DeleteAttachmentResponseMessage`` elements."""
        ids = "".join(f"<t:AttachmentId Id={quoteattr(value)}/>" for value in attachment_ids)
        body_xml = (
            f"<m:DeleteAttachment><m:AttachmentIds>{ids}</m:AttachmentIds></m:DeleteAttachment>"
        )
        response = await self.call(body_xml)
        return response.findall(
            f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}DeleteAttachmentResponseMessage"
        )

    async def resolve_names(
        self, query: str, *, return_full_contact_data: bool = False
    ) -> list[Element]:
        """Issue a ResolveNames; return the ``m:ResolveNamesResponseMessage`` elements."""
        full = "true" if return_full_contact_data else "false"
        body_xml = (
            f'<m:ResolveNames ReturnFullContactData="{full}">'
            f"<m:UnresolvedEntry>{escape(query)}</m:UnresolvedEntry>"
            "</m:ResolveNames>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}ResolveNamesResponseMessage")

    async def expand_dl(
        self, *, item_id: str | None = None, email_address: str | None = None
    ) -> list[Element]:
        """Issue an ExpandDL; return the ``m:ExpandDLResponseMessage`` elements.

        ``item_id`` is the stored DistributionList item's opaque ItemId — the
        primary path a client uses on a stored group
        (:mod:`pyexchangeserver.ews.operations.expanddl`). ``email_address``
        is accepted per the EmailAddressType child sequence (Name/
        EmailAddress/RoutingType/MailboxType/ItemId) but never independently
        resolves a target — the store keeps no email-address index on a
        DistList item.
        """
        email_xml = (
            f"<t:EmailAddress>{escape(email_address)}</t:EmailAddress>" if email_address else ""
        )
        item_id_xml = f"<t:ItemId Id={quoteattr(item_id)}/>" if item_id else ""
        body_xml = f"<m:ExpandDL><m:Mailbox>{email_xml}{item_id_xml}</m:Mailbox></m:ExpandDL>"
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}ExpandDLResponseMessage")

    async def sync_folder_hierarchy(
        self,
        sync_state: str | None = None,
        *,
        shape: str = "Default",
        sync_folder_id: str | None = None,
    ) -> list[Element]:
        """Issue a SyncFolderHierarchy; return its response-message elements.

        ``sync_state`` is the opaque m:SyncState string from an earlier response;
        None primes a from-zero sync. ``sync_folder_id`` is a distinguished folder name or an
        opaque FolderId (told apart as in :meth:`get_folder`) for m:SyncFolderId, the folder
        whose hierarchy is synced; None omits the element (the server's default scope).
        """
        state = f"<m:SyncState>{escape(sync_state)}</m:SyncState>" if sync_state else ""
        scope = (
            f"<m:SyncFolderId>{self._folder_ref(sync_folder_id)}</m:SyncFolderId>"
            if sync_folder_id
            else ""
        )
        body_xml = (
            "<m:SyncFolderHierarchy>"
            f"<m:FolderShape><t:BaseShape>{shape}</t:BaseShape></m:FolderShape>"
            f"{scope}{state}"
            "</m:SyncFolderHierarchy>"
        )
        response = await self.call(body_xml)
        return response.findall(
            f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}SyncFolderHierarchyResponseMessage"
        )

    async def sync_folder_items(
        self,
        folder_id: str,
        sync_state: str | None = None,
        *,
        max_changes: int = 100,
        shape: str = "Default",
        scope: str | None = None,
        ignore: tuple[str, ...] = (),
    ) -> list[Element]:
        """Issue a SyncFolderItems for one folder; return its response messages.

        ``folder_id`` is a distinguished folder name or an opaque FolderId (told
        apart as in :meth:`get_folder`); ``ignore`` is opaque ItemId strings for
        the m:Ignore list. Elements follow the SyncFolderItemsType sequence:
        ItemShape, SyncFolderId, SyncState, Ignore, MaxChangesReturned, SyncScope.
        """
        state = f"<m:SyncState>{escape(sync_state)}</m:SyncState>" if sync_state else ""
        ignore_xml = ""
        if ignore:
            ids = "".join(f"<t:ItemId Id={quoteattr(value)}/>" for value in ignore)
            ignore_xml = f"<m:Ignore>{ids}</m:Ignore>"
        scope_xml = f"<m:SyncScope>{escape(scope)}</m:SyncScope>" if scope else ""
        body_xml = (
            "<m:SyncFolderItems>"
            f"<m:ItemShape><t:BaseShape>{shape}</t:BaseShape></m:ItemShape>"
            f"<m:SyncFolderId>{self._folder_ref(folder_id)}</m:SyncFolderId>"
            f"{state}{ignore_xml}"
            f"<m:MaxChangesReturned>{max_changes}</m:MaxChangesReturned>"
            f"{scope_xml}"
            "</m:SyncFolderItems>"
        )
        response = await self.call(body_xml)
        return response.findall(
            f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}SyncFolderItemsResponseMessage"
        )

    async def get_user_availability(
        self,
        *emails: str,
        start: str | None = None,
        end: str | None = None,
        view: str = "FreeBusy",
        interval: int | None = None,
    ) -> list[Element]:
        """Issue a GetUserAvailabilityRequest; return the ``m:FreeBusyResponse`` elements.

        Each email becomes one Required-attendee t:MailboxData. ``start``/``end``
        are xs:dateTime strings for the t:TimeWindow; absent, a fixed one-day
        placeholder window is sent (the stub server ignores it either way). ``view``
        is the t:RequestedView (e.g. ``FreeBusyMerged``); ``interval`` is the
        t:MergedFreeBusyIntervalInMinutes, omitted from the wire when ``None``. The
        t:TimeZone is a flat UTC SerializableTimeZone. Note the response nests
        FreeBusyResponse under m:FreeBusyResponseArray, not m:ResponseMessages.
        """
        window_start = start or "2000-01-01T00:00:00Z"
        window_end = end or "2000-01-02T00:00:00Z"
        transition = (
            "<t:Bias>0</t:Bias><t:Time>00:00:00</t:Time>"
            "<t:DayOrder>1</t:DayOrder><t:Month>1</t:Month>"
            "<t:DayOfWeek>Sunday</t:DayOfWeek>"
        )
        mailboxes = "".join(
            "<t:MailboxData>"
            f"<t:Email><t:Address>{escape(address)}</t:Address></t:Email>"
            "<t:AttendeeType>Required</t:AttendeeType>"
            "</t:MailboxData>"
            for address in emails
        )
        interval_xml = (
            f"<t:MergedFreeBusyIntervalInMinutes>{interval}</t:MergedFreeBusyIntervalInMinutes>"
            if interval is not None
            else ""
        )
        body_xml = (
            "<m:GetUserAvailabilityRequest>"
            "<t:TimeZone><t:Bias>0</t:Bias>"
            f"<t:StandardTime>{transition}</t:StandardTime>"
            f"<t:DaylightTime>{transition}</t:DaylightTime>"
            "</t:TimeZone>"
            f"<m:MailboxDataArray>{mailboxes}</m:MailboxDataArray>"
            "<t:FreeBusyViewOptions>"
            "<t:TimeWindow>"
            f"<t:StartTime>{escape(window_start)}</t:StartTime>"
            f"<t:EndTime>{escape(window_end)}</t:EndTime>"
            "</t:TimeWindow>"
            f"{interval_xml}"
            f"<t:RequestedView>{escape(view)}</t:RequestedView>"
            "</t:FreeBusyViewOptions>"
            "</m:GetUserAvailabilityRequest>"
        )
        response = await self.call(body_xml)
        return response.findall(f"{{{NS_M}}}FreeBusyResponseArray/{{{NS_M}}}FreeBusyResponse")

    async def get_server_timezones(self, *ids: str, full: bool = False) -> list[Element]:
        """Issue a GetServerTimeZones; return its response-message elements.

        Each id fills one t:Id under m:Ids (none sent, the server returns its
        whole known-zone set). ``full`` maps to the ReturnFullTimeZoneData
        attribute — false asks for Id/Name-only t:TimeZoneDefinition elements.
        """
        flag = "true" if full else "false"
        ids_xml = ""
        if ids:
            entries = "".join(f"<t:Id>{escape(value)}</t:Id>" for value in ids)
            ids_xml = f"<m:Ids>{entries}</m:Ids>"
        body_xml = (
            f'<m:GetServerTimeZones ReturnFullTimeZoneData="{flag}">'
            f"{ids_xml}</m:GetServerTimeZones>"
        )
        response = await self.call(body_xml)
        return response.findall(
            f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}GetServerTimeZonesResponseMessage"
        )

    async def get_user_oof(self, email: str | None = None) -> Element:
        """Issue a GetUserOofSettingsRequest; return the whole response element.

        The OOF responses carry one bare m:ResponseMessage plus m:OofSettings
        (no m:ResponseMessages batch), so the m:GetUserOofSettingsResponse
        element itself is returned. ``email`` fills t:Mailbox/t:Address; None
        omits the t:Mailbox and the server reads the authenticated user's OOF.
        """
        mailbox_xml = ""
        if email is not None:
            mailbox_xml = f"<t:Mailbox><t:Address>{escape(email)}</t:Address></t:Mailbox>"
        body_xml = f"<m:GetUserOofSettingsRequest>{mailbox_xml}</m:GetUserOofSettingsRequest>"
        return await self.call(body_xml)

    async def set_user_oof(
        self,
        email: str,
        state: str,
        internal_reply: str | None = None,
        external_reply: str | None = None,
    ) -> Element:
        """Issue a SetUserOofSettingsRequest; return the whole response element.

        ``state`` is an OofState name (``"Disabled"``/``"Enabled"``/
        ``"Scheduled"``); a None reply leaves the stored text untouched (the
        server only applies fields present in t:UserOofSettings). Returns the
        m:SetUserOofSettingsResponse element (bare m:ResponseMessage, as in
        :meth:`get_user_oof`).
        """
        parts = [f"<t:OofState>{escape(state)}</t:OofState>"]
        if internal_reply is not None:
            parts.append(
                f"<t:InternalReply><t:Message>{escape(internal_reply)}</t:Message>"
                "</t:InternalReply>"
            )
        if external_reply is not None:
            parts.append(
                f"<t:ExternalReply><t:Message>{escape(external_reply)}</t:Message>"
                "</t:ExternalReply>"
            )
        body_xml = (
            "<m:SetUserOofSettingsRequest>"
            f"<t:Mailbox><t:Address>{escape(email)}</t:Address></t:Mailbox>"
            f"<t:UserOofSettings>{''.join(parts)}</t:UserOofSettings>"
            "</m:SetUserOofSettingsRequest>"
        )
        return await self.call(body_xml)
