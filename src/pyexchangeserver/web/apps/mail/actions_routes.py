"""Mail: the handlers of the message actions, the folder operations and their dialogs.

``POST /mail/actions/{action}`` -- ``flag unflag read unread trash junk notjunk archive move undo
mark-all-read empty``. Form fields:

* ``mids``: comma separated message ids (at most 500);
* ``conversation=1``: the conversation's messages in the folder come along;
* ``folder``: the open list (a plain form goes back to it); for ``mark-all-read`` / ``empty`` the
  folder id acted on;
* ``to``: a folder id (``move``); ``undo``: the id the answer to a move gave (``undo``, see
  ``undo.py``: the server keeps what each action moved);
* ``confirm=1``: ``trash`` of what is already in Trash, and ``empty``, are refused without it.

htmx gets ``204`` and an ``HX-Trigger`` event ``mail-acted`` (``mail.js`` shows its text and Undo);
a plain form gets ``303`` back. A refusal is ``422`` with the reason in the event. The event is
small whatever the action moved (a proxy's response-header buffer is 4 KB).

``mark-all-read``, ``empty`` and the folder delete work through a big folder in batches, each its
own short transaction (``actions.BATCH_SIZE``), with a pause in between so other writers get in.

``GET /mail/move`` (the "Move to..." dialog: ``mids``, ``folder``, ``conversation``), ``GET
/mail/confirm/delete`` (the same), ``GET /mail/confirm/empty`` (``role=deleted|junk``), ``GET
/mail/folders/new`` and ``GET /mail/folders/{fid}/rename|move|delete`` are the dialogs; the
matching ``POST /mail/folders/new`` (``name``, ``parent``) and ``POST
/mail/folders/{fid}/rename|move|delete`` do the work.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from aiohttp import web
from sqlalchemy import select
from sqlalchemy.orm import Session

from ....store import Folder, SpecialFolder, folder_within
from ....store.service import folder_by_role
from ...core.render import html_response, is_htmx, is_relative_location, redirect
from ...core.sessions import session_of
from ...core.textinput import parse_uint
from . import actions, model
from .actions import ActionResult
from .dialogs import (
    confirm_delete,
    confirm_empty,
    folder_delete_dialog,
    folder_move_dialog,
    folder_name_dialog,
    move_dialog,
)
from .model import ROLE_LABELS, SearchSpec
from .undo import UndoStore
from .views import ActionContext, folder_ref_url

if TYPE_CHECKING:
    from .routes import MailRoutes

ACTIONS = frozenset(
    {
        "flag",
        "unflag",
        "read",
        "unread",
        "trash",
        "junk",
        "notjunk",
        "archive",
        "move",
        "undo",
        "mark-all-read",
        "empty",
    }
)
#: The actions that need messages (the others act on a folder).
_NEEDS_MESSAGES = ACTIONS - {"mark-all-read", "empty", "undo"}

#: The actions that work through a folder in batches.
_BULK = frozenset({"mark-all-read", "empty"})
#: How long one request keeps working through a folder before it answers with what is done so far
#: (the proxy in front gives up on a request after 60 s).
BULK_BUDGET = 25.0
#: A folder name in a toast, at most (the header the toast travels in must stay small).
_LABEL_MAX = 60


def parse_id(text: object) -> int | None:
    return parse_uint(text)


def parse_mids(text: object) -> tuple[int, ...]:
    """``"3,4,5"`` as ids; anything that is not a number is left out."""
    if not isinstance(text, str):
        return ()
    found = (parse_id(part.strip()) for part in text.split(",")[: actions.MAX_TARGETS])
    return tuple(mid for mid in found if mid is not None)


@dataclass(frozen=True, slots=True)
class ActionRequest:
    action: str
    mids: tuple[int, ...] = ()
    conversation: bool = False
    folder_ref: str = ""
    to: int | None = None
    confirm: bool = False
    #: ``undo``: the ``(mid, folder id)`` pairs of the action it undoes, from the undo store.
    pairs: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True, slots=True)
class Outcome:
    result: ActionResult
    #: What the toast says ("" for none).
    text: str = ""


def _plural(count: int, singular: str, plural: str) -> str:
    return singular if count == 1 else f"{count} {plural}"


def _folder_label(folder: Folder) -> str:
    label = ROLE_LABELS.get(folder.special_role or "", folder.display_name)
    return label if len(label) <= _LABEL_MAX else label[: _LABEL_MAX - 1] + "\u2026"


def perform(
    session: Session, mailbox_id: int, req: ActionRequest, learn_enabled: bool
) -> Outcome | None:
    """Do one message action in one transaction (the folder-wide ones, ``mark-all-read`` and
    ``empty``, are :meth:`MailActions._bulk`). ``None``: nothing of what it names is in this
    mailbox."""
    action = req.action
    learn = actions.new_learn_queue(learn_enabled)
    if action == "undo":
        by_folder: dict[int, list[int]] = {}
        for mid, fid in req.pairs:
            by_folder.setdefault(fid, []).append(mid)
        done = 0
        for fid, mids in by_folder.items():
            items = actions.target_items(session, mailbox_id, mids)
            result = actions.move_messages(
                session, mailbox_id, items, fid, learn=learn, restoring=True
            )
            done += result.count
        return Outcome(ActionResult(count=done, learn=learn))
    items = actions.target_items(session, mailbox_id, req.mids, conversation=req.conversation)
    if not items:
        return None

    if action in ("flag", "unflag"):
        return Outcome(ActionResult(count=actions.set_flag(session, items, action == "flag")))
    if action in ("read", "unread"):
        return Outcome(ActionResult(count=actions.set_read_state(session, items, action == "read")))
    if action == "trash":
        result = actions.delete_messages(session, mailbox_id, items, confirmed=req.confirm)
        if result.error:
            return Outcome(result)
        if result.deleted and not result.moved:
            return Outcome(result, "Deleted")
        return Outcome(result, "Moved to Trash")
    if action in ("junk", "notjunk"):
        result = actions.mark_junk(
            session, mailbox_id, items, is_junk=action == "junk", learn=learn
        )
        return Outcome(result, "Moved to Junk" if action == "junk" else "Moved to Inbox")
    if action == "archive":
        result = actions.archive_messages(session, mailbox_id, items)
        return Outcome(result, "Archived")
    # move
    if req.to is None:
        return Outcome(ActionResult(error="Choose a folder."))
    result = actions.move_messages(session, mailbox_id, items, req.to, learn=learn)
    if result.error:
        return Outcome(result)
    destination = session.scalar(
        select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.fid == req.to)
    )
    return Outcome(result, f"Moved to {_folder_label(destination)}" if destination else "Moved")


def _event(outcome: Outcome, action: str, undo: str = "") -> dict[str, object]:
    result = outcome.result
    return {
        "action": action,
        "text": result.error or outcome.text,
        "error": bool(result.error),
        "count": result.count,
        "undo": undo,
    }


class MailActions:
    def __init__(self, pages: MailRoutes) -> None:
        self.pages = pages
        self.dbwork = pages.dbwork
        self.rspamd = pages.context.rspamd
        self.undo = UndoStore()

    # -- the action ---------------------------------------------------------------------------

    def _parse(self, action: str, form) -> ActionRequest:  # noqa: ANN001
        return ActionRequest(
            action=action,
            mids=parse_mids(form.get("mids")),
            conversation=form.get("conversation") == "1",
            folder_ref=str(form.get("folder", "")),
            to=parse_id(form.get("to")),
            confirm=form.get("confirm") == "1",
        )

    def _back(self, form) -> str:  # noqa: ANN001
        target = form.get("back")
        if isinstance(target, str) and is_relative_location(target) and target.startswith("/mail"):
            return target
        ref = str(form.get("folder", ""))
        return folder_ref_url(ref) if ref == "flagged" or parse_id(ref) is not None else "/mail"

    async def post_action(self, request: web.Request) -> web.Response:
        action = request.match_info["action"]
        if action not in ACTIONS:
            raise web.HTTPNotFound
        info = session_of(request)
        assert info.mailbox_id is not None
        form = await request.post()
        req = self._parse(action, form)
        if action in _NEEDS_MESSAGES and not req.mids:
            raise web.HTTPNotFound
        undo_id = ""
        if action == "undo":
            # Only what the action being undone did can be undone: the pairs are the
            # server's, found by the id its answer gave this session.
            undo_id = str(form.get("undo", ""))[:64]
            pairs = self.undo.get(info.id_hash, undo_id)
            if pairs is None:
                outcome: Outcome | None = Outcome(
                    ActionResult(error="Undo is no longer available.")
                )
            else:
                req = replace(req, pairs=pairs)
                outcome = await self.dbwork.write(
                    perform, info.mailbox_id, req, self.rspamd is not None, key=info.id_hash
                )
                self.undo.discard(info.id_hash, undo_id)
        elif action in _BULK:
            outcome = await self._bulk(info.mailbox_id, req, info.id_hash)
        else:
            outcome = await self.dbwork.write(
                perform, info.mailbox_id, req, self.rspamd is not None, key=info.id_hash
            )
        if outcome is None:
            raise web.HTTPNotFound
        learn = outcome.result.learn
        if self.rspamd is not None and learn is not None:
            self.rspamd.dispatch(learn)  # committed: teach the filter without waiting
        undo = self.undo.put(info.id_hash, [(m.mid, m.from_fid) for m in outcome.result.moved])
        event = json.dumps({"mail-acted": _event(outcome, action, undo)})
        if is_htmx(request):
            return web.Response(
                status=422 if outcome.result.error else 204, headers={"HX-Trigger": event}
            )
        if outcome.result.error:
            return web.Response(status=422, text=outcome.result.error)
        return redirect(request, self._back(form))

    async def _batches(self, call, more):  # noqa: ANN001, ANN202
        """``call()`` (one short write transaction each time) until ``more(result)`` is false, with
        a pause between calls so the writers waiting for the database get in, or until this request
        has used :data:`BULK_BUDGET`. Returns the results and whether the work is finished."""
        results = []
        started = time.monotonic()
        while True:
            result = await call()
            results.append(result)
            if not more(result):
                return results, True
            if time.monotonic() - started >= BULK_BUDGET:
                return results, False
            await asyncio.sleep(actions.BATCH_PAUSE)

    async def _bulk(self, mailbox_id: int, req: ActionRequest, key) -> Outcome | None:  # noqa: ANN001
        """``mark-all-read`` and ``empty`` on a folder, a batch at a time: one
        transaction over a whole big folder holds the database's only writer lock for seconds,
        and the other writers (inbound mail, the phone, the Mac) fail after five."""
        fid = parse_id(req.folder_ref)
        if fid is None:
            return None
        if req.action == "empty":
            if not req.confirm:
                return Outcome(ActionResult(error="Emptying cannot be undone."))
            steps, finished = await self._batches(
                lambda: self.dbwork.write(
                    actions.empty_folder, mailbox_id, fid, limit=actions.BATCH_SIZE, key=key
                ),
                lambda result: result.more,
            )
            if steps[0].error:
                return Outcome(steps[0])
            total = sum(step.count for step in steps)
            result = ActionResult(count=total, deleted=total)
            if not finished:
                return Outcome(
                    result,
                    f"{_plural(total, '1 message', 'messages')} deleted so far. "
                    "Empty it again to delete the rest.",
                )
            return Outcome(result, f"{_plural(total, '1 message', 'messages')} deleted")
        steps, _finished = await self._batches(
            lambda: self.dbwork.write(
                actions.mark_folder_read, mailbox_id, fid, limit=actions.BATCH_SIZE, key=key
            ),
            lambda changed: changed is not None and changed >= actions.BATCH_SIZE,
        )
        if steps[0] is None:
            return None
        return Outcome(ActionResult(count=sum(changed or 0 for changed in steps)))

    async def get_mids(self, request: web.Request) -> web.Response:
        """``select all``: the ids of the rows of a list (``folder``, ``q``, ``field``, ``scope``;
        ``conversation=1``: the list shows one row per conversation), newest first, at most 500, as
        comma separated text."""
        info = session_of(request)
        assert info.mailbox_id is not None
        from .routes import parse_search  # noqa: PLC0415

        found = await self.dbwork.read(
            self._list_mids,
            info.mailbox_id,
            self._ref(request),
            parse_search(request),
            request.query.get("conversation") == "1",
            key=info.id_hash,
        )
        if found is None:
            raise web.HTTPNotFound
        return web.Response(text=",".join(str(m) for m in found), content_type="text/plain")

    @staticmethod
    def _list_mids(
        session: Session, mailbox_id: int, ref: str, search: SearchSpec | None, grouped: bool
    ) -> list[int] | None:
        scope = model.folder_scope(session, mailbox_id, ref)
        if scope is None:
            return None
        return actions.list_mids(session, mailbox_id, scope, search, grouped=grouped)

    # -- the dialogs ----------------------------------------------------------------------------

    def _context(self, request: web.Request, ref: str = "", mids: str = "") -> ActionContext:
        info = session_of(request)
        return ActionContext(info.csrf_token, ref, True, mids)

    def _ref(self, request: web.Request) -> str:
        ref = request.query.get("folder", "")
        return ref if ref == "flagged" or parse_id(ref) is not None else ""

    async def _of_conversations(self, request: web.Request) -> bool:
        """Whether the ids in a dialog's address stand for their conversations. The page says so
        (``conversation=1`` or ``0``), as its list shows them. One that an older version made, still
        open in a tab, does not: then the user's switch decides, as it did there."""
        said = request.query.get("conversation")
        if said is not None:
            return said == "1"
        info = session_of(request)
        return await self.dbwork.read(self._threaded, info.user_id, key=info.id_hash)

    @staticmethod
    def _threaded(session: Session, user_id: int) -> bool:
        return model.mail_prefs(session, user_id).threads

    async def get_move(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        ref = self._ref(request)
        mids = ",".join(str(m) for m in parse_mids(request.query.get("mids")))
        ctx = ActionContext(info.csrf_token, ref, await self._of_conversations(request), mids)
        sidebar = await self.dbwork.read(model.sidebar, info.mailbox_id, 0, key=info.id_hash)
        current = parse_id(ref)
        return await self.pages.overlay_response(
            request, move_dialog(sidebar, ctx, mids, exclude_fid=current), ref or None
        )

    async def get_confirm_delete(self, request: web.Request) -> web.Response:
        """The "delete for good?" card. A link from anywhere can open it, so it is built from what
        the mailbox holds, not from the address: only messages in the named folder
        and in Trash are put on it, and it says how many and which, so a page that borrows a
        signed-in user's click cannot make the card say less than what a click would delete. The
        rest of a conversation (``conversation=1``) is on it too, and its button takes the messages
        on the card and no other."""
        info = session_of(request)
        assert info.mailbox_id is not None
        ref = self._ref(request)
        asked = parse_mids(request.query.get("mids"))
        found = await self.dbwork.read(
            self._deletable,
            info.mailbox_id,
            ref,
            asked,
            await self._of_conversations(request),
            key=info.id_hash,
        )
        if not found[0]:
            raise web.HTTPNotFound
        mids, subjects = found
        joined = ",".join(str(m) for m in mids)
        ctx = ActionContext(info.csrf_token, ref, False, joined)
        return await self.pages.overlay_response(
            request, confirm_delete(ctx, joined, subjects), ref or None
        )

    @staticmethod
    def _deletable(
        session: Session, mailbox_id: int, ref: str, mids: tuple[int, ...], conversation: bool
    ) -> tuple[tuple[int, ...], tuple[str, ...]]:
        """Which of ``mids`` (with ``conversation``, and of the rest of their conversations in the
        folder) a delete for good may take: the messages of this mailbox that are in Trash (or a
        folder under it) and, when ``ref`` is a folder, in that folder; and their subjects, as the
        card shows them: first those of ``mids``."""
        trash = folder_by_role(session, mailbox_id, SpecialFolder.DELETED)
        only = parse_id(ref)
        kept = []
        for item in actions.target_items(session, mailbox_id, mids, conversation=conversation):
            folder = session.get(Folder, item.folder_id)
            if trash is None or folder is None or not folder_within(session, folder, trash):
                continue
            if only is not None and folder.fid != only:
                continue
            kept.append(item)
        kept.sort(key=lambda item: item.mid not in mids)
        return tuple(i.mid for i in kept), tuple(i.subject or "" for i in kept)

    async def get_confirm_empty(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        role = request.query.get("role", "")
        if role not in ("deleted", "junk"):
            raise web.HTTPNotFound
        found = await self.dbwork.read(
            self._emptyable, info.mailbox_id, SpecialFolder(role), key=info.id_hash
        )
        if found is None:
            raise web.HTTPNotFound
        fid, count = found
        ctx = ActionContext(info.csrf_token, "", True)
        name = ROLE_LABELS[role]
        return await self.pages.overlay_response(
            request, confirm_empty(ctx, name=name, fid=fid, count=count), None
        )

    @staticmethod
    def _emptyable(
        session: Session, mailbox_id: int, role: SpecialFolder
    ) -> tuple[int, int] | None:
        folder = folder_by_role(session, mailbox_id, role)
        if folder is None:
            return None
        return folder.fid, actions.folder_message_count(session, mailbox_id, folder.fid)

    # -- folders --------------------------------------------------------------------------------

    async def _folder_dialog_data(self, request: web.Request, fid: int):  # noqa: ANN202
        info = session_of(request)
        assert info.mailbox_id is not None
        return await self.dbwork.read(self._folder_facts, info.mailbox_id, fid, key=info.id_hash)

    @staticmethod
    def _folder_facts(session: Session, mailbox_id: int, fid: int):  # noqa: ANN205
        folder = actions.user_folder(session, mailbox_id, fid)
        if folder is None:
            return None
        sidebar = model.sidebar(session, mailbox_id, 0)
        below = {fid}
        frontier = [fid]
        while frontier:
            kids = list(
                session.scalars(
                    select(Folder.fid).where(
                        Folder.mailbox_id == mailbox_id, Folder.parent_fid.in_(frontier)
                    )
                )
            )
            below.update(kids)
            frontier = kids
        root = folder_by_role(session, mailbox_id, SpecialFolder.ROOT)
        parent = folder.parent_fid if root is None or folder.parent_fid != root.fid else None
        count = actions.folder_message_count(session, mailbox_id, fid)
        return folder.display_name, sidebar, below, parent, count

    async def get_new_folder(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        sidebar = await self.dbwork.read(model.sidebar, info.mailbox_id, 0, key=info.id_hash)
        parent = parse_id(request.query.get("parent"))
        return await self.pages.overlay_response(
            request,
            folder_name_dialog(
                "New Folder", "/mail/folders/new", info.csrf_token, parent=parent, sidebar=sidebar
            ),
            None,
        )

    async def get_folder_dialog(self, request: web.Request) -> web.Response:
        fid = parse_id(request.match_info["fid"])
        kind = request.match_info["kind"]
        if fid is None or kind not in ("rename", "move", "delete"):
            raise web.HTTPNotFound
        facts = await self._folder_dialog_data(request, fid)
        if facts is None:
            raise web.HTTPNotFound
        name, sidebar, below, parent, count = facts
        csrf = session_of(request).csrf_token
        if kind == "rename":
            node = folder_name_dialog(
                "Rename Folder", f"/mail/folders/{fid}/rename", csrf, name=name
            )
        elif kind == "move":
            node = folder_move_dialog(csrf, fid, sidebar, current_parent=parent, exclude=below)
        else:
            node = folder_delete_dialog(csrf, fid, name, count)
        return await self.pages.overlay_response(request, node, None)

    async def _folder_done(
        self,
        request: web.Request,
        result: actions.FolderResult,
        dialog,
        status: int = 422,  # noqa: ANN001
    ) -> web.Response:
        if result.error:
            if is_htmx(request):
                return html_response(dialog(result.error), status=status)
            return await self.pages.overlay_response(
                request, dialog(result.error), None, status=status
            )
        return redirect(request, "/mail")

    async def post_new_folder(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        form = await request.post()
        name = str(form.get("name", ""))
        parent = parse_id(form.get("parent"))
        result = await self.dbwork.write(
            actions.create_mail_folder, info.mailbox_id, name, parent, key=info.id_hash
        )
        sidebar = await self.dbwork.read(model.sidebar, info.mailbox_id, 0, key=info.id_hash)
        return await self._folder_done(
            request,
            result,
            lambda error: folder_name_dialog(
                "New Folder",
                "/mail/folders/new",
                info.csrf_token,
                name=name,
                parent=parent,
                sidebar=sidebar,
                error=error,
            ),
        )

    async def post_rename_folder(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        fid = parse_id(request.match_info["fid"])
        if fid is None:
            raise web.HTTPNotFound
        name = str((await request.post()).get("name", ""))
        result = await self.dbwork.write(
            actions.rename_mail_folder, info.mailbox_id, fid, name, key=info.id_hash
        )
        return await self._folder_done(
            request,
            result,
            lambda error: folder_name_dialog(
                "Rename Folder",
                f"/mail/folders/{fid}/rename",
                info.csrf_token,
                name=name,
                error=error,
            ),
        )

    async def post_move_folder(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        fid = parse_id(request.match_info["fid"])
        if fid is None:
            raise web.HTTPNotFound
        parent = parse_id((await request.post()).get("parent"))
        result = await self.dbwork.write(
            actions.move_mail_folder, info.mailbox_id, fid, parent, key=info.id_hash
        )
        facts = await self._folder_dialog_data(request, fid)
        if facts is None:
            return await self._folder_done(request, result, lambda _e: html_response(None))
        _name, sidebar, below, _parent, _count = facts
        return await self._folder_done(
            request,
            result,
            lambda error: folder_move_dialog(
                info.csrf_token, fid, sidebar, current_parent=parent, exclude=below, error=error
            ),
        )

    async def post_delete_folder(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        fid = parse_id(request.match_info["fid"])
        if fid is None:
            raise web.HTTPNotFound
        mailbox_id = info.mailbox_id
        steps, finished = await self._batches(
            lambda: self.dbwork.write(
                actions.delete_mail_folder,
                mailbox_id,
                fid,
                limit=actions.BATCH_SIZE,
                key=info.id_hash,
            ),
            lambda result: result.more,
        )
        error = next((step.error for step in steps if step.error), "")
        if error and len(steps) == 1:
            return web.Response(status=422, text=error)
        if not finished:
            return web.Response(
                status=422,
                text="That folder is large and not all of it is deleted yet. Delete it again.",
            )
        return redirect(request, "/mail")

    def routes(self) -> list[web.RouteDef]:
        return [
            web.post("/mail/actions/{action}", self.post_action),
            web.get("/mail/mids", self.get_mids),
            web.get("/mail/move", self.get_move),
            web.get("/mail/confirm/delete", self.get_confirm_delete),
            web.get("/mail/confirm/empty", self.get_confirm_empty),
            web.get("/mail/folders/new", self.get_new_folder),
            web.post("/mail/folders/new", self.post_new_folder),
            web.get("/mail/folders/{fid}/{kind}", self.get_folder_dialog),
            web.post("/mail/folders/{fid}/rename", self.post_rename_folder),
            web.post("/mail/folders/{fid}/move", self.post_move_folder),
            web.post("/mail/folders/{fid}/delete", self.post_delete_folder),
        ]
