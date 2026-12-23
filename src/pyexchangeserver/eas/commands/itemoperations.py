"""ItemOperations ([MS-ASCMD] 2.2.1.10) — fetch full items and attachments.

An item Fetch is keyed by airsync:CollectionId+ServerId or — additively, when
no ServerId is present — by the ``search:LongId`` (``fid:mid``) a Search
response handed out. A LongId-keyed success echoes the LongId in place of the
CollectionId/ServerId pair, in the Search namespace: ItemOperations page 20
has no LongId token (its 0x0E is Response), and the ItemOperationsResponse
XSD's Fetch sequence references ``search:LongId``.

The fetched item is served as its folder's class (Email, Calendar, Contacts, Tasks or Notes: the
``Class`` and the ``Properties`` children are that class's own), and an ``Options > Schema``
restricts ``Properties`` to the elements it names ([MS-ASCMD] 2.2.3.158; MS-ASEMAIL R63,
MS-ASCNTC R485, MS-ASNOTE R103, MS-ASTASK R358).

An attachment Fetch (``airsyncbase:FileReference``) may carry ``Options > Range`` -- "m-n", the
zero-based inclusive byte range the client wants ([MS-ASCMD] 2.2.3.143.2). The answer then holds
the bytes the server actually serves (``Range``, best effort: an end past the file is cut to its
last byte), the file's size (``Total``) and the ``Data`` of that slice; a range that starts past
the end of the file, or is not ``m-n``, is the Fetch's Status 8 ("the byte-range is invalid or too
large"). Range on an item Fetch is still the command-level Status 2.

The Fetches of one request are answered up to :data:`MAX_ANSWER_BYTES` of data, attachments and
item bodies alike. The first one that does not fit, and every one after it, is the Fetch's Status
11 ("the requested data size is too large", [MS-ASCMD] 2.2.3.177.8); the first Fetch to serve
anything is never refused for its size alone.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass

from sqlalchemy import select

from ... import itemactions
from ...store import Attachment, Folder, Item
from ..dataclasses import for_folder, is_served
from ..dataclasses.calendar import SYNC_ONLY
from ..dataclasses.datatypes import parse_int
from ..dataclasses.email import (
    parse_body_part_preferences,
    parse_body_preferences,
    serialize_email_properties,
    serialize_for_request,
)
from ..wbxml import Element
from .base import EasContext, command, folder_by_fid, mailbox_for
from .foldersync import RECIPIENT_INFO_CACHE_ID
from .sync import EAS_CLASS_BY_FOLDER_CLASS

IO = "ItemOperations"
BASE = "AirSyncBase"

#: The stores a Fetch may name ([MS-ASCMD] 2.2.3.167 Store). DocumentLibrary is known but declined
#: (answered like any object that is not there); anything else is "unknown or unsupported".
_STORE_MAILBOX = "mailbox"
_STORE_DOCUMENT_LIBRARY = "documentlibrary"
STATUS_UNKNOWN_STORE = "9"
#: The recipient-information cache is a virtual folder the client may read but not empty.
STATUS_ACCESS_DENIED = "16"
#: A Fetch's byte range is not "m-n", or starts past the end of the file ([MS-ASCMD] 2.2.3.177.8).
STATUS_INVALID_RANGE = "8"
_BYTE_RANGE = re.compile(r"(\d+)-(\d+)")

#: ItemOperationsResponse.xsd orders ``Response`` as Move*, EmptyFolderContents*, Fetch*; the
#: operations still RUN in request order.
_RESPONSE_ORDER = {"Move": 0, "EmptyFolderContents": 1, "Fetch": 2}

#: [MS-ASCMD] 3.1.5.10 Limiting Size of Command Requests: the sum of the EmptyFolderContents,
#: Fetch and Move elements in one request. More is refused whole with Status 11.
MAX_OPERATIONS = 100
_COUNTED_OPERATIONS = frozenset({"EmptyFolderContents", "Fetch", "Move"})

#: The most data one request's Fetches may be answered with: the text and opaque bytes under their
#: ``Properties``, an attachment counting as the base64 text it travels as. 100 Fetches of one
#: large file are 100 copies, all built in memory before any is sent. 48 MiB is half as much again
#: as the 32 MiB message the SMTP listener takes, so a received message comes back in one request
#: whole, or all its attachments (31 MiB of base64 at most). A Fetch that alone is bigger, such as
#: a 47 MiB file uploaded over HTTP, is still served when it is the first to serve anything (see
#: :class:`_Budget`).
MAX_ANSWER_BYTES = 48 * 1024 * 1024
#: A Fetch the budget has run out for ([MS-ASCMD] 2.2.3.177.8 Status 11: the requested data size
#: is too large); the client asks for it again in a request of its own.
STATUS_TOO_LARGE = "11"


def _schema_tags(options: Element | None) -> frozenset[str] | None:
    """The element names under ``Options > Schema`` ([MS-ASCMD] 2.2.3.158), or None when the
    Fetch names no Schema (or an empty one): then nothing is left out."""
    schema = options.find("Schema") if options is not None else None
    if schema is None or not schema.children:
        return None
    return frozenset(child.tag for child in schema.children)


def _item_properties(item: Item, folder: Folder, fetch: Element) -> Element:
    """The Fetch's ``Properties``: the item as its folder's class, Schema-restricted."""
    options = fetch.find("Options")
    prefs = parse_body_preferences(options)
    parts = parse_body_part_preferences(options)
    data_class = for_folder(folder.folder_class)
    if data_class is None or folder.folder_class == "IPF.Note":
        properties = serialize_email_properties(item, prefs, body_parts=parts)
    else:
        properties = Element(IO, "Properties")
        served = serialize_for_request(data_class, item, prefs, parts).children
        properties.children = [child for child in served if (child.ns, child.tag) != SYNC_ONLY]
    schema = _schema_tags(options)
    if schema is not None:
        properties.children = [child for child in properties.children if child.tag in schema]
    return properties


def _fetch_item(ctx: EasContext, fetch: Element, response: Element) -> None:
    id_el = fetch.find("CollectionId")
    server_el = fetch.find("ServerId")
    collection_id = id_el.text if id_el is not None else None
    mid = parse_int(server_el.text) if server_el is not None else None
    long_id: str | None = None
    if server_el is None:
        # Additive Fetch-by-LongId fallback: when no ServerId is present (a
        # present ServerId always wins), the search:LongId a Search response
        # emitted ("fid:mid", see search.py) keys the fetch. find() matches
        # the local tag namespace-agnostically, so the Search-namespace
        # request token needs no ItemOperations-page work. The parsed fid/mid
        # feed the EXISTING mailbox-scoped resolve chain below — a LongId
        # from another mailbox funnels into the same Status 6 as any other
        # unresolvable id, never a cross-mailbox read.
        long_el = fetch.find("LongId")
        if long_el is not None and long_el.text:
            try:
                fid_str, mid_str = long_el.text.split(":", 1)
                collection_id, mid = fid_str, int(mid_str)
                long_id = long_el.text
            except ValueError:
                pass  # malformed LongId -> unresolved -> Status 6, never a 500
    result = response.add(Element(IO, "Fetch"))

    mailbox = mailbox_for(ctx.session, ctx.user)
    fid = parse_int(collection_id)  # non-numeric ids -> None -> Status 6, never a 500
    folder = folder_by_fid(ctx.session, mailbox, fid) if fid is not None else None
    item = (
        ctx.session.scalar(select(Item).where(Item.folder_id == folder.id, Item.mid == mid))
        if folder is not None and mid is not None
        else None
    )
    if item is None or (
        folder is not None and not is_served(item.message_class, folder.folder_class)
    ):
        # Not found / conversion error. An item the collection does not list (a deleted event in
        # Deleted Items: an e-mail collection serves mail classes only) is not fetchable.
        result.add(Element(IO, "Status", text="6"))
        return
    result.add(Element(IO, "Status", text="1"))
    if long_id is not None:
        # LongId-keyed success: echo the request's LongId in place of the
        # CollectionId/ServerId pair. The ItemOperationsResponse XSD's Fetch
        # xs:sequence is Status, CollectionId?, ServerId?, search:LongId?,
        # Class?, ..., Properties? — and the echo MUST be Search-namespace
        # (page-15 0x18): page 20 has no LongId token, so an
        # ItemOperations-namespace element would raise WbxmlError at encode.
        result.add(Element("Search", "LongId", text=long_id))
    else:
        result.add(Element("AirSync", "CollectionId", text=collection_id or ""))
        result.add(Element("AirSync", "ServerId", text=str(mid)))
    assert folder is not None  # the item was found in it
    result.add(
        Element(
            "AirSync", "Class", text=EAS_CLASS_BY_FOLDER_CLASS.get(folder.folder_class, "Email")
        )
    )
    result.add(_item_properties(item, folder, fetch))


def _fetch_attachment(ctx: EasContext, fetch: Element, file_ref: str, response: Element) -> None:
    # Response Fetch is an xs:sequence: Status first, then the echoed
    # FileReference, then Properties (ItemOperationsResponse XSD).
    result = response.add(Element(IO, "Fetch"))
    try:
        mid_str, num_str = file_ref.split(":", 1)
        mid, number = int(mid_str), int(num_str)
    except ValueError:
        # An unparseable FileReference is an invalid attachment id, not a
        # malformed request: Status 15 ([MS-ASCMD] R4166, S08_TC17 sends the
        # literal "InvalidAttachmentID"). Status 2 is reserved for a genuinely
        # malformed request structure (see _invalid_option).
        result.add(Element(IO, "Status", text="15"))
        result.add(Element(BASE, "FileReference", text=file_ref))
        return

    # Scope to the caller's mailbox: mids are unique only per mailbox, so an
    # unscoped lookup would disclose another user's attachment bytes.
    mailbox = mailbox_for(ctx.session, ctx.user)
    attachment = ctx.session.scalar(
        select(Attachment)
        .join(Item, Attachment.item_id == Item.id)
        .where(
            Item.mailbox_id == mailbox.id,
            Item.mid == mid,
            Attachment.attach_number == number,
        )
    )
    if attachment is None or attachment.content is None:
        result.add(Element(IO, "Status", text="15"))  # invalid attachment id
        result.add(Element(BASE, "FileReference", text=file_ref))
        return
    content = attachment.content
    options = fetch.find("Options")
    range_el = options.find("Range") if options is not None else None
    served = (0, len(content) - 1)  # the whole file unless a Range narrows it
    if range_el is not None:
        wanted = _BYTE_RANGE.fullmatch((range_el.text or "").strip())
        first = int(wanted.group(1)) if wanted else -1
        last = int(wanted.group(2)) if wanted else -1
        if wanted is None or first > last or first >= len(content):
            result.add(Element(IO, "Status", text=STATUS_INVALID_RANGE))
            result.add(Element(BASE, "FileReference", text=file_ref))
            return
        served = (first, min(last, len(content) - 1))
        content = content[served[0] : served[1] + 1]
    result.add(Element(IO, "Status", text="1"))
    result.add(Element(BASE, "FileReference", text=file_ref))
    properties = result.add(Element(IO, "Properties"))
    properties.add(Element(BASE, "ContentType", text=attachment.content_type))
    if range_el is not None:
        # What was served and how big the file is (the spec's example order: Range, Total, Data).
        properties.add(Element(IO, "Range", text=f"{served[0]}-{served[1]}"))
        properties.add(Element(IO, "Total", text=str(len(attachment.content))))
    properties.add(Element(IO, "Data", text=base64.b64encode(content).decode("ascii")))


def _empty_folder_contents(ctx: EasContext, op: Element, response: Element) -> None:
    """EmptyFolderContents ([MS-ASCMD] 2.2.3.53): hard-delete every normal item
    of a folder (the live target is Deleted Items — "Trash > Delete All").

    Response is Status then the echoed airsync:CollectionId, mirroring the Fetch
    response's xs:sequence. The root command Status stays 1; an unresolvable
    CollectionId is a per-op Status 6 (the not-found code Fetch uses). Deletion
    is hard-delete-plus-tombstone (no dumpster, mirroring DeleteItem), so every
    other device converges via Deletes on its next Sync; FAI items survive.
    """
    id_el = op.find("CollectionId")
    collection_id = id_el.text if id_el is not None else None
    options = op.find("Options")
    delete_subfolders = options is not None and options.find("DeleteSubFolders") is not None
    result = response.add(Element(IO, "EmptyFolderContents"))

    if collection_id == RECIPIENT_INFO_CACHE_ID:
        # The recipient-information cache exists only as a virtual folder: it can be read, not
        # emptied -- access to the resource is denied ([MS-ASCMD] 2.2.3.177.8 Status 16, R4167).
        result.add(Element(IO, "Status", text=STATUS_ACCESS_DENIED))
        result.add(Element("AirSync", "CollectionId", text=collection_id))
        return

    mailbox = mailbox_for(ctx.session, ctx.user)
    fid = parse_int(collection_id)  # non-numeric ids -> None -> Status 6, never a 500
    folder = folder_by_fid(ctx.session, mailbox, fid) if fid is not None else None
    if folder is None:
        result.add(Element(IO, "Status", text="6"))
        result.add(Element("AirSync", "CollectionId", text=collection_id or ""))
        return

    # Every normal item goes (a tombstone each); with DeleteSubFolders each direct subfolder
    # too, except one that is or holds a built-in folder (F7; EWS refuses the whole call).
    itemactions.empty_folder(
        ctx.session,
        folder,
        disposal="hard",
        subfolders=delete_subfolders,
        below="skip",
        by_id=False,
    )

    result.add(Element(IO, "Status", text="1"))
    result.add(Element("AirSync", "CollectionId", text=collection_id or ""))


def _invalid_request(request: Element | None) -> bool:
    """A request that breaks the schema's constraints draws a command-level Status 2
    ([MS-ASCMD] R3547, R765):

    * an Options child that is invalid for its parent -- Range does not apply to a Mailbox-store
      item Fetch (MSASCMD_S08_TC02 sends an empty Range to trigger exactly this); it is the one
      thing an attachment Fetch's Options may hold (2.2.3.8, 2.2.3.143.2);
    * more than one ``airsyncbase:FileReference`` in one Fetch (MSASCMD_S08_TC18).
    """
    if request is None:
        return False
    for op in request.children:
        if op.tag != "Fetch":
            continue
        options = op.find("Options")
        if (
            options is not None
            and options.find("Range") is not None
            and op.find("FileReference") is None
        ):
            return True
        if sum(1 for child in op.children if child.tag == "FileReference") > 1:
            return True
    return False


def _store_of(fetch: Element) -> str:
    """The Fetch's ``Store``, lower-cased; a Fetch that names none is a Mailbox fetch."""
    store_el = fetch.find("Store")
    if store_el is None:
        return _STORE_MAILBOX
    return (store_el.text or "").strip().lower()


