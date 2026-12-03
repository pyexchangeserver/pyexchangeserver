"""Mail helpers for the bundle-G scenarios (Reply-To on a Mac send, winmail.dat from Outlook).

Kept in a module of their own, apart from ``devices.py``, so the bundle's parallel items merge
without touching the same lines. They only compose what ``devices`` already provides.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Sequence
from email import message_from_bytes
from email.message import EmailMessage, Message
from email.policy import default as default_policy
from xml.etree.ElementTree import Element as XmlElement
from xml.sax.saxutils import escape

from sqlalchemy import select

from apple_clients import iphone_eas
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.store import Item, OutboundMessage, session_scope
from scenarios.devices import EasItem, EwsItem, IPhone, Mac, ScenarioError, World

#: A second iPhone's device id (the world's own phone uses the default one).
SECOND_IPHONE_DEVICE_ID = "ApplG2K7P9WQ4XRB"


async def add_iphone(world: World, address: str) -> IPhone:
    """An iPhone signed into ``address`` (a mailbox of the world's server), already brought up."""
    phone = IPhone(iphone_eas(world.server, address, device_id=SECOND_IPHONE_DEVICE_ID))
    await phone.bring_up()
    return phone


def _mailbox(address: str, name: str | None = None) -> str:
    name_xml = f"<t:Name>{escape(name)}</t:Name>" if name else ""
    return f"<t:Mailbox>{name_xml}<t:EmailAddress>{escape(address)}</t:EmailAddress></t:Mailbox>"


async def mac_send_mail(
    mac: Mac,
    *,
    to: str,
    subject: str,
    body: str,
    reply_to: Sequence[tuple[str, str]] = (),
    disposition: str = "SendAndSaveCopy",
    folder: str = "sentitems",
) -> XmlElement:
    """The Mac creates a plain mail with CreateItem, as a structured t:Message: sent and filed in
    Sent Items by default, or (``disposition="SaveOnly"``, ``folder="drafts"``) saved as a draft.

    ``reply_to`` is the ``(name, address)`` list of its t:ReplyTo. Returns the response message.
    """
    reply_xml = (
        "<t:ReplyTo>" + "".join(_mailbox(a, n) for n, a in reply_to) + "</t:ReplyTo>"
        if reply_to
        else ""
    )
    response = await mac.ews.call(
        f'<m:CreateItem MessageDisposition="{disposition}">'
        f'<m:SavedItemFolderId><t:DistinguishedFolderId Id="{folder}"/></m:SavedItemFolderId>'
        "<m:Items><t:Message>"
        f"<t:Subject>{escape(subject)}</t:Subject>"
        f'<t:Body BodyType="Text">{escape(body)}</t:Body>'
        f"<t:ToRecipients>{_mailbox(to)}</t:ToRecipients>"
        f"{reply_xml}"
        "</t:Message></m:Items></m:CreateItem>"
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")
    if message.get("ResponseClass") != "Success":
        raise ScenarioError(f"CreateItem answered {message.findtext(f'{{{NS_M}}}ResponseCode')}")
    return message


def relayed_messages(world: World) -> list[tuple[Message, list[str]]]:
    """Every message queued for the outside world as ``(parsed message, envelope recipients)``,
    oldest first -- any mail, not only iMIP (``World.relayed`` insists on a calendar part)."""
    with session_scope(world.server.factory) as session:
        rows = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)).all()
        return [
            (
                message_from_bytes(bytes(row.mime_blob), policy=default_policy),
                json.loads(row.envelope_to),
            )
            for row in rows
        ]


# --------------------------------------------------------------------------- #
# Outlook mail with a winmail.dat (TNEF), seen from both devices
# --------------------------------------------------------------------------- #


def outlook_mail(subject: str, tnef_stream: bytes, *, text: str = "") -> bytes:
    """What an Outlook "Rich Text" sender's mail looks like on the wire: a (usually empty) text body
    plus one ``application/ms-tnef`` part named ``winmail.dat`` holding the real attachments."""
    message = EmailMessage()
    message["From"] = "Olivia Outlook <olivia@remote.example>"
    message["To"] = "user-a@example.org"
    message["Subject"] = subject
    message["Date"] = "Tue, 21 Jul 2026 09:30:00 +0000"
    message["Message-ID"] = f"<{subject.replace(' ', '-')}@remote.example>"
    message.set_content(text)
    message.add_attachment(
        tnef_stream, maintype="application", subtype="ms-tnef", filename="winmail.dat"
    )
    return message.as_bytes()


def iphone_attachments(item: EasItem) -> list[tuple[str, str]]:
    """``(DisplayName, FileReference)`` of each attachment the phone was told about for ``item``."""
    holder = item.data.find("Attachments") if item.data is not None else None
    found: list[tuple[str, str]] = []
    for attachment in holder.children if holder is not None else []:
        name, reference = attachment.find("DisplayName"), attachment.find("FileReference")
        if name is not None and reference is not None:
            found.append((name.text or "", reference.text or ""))
    return found


