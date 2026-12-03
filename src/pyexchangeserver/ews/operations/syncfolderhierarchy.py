"""SyncFolderHierarchy ([MS-OXWSSYNC] §3.1.4.1) — folder-tree delta sync.

Maps the scoped membership engine (:func:`pyexchangeserver.store.sync.sync_hierarchy_below`)
onto the EWS Changes vocabulary: ADD -> ``t:Create``, CHANGE -> ``t:Update``
(both carrying a full folder element), DELETE -> ``t:Delete`` with the
FolderId of the folder that went away. The hierarchy is not paged, so
``IncludesLastFolderInRange`` is always true.

**Scope.** ``m:SyncFolderId`` names the folder whose hierarchy is synced
([MS-OXWSSYNC] §3.1.4.1.3.6 "the target folder for the operation"): the changes are for the
folders BELOW it -- its descendants, not the folder itself (the Interop suite syncs the Inbox
and expects only the subfolders it creates). It resolves like GetFolder's reference, with the
same access check, and an unresolvable one is ErrorFolderNotFound. With no ``SyncFolderId``
the sync covers the IPM subtree (``msgfolderroot``, :data:`DEFAULT_SYNC_SCOPE`): what Mail 844
sends, and what EAS and FindFolder(msgfolderroot, Deep) show. Real Exchange's answer to an
unscoped call is UNSURE (the whole mailbox, or
the IPM subtree); flipping :data:`DEFAULT_SYNC_SCOPE` to ``SpecialFolder.MAILBOX_ROOT`` is the
one-line change to the first reading.

A folder that moves out of the scope since the client's SyncState is a Delete, one that moves
in (or whose containing subtree moves in) is a Create. The SyncState is bound to the scope it
was issued for (see :mod:`..state`): replayed against another scope it is
ErrorInvalidSyncStateData, never a delta against the wrong set.

Priming (no usable SyncState — absent, or epoch mismatch after a backup
restore) is a from-zero sync: the client holds nothing, so there is nothing to Delete and
Creates are ordered parent-before-child, the sync contract:
change-number order alone
can invert it (e.g. a parent renamed after its child was created). A SyncState
that is present but was never issued by this server is instead rejected with
ErrorInvalidSyncStateData ([MS-OXWSSYNC] §3.1.4.1), not silently re-primed.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element

from ...store import ChangeKind, Folder, FolderDelta, Mailbox, SpecialFolder, sync_hierarchy_below
from ...store.service import folder_by_role
from ...store.sync import implied_flat_members
from ..access import Right
from ..folders import encode_change_key, encode_folder_id, folder_for_reference
from ..serializers import serialize_folder
from ..soap import first_child, operation_response, response_message
from ..state import SyncStateKind, decode_hierarchy_state, encode_hierarchy_state
from .base import (
    EwsContext,
    base_shape,
    operation,
    requested_folder_extended_field_uris,
    requested_folder_fields,
)

#: The scope of a SyncFolderHierarchy that names none: the folders below this role's folder.
DEFAULT_SYNC_SCOPE = SpecialFolder.ROOT


def request_sync_state(request: Element) -> str | None:
    """The ``m:SyncState`` child's text, or None when absent (shared with items)."""
    node = first_child(request, "SyncState")
    return node.text if node is not None else None


def _parents_first(creates: list[FolderDelta]) -> list[FolderDelta]:
    """Reorder Creates so a child folder never precedes its parent.

    Walks each create's ``parent_fid`` chain within the batch and emits
    ancestors first. A create whose parent is outside the batch (the scope folder
    itself, or a folder the client already has) needs no reordering and anchors
    its subtree.
    """
    by_fid = {delta.fid: delta for delta in creates}
    ordered: list[FolderDelta] = []
    placed: set[int] = set()
    for delta in creates:
        chain: list[FolderDelta] = []
        cursor: FolderDelta | None = delta
        while cursor is not None and cursor.fid not in placed:
            chain.append(cursor)
            placed.add(cursor.fid)
            assert cursor.folder is not None  # a Create always carries its folder
            parent_fid = cursor.folder.parent_fid
            cursor = by_fid.get(parent_fid) if parent_fid is not None else None
        ordered.extend(reversed(chain))
    return ordered


