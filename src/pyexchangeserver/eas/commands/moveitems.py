"""MoveItems ([MS-ASCMD] 2.2.1.12) — move items between folders.

Each Move gets its own Response (SrcMsgId, Status, and DstMsgId on success);
a structurally invalid request draws the common Status 103 at the root instead
([MS-ASCMD] 2.2.4 / R5653). A successful move mints a new ServerId for the item
(DstMsgId must differ from SrcMsgId, R285/R290), and the next Sync of the two
folders reports the move as a Delete in the source and an Add in the
destination (R289) via the store's tombstone machinery.

The device performs the move itself, so it holds ``DstMsgId`` in the destination from then on:
that ServerId is recorded in the destination's held set (``eas/held.py``) when the device tracks
the collection. Without it a delete of the item before the device syncs the destination would be
left unsent (a Delete is only sent for what the device holds), and the moved message would stay on
the phone for good.

A move into the Junk folder (from any other) or out of it into the Inbox is also what a content
spam filter learns from: with rspamd configured, the item's stored MIME is taught to it as spam
or ham after the request commits (``EasContext.learn``).
"""

from __future__ import annotations

from sqlalchemy import select

from ... import itemactions
from ...store import Item, Mailbox
from .. import held
from ..dataclasses import is_served
from ..dataclasses.datatypes import parse_int
from ..wbxml import Element
from .base import EasContext, command, find_sync_state, folder_by_fid, mailbox_for
from .foldersync import RECIPIENT_INFO_CACHE_ID

MOVE = "Move"

#: [MS-ASCMD] 2.2 (Limiting Size of Command Requests): more than 1000 Move
#: elements in one request draws the common Status 103 (R5653 / S10_TC07).
MAX_MOVES = 1000


def _element_text(move: Element, tag: str) -> str | None:
    child = move.find(tag)
    return child.text if child is not None and child.text else None


def _apply_move(
    ctx: EasContext,
    mailbox: Mailbox,
    seen_src_ids: set[str],
    src_msg: str,
    src_fld: str,
    dst_fld: str,
) -> tuple[str, int | None]:
    """Perform one Move; return (per-Move Status, new mid on success).

    Status semantics verified against S10 + S21_TC04:
      1 - source folder unrecognized, or the item is not (or no longer) in it
      2 - destination folder unrecognized
      3 - success (DstMsgId carries the newly assigned ServerId)
      4 - destination folder equals the source
      5 - the same item appeared in an earlier Move of this request (more than
          one DstFldId for one item, R4222); the first Move alone is applied
      105 - destination is the virtual recipient-information-cache folder
    """
    if src_msg in seen_src_ids:
        return "5", None
    seen_src_ids.add(src_msg)

    src_fid = parse_int(src_fld)
    source = folder_by_fid(ctx.session, mailbox, src_fid) if src_fid is not None else None
    if source is None:
        return "1", None
    mid = parse_int(src_msg)
    item = (
        ctx.session.scalar(select(Item).where(Item.folder_id == source.id, Item.mid == mid))
        if mid is not None
        else None
    )
    if item is None or not is_served(item.message_class, source.folder_class):
        # Not in the source collection -- including an item it holds but does not list (a deleted
        # event in Deleted Items: an e-mail collection serves mail classes only).
        return "1", None

    if dst_fld == RECIPIENT_INFO_CACHE_ID:
        # The RI cache exists only as a virtual FolderSync entry; moving mail
        # into it is an invalid parameter combination (S21_TC04 / R4821).
        return "105", None
    dst_fid = parse_int(dst_fld)
    destination = folder_by_fid(ctx.session, mailbox, dst_fid) if dst_fid is not None else None
    if destination is None:
        return "2", None
    if destination.id == source.id:
        return "4", None

    # The user's own move into / out of Junk is rspamd's training signal, noted before the move
    # with the roles of both ends and taught only once the request has committed. Same folder
    # was answered above (Status 4), so "skip" never applies here.
    itemactions.user_move(ctx.session, item, destination, learn=ctx.learn, same_folder="skip")
    # The device now holds the new ServerId in the destination (it moved the item itself); the
    # destination's next delta still sends the Add, which stays an Add for a held mid.
    destination_state = find_sync_state(ctx.session, ctx.device, str(destination.fid))
    if destination_state is not None and destination_state.held_tracked:
        held.hold(ctx.session, destination_state, [item.mid])
    return "3", item.mid


@command("MoveItems")
def handle_move_items(ctx: EasContext) -> Element:
    response = Element(MOVE, "MoveItems")
    moves = [m for m in ctx.request.children if m.tag == "Move"] if ctx.request else []
    parsed = [
        (
            _element_text(move, "SrcMsgId"),
            _element_text(move, "SrcFldId"),
            _element_text(move, "DstFldId"),
        )
        for move in moves
    ]
    if not parsed or len(parsed) > MAX_MOVES or any(None in triple for triple in parsed):
        # No Move at all, over the request-size limit, or a Move missing one of
        # its three required elements: the whole command fails with the common
        # Status 103 at the root, no per-Move Responses.
        response.add(Element(MOVE, "Status", text="103"))
        return response

    mailbox = mailbox_for(ctx.session, ctx.user)
    seen_src_ids: set[str] = set()
    for src_msg, src_fld, dst_fld in parsed:
        assert src_msg is not None and src_fld is not None and dst_fld is not None
        status, new_mid = _apply_move(ctx, mailbox, seen_src_ids, src_msg, src_fld, dst_fld)
        entry = response.add(Element(MOVE, "Response"))
        entry.add(Element(MOVE, "SrcMsgId", text=src_msg))
        entry.add(Element(MOVE, "Status", text=status))
        if new_mid is not None:
            entry.add(Element(MOVE, "DstMsgId", text=str(new_mid)))
    return response
