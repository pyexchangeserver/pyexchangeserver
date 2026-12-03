"""The served-bytes dump -- everything a stored message serves.

The shared store holds every stored message's bytes in one counted place. A client or a recipient
must be served the same bytes before and after, and "the same rows" does not say so: the rows can
be equal while a reader joins them wrongly. This module asks the server's own protocol handlers,
as a client does, for every mail item of a database, and boils the answers down to a dump that does
not depend on the clock, the ids or the order the rows were made in. A test calls it on a world,
and compares the dump (or its :func:`digest`) with the one recorded on the code before::

    dump = await served_bytes.dump_served(factory, read_factory)

``dump_served`` covers, for each mail item of each mailbox (a message class EWS serves as a
message, not an associated item):

* **EWS GetItem** (``AllProperties`` and ``IncludeMimeContent``, with
  ``item:InternetMessageHeaders``, ``message:References`` and ``message:InReplyTo`` asked for):
  ``MimeContent`` (decoded, as a length and a digest, with its character set), ``Size``,
  ``Importance``, ``Sensitivity``, the read and delivery receipt requests, ``References``,
  ``InReplyTo``, ``InternetMessageId``, the conversation topic, the header fields as served, the
  body, the recipient lists and the attachment list; and **GetAttachment** for each file (its
  bytes, as a length and a digest);
* **EAS Sync** of each folder that holds mail with a Type 4 (MIME) body preference and MIMESupport 2
  ("MIME for all messages"): every element of the item's ApplicationData as the phone gets it,
  with the body's ``Data`` as a length and a digest, and whether it went as a string or as OPAQUE
  bytes; the same Sync with MIMESupport 1 ("MIME for S/MIME messages only"), which decides by the
  first 4 KiB of the stored message (``eas.dataclasses.email._is_smime``); **ItemOperations
  Fetch** of the item with a Type 4 body, and of each of its attachments by ``FileReference`` (the
  file's bytes are base64 text in the answer: both the text and what it decodes to are digested);
* **the web**: the download of each file (``GET /mail/message/<mid>/attachment/<n>``: the status,
  the type, the disposition and the bytes), and the head of the message that the reader reads to
  vouch for its sender (``model.mime_heads``: the first 16 KiB, as a length and a digest) with the
  verdict ``sender_auth.authenticated_for`` gives it for the message's From.

``relay_wire`` is the other half and runs the outbound relay once against a local SMTP peer: for
each message the relay sends it records the envelope and the DATA the peer received (a length and
a digest, with the value of each signature's ``b=`` and ``t=`` blanked: the key and the moment
differ run to run), whether DKIM verifies, and, for a message that carries an ARC set, whether ARC
validates. It SETTLES the queue (the sent rows are emptied), so it comes last.

Nothing in a dump is an id, a change number or a moment: what is a moment (``DateReceived``) is
``<time>``. Entries are sorted by what they say, not by the order the rows were made in. A message
that cannot be served (an error status) is an entry that says so, so that the digest of a world
holds the errors too.

The helpers read the rows with the ORM and ask the server for everything else; they name no column
a later item moves. A later item that changes how a message is stored changes nothing here.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import re
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from xml.etree import ElementTree as ET

import dkim
import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient, EwsClientError
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.serializers import is_message_class
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import add_ews_routes
from pyexchangeserver.httpguard import HttpAuthGuard
from pyexchangeserver.smtp import outbound as outbound_module
from pyexchangeserver.smtp.outbound import OutboundRelay, make_dkim_signer, smarthost_sender
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    Mailbox,
    Recipient,
    RecipientType,
    User,
    session_scope,
)
from pyexchangeserver.web.apps.mail import model
from pyexchangeserver.web.apps.mail.sender_auth import authenticated_for
from pyexchangeserver.web.core.app import create_web_app
from pyexchangeserver.web.core.sessions import CookieNames
from web.harness import WebUser, add_session, dev_config

#: The password of every account in the scenario worlds (``one_reading_scenarios.PASSWORD``).
PASSWORD = "pw"  # noqa: S105 - test fixture value, not a real credential
#: The authserv-id the web checks a message's stamped ``Authentication-Results`` against.
AUTHSERV_ID = "mx.example.com"
#: The channels of :func:`dump_served`.
CHANNELS = ("ews", "eas", "web")
#: ``InternetMessageHeaders`` are listed in full up to this many fields, and by count and digest
#: beyond (a header block of 256 KiB has hundreds of padding fields).
HEADERS_IN_FULL = 40

_DEVICES = itertools.count(1)
_TIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z$")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:20]


def blob(data: bytes | None) -> list[Any] | None:
    """``[length, digest]``, ``None`` for no bytes at all."""
    return None if data is None else [len(data), sha(data)]


def digest(dump: Any) -> str:
    """The digest of a dump, made as ``one_reading_scenarios.digest`` makes one."""
    text = json.dumps(dump, sort_keys=True, default=str, ensure_ascii=True)
    return hashlib.sha256(text.encode()).hexdigest()[:24]


# --------------------------------------------------------------------------- #
# What is stored: the rows that say which messages there are
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Account:
    address: str
    user_id: int
    mailbox_id: int


@dataclass(frozen=True)
class Stored:
    """A mail item as the rows name it (no bytes of it are read)."""

    mailbox_id: int
    mid: int
    fid: int
    folder: str
    subject: str
    message_id: str
    sender: str
    files: tuple[int, ...]


def accounts_of(factory: sessionmaker[Session]) -> list[Account]:
    with session_scope(factory) as session:
        rows = session.execute(
            select(User.primary_address, User.id, Mailbox.id)
            .join(Mailbox, Mailbox.owner_user_id == User.id)
            .order_by(User.primary_address)
        ).all()
    return [Account(address, user_id, mailbox_id) for address, user_id, mailbox_id in rows]


def stored_messages(factory: sessionmaker[Session], account: Account) -> list[Stored]:
    """The mail items of ``account`` (what EWS serves as a message; not the hidden ones), with the
    attachment numbers each has and the address it is from."""
    found: list[Stored] = []
    with session_scope(factory) as session:
        rows = session.execute(
            select(
                Item.id,
                Item.mid,
                Item.message_class,
                Item.subject,
                Item.internet_message_id,
                Folder.fid,
                Folder.special_role,
            )
            .join(Folder, Folder.id == Item.folder_id)
            .where(Item.mailbox_id == account.mailbox_id, Item.is_associated.is_(False))
            .order_by(Item.id)
        ).all()
        for row in rows:
            if not is_message_class(row.message_class):
                continue
            files = session.scalars(
                select(Attachment.attach_number)
                .where(Attachment.item_id == row.id)
                .order_by(Attachment.attach_number)
            ).all()
            sender = session.scalar(
                select(Recipient.email_address).where(
                    Recipient.item_id == row.id, Recipient.recipient_type == RecipientType.ORIG
                )
            )
            found.append(
                Stored(
                    account.mailbox_id,
                    row.mid,
                    row.fid,
                    row.special_role or f"folder-{row.fid}",
                    row.subject or "",
                    row.internet_message_id or "",
                    sender or "",
                    tuple(files),
                )
            )
    return found


def _sorted(entries: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Entries in the order of what they say: the order the rows were made in is not a thing a
    client is served."""
    return sorted(
        entries,
        key=lambda e: (
            e.get("subject", ""),
            e.get("message_id", ""),
            json.dumps(e, sort_keys=True),
        ),
    )


