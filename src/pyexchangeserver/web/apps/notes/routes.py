"""Notes: the aiohttp handlers.

Every gesture is a plain request: a page (``GET /notes``, ``/notes/n/{mid}``), a fragment for htmx
(the same URL with ``HX-Request``), a POST that changes one thing. The editor's autosave is a
``fetch`` POST answered in JSON (it carries the change number the editor was made from; a stale
one is a ``409`` and the editor shows "changed elsewhere"). Note and folder ids are looked up in the
session's own mailbox, so another mailbox's id is the same 404 as an id nobody has.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aiohttp import web
from htpy import div

from ...core.components.layout import empty_state
from ...core.dates import long_date
from ...core.dbwork import DbWork
from ...core.errors import error_response
from ...core.panes import held_version_of, unchanged_response, version_check_response
from ...core.render import html_response, redirect, render_page, wants_fragment
from ...core.sessions import SessionInfo, request_prefs, session_of
from ...core.textinput import parse_int, parse_uint
from ..context import AppContext
from . import model
from .views import (
    ALL,
    Scope,
    delete_folder_dialog,
    delete_note_dialog,
    detail_page,
    editor,
    folder_dialog,
    list_pane,
    no_note,
    notes_page,
    sidebar,
)

MISSING_NOTE = "That note does not exist (it may have been deleted somewhere else)."
MISSING_FOLDER = "That folder does not exist (it may have been deleted somewhere else)."
NAME_PROBLEM = "Enter a name that none of your folders has."
CHANGED_TRIGGER = "notes-changed"


def _mailbox(info: SessionInfo) -> int:
    if info.mailbox_id is None:
        raise web.HTTPNotFound
    return info.mailbox_id


def _id(request: web.Request, name: str) -> int:
    found = parse_uint(request.match_info[name])
    if found is None:
        raise web.HTTPNotFound
    return found


def _scope_of(data: Any) -> Scope:
    """The open folder and search of a request; junk reads as All Notes."""
    chosen = str(data.get("folder", ALL))
    if parse_uint(chosen) is None:
        chosen = ALL
    return Scope(chosen, str(data.get("q", "")).strip()[:100])


class NotesRoutes:
    def __init__(self, context: AppContext) -> None:
        self.dbwork: DbWork = context.dbwork

    # ---- helpers ---------------------------------------------------------------------------

    async def _read(self, info: SessionInfo, fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
        return await self.dbwork.read(fn, _mailbox(info), *args, key=info.id_hash, **kw)

    async def _write(self, info: SessionInfo, fn: Callable[..., Any], *args: Any) -> Any:
        return await self.dbwork.write(fn, _mailbox(info), *args, key=info.id_hash)

    async def _page(self, info: SessionInfo, scope: Scope) -> model.NotesPage:
        return await self._read(info, _page_data, scope.fid, scope.query)

    async def _full_page(
        self,
        request: web.Request,
        info: SessionInfo,
        scope: Scope,
        detail: Any,
        *,
        selected: int | None = None,
    ) -> web.Response:
        page = await self._page(info, scope)
        prefs = request_prefs(request)
        return render_page(
            request,
            notes_page(page, scope, selected, detail, info.csrf_token, prefs.zone, prefs.clock),
        )

    def _editor_view(
        self,
        request: web.Request,
        info: SessionInfo,
        note: model.Note,
        folders: tuple[model.NotesFolder, ...],
        scope: Scope,
        watermark: int,
        *,
        is_new: bool = False,
    ) -> Any:
        prefs = request_prefs(request)
        return editor(
            note,
            folders,
            scope,
            info.csrf_token,
            prefs.zone,
            prefs.clock,
            watermark,
            is_new=is_new,
        )

    # ---- pages -----------------------------------------------------------------------------

    async def get_notes(self, request: web.Request) -> web.Response:
        info = session_of(request)
        scope = _scope_of(request.query)
        page = await self._page(info, scope)
        if scope.fid is not None and not any(f.fid == scope.fid for f in page.folders):
            scope = Scope(ALL, scope.query)
            page = await self._page(info, scope)
        prefs = request_prefs(request)
        return render_page(
            request,
            notes_page(
                page,
                scope,
                None,
                no_note(scope, info.csrf_token),
                info.csrf_token,
                prefs.zone,
                prefs.clock,
            ),
        )

    async def get_list(self, request: web.Request) -> web.Response:
        """The live list: a ``204`` when nothing in any notes folder changed since ``?since=``,
        else the pane again (plus the Folders sidebar's counts, out of band)."""
        info = session_of(request)
        fids = await self._read(info, model.note_folder_fids)
        unchanged = await unchanged_response(
            request, self.dbwork, _mailbox(info), folder_fids=fids, key=info.id_hash
        )
        if unchanged is not None:
            return unchanged
        scope = _scope_of(request.query)
        page = await self._page(info, scope)
        prefs = request_prefs(request)
        pane = list_pane(page, scope, None, prefs.zone, prefs.clock, with_toolbar=False)
        side = div({"hx-swap-oob": "innerHTML:#pane-sidebar"})[
            sidebar(page, scope, info.csrf_token)
        ]
        return html_response([pane, side])

    async def get_note(self, request: web.Request) -> web.Response:
        """A note in the editor. The editor's own live refresh asks with ``since`` and the change
        number it holds (``cn``): ``204`` while the note is still that version."""
        info = session_of(request)
        mid, scope = _id(request, "mid"), _scope_of(request.query)
        # a live refresh sends a watermark; the Reload button sends an empty one: always renders
        refreshing = parse_uint(request.query.get("since", "")) is not None
        held = parse_int(request.query.get("cn"), -1)
        current = await self._read(info, model.note_change_number, mid)
        if refreshing and current is not None and current == held:
            return web.Response(status=204)
        data = await self._read(info, _note_data, mid)
        if data is None:
            if refreshing:
                return html_response(
                    div("#note-live.live-pane.note-live")[
                        empty_state(
                            "trash",
                            "This note was deleted somewhere else",
                            "Choose another note, or write a new one.",
                        )
                    ]
                )
            return error_response(request, 404, MISSING_NOTE)
        note, folders, watermark = data
        shown = self._editor_view(request, info, note, folders, scope, watermark)
        if wants_fragment(request):
            return render_page(request, detail_page(shown))
        return await self._full_page(request, info, scope, shown, selected=mid)

    async def get_check(self, request: web.Request) -> web.Response:
        """The open editor's check (``data-live-check``): ``204`` while the note still has the
        change number the editor holds (``cn``), else ``200`` with ``changed`` or ``gone``.
        ``live.js`` asks it before showing "changed elsewhere"; the editor asks it to hide the bar
        of its own save."""
        info = session_of(request)
        mid = _id(request, "mid")
        current = await self._read(info, model.note_change_number, mid)
        return version_check_response(current, held_version_of(request))

    # ---- notes -----------------------------------------------------------------------------

    async def post_new(self, request: web.Request) -> web.Response:
        """A new empty note in the open folder (the default folder under All Notes)."""
        info = session_of(request)
        scope = _scope_of(await request.post())
        saved = await self._write(info, model.create_note, scope.fid or 0)
        if saved.note is None:
            return error_response(request, 404, MISSING_FOLDER)
        note_url = scope.note_url(saved.note.mid)
        if not wants_fragment(request):
            return redirect(request, note_url)
        folders = (await self._page(info, Scope())).folders
        shown = self._editor_view(
            request, info, saved.note, folders, scope, saved.watermark, is_new=True
        )
        response = render_page(request, detail_page(shown))
        response.headers["HX-Push-Url"] = note_url
        response.headers["HX-Trigger"] = CHANGED_TRIGGER
        return response

    async def post_save(self, request: web.Request) -> web.Response:
        """The autosave: ``cn`` and ``html`` in, JSON out."""
        info = session_of(request)
        mid = _id(request, "mid")
        post = await request.post()
        saved = await self._write(
            info, model.save_note, mid, parse_int(post.get("cn"), -1), str(post.get("html", ""))
        )
        if saved.note is None:
            status = {"missing": 404, "conflict": 409, "too-long": 422}.get(saved.problem, 404)
            return web.json_response({"problem": saved.problem}, status=status)
        prefs = request_prefs(request)
        return web.json_response(
            {
                "cn": saved.note.change_number,
                "title": saved.note.title,
                "stamp": long_date(saved.note.modified, prefs.zone, clock=prefs.clock),
                "watermark": saved.watermark,
            }
        )

    async def post_move(self, request: web.Request) -> web.Response:
        """Move to another folder; JSON with the note's new address (a move gives a new ``mid``)."""
        info = session_of(request)
        mid = _id(request, "mid")
        post = await request.post()
        scope = _scope_of(post)
        saved = await self._write(info, model.move_note, mid, parse_int(post.get("fid"), -1))
        if saved.note is None:
            status = 404
            return web.json_response({"problem": saved.problem}, status=status)
        return web.json_response({"url": scope.note_url(saved.note.mid)})

    async def post_discard(self, request: web.Request) -> web.Response:
        """Delete a note nobody wrote in (a new note that was left); anything else stays."""
        info = session_of(request)
        deleted = await self._write(info, model.discard_if_empty, _id(request, "mid"))
        return web.json_response({"deleted": bool(deleted)})

    async def get_delete(self, request: web.Request) -> web.Response:
        info = session_of(request)
        mid, scope = _id(request, "mid"), _scope_of(request.query)
        note = await self._read(info, model.get_note, mid)
        if note is None:
            return error_response(request, 404, MISSING_NOTE)
        if not wants_fragment(request):
            return redirect(request, scope.note_url(mid))
        return html_response(delete_note_dialog(note, scope, info.csrf_token))

    async def post_delete(self, request: web.Request) -> web.Response:
        info = session_of(request)
        scope = _scope_of(await request.post())
        if not await self._write(info, model.delete_note, _id(request, "mid")):
            return error_response(request, 404, MISSING_NOTE)
        return redirect(request, scope.page_url())

    # ---- folders ---------------------------------------------------------------------------

    def _folder_dialog(
        self,
        request: web.Request,
        info: SessionInfo,
        *,
        title: str,
        action: str,
        name: str,
        confirm: str,
        error: str = "",
        status: int = 200,
    ) -> web.Response:
        if not wants_fragment(request):
            return redirect(request, "/notes")
        return html_response(
            folder_dialog(
                title=title,
                action=action,
                csrf=info.csrf_token,
                name=name,
                confirm=confirm,
                error=error,
            ),
            status=status,
        )

    async def get_folder_new(self, request: web.Request) -> web.Response:
        info = session_of(request)
        return self._folder_dialog(
            request, info, title="New Folder", action="/notes/folders", name="", confirm="Create"
        )

    async def post_folder_create(self, request: web.Request) -> web.Response:
        info = session_of(request)
        name = str((await request.post()).get("name", ""))
        created = await self._write(info, model.create_notes_folder, name)
        if created is None:
            return self._folder_dialog(
                request,
                info,
                title="New Folder",
                action="/notes/folders",
                name=name,
                confirm="Create",
                error=NAME_PROBLEM,
                status=422,
            )
        return redirect(request, Scope(str(created.fid)).page_url())

    async def get_folder_rename(self, request: web.Request) -> web.Response:
        info = session_of(request)
        fid = _id(request, "fid")
        folder = await self._read(info, _folder_data, fid)
        if folder is None:
            return error_response(request, 404, MISSING_FOLDER)
        if folder.is_default:
            return error_response(request, 409, "The default folder keeps its name.")
        return self._folder_dialog(
            request,
            info,
            title="Rename Folder",
            action=f"/notes/folders/{fid}/rename",
            name=folder.name,
            confirm="Done",
        )

    async def post_folder_rename(self, request: web.Request) -> web.Response:
        info = session_of(request)
        fid = _id(request, "fid")
        name = str((await request.post()).get("name", ""))
        outcome = await self._write(info, model.rename_notes_folder, fid, name)
        if outcome == "missing":
            return error_response(request, 404, MISSING_FOLDER)
        if outcome == "default":
            return error_response(request, 409, "The default folder keeps its name.")
        if outcome:
            return self._folder_dialog(
                request,
                info,
                title="Rename Folder",
                action=f"/notes/folders/{fid}/rename",
                name=name,
                confirm="Done",
                error=NAME_PROBLEM,
                status=422,
            )
        return redirect(request, Scope(str(fid)).page_url())

    async def get_folder_delete(self, request: web.Request) -> web.Response:
        info = session_of(request)
        fid = _id(request, "fid")
        data = await self._read(info, _folder_delete_data, fid)
        if data is None:
            return error_response(request, 404, MISSING_FOLDER)
        folder, inner_folders, inner_notes = data
        if folder.is_default:
            return error_response(request, 409, "The default folder cannot be deleted.")
        if not wants_fragment(request):
            return redirect(request, Scope(str(fid)).page_url())
        return html_response(
            delete_folder_dialog(folder, info.csrf_token, inner_folders, inner_notes)
        )

    async def post_folder_delete(self, request: web.Request) -> web.Response:
        info = session_of(request)
        outcome = await self._write(info, model.delete_notes_folder, _id(request, "fid"))
        if outcome == "missing":
            return error_response(request, 404, MISSING_FOLDER)
        if outcome == "default":
            return error_response(request, 409, "The default folder cannot be deleted.")
        if outcome == "protected":
            return error_response(
                request, 409, "This folder holds a folder that cannot be deleted."
            )
        return redirect(request, "/notes")

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get("/notes", self.get_notes),
            web.get("/notes/list", self.get_list),
            web.post("/notes/new", self.post_new),
            web.get("/notes/n/{mid}", self.get_note),
            web.post("/notes/n/{mid}", self.post_save),
            web.get("/notes/n/{mid}/check", self.get_check),
            web.post("/notes/n/{mid}/move", self.post_move),
            web.post("/notes/n/{mid}/discard", self.post_discard),
            web.get("/notes/n/{mid}/delete", self.get_delete),
            web.post("/notes/n/{mid}/delete", self.post_delete),
            web.get("/notes/folders/new", self.get_folder_new),
            web.post("/notes/folders", self.post_folder_create),
            web.get("/notes/folders/{fid}/rename", self.get_folder_rename),
            web.post("/notes/folders/{fid}/rename", self.post_folder_rename),
            web.get("/notes/folders/{fid}/delete", self.get_folder_delete),
            web.post("/notes/folders/{fid}/delete", self.post_folder_delete),
        ]