def _served_bytes(fetch: Element) -> int:
    """What a built Fetch answers with: the bytes of text and opaque data under its ``Properties``
    (text counted as UTF-8, its size on the wire). A Fetch that failed has none."""
    properties = fetch.find("Properties")
    total = 0
    pending = [properties] if properties is not None else []
    while pending:
        node = pending.pop()
        pending.extend(node.children)
        if node.text is not None:
            total += len(node.text) if node.text.isascii() else len(node.text.encode("utf-8"))
        if node.data is not None:
            total += len(node.data)
    return total


@dataclass(slots=True)
class _Budget:
    """The data a request's Fetches have been answered with so far, against
    :data:`MAX_ANSWER_BYTES`."""

    spent: int = 0
    stopped: bool = False

    def admit(self, size: int) -> bool:
        """Count a built Fetch of ``size`` bytes; False if that takes the total past the budget,
        and then for every Fetch after it too, none of which is built (the client asks for them
        again). The first Fetch that serves anything is always admitted, whatever its size: one
        attachment or message is never refused for being big."""
        if not self.stopped and (not self.spent or self.spent + size <= MAX_ANSWER_BYTES):
            self.spent += size
            return True
        self.stopped = True
        return False


def _too_large(file_ref: Element | None) -> Element:
    """The answer to a Fetch the budget has run out for: Status 11, with the FileReference echoed
    for an attachment as every attachment failure does (an item failure carries the Status only)."""
    fetch = Element(IO, "Fetch")
    fetch.add(Element(IO, "Status", text=STATUS_TOO_LARGE))
    if file_ref is not None:
        fetch.add(Element(BASE, "FileReference", text=file_ref.text or ""))
    return fetch