def _named(message: Stored, **facts: Any) -> dict[str, Any]:
    return {"subject": message.subject, "message_id": message.message_id, **facts}


# --------------------------------------------------------------------------- #
# EWS
# --------------------------------------------------------------------------- #


def _t(name: str) -> str:
    return f"{{{NS_T}}}{name}"


_EWS_TEXT = (
    "ItemClass",
    "Subject",
    "Sensitivity",
    "Importance",
    "Size",
    "InternetMessageId",
    "HasAttachments",
    "IsReadReceiptRequested",
    "IsDeliveryReceiptRequested",
    "ConversationTopic",
    "DisplayTo",
    "DisplayCc",
    "References",
    "InReplyTo",
)


def _get_item_xml(message: Stored) -> str:
    return (
        "<m:GetItem><m:ItemShape><t:BaseShape>AllProperties</t:BaseShape>"
        "<t:IncludeMimeContent>true</t:IncludeMimeContent><t:AdditionalProperties>"
        '<t:FieldURI FieldURI="item:InternetMessageHeaders"/>'
        '<t:FieldURI FieldURI="message:References"/>'
        '<t:FieldURI FieldURI="message:InReplyTo"/>'
        '<t:FieldURI FieldURI="message:IsReadReceiptRequested"/>'
        '<t:FieldURI FieldURI="item:Importance"/>'
        '<t:FieldURI FieldURI="item:Sensitivity"/>'
        '<t:FieldURI FieldURI="item:Size"/>'
        "</t:AdditionalProperties></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{encode_item_id(message.mailbox_id, message.mid)}"/></m:ItemIds>'
        "</m:GetItem>"
    )


