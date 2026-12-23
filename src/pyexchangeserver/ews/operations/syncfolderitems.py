"""SyncFolderItems ([MS-OXWSSYNC] §3.1.4.2) — item delta sync for one folder.

Maps the shared delta engine (:func:`pyexchangeserver.store.sync.sync_folder_items`)
onto the EWS Changes vocabulary: ADD -> ``t:Create``, CHANGE -> ``t:Update``
(both carrying a typed item element in the requested shape), DELETE ->
``t:Delete`` with the tombstone's ItemId. Paging follows MaxChangesReturned;
``IncludesLastItemInRange`` is false while more changes remain.

The folder is the caller's own or one shared from another mailbox (authorized for READ against
its ACL); for a shared folder every id, the sync epoch and the Ignore list belong to the OWNER's
mailbox, not the caller's. An unresolvable folder is ErrorSyncFolderNotFound ([MS-OXWSCDATA]: "the
folder ID specified in the SyncFolderItems call does not exist" -- also the answer for one the
caller may not read, so nothing leaks).

The SyncState carries a complete floor (see :func:`..state.encode_item_sync_state`): a read-state
toggle is a ``t:ReadFlagChange`` only for an item whose content change the floor covers, in a
request with no window; anything else is a ``t:Update``.

The SyncState is bound to its folder (:func:`..state.encode_item_sync_state`): one issued for
another folder is ErrorInvalidSyncStateData, never a silent skip of that folder's older items.
``NumberOfDays``, ``MaximumCount`` and ``MinimumCount`` ([MS-OXWSSYNC] 3.1.4.2.3.8) are the
window of the items REPORTED: those received in the last N days, at most the M most recent, and
at least the K most recent (see :func:`pyexchangeserver.store.sync.sync_folder_items`). A value
that is not a whole number, or is negative, is ErrorInvalidArgument; 0 means "no such limit".

Priming (no usable SyncState — absent, or epoch mismatch after a backup
restore) is a from-zero sync and drops Deletes: the client has no prior copies
to delete. A SyncState that is present but was never issued by this server is
instead rejected with ErrorInvalidSyncStateData ([MS-OXWSSYNC] §3.1.4.2), not
silently re-primed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from xml.etree.ElementTree import Element

from ...store import ChangeKind, Folder, sync_folder_items
from ...store.service import content_change_number_of
from ..folders import encode_change_key, folder_for_reference
from ..items import encode_item_id, mid_for_item_id
from ..serializers import is_private, serialize_listed_item
from ..soap import first_child, local_name, operation_response, response_message
from ..state import SyncStateKind, decode_item_sync_state, encode_item_sync_state
from .base import EwsContext, item_response_shape, operation, requested_extended_field_uris
from .syncfolderhierarchy import request_sync_state

#: MaxChangesReturned MUST be 1..512 ([MS-OXWSSYNC] §3.1.4.2.3.8). Unlike EAS
#: WindowSize there is no silent clamp — out-of-range is a protocol error.
MIN_CHANGES = 1
MAX_CHANGES = 512


def _target_folder(ctx: EwsContext) -> Folder | None:
    """Resolve m:SyncFolderId's DistinguishedFolderId/FolderId child, or None."""
    node = first_child(ctx.request, "SyncFolderId")
    if node is None:
        return None
    target = next(iter(node), None)
    if target is None:
        return None
    return folder_for_reference(ctx.session, ctx.mailbox, target, access=ctx.access)


def _max_changes(request: Element) -> int | None:
    """The validated MaxChangesReturned, or None (missing/non-numeric/out of range)."""
    node = first_child(request, "MaxChangesReturned")
    if node is None or node.text is None:
        return None
    try:
        value = int(node.text.strip())
    except ValueError:
        return None
    return value if MIN_CHANGES <= value <= MAX_CHANGES else None


def _now() -> datetime:
    """The clock the NumberOfDays window runs on (a seam for tests)."""
    return datetime.now(UTC)


def _sync_window(request: Element) -> tuple[int | None, int | None, int | None] | None:
    """``(NumberOfDays, MaximumCount, MinimumCount)`` of the request, each None when absent or 0
    ("no such limit"), or None altogether when one is not a whole number or is negative."""
    values: list[int | None] = []
    for name in ("NumberOfDays", "MaximumCount", "MinimumCount"):
        node = first_child(request, name)
        if node is None:
            values.append(None)
            continue
        try:
            value = int((node.text or "").strip())
        except ValueError:
            return None
        if value < 0:
            return None
        values.append(value or None)
    days, maximum, minimum = values
    return days, maximum, minimum


def _ignored_mids(request: Element, mailbox_id: int) -> set[int]:
    """The mids of m:Ignore's ItemIds; foreign/undecodable Ids are dropped."""
    node = first_child(request, "Ignore")
    if node is None:
        return set()
    mids: set[int] = set()
    for child in node:
        if local_name(child.tag) != "ItemId":
            continue
        mid = mid_for_item_id(mailbox_id, child.get("Id", ""))
        if mid is not None:
            mids.add(mid)
    return mids