@command("ItemOperations")
def handle_item_operations(ctx: EasContext) -> Element:
    response = Element(IO, "ItemOperations")
    if ctx.request is not None and (
        sum(1 for op in ctx.request.children if op.tag in _COUNTED_OPERATIONS) > MAX_OPERATIONS
    ):
        response.add(Element(IO, "Status", text="11"))
        return response
    if _invalid_request(ctx.request):
        response.add(Element(IO, "Status", text="2"))
        return response
    response.add(Element(IO, "Status", text="1"))
    results = Element(IO, "Response")
    budget = _Budget()
    if ctx.request is not None:
        for op in ctx.request.children:
            if op.tag == "Fetch":
                store = _store_of(op)
                if store not in (_STORE_MAILBOX, _STORE_DOCUMENT_LIBRARY):
                    # An unknown store: this Fetch fails, the others in the request do not
                    # ([MS-ASCMD] 2.2.3.177.8 Status 9, R4161).
                    results.add(Element(IO, "Fetch")).add(
                        Element(IO, "Status", text=STATUS_UNKNOWN_STORE)
                    )
                    continue
                file_ref = op.find("FileReference")
                if budget.stopped:
                    results.add(_too_large(file_ref))
                    continue
                # Built apart: a Fetch the budget does not stretch to is dropped, not sent.
                built = Element(IO, "Response")
                if file_ref is not None:
                    # A present FileReference makes this an attachment fetch -- an empty one
                    # names no attachment (Status 15), it does not fall back to an item fetch.
                    _fetch_attachment(ctx, op, file_ref.text or "", built)
                else:
                    _fetch_item(ctx, op, built)
                (fetch,) = built.children
                results.add(fetch if budget.admit(_served_bytes(fetch)) else _too_large(file_ref))
            elif op.tag == "EmptyFolderContents":
                _empty_folder_contents(ctx, op, results)
            # Every other sub-op (Move, DocumentLibrary, ...) stays a recorded
            # swallow (COVERAGE §10 / INTEROP §2.2): no per-op Response, root
            # Status 1 -- matching the shape S08's enabled cases see.
    # Run in request order, answered in schema order (a stable sort keeps same-kind results in
    # the order their operations came).
    results.children.sort(key=lambda el: _RESPONSE_ORDER.get(el.tag, len(_RESPONSE_ORDER)))
    response.add(results)
    return response