def _mailboxes(parent: ET.Element | None) -> list[list[str]]:
    return [
        [mailbox.findtext(_t("Name")) or "", mailbox.findtext(_t("EmailAddress")) or ""]
        for mailbox in (parent.iter(_t("Mailbox")) if parent is not None else ())
    ]


def ews_facts(item: ET.Element) -> dict[str, Any]:
    """What a ``t:Message`` of a GetItem says that comes from the stored message (or is the size
    of it): not the ids, and not the moments."""
    facts: dict[str, Any] = {}
    for name in _EWS_TEXT:
        node = item.find(_t(name))
        if node is not None:
            facts[name] = node.text or ""
    mime = item.find(_t("MimeContent"))
    if mime is not None:
        facts["MimeContent"] = {
            "charset": mime.get("CharacterSet"),
            "bytes": blob(base64.b64decode(mime.text or "")),
        }
    body = item.find(_t("Body"))
    if body is not None:
        facts["Body"] = [body.get("BodyType"), *(blob((body.text or "").encode("utf-8")) or [])]
    headers = item.find(_t("InternetMessageHeaders"))
    if headers is not None:
        pairs = [[h.get("HeaderName"), h.text or ""] for h in headers]
        facts["InternetMessageHeaders"] = (
            pairs
            if len(pairs) <= HEADERS_IN_FULL
            else {"count": len(pairs), "digest": digest(pairs)}
        )
    for name in ("From", "Sender", "ToRecipients", "CcRecipients", "BccRecipients"):
        node = item.find(_t(name))
        if node is not None:
            facts[name] = _mailboxes(node)
    return facts


async def _ews_message(ews: EwsClient, message: Stored) -> dict[str, Any]:
    try:
        response = await ews.call(_get_item_xml(message))
    except EwsClientError as exc:
        return _named(message, error=f"HTTP {exc.status}")
    answer = response.find(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}GetItemResponseMessage")
    if answer is None:
        return _named(message, error="no GetItemResponseMessage")
    code = answer.findtext(f"{{{NS_M}}}ResponseCode") or ""
    item = answer.find(f"{{{NS_M}}}Items/{_t('Message')}")
    if item is None:
        return _named(message, error=code)
    facts = ews_facts(item)
    files: list[dict[str, Any]] = []
    for attachment in item.iterfind(f"{_t('Attachments')}/{_t('FileAttachment')}"):
        entry: dict[str, Any] = {
            name: attachment.findtext(_t(name))
            for name in ("Name", "ContentType", "ContentId", "Size", "IsInline")
            if attachment.find(_t(name)) is not None
        }
        reference = attachment.find(_t("AttachmentId"))
        if reference is not None:
            (got,) = await ews.get_attachment(reference.get("Id") or "")
            content = got.find(f"{{{NS_M}}}Attachments/{_t('FileAttachment')}/{_t('Content')}")
            entry["content"] = (
                blob(base64.b64decode(content.text or ""))
                if content is not None
                else got.findtext(f"{{{NS_M}}}ResponseCode")
            )
        files.append(entry)
    return _named(message, **facts, attachments=files)


# --------------------------------------------------------------------------- #
# EAS
# --------------------------------------------------------------------------- #

#: Elements whose value is a moment, and ones whose bytes are made of one: only that they are
#: there (and how long) is a fact about the message.
_EAS_CLOCK = frozenset({"DateReceived"})
_EAS_LENGTH_ONLY = frozenset({"ConversationId", "ConversationIndex"})
#: The elements that hold the bytes of a body or a file.
_EAS_BYTES = frozenset({"Data"})