async def iphone_download(phone: IPhone, file_reference: str) -> bytes:
    """The phone opens an attachment: ItemOperations Fetch of its FileReference."""
    fetch = await phone.eas.fetch_attachment(file_reference)
    status = fetch.find("Status")
    if status is None or status.text != "1":
        raise ScenarioError(f"fetching {file_reference} answered {status.text if status else '?'}")
    properties = fetch.find("Properties")
    data = properties.find("Data") if properties is not None else None
    if data is None or data.text is None:
        raise ScenarioError("the fetched attachment has no Data")
    return base64.b64decode(data.text)


async def mac_attachments(mac: Mac, item: EwsItem) -> list[tuple[str, str, str]]:
    """``(AttachmentId, Name, ContentType)`` of the attachments the Mac's GetItem lists."""
    (message,) = await mac.ews.get_item(item.item_id, shape="AllProperties")
    found: list[tuple[str, str, str]] = []
    for node in message.iter(f"{{{NS_T}}}FileAttachment"):
        identifier = node.find(f"{{{NS_T}}}AttachmentId")
        found.append(
            (
                identifier.get("Id", "") if identifier is not None else "",
                node.findtext(f"{{{NS_T}}}Name") or "",
                node.findtext(f"{{{NS_T}}}ContentType") or "",
            )
        )
    return found


async def mac_download(mac: Mac, attachment_id: str) -> bytes:
    """The Mac opens an attachment: GetAttachment, base64 ``t:Content`` decoded."""
    (message,) = await mac.ews.get_attachment(attachment_id)
    content = message.find(f".//{{{NS_T}}}Content")
    if content is None or content.text is None:
        raise ScenarioError("GetAttachment returned no Content")
    return base64.b64decode(content.text)


# --------------------------------------------------------------------------- #
# The MIME itself, the way the devices fetch it
# --------------------------------------------------------------------------- #


async def mac_fetch_mime(mac: Mac, item: EwsItem) -> bytes:
    """What macOS Mail fetches for a message: GetItem ``IdOnly`` + ``IncludeMimeContent`` (the
    request in ``tests/device/replay/corpus/macos_ews_bringup.jsonl``); it never reads
    t:Attachments."""
    (message,) = await mac.ews.get_item(item.item_id, shape="IdOnly", include_mime=True)
    content = message.find(f".//{{{NS_T}}}MimeContent")
    if content is None or content.text is None:
        raise ScenarioError("GetItem returned no MimeContent")
    return base64.b64decode(content.text)


async def mac_size(mac: Mac, item: EwsItem) -> int:
    """The ``t:Size`` the Mac's GetItem (all properties) reports for the message."""
    (message,) = await mac.ews.get_item(item.item_id, shape="AllProperties")
    items = message.find(f"{{{NS_M}}}Items")
    size = items[0].findtext(f"{{{NS_T}}}Size") if items is not None and len(items) else None
    if size is None:  # the message's own Size, not a FileAttachment's
        raise ScenarioError("GetItem returned no Size")
    return int(size)


async def iphone_fetch_mime(
    phone: IPhone, item: EasItem, *, folder: str = "Inbox"
) -> tuple[bytes, int, bool]:
    """A MIME (Type 4) body fetch, as a client asks for it: ``(MIME bytes, EstimatedDataSize,
    Truncated)`` of the ItemOperations Fetch of the message."""
    fetch = await phone.eas.fetch_item(phone.folder_id(folder), item.server_id, body_type=4)
    status = fetch.find("Status")
    properties = fetch.find("Properties")
    body = properties.find("Body") if properties is not None else None
    if status is None or status.text != "1" or body is None:
        raise ScenarioError("the MIME fetch returned no Body")
    data, size, truncated = (
        body.find("Data"),
        body.find("EstimatedDataSize"),
        body.find("Truncated"),
    )
    if data is None or size is None or truncated is None:
        raise ScenarioError("the MIME Body is incomplete")
    # Body Data is a WBXML string; wire MIME is 7-bit, which latin-1 maps one byte per character.
    return (data.text or "").encode("latin-1"), int(size.text or "0"), truncated.text == "1"


def mime_leaves(raw: bytes) -> list[tuple[str, str | None, bytes]]:
    """``(content type, file name, decoded payload)`` of every leaf part of a MIME message."""
    message = message_from_bytes(raw, policy=default_policy)
    leaves: list[tuple[str, str | None, bytes]] = []
    for part in message.walk():
        if not part.is_multipart():
            payload = part.get_payload(decode=True)
            leaves.append((part.get_content_type(), part.get_filename(), bytes(payload or b"")))
    return leaves


def stored_mime(world: World, subject: str) -> bytes:
    """The bytes the server stored for the Inbox message titled ``subject`` -- what arrived."""
    with session_scope(world.server.factory) as session:
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None and item.mime_blob is not None
        return bytes(item.mime_blob)