def _include_associated(request: Element) -> bool:
    """SyncScope: NormalAndAssociatedItems includes FAI items ([MS-OXWSSYNC])."""
    node = first_child(request, "SyncScope")
    return node is not None and (node.text or "").strip() == "NormalAndAssociatedItems"


@operation("SyncFolderItems")
def handle_sync_folder_items(ctx: EwsContext) -> str:
    def error(code: str) -> str:
        return operation_response(
            "SyncFolderItems", [response_message("SyncFolderItems", "Error", code)]
        )

    folder = _target_folder(ctx)
    if folder is None:
        return error("ErrorSyncFolderNotFound")
    max_changes = _max_changes(ctx.request)
    if max_changes is None:
        return error("ErrorInvalidSyncStateData")
    window = _sync_window(ctx.request)
    if window is None:
        return error("ErrorInvalidArgument")
    days, newest_cap, newest_floor = window

    shape = item_response_shape(ctx.request)
    extended = requested_extended_field_uris(ctx.request)
    # The folder's own mailbox: the caller's, or -- for a folder shared with them -- the owner's.
    # Its epoch stamps the state, its id every ItemId (a Delete's included) and the Ignore list.
    owner = folder.mailbox
    epoch = owner.sync_epoch
    state = decode_item_sync_state(request_sync_state(ctx.request), epoch, folder.fid)
    if state.kind is SyncStateKind.INVALID:
        return error("ErrorInvalidSyncStateData")
    priming = state.kind is SyncStateKind.PRIME
    ignored = _ignored_mids(ctx.request, owner.id)
    # An Ignore list leaves changes undelivered, as a window does: the floor must not pass them.
    windowed = (
        days is not None or newest_cap is not None or newest_floor is not None or bool(ignored)
    )
    result = sync_folder_items(
        ctx.session,
        folder,
        state.watermark,
        max_count=max_changes,
        include_associated=_include_associated(ctx.request),
        min_date_received=_now() - timedelta(days=days) if days is not None else None,
        newest_cap=newest_cap,
        newest_floor=newest_floor,
    )

    parts: list[str] = []
    for change in result.item_changes:
        if change.mid in ignored:
            continue
        if change.kind is ChangeKind.DELETE:
            if priming:
                continue  # from-zero sync: the client has no prior copies
            attrs = (
                f'Id="{encode_item_id(owner.id, change.mid)}" '
                f'ChangeKey="{encode_change_key(change.change_number)}"'
            )
            parts.append(f"<t:Delete><t:ItemId {attrs}/></t:Delete>")
            continue
        assert change.item is not None  # ADD/CHANGE always carry the item
        may_view_private = ctx.access.can_view_private(change.item.mailbox_id)
        masked = is_private(change.item) and not may_view_private
        content_cn = content_change_number_of(change.item)
        if (
            change.kind is ChangeKind.CHANGE
            and not windowed
            and not change.item.is_associated  # the client may not hold it (SyncScope)
            and not masked  # a read flag change would hand a delegate a private item's IsRead
            and content_cn is not None
            and content_cn <= state.floor
        ):
            # Only the read flag moved since this client's state, and the client holds the content
            # of every item as of its complete floor (a paged or windowed sync promises less).
            # Exchange says so with t:ReadFlagChange, and it is the only way macOS Mail learns the
            # read state of an item that is not a message (a calendar item in a mail folder has no
            # message:IsRead in what it fetches, so a t:Update would leave it unread and Mail would
            # mark it read again, in a loop).
            parts.append(
                "<t:ReadFlagChange>"
                f'<t:ItemId Id="{encode_item_id(owner.id, change.mid)}" '
                f'ChangeKey="{encode_change_key(change.change_number)}"/>'
                f"<t:IsRead>{'true' if change.item.is_read else 'false'}</t:IsRead>"
                "</t:ReadFlagChange>"
            )
            continue
        tag = "Create" if change.kind is ChangeKind.ADD else "Update"
        rendered = serialize_listed_item(
            change.item,
            shape,
            mask_private=masked,
            may_view_private=may_view_private,
            extended_field_uris=extended,
            server_version=ctx.header.request_server_version,
        )
        parts.append(f"<t:{tag}>{rendered}</t:{tag}>")

    last = "false" if result.more_available else "true"
    # The floor moves up only when this response ends the range with no window, and only while no
    # windowed response has been given since it was set (the window may have left out changes);
    # a continuation page keeps the floor it was given.
    clean = state.floor_clean and not windowed
    floor = result.new_watermark if clean and not result.more_available else state.floor
    state_out = encode_item_sync_state(epoch, result.new_watermark, folder.fid, floor, clean)
    inner = (
        f"<m:SyncState>{state_out}</m:SyncState>"
        f"<m:IncludesLastItemInRange>{last}</m:IncludesLastItemInRange>"
        f"<m:Changes>{''.join(parts)}</m:Changes>"
    )
    message = response_message("SyncFolderItems", "Success", "NoError", inner)
    return operation_response("SyncFolderItems", [message])