def eas_node(element: Element) -> Any:
    """An EAS element as plain data: ``[[ns:tag, value], ...]`` for a container, the text for a
    leaf (``<time>`` for a moment), and for the bytes of a body or a file their length and digest
    and whether they went as a string or as OPAQUE bytes."""
    if element.children:
        return [[f"{child.ns}:{child.tag}", eas_node(child)] for child in element.children]
    if element.tag in _EAS_BYTES:
        data = element.data if element.data is not None else (element.text or "").encode("utf-8")
        node: dict[str, Any] = {
            "bytes": blob(data),
            "as": "opaque" if element.data is not None else "string",
        }
        if element.ns == "ItemOperations":  # a file: its bytes are base64 text in the answer
            try:
                node["decoded"] = blob(base64.b64decode(data, validate=True))
            except ValueError:
                node["decoded"] = "not base64"
        return node
    if element.tag == "FileReference":
        return "<reference>"  # (it holds the item's id: the files are fetched by it, below)
    if element.data is not None:
        return {"opaque": len(element.data)}
    text = element.text or ""
    if element.tag in _EAS_CLOCK or _TIME.match(text):
        return "<time>"
    if element.tag in _EAS_LENGTH_ONLY:
        return {"length": len(text)}
    return text


def _find_all(element: Element, tag: str) -> list[Element]:
    found = [element] if element.tag == tag else []
    for child in element.children:
        found.extend(_find_all(child, tag))
    return found


def _sync_request(fid: str, key: str, mime_support: int) -> Element:
    """A Sync of one collection that asks for MIME bodies (Type 4) with this MIMESupport."""
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    if key != "0":
        collection.add(Element("AirSync", "GetChanges", text="1"))
    options = collection.add(Element("AirSync", "Options"))
    options.add(Element("AirSync", "MIMESupport", text=str(mime_support)))
    preference = options.add(Element("AirSyncBase", "BodyPreference"))
    preference.add(Element("AirSyncBase", "Type", text="4"))
    return request


async def _synced(phone: EasClient, fid: str, mime_support: int) -> dict[str, Element] | str:
    """``{ServerId: ApplicationData}`` of every item of a folder, or the status that refused."""
    first = await phone.sync(fid, "0")
    key = first.find("SyncKey")
    if key is None or not key.text:
        return "no SyncKey"
    items: dict[str, Element] = {}
    for _ in range(20):
        response = await phone.send("Sync", _sync_request(fid, key.text, mime_support))
        collection = None if response is None else response.find("Collections")
        collection = None if collection is None else collection.find("Collection")
        if collection is None:
            break
        status = collection.find("Status")
        if status is not None and status.text != "1":
            return f"Status {status.text}"
        commands = collection.find("Commands")
        for add in commands.children if commands is not None else ():
            server_id, app = add.find("ServerId"), add.find("ApplicationData")
            if add.tag == "Add" and server_id is not None and app is not None:
                items[server_id.text or ""] = app
        new_key = collection.find("SyncKey")
        if new_key is None or not new_key.text:
            break
        key = new_key
        if collection.find("MoreAvailable") is None:
            break
    return items


def _body_of(app: Element) -> Any:
    body = app.find("Body")
    return eas_node(body) if body is not None else None


async def _eas_account(
    client: TestClient, account: Account, messages: Sequence[Stored], password: str
) -> list[tuple[Stored, dict[str, Any]]]:
    phone = EasClient(
        client,
        username=account.address,
        password=password,
        device_id=f"served{next(_DEVICES)}",
        device_type="iPhone",
    )
    entries: list[tuple[Stored, dict[str, Any]]] = []
    try:
        await phone.folder_sync("0")
    except EasClientError as exc:
        return [(m, _named(m, error=f"FolderSync HTTP {exc.status}")) for m in messages]
    for fid in sorted({m.fid for m in messages}):
        in_folder = [m for m in messages if m.fid == fid]
        try:
            everything = await _synced(phone, str(fid), 2)
            smime_only = await _synced(phone, str(fid), 1)
        except EasClientError as exc:
            entries += [(m, _named(m, error=f"Sync HTTP {exc.status}")) for m in in_folder]
            continue
        for message in in_folder:
            server_id = str(message.mid)
            if isinstance(everything, str) or server_id not in everything:
                why = everything if isinstance(everything, str) else "not synced"
                entries.append((message, _named(message, error=why)))
                continue
            app = everything[server_id]
            entry = _named(message, sync=eas_node(app))
            if isinstance(smime_only, dict) and server_id in smime_only:
                entry["sync_mime_support_1"] = _body_of(smime_only[server_id])
            try:
                fetched = await phone.fetch_item(str(fid), server_id, body_type=4)
                properties = fetched.find("Properties")
                tree = eas_node(properties) if properties is not None else None
                # (the Fetch of an item says what its Sync says, and it is a thing that it does)
                entry["fetch"] = "as the Sync" if tree == entry["sync"] else tree
                files = []
                for attachment in _find_all(app, "Attachment"):
                    reference = attachment.find("FileReference")
                    if reference is None or not reference.text:
                        continue
                    got = await phone.fetch_attachment(reference.text)
                    properties = got.find("Properties")
                    files.append(eas_node(properties) if properties is not None else None)
                entry["files"] = files
            except EasClientError as exc:
                entry["error"] = f"Fetch HTTP {exc.status}"
            entries.append((message, entry))
    return entries