# ---- store functions run through dbwork (plain values in and out) -------------------------------


def _page_data(session: Any, mailbox_id: int, fid: int | None, query: str) -> model.NotesPage:
    return model.notes_page(session, mailbox_id, fid=fid, query=query)


def _note_data(
    session: Any, mailbox_id: int, mid: int
) -> tuple[model.Note, tuple[model.NotesFolder, ...], int] | None:
    """The note, the folders, and the watermark of the same snapshot."""
    note = model.get_note(session, mailbox_id, mid)
    if note is None:
        return None
    page = model.notes_page(session, mailbox_id, fid=-1)
    return note, page.folders, page.watermark


def _folder_data(session: Any, mailbox_id: int, fid: int) -> model.NotesFolder | None:
    page = model.notes_page(session, mailbox_id, fid=-1)
    return next((f for f in page.folders if f.fid == fid), None)


def _folder_delete_data(
    session: Any, mailbox_id: int, fid: int
) -> tuple[model.NotesFolder, int, int] | None:
    """The folder, and the folders and items below it (a delete takes the whole subtree)."""
    folder = _folder_data(session, mailbox_id, fid)
    if folder is None:
        return None
    return (folder, *model.subtree_counts(session, mailbox_id, fid))


def routes(context: AppContext) -> list[web.RouteDef]:
    return NotesRoutes(context).routes()
