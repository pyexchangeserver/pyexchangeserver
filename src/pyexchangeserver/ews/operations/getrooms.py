"""GetRoomLists / GetRooms ([MS-OXWSGTRM]) — the conference-room picker.

Room LISTS are SYNTHESIZED, not stored: rooms are ordinary Room-typed
mailboxes (:attr:`~pyexchangeserver.store.models.Mailbox.mailbox_type` ==
``"Room"``), and this module groups them per owner-address domain, emitting
one synthetic PublicDL list address ``rooms@{domain}`` per room-bearing
domain. GetRooms parses that same synthetic address back to its domain, so
the list round-trips deterministically with no stored grouping table.

Both response envelopes are HAND-ROLLED here: GTRM is NOT the
ResponseMessages batch shape — ``GetRoomListsResponse``/``GetRoomsResponse``
carry ``ResponseClass`` on the top-level response element with
``m:ResponseCode`` then ``m:RoomLists``/``m:Rooms`` directly inside, no
``m:ResponseMessages`` wrapper — so the shared ``operation_response``/
``response_message`` builders must not be used.

An unknown or unparseable RoomList yields Success with an empty ``m:Rooms``
(real Exchange returns Success, not a fault — a bad picker input must never
500).
"""

from __future__ import annotations

from xml.sax.saxutils import escape

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...store import Mailbox
from ..soap import first_child
from .base import EwsContext, operation

#: Local part of the synthetic per-domain room-list address. Shared by both
#: handlers (co-located) so the address GetRoomLists emits is exactly the one
#: GetRooms parses back — the round-trip key is the domain alone.
_ROOM_LIST_LOCAL_PART = "rooms"


def room_list_address(domain: str) -> str:
    """The synthetic room-list address for a room-bearing domain."""
    return f"{_ROOM_LIST_LOCAL_PART}@{domain}"


def _domain(address: str) -> str | None:
    """The domain after ``@``, or None for an address without one (unparseable)."""
    _local, sep, domain = address.partition("@")
    if not sep or not domain:
        return None
    return domain


def _room_mailboxes(session: Session) -> list[Mailbox]:
    """Every Room-typed mailbox, in creation (id) order — first-seen is stable."""
    return list(
        session.scalars(select(Mailbox).where(Mailbox.mailbox_type == "Room").order_by(Mailbox.id))
    )


def _room_xml(mailbox: Mailbox) -> str:
    """One ``t:Room`` wrapping a single ``t:Id`` of EmailAddressType (NOT an ItemId)."""
    owner = mailbox.owner
    return (
        "<t:Room><t:Id>"
        f"<t:Name>{escape(owner.display_name)}</t:Name>"
        f"<t:EmailAddress>{escape(owner.primary_address)}</t:EmailAddress>"
        "<t:RoutingType>SMTP</t:RoutingType>"
        "<t:MailboxType>Mailbox</t:MailboxType>"
        "</t:Id></t:Room>"
    )


@operation("GetRoomLists")
def handle_get_room_lists(ctx: EwsContext) -> str:
    """One synthetic PublicDL EmailAddressType entry per room-bearing domain.

    Children follow the EmailAddressType sequence; ``MailboxType=PublicDL`` is
    EXACT — clients silently drop the entry otherwise. No Room mailboxes →
    Success with an empty ``m:RoomLists``.
    """
    domains: dict[str, str] = {}
    for mailbox in _room_mailboxes(ctx.session):
        domain = _domain(mailbox.owner.primary_address)
        if domain is not None:
            domains.setdefault(domain.casefold(), domain)
    addresses = "".join(
        "<t:Address>"
        "<t:Name>Rooms</t:Name>"
        f"<t:EmailAddress>{escape(room_list_address(domain))}</t:EmailAddress>"
        "<t:RoutingType>SMTP</t:RoutingType>"
        "<t:MailboxType>PublicDL</t:MailboxType>"
        "</t:Address>"
        for domain in domains.values()
    )
    lists_xml = f"<m:RoomLists>{addresses}</m:RoomLists>" if addresses else "<m:RoomLists/>"
    return (
        '<m:GetRoomListsResponse ResponseClass="Success">'
        "<m:ResponseCode>NoError</m:ResponseCode>"
        f"{lists_xml}"
        "</m:GetRoomListsResponse>"
    )


@operation("GetRooms")
def handle_get_rooms(ctx: EwsContext) -> str:
    """Expand a synthetic room-list address to its domain's Room mailboxes.

    The ``m:RoomList``'s ``t:EmailAddress`` is the address
    :func:`handle_get_room_lists` emitted; the domain after ``@`` keys the
    match, so no stored table is needed. Plain User mailboxes never appear;
    an unknown or unparseable list is Success with an empty ``m:Rooms``.
    """
    room_list = first_child(ctx.request, "RoomList")
    email = first_child(room_list, "EmailAddress") if room_list is not None else None
    address = (email.text or "").strip() if email is not None else ""
    domain = _domain(address)
    rooms = ""
    if domain is not None:
        wanted = domain.casefold()
        rooms = "".join(
            _room_xml(mailbox)
            for mailbox in _room_mailboxes(ctx.session)
            if (owner_domain := _domain(mailbox.owner.primary_address)) is not None
            and owner_domain.casefold() == wanted
        )
    rooms_xml = f"<m:Rooms>{rooms}</m:Rooms>" if rooms else "<m:Rooms/>"
    return (
        '<m:GetRoomsResponse ResponseClass="Success">'
        "<m:ResponseCode>NoError</m:ResponseCode>"
        f"{rooms_xml}"
        "</m:GetRoomsResponse>"
    )