# --------------------------------------------------------------------------- #
# The web
# --------------------------------------------------------------------------- #


async def _web_account(
    client: TestClient,
    cookie: str,
    account: Account,
    messages: Sequence[Stored],
    read_factory: sessionmaker[Session],
    authserv_id: str,
) -> list[tuple[Stored, dict[str, Any]]]:
    with session_scope(read_factory) as session:
        heads = model.mime_heads(session, account.mailbox_id, [m.mid for m in messages])
    entries: list[tuple[Stored, dict[str, Any]]] = []
    for message in messages:
        head = heads.get(message.mid, b"")
        files = []
        for number in (*message.files, max(message.files, default=-1) + 1):
            response = await client.get(
                f"/mail/message/{message.mid}/attachment/{number}", headers={"Cookie": cookie}
            )
            body = await response.read()
            files.append(
                {
                    "status": response.status,
                    "type": response.headers.get("Content-Type"),
                    "disposition": response.headers.get("Content-Disposition"),
                    "bytes": blob(body) if response.status == 200 else None,
                }
            )
        entries.append(
            (
                message,
                _named(
                    message,
                    head=blob(head),
                    vouched=authenticated_for(head, message.sender, authserv_id),
                    files=files,
                ),
            )
        )
    return entries


# --------------------------------------------------------------------------- #
# The dump
# --------------------------------------------------------------------------- #


@asynccontextmanager
async def _servers(
    factory: sessionmaker[Session], read_factory: sessionmaker[Session], *, web: bool
) -> AsyncIterator[tuple[TestClient, TestClient | None]]:
    """The EAS and EWS apps (one server) and the web app, over the world's database."""
    app = build_eas_app(factory, read_factory=read_factory)
    add_ews_routes(app, factory, read_factory=read_factory)
    protocols = TestClient(TestServer(app))
    await protocols.start_server()
    browser: TestClient | None = None
    try:
        if web:
            site = create_web_app(
                factory,
                read_factory,
                bus=NotificationBus(),
                guard=HttpAuthGuard(),
                rspamd=None,
                config=dev_config(web_dev=True),
            )
            browser = TestClient(TestServer(site))
            await browser.start_server()
        yield protocols, browser
    finally:
        if browser is not None:
            await browser.close()
        await protocols.close()