def _creates_parents_first(changes: list[FolderDelta]) -> list[FolderDelta]:
    """``changes`` with the Creates reordered parent-before-child, everything else where it was.

    A subtree moved into the scope arrives as Creates whose change numbers (the sort key) leave
    a child ahead of its parent; the Creates' own slots are refilled in parents-first order.
    """
    slots = [i for i, change in enumerate(changes) if change.kind is ChangeKind.ADD]
    ordered = iter(_parents_first([changes[i] for i in slots]))
    result = list(changes)
    for i in slots:
        result[i] = next(ordered)
    return result


def _sync_scope(ctx: EwsContext) -> Folder | None:
    """The folder whose hierarchy is synced: ``m:SyncFolderId``'s, else the default scope.

    The reference resolves exactly as GetFolder's does (a FolderId or a DistinguishedFolderId,
    including the cross-mailbox delegate shapes, authorized for READ); ``None`` -- unresolvable,
    or a SyncFolderId with no usable child -- is ErrorFolderNotFound.
    """
    node = first_child(ctx.request, "SyncFolderId")
    if node is None:
        return folder_by_role(ctx.session, ctx.mailbox.id, DEFAULT_SYNC_SCOPE)
    target = next(iter(node), None)
    if target is None:
        return None
    return folder_for_reference(ctx.session, ctx.mailbox, target, access=ctx.access)


@operation("SyncFolderHierarchy")
def handle_sync_folder_hierarchy(ctx: EwsContext) -> str:
    def error(code: str) -> str:
        return operation_response(
            "SyncFolderHierarchy", [response_message("SyncFolderHierarchy", "Error", code)]
        )

    shape = base_shape(ctx.request)
    extra = requested_folder_fields(ctx.request)
    extended = requested_folder_extended_field_uris(ctx.request)
    scope = _sync_scope(ctx)
    if scope is None:
        return error("ErrorFolderNotFound")
    # The scope's own mailbox: the caller's, or -- for a folder shared with them -- the owner's.
    owner = (
        ctx.mailbox
        if scope.mailbox_id == ctx.mailbox.id
        else ctx.session.get(Mailbox, scope.mailbox_id)
    )
    if owner is None:  # pragma: no cover - a folder's mailbox exists
        return error("ErrorFolderNotFound")
    epoch = owner.sync_epoch
    # The pre-scoping token (watermark only) described the whole mailbox but for the IPM root
    # row, which is what the IPM subtree's sync is now; it is admitted for that scope alone.
    state = decode_hierarchy_state(
        request_sync_state(ctx.request),
        epoch,
        scope.fid,
        accept_flat=scope.special_role == SpecialFolder.ROOT.value,
    )
    if state.kind is SyncStateKind.INVALID:
        return error("ErrorInvalidSyncStateData")
    priming = state.kind is SyncStateKind.PRIME
    if state.members is not None:
        known = state.members
    elif priming:
        known = frozenset()
    else:  # a pre-scoping token: the folders it implies the client holds
        known = implied_flat_members(ctx.session, owner.id, state.watermark)

    def readable(folder: Folder) -> bool:
        return ctx.access.resolve(owner.id, Right.READ, folder) is not None

    result = sync_hierarchy_below(
        ctx.session,
        scope,
        known=known,
        watermark=state.watermark,
        # a delegate sees only the descendants their folder ACL lets them read
        readable=readable if owner.id != ctx.mailbox.id else None,
    )

    changes = _creates_parents_first(result.folder_changes)

    parts: list[str] = []
    for change in changes:
        if change.kind is ChangeKind.DELETE:
            attrs = (
                f'Id="{encode_folder_id(owner.id, change.fid)}" '
                f'ChangeKey="{encode_change_key(change.change_number)}"'
            )
            parts.append(f"<t:Delete><t:FolderId {attrs}/></t:Delete>")
            continue
        assert change.folder is not None  # ADD/CHANGE always carry the folder
        tag = "Create" if change.kind is ChangeKind.ADD else "Update"
        rendered = serialize_folder(ctx.session, change.folder, shape, extra, extended)
        parts.append(f"<t:{tag}>{rendered}</t:{tag}>")

    state_out = encode_hierarchy_state(epoch, result.new_watermark, scope.fid, result.members)
    inner = (
        f"<m:SyncState>{state_out}</m:SyncState>"
        "<m:IncludesLastFolderInRange>true</m:IncludesLastFolderInRange>"
        f"<m:Changes>{''.join(parts)}</m:Changes>"
    )
    message = response_message("SyncFolderHierarchy", "Success", "NoError", inner)
    return operation_response("SyncFolderHierarchy", [message])
