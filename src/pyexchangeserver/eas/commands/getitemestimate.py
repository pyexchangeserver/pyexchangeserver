"""GetItemEstimate ([MS-ASCMD] 2.2.1.9) — estimate items to sync per collection.

Failures follow the [MS-ASCMD] 2.2.3.162.6 split: an invalid class combination
fails the whole command (root Status 4), everything else is reported per
Response — unknown collection (2), ConversationMode on a non-email collection
(103), an unprimed SyncKey of 0 (3), and a key that is malformed or is not the
one the next Sync of THAT collection would accept (4). Keys are bound to their
collection through the sync state Sync records: the last minted key (and its
predecessor, for a lost response) is the only pair GetItemEstimate honors.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select

from ...store import SyncState, count_folder_changes
from ..dataclasses import class_fence
from ..dataclasses.datatypes import parse_int
from ..synckey import is_priming, parse_sync_key
from ..syncwindow import filter_in_domain, pim_window
from ..wbxml import Element
from .base import (
    EasContext,
    cached_filter_type,
    command,
    filter_cutoff,
    filter_type_from_options,
    folder_by_fid,
    mailbox_for,
)
from .foldersync import RECIPIENT_INFO_CACHE_ID
from .sync import NON_EMAIL_CLASSES, options_class_error

GIE = "GetItemEstimate"

#: [MS-ASCMD] 3.1.5.10 Limiting Size of Command Requests: more than 1000 Collection elements
#: fail the whole command with the common root Status 103 (R5647, S07_TC15).
MAX_COLLECTIONS = 1000


def _sync_state(ctx: EasContext, collection_id: str) -> SyncState | None:
    return ctx.session.scalar(
        select(SyncState).where(
            SyncState.device_id == ctx.device.id, SyncState.collection_key == collection_id
        )
    )


def _key_status(presented: str, epoch: str, state: SyncState | None) -> str | None:
    """Per-collection SyncKey validation; None when the key is acceptable.

    Takes the already-fetched state row so the handler queries it once and can
    read the cached FilterType from the same row.
    """
    if is_priming(presented):
        # GetItemEstimate before a priming Sync: the synchronization state has
        # not been primed ([MS-ASCMD] R4139/R4140, S07_TC10).
        return "3"
    if parse_sync_key(presented, epoch) is None:
        return "4"  # malformed or wrong-epoch key ([MS-ASCMD] R4142, S07_TC11)
    minted = (state.sync_key, state.prev_sync_key) if state is not None else ()
    if presented not in [key for key in minted if key is not None]:
        # A well-formed key that was minted for a different collection is not
        # one "expected within the next Sync command request" of this one ->
        # Status 4 ([MS-ASCMD] R4594, S07_TC12/S07_TC16).
        return "4"
    return None


def _gie_filter_type(collection: Element, state: SyncState | None) -> int:
    """Effective FilterType for an estimate: the request's own Options value
    when present, else the cached Sync value. GetItemEstimate is read-only and
    NEVER writes cached_options ([MS-ASCMD] 2.2.3.115.2)."""
    requested = filter_type_from_options(collection)
    if requested is not None:
        return requested
    return cached_filter_type(state) if state is not None else 0


def _add_estimate(result: Element, collection_id: str, estimate: int) -> None:
    result.add(Element(GIE, "Status", text="1"))
    coll = result.add(Element(GIE, "Collection"))
    coll.add(Element(GIE, "CollectionId", text=collection_id))
    coll.add(Element(GIE, "Estimate", text=str(estimate)))


@command("GetItemEstimate")
def handle_get_item_estimate(ctx: EasContext) -> Element:
    response = Element(GIE, "GetItemEstimate")
    mailbox = mailbox_for(ctx.session, ctx.user)
    epoch = mailbox.sync_epoch

    collections = ctx.request.find("Collections") if ctx.request else None
    requested = [
        c
        for c in (collections.children if collections is not None else [])
        if c.tag == "Collection"
    ]
    if len(requested) > MAX_COLLECTIONS:
        response.add(Element(GIE, "Status", text="103"))
        return response
    if any(options_class_error(c) for c in requested):
        # A class mix other than Email+SMS fails the entire command: root
        # Status 4, no Response elements ([MS-ASCMD] R908, S07_TC16).
        response.add(Element(GIE, "Status", text="4"))
        return response
    # FilterType domain. A value the spec's table says "No" to for the collection's
    # class -- email 6/7/8, calendar 1/2/3/8, tasks 1-7 -- fails the WHOLE command with root
    # Status 110, no Response elements: the same shape as the class-mix Status 4 above
    # ([MS-ASCMD] 2.2.3.68.1, R3005-R3007 for email, R3009-R3011/R3016 calendar, R3018-R3024
    # tasks; S07_TC04/TC05/TC06 read ResponseData.Status). An out-of-range value (>=9) is instead
    # a PER-COLLECTION Status 103 in the loop below (S07_TC07 reads Response[0].Status) -- do not
    # conflate the two levels. A class with no window (contacts, notes) ignores the element.
    for collection in requested:
        ft = filter_type_from_options(collection)
        if ft is None or ft >= 9:
            continue
        id_el = collection.find("CollectionId")
        fid = parse_int(id_el.text) if id_el is not None and id_el.text else None
        folder = folder_by_fid(ctx.session, mailbox, fid) if fid is not None else None
        if folder is not None and not filter_in_domain(folder.folder_class, ft):
            response.add(Element(GIE, "Status", text="110"))
            return response

    for collection in requested:
        key_el = collection.find("SyncKey")
        id_el = collection.find("CollectionId")
        presented = key_el.text if key_el is not None and key_el.text else "0"
        collection_id = id_el.text if id_el is not None else None

        result = response.add(Element(GIE, "Response"))
        if (ft := filter_type_from_options(collection)) is not None and ft >= 9:
            # A FilterType of 9 or above is out of range for every collection
            # class -> per-collection Status 103 ([MS-ASCMD] R2984, S07_TC07).
            result.add(Element(GIE, "Status", text="103"))
            continue
        if collection_id == RECIPIENT_INFO_CACHE_ID:
            # The virtual recipient-information cache is estimable like any
            # other collection (S07_TC08) — it just never holds items.
            status = _key_status(presented, epoch, _sync_state(ctx, collection_id))
            if status is not None:
                result.add(Element(GIE, "Status", text=status))
            else:
                _add_estimate(result, collection_id, 0)
            continue
        fid = parse_int(collection_id)  # non-numeric -> None -> Status 2, never a 500
        folder = folder_by_fid(ctx.session, mailbox, fid) if fid is not None else None
        if folder is None:
            result.add(Element(GIE, "Status", text="2"))  # invalid collection
            continue
        if collection.find("ConversationMode") is not None and (
            folder.folder_class in NON_EMAIL_CLASSES
        ):
            # ConversationMode on a collection that does not store email:
            # Status 103, before any SyncKey checks ([MS-ASCMD] R2100, S07_TC13).
            result.add(Element(GIE, "Status", text="103"))
            continue
        state = _sync_state(ctx, collection_id or "")
        status = _key_status(presented, epoch, state)
        if status is not None:
            result.add(Element(GIE, "Status", text=status))
            continue
        parsed = parse_sync_key(presented, epoch)
        assert parsed is not None  # _key_status vetted it
        # FilterType parity: estimate only the in-window set -- email by date received,
        # a Calendar by when its appointments end, Tasks by completion. The estimate is
        # approximate -- it does NOT count the boundary engine's aging synthetics,
        # matching Exchange's approximate estimate.
        now = datetime.now(UTC)
        filter_type = _gie_filter_type(collection, state)
        pim = pim_window(folder.folder_class, filter_type, now)
        cutoff = filter_cutoff(filter_type, now) if folder.folder_class == "IPF.Note" else None
        _add_estimate(
            result,
            collection_id or "",
            count_folder_changes(
                ctx.session,
                folder,
                parsed.watermark,
                min_date_received=cutoff,
                class_fence=class_fence(folder.folder_class),
                window_member=pim.member if pim is not None and pim.cutoff is not None else None,
            ),
        )
    return response