async def dump_served(
    factory: sessionmaker[Session],
    read_factory: sessionmaker[Session],
    *,
    password: str = PASSWORD,
    authserv_id: str = AUTHSERV_ID,
    channels: Iterable[str] = CHANNELS,
) -> dict[str, Any]:
    """What every mail item of the database serves, by channel, account and folder (see the module
    docstring). ``{"ews": {address: {folder: [entry, ...]}}, "eas": ..., "web": ...}``, a channel
    left out of ``channels`` left out of the dump. Reads: it writes nothing a dump of the rows
    (``dump_world``) shows, so it can come before or after one."""
    wanted = tuple(channels)
    accounts = accounts_of(factory)
    stored = {a.address: stored_messages(factory, a) for a in accounts}
    out: dict[str, Any] = {name: {} for name in CHANNELS if name in wanted}
    async with _servers(factory, read_factory, web="web" in wanted) as (protocols, browser):
        sessions: dict[str, str] = {}
        if browser is not None:
            names = CookieNames.for_config(dev_config(web_dev=True))
            for account in accounts:
                new = add_session(
                    factory, WebUser(account.user_id, account.address, password, account.mailbox_id)
                )
                sessions[account.address] = f"{names.session}={new.cookie_value}"
        for account in accounts:
            messages = stored[account.address]
            if not messages:
                continue
            per_channel: dict[str, list[tuple[Stored, dict[str, Any]]]] = {}
            if "ews" in wanted:
                ews = EwsClient(protocols, username=account.address, password=password)
                per_channel["ews"] = [(m, await _ews_message(ews, m)) for m in messages]
            if "eas" in wanted:
                per_channel["eas"] = await _eas_account(protocols, account, messages, password)
            if "web" in wanted and browser is not None:
                per_channel["web"] = await _web_account(
                    browser, sessions[account.address], account, messages, read_factory, authserv_id
                )
            for name, pairs in per_channel.items():
                folders: dict[str, list[dict[str, Any]]] = {}
                for message, entry in pairs:
                    folders.setdefault(message.folder, []).append(entry)
                out[name][account.address] = {
                    folder: _sorted(group) for folder, group in sorted(folders.items())
                }
    return out


# --------------------------------------------------------------------------- #
# The relay's wire bytes at a peer, with DKIM and ARC verified
# --------------------------------------------------------------------------- #

#: The headers that hold a signature: the value of their ``b=`` tag (a signature, which differs with
#: the key) and of their ``t=`` tag (the moment) is not a fact about the message.
_SIGNATURE_HEADERS = (b"dkim-signature", b"arc-seal", b"arc-message-signature")
#: A tag ``b=`` or ``t=`` and its value to the next ``;`` or the end of the field, folds included
#: (the line break that ends the field is not part of it).
_SIGNED_TAGS = re.compile(rb"((?:^|;)\s*(?:b|t)=)[^;\r\n]*(?:\r?\n[ \t]+[^;\r\n]*)*", re.IGNORECASE)
_HEADER_START = re.compile(rb"(?m)^(?=\S)")
_BLANK_LINE = re.compile(rb"\r?\n\r?\n")


def without_signature_values(mime: bytes) -> bytes:
    """``mime`` with the value of the ``b=`` and ``t=`` tags blanked in each DKIM-Signature,
    ARC-Seal and ARC-Message-Signature header of its header block: the message as it is but for
    what a key and a clock make of it. The ``bh=`` (the hash of the body) stays."""
    blank = _BLANK_LINE.search(mime)
    block_end = len(mime) if blank is None else blank.start()
    block, rest = mime[:block_end], mime[block_end:]
    out = []
    for piece in _HEADER_START.split(block):
        name = piece.split(b":", 1)[0].strip().lower()
        out.append(
            _SIGNED_TAGS.sub(rb"\1<blanked>", piece) if name in _SIGNATURE_HEADERS else piece
        )
    return b"".join(out) + rest


@dataclass(frozen=True)
class Keys:
    """A DKIM key: the PEM the server signs with, and the TXT record a verifier looks up."""

    pem: bytes
    txt: bytes


_KEYS: Keys | None = None


def dkim_keys() -> Keys:
    """A test key (RSA 1024, made once per process). Its signatures differ from run to run:
    :func:`without_signature_values` is what makes a digest of a signed message stable."""
    global _KEYS  # noqa: PLW0603
    if _KEYS is None:
        key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        public = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        _KEYS = Keys(pem, b"v=DKIM1; k=rsa; p=" + base64.b64encode(public))
    return _KEYS


@dataclass(frozen=True)
class Received:
    """One message as the peer was sent it."""

    mail_from: str
    recipients: tuple[str, ...]
    wire: bytes


