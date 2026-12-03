"""The per-pane refresh rule: ``204`` when the pane has nothing new.

A live pane (:func:`~.components.live.live_pane`) re-fetches its URL on every ``changed`` event of
the stream, sending ``?since=<the watermark it was rendered at>``. A handler that serves such a pane
starts with::

    if (unchanged := await unchanged_response(request, dbwork, mailbox_id, folder_fids=[fid])):
        return unchanged

so a change in ANOTHER folder (a delivery to the Inbox while the user reads Sent) costs two
indexed ``max()`` reads and no rendering. Without ``since`` (the first render, or the Reload
button) the helper answers ``None`` and the handler renders.

"Changed" for a folder means its newest item ``change_number`` or its newest item tombstone (an
item deleted or moved out) is above ``since``; both are index lookups (``ix_item_folder_change``,
``ix_item_tombstone_folder_change``). A pane that shows the whole mailbox (the folder tree with its
unread counts) passes no folders and is "changed" by any commit
(:func:`~pyexchangeserver.store.current_watermark`). The pane's data and its watermark must be
read in ONE ``dbwork.read`` (one snapshot); the pane renders the new watermark into itself.

An open editor inside a pane (``data-live-editing``) is never re-rendered; when the stream says
the mailbox changed, ``live.js`` asks the editor's own check URL (``data-live-check``) whether the
ONE item it edits changed, and shows the pane's "changed elsewhere" bar only when it did. The check
is a read-only GET that takes the change number the editor holds (``?cn=``) and answers with
:func:`version_check_response`.
"""

from __future__ import annotations

from collections.abc import Hashable, Sequence

from aiohttp import web
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...store import Folder, Item, ItemTombstone, current_watermark
from .dbwork import DbWork
from .textinput import parse_uint

#: The query parameter a live pane sends.
SINCE_PARAM = "since"
#: The query parameter of an open editor's check: the change number its form holds.
HELD_PARAM = "cn"
#: The bodies of a check's ``200``; ``live.js`` shows its bar for exactly these two.
CHECK_CHANGED = "changed"
CHECK_GONE = "gone"


def since_of(request: web.Request) -> int | None:
    """The watermark the pane was rendered at; ``None`` (render) when absent, empty or no number."""
    raw = request.query.get(SINCE_PARAM, "")
    if not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        return None
    return int(raw)


def folder_changed_since(
    session: Session, mailbox_id: int, folder_fids: Sequence[int], since: int
) -> bool:
    """True when any of the folders (their ``fid``, as the URLs carry them) has an item change or
    an item tombstone newer than ``since``. A folder that does not exist counts as changed (the
    handler then renders its own 404)."""
    for fid in folder_fids:
        folder_id = session.scalar(
            select(Folder.id).where(Folder.mailbox_id == mailbox_id, Folder.fid == fid)
        )
        if folder_id is None:
            return True
        newest_item = session.scalar(
            select(func.max(Item.change_number)).where(Item.folder_id == folder_id)
        )
        if newest_item is not None and newest_item > since:
            return True
        newest_tombstone = session.scalar(
            select(func.max(ItemTombstone.change_number)).where(
                ItemTombstone.mailbox_id == mailbox_id, ItemTombstone.folder_fid == fid
            )
        )
        if newest_tombstone is not None and newest_tombstone > since:
            return True
    return False


def mailbox_changed_since(session: Session, mailbox_id: int, since: int) -> bool:
    """True when anything in the mailbox changed after ``since``."""
    return current_watermark(session, mailbox_id) > since


def _changed(session: Session, mailbox_id: int, folder_fids: Sequence[int], since: int) -> bool:
    if folder_fids:
        return folder_changed_since(session, mailbox_id, folder_fids, since)
    return mailbox_changed_since(session, mailbox_id, since)


async def unchanged_response(
    request: web.Request,
    dbwork: DbWork,
    mailbox_id: int,
    *,
    folder_fids: Sequence[int] = (),
    key: Hashable = None,
) -> web.Response | None:
    """A ``204`` when the request says it was rendered at ``?since=N`` and nothing it shows changed
    after N; ``None`` when the pane must be rendered (no ``since``, or something changed).

    ``key`` is the session id for ``dbwork``'s per-session limit.
    """
    since = since_of(request)
    if since is None:
        return None
    changed = await dbwork.read(_changed, mailbox_id, tuple(folder_fids), since, key=key)
    return None if changed else web.Response(status=204)


def held_version_of(request: web.Request) -> int | None:
    """The change number the asking editor holds (``?cn=``); ``None`` when absent or no number."""
    return parse_uint(request.query.get(HELD_PARAM, ""))


def version_check_response(current: int | None, held: int | None) -> web.Response:
    """The answer to an open editor's check: ``204`` while the item still has the change number the
    editor holds; else ``200`` with the one-word ``text/plain`` body ``changed`` (it moved on, or
    the editor holds no usable number) or ``gone`` (there is no such item).

    Always a 2xx: a browser logs every 4xx as a console error, and a changed or deleted item is
    ordinary news here (the own autosave's live event routinely beats the save's response).

    ``current`` is the item's change number read INSIDE the signed-in user's own mailbox, ``None``
    when there is no such item there; another mailbox's item is that same ``gone``, byte for byte,
    so the answer never says whether an id exists elsewhere. Nothing of the item is sent."""
    if current is None:
        return web.Response(text=CHECK_GONE, content_type="text/plain")
    if held is None or current != held:
        return web.Response(text=CHECK_CHANGED, content_type="text/plain")
    return web.Response(status=204)