class Peer:
    """An SMTP peer on loopback that keeps every message it is sent, as the bytes of the message
    (the dots of DATA un-stuffed and the closing line off): what a receiving server would store."""

    def __init__(self) -> None:
        self.received: list[Received] = []
        self.port = 0
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    async def __aenter__(self) -> Peer:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=1 << 31)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        assert self._server is not None
        self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        mail_from, recipients = "", []
        try:
            writer.write(b"220 peer.test ESMTP\r\n")
            while line := await reader.readline():
                command = line.decode("ascii", "replace").strip()
                verb = command.split(" ", 1)[0].upper()
                address = re.search(r"<([^>]*)>", command)
                if verb in ("EHLO", "HELO"):
                    writer.write(b"250-peer.test\r\n250 8BITMIME\r\n")
                elif verb == "MAIL":
                    mail_from, recipients = (address.group(1) if address else ""), []
                    writer.write(b"250 2.1.0 Ok\r\n")
                elif verb == "RCPT":
                    recipients.append(address.group(1) if address else "")
                    writer.write(b"250 2.1.5 Ok\r\n")
                elif verb == "DATA":
                    writer.write(b"354 Go ahead\r\n")
                    await writer.drain()
                    data = await reader.readuntil(b"\r\n.\r\n")
                    wire = re.sub(rb"(?m)^\.\.", b".", data[:-3])
                    self.received.append(Received(mail_from, tuple(recipients), wire))
                    writer.write(b"250 2.0.0 Ok: queued\r\n")
                elif verb == "RSET":
                    writer.write(b"250 2.0.0 Ok\r\n")
                elif verb == "QUIT":
                    writer.write(b"221 2.0.0 Bye\r\n")
                    await writer.drain()
                    return
                else:
                    writer.write(b"500 5.5.2 what?\r\n")
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.CancelledError):
            return
        finally:
            writer.close()
            self._tasks.discard(task)


def _wire_facts(received: Received, keys: Keys) -> dict[str, Any]:
    wire = received.wire
    block = wire.split(b"\r\n\r\n", 1)[0]
    lowered = block.lower()
    names = [
        line.split(b":", 1)[0].decode("ascii", "replace")
        for line in block.split(b"\r\n")
        if line[:1] not in (b" ", b"\t", b"") and b":" in line
    ]

    def lookup(name: bytes, timeout: int = 5) -> bytes:
        return keys.txt

    facts: dict[str, Any] = {
        "mail_from": received.mail_from,
        "recipients": list(received.recipients),
        "wire": blob(without_signature_values(wire)),
        "headers": names if len(names) <= HEADERS_IN_FULL else {"count": len(names)},
        "dkim": None,
        "arc": None,
    }
    if b"dkim-signature:" in lowered:
        try:
            facts["dkim"] = bool(dkim.verify(wire, dnsfunc=lookup))
        except Exception as exc:  # noqa: BLE001 - what the verifier makes of garbage is a fact
            facts["dkim"] = f"error: {type(exc).__name__}"
    if b"arc-seal:" in lowered:
        try:
            cv, _results, reason = dkim.arc_verify(wire, dnsfunc=lookup)
            facts["arc"] = {"cv": cv.decode("ascii", "replace"), "reason": str(reason)}
        except Exception as exc:  # noqa: BLE001
            facts["arc"] = {"cv": f"error: {type(exc).__name__}", "reason": ""}
    return facts


async def relay_wire(
    factory: sessionmaker[Session],
    read_factory: sessionmaker[Session],
    *,
    keys: Keys | None = None,
    config: Config | None = None,
    stream: bool = True,
) -> list[dict[str, Any]]:
    """Run the outbound relay once against a local SMTP peer and describe each message the peer
    was sent: the envelope, the header names, the message (a length and a digest, signature values
    blanked), whether its DKIM signature verifies and, if it has an ARC set, whether that
    validates. The relay signs with ``keys`` (a key of the process by default) for ``example.com``;
    ``config`` is what it composes a rule's send with. ``stream`` makes every message go through
    the relay in pieces (``STREAM_BYTES`` lowered to one byte, as the relay sends a message of a
    megabyte or more), the way the code that reads a message in pieces is exercised; ``False`` reads
    each whole.

    The relay SETTLES what it sends: the rows are emptied and marked sent. Dump the rows first."""
    keys = keys or dkim_keys()
    signer = make_dkim_signer("example.com", "sel", keys.pem)
    async with Peer() as peer:
        sender = smarthost_sender(
            "127.0.0.1", peer.port, start_tls=False, local_hostname="relay.test"
        )
        relay = OutboundRelay(
            factory, sender, dkim_signer=signer, read_factory=read_factory, config=config
        )
        with pytest.MonkeyPatch.context() as patch:
            if stream:
                patch.setattr(outbound_module, "STREAM_BYTES", 1)
            await relay.process_once()
    return [_wire_facts(received, keys) for received in peer.received]
