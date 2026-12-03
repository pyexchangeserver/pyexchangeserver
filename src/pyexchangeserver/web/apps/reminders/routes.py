"""Reminders: the aiohttp handlers.

Every gesture is a plain request: a page (``GET /reminders``), a fragment for htmx, a POST that
changes one thing (quick add, save, tick off, delete, a list). Reminder and list ids are looked up
in the session's own mailbox, so another mailbox's id is the same 404 as an id nobody has. The
user's zone comes with the session (``request_zone``): "today" is their day. After a write the
answer carries ``HX-Trigger: reminders-changed`` and ``reminders.js`` refreshes the list at once
(live updates would do it a moment later anyway).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aiohttp import web
from htpy import Element, div

from ...core.dbwork import DbWork
from ...core.errors import error_response
from ...core.panes import unchanged_response
from ...core.render import html_response, redirect, render_page, wants_fragment
from ...core.sessions import SessionInfo, request_prefs, request_zone, session_of
from ...core.textinput import parse_int, parse_uint
from ..context import AppContext
from . import model
from .views import (
    SMART_SLUGS,
    Scope,
    delete_list_dialog,
    delete_reminder_dialog,
    details_form,
    list_dialog,
    list_page,
    reminders_page,
    sidebar,
)

MISSING_REMINDER = "That reminder does not exist (it may have been deleted somewhere else)."
MISSING_LIST = "That list does not exist (it may have been deleted somewhere else)."
CHANGED = "This reminder changed somewhere else. Reload to see the newer version."
TICK_CHANGED = "This reminder changed somewhere else. The list is refreshing."
NAME_PROBLEM = "Enter a name that none of your lists has."
CHANGED_TRIGGER = "reminders-changed"


def _mailbox(info: SessionInfo) -> int:
    if info.mailbox_id is None:
        raise web.HTTPNotFound
    return info.mailbox_id


def _id(request: web.Request, name: str) -> int:
    found = parse_uint(request.match_info[name])
    if found is None:
        raise web.HTTPNotFound
    return found


def _scope_of(data: Any, key: str = "list") -> Scope:
    """The open list and search of a request; an unknown list reads as Today."""
    chosen = str(data.get(key, "today"))
    if chosen not in SMART_SLUGS and parse_uint(chosen) is None:
        chosen = "today"
    return Scope(
        chosen, str(data.get("q", "")).strip()[:100], str(data.get("completed", "")) == "1"
    )


def input_of_form(post: Any) -> model.ReminderInput:
    """The Details form as posted. The date counts only when "Remind me on a Day" is on, the time
    only when "Time" is on (a browser without script posts both rows)."""
    has_date = str(post.get("has_date", "")) == "1"
    has_time = has_date and str(post.get("has_time", "")) == "1"
    return model.ReminderInput(
        title=str(post.get("title", "")),
        notes=str(post.get("notes", "")),
        due_date=str(post.get("due_date", "")) if has_date else "",
        due_time=str(post.get("due_time", "")) if has_time else "",
        priority=parse_int(post.get("priority"), model.PRIORITY_NORMAL),
        repeat=str(post.get("repeat", "")),
        list_fid=parse_int(post.get("list_fid")),
    )


class RemindersRoutes:
    def __init__(self, context: AppContext) -> None:
        self.dbwork: DbWork = context.dbwork

    # ---- helpers ---------------------------------------------------------------------------

    async def _read(self, info: SessionInfo, fn: Callable[..., Any], *args: Any) -> Any:
        return await self.dbwork.read(fn, _mailbox(info), *args, key=info.id_hash)

    async def _write(self, info: SessionInfo, fn: Callable[..., Any], *args: Any) -> Any:
        return await self.dbwork.write(fn, _mailbox(info), *args, key=info.id_hash)

    async def _page(self, request: web.Request, info: SessionInfo) -> model.RemindersPage:
        zone = request_zone(request)
        return await self._read(info, _page_data, info.user_id, zone)

    def _changed(self, response: web.Response) -> web.Response:
        response.headers["HX-Trigger"] = CHANGED_TRIGGER
        return response

    def _popover(
        self, request: web.Request, content: Element, *, status: int = 200
    ) -> web.Response:
        return html_response(content, status=status)

    # ---- pages -----------------------------------------------------------------------------

    async def get_reminders(self, request: web.Request) -> web.Response:
        info = session_of(request)
        scope = _scope_of(request.query)
        page = await self._page(request, info)
        if scope.fid is not None and not any(x.fid == scope.fid for x in page.lists):
            scope = Scope("today", scope.query)
        prefs = request_prefs(request)
        return render_page(
            request, reminders_page(page, scope, info.csrf_token, prefs.zone, prefs.clock)
        )

    async def get_list(self, request: web.Request) -> web.Response:
        """The live list: a ``204`` when nothing in any list changed since ``?since=``, else the
        pane again (plus the sidebar's counts, out of band)."""
        info = session_of(request)
        fids = await self._read(info, model.task_folder_fids)
        unchanged = await unchanged_response(
            request, self.dbwork, _mailbox(info), folder_fids=fids, key=info.id_hash
        )
        if unchanged is not None:
            return unchanged
        scope = _scope_of(request.query)
        page = await self._page(request, info)
        prefs = request_prefs(request)
        pane = list_page(page, scope, info.csrf_token, prefs.zone, prefs.clock)
        side = div({"hx-swap-oob": "innerHTML:#pane-sidebar"})[
            sidebar(page, scope, info.csrf_token)
        ]
        return html_response([pane, side])

    # ---- reminders -------------------------------------------------------------------------

    async def post_new(self, request: web.Request) -> web.Response:
        """Quick add: a title in the open list (Today and Scheduled: due today)."""
        info = session_of(request)
        post = await request.post()
        scope = _scope_of(post)
        zone = request_zone(request)
        fid = scope.fid or 0
        due = model.today_in(zone).isoformat() if scope.list in ("today", "scheduled") else ""
        saved = await self._write(
            info,
            model.create_reminder,
            zone,
            model.ReminderInput(title=str(post.get("title", "")), due_date=due, list_fid=fid),
        )
        if saved.problem == "errors":
            return error_response(request, 422, "Enter a title.")
        if saved.problem:
            return error_response(request, 404, MISSING_LIST)
        if wants_fragment(request):
            return self._changed(web.Response(status=204))
        return redirect(request, scope.page_url())

    async def get_edit(self, request: web.Request) -> web.Response:
        info = session_of(request)
        mid, scope = _id(request, "mid"), _scope_of(request.query)
        page = await self._page(request, info)
        reminder = next((r for r in page.reminders if r.mid == mid), None)
        if reminder is None:
            return error_response(request, 404, MISSING_REMINDER)
        if not wants_fragment(request):
            return redirect(request, scope.page_url())
        return self._popover(
            request,
            details_form(
                model.input_of(reminder),
                page.lists,
                mid=mid,
                change_number=reminder.change_number,
                scope=scope,
                csrf=info.csrf_token,
                errors={},
            ),
        )

    async def post_save(self, request: web.Request) -> web.Response:
        info = session_of(request)
        mid = _id(request, "mid")
        post = await request.post()
        scope = _scope_of(post, "list_scope")
        data = input_of_form(post)
        saved = await self._write(
            info, model.update_reminder, request_zone(request), mid, parse_int(post.get("cn")), data
        )
        if saved.reminder is not None:
            if wants_fragment(request):
                return self._changed(html_response([]))  # an empty popover: it closes
            return redirect(request, scope.page_url())
        if saved.problem in ("missing", "no-list"):
            return error_response(request, 404, MISSING_REMINDER)
        page = await self._page(request, info)
        form_view = details_form(
            data,
            page.lists,
            mid=mid,
            change_number=parse_int(post.get("cn")),
            scope=scope,
            csrf=info.csrf_token,
            errors=saved.errors,
            banner=CHANGED if saved.problem == "conflict" else "",
        )
        status = 409 if saved.problem == "conflict" else 422
        if wants_fragment(request):
            return self._popover(request, form_view, status=status)
        return redirect(request, scope.page_url())

    async def post_complete(self, request: web.Request) -> web.Response:
        info = session_of(request)
        mid = _id(request, "mid")
        post = await request.post()
        scope = _scope_of(post)
        saved = await self._write(
            info,
            _complete,
            request_zone(request),
            mid,
            str(post.get("complete", "1")) == "1",
            parse_int(post.get("cn"), -1),
        )
        if saved.problem == "conflict":
            # the tick was made on an older version of the reminder (a double click, a stale tab):
            # nothing was written; the list refreshes and shows where it is now
            if wants_fragment(request):
                return self._changed(error_response(request, 409, TICK_CHANGED))
            return redirect(request, scope.page_url())
        if saved.problem:
            return error_response(request, 404, MISSING_REMINDER)
        if wants_fragment(request):
            return self._changed(web.Response(status=204))
        return redirect(request, scope.page_url())

    async def get_delete(self, request: web.Request) -> web.Response:
        info = session_of(request)
        mid, scope = _id(request, "mid"), _scope_of(request.query)
        page = await self._page(request, info)
        reminder = next((r for r in page.reminders if r.mid == mid), None)
        if reminder is None:
            return error_response(request, 404, MISSING_REMINDER)
        if not wants_fragment(request):
            return redirect(request, scope.page_url())
        return html_response(delete_reminder_dialog(reminder, scope, info.csrf_token))

    async def post_delete(self, request: web.Request) -> web.Response:
        info = session_of(request)
        scope = _scope_of(await request.post())
        if not await self._write(info, model.delete_reminder, _id(request, "mid")):
            return error_response(request, 404, MISSING_REMINDER)
        return redirect(request, scope.page_url())

    # ---- lists -----------------------------------------------------------------------------

    def _list_dialog(
        self,
        request: web.Request,
        info: SessionInfo,
        *,
        title: str,
        action: str,
        name: str,
        colour: str,
        confirm: str,
        error: str = "",
        locked: bool = False,
        status: int = 200,
    ) -> web.Response:
        if not wants_fragment(request):
            return redirect(request, "/reminders")
        return html_response(
            list_dialog(
                title=title,
                action=action,
                csrf=info.csrf_token,
                name=name,
                colour=colour,
                confirm=confirm,
                error=error,
                name_locked=locked,
            ),
            status=status,
        )

    async def get_list_new(self, request: web.Request) -> web.Response:
        info = session_of(request)
        return self._list_dialog(
            request,
            info,
            title="New List",
            action="/reminders/lists",
            name="",
            colour=model.DEFAULT_COLOUR,
            confirm="Create",
        )

    async def post_list_create(self, request: web.Request) -> web.Response:
        info = session_of(request)
        post = await request.post()
        name, colour = str(post.get("name", "")), str(post.get("colour", ""))
        created = await self._write(info, _create_list, info.user_id, name, colour)
        if created is None:
            return self._list_dialog(
                request,
                info,
                title="New List",
                action="/reminders/lists",
                name=name,
                colour=colour or model.DEFAULT_COLOUR,
                confirm="Create",
                error=NAME_PROBLEM,
                status=422,
            )
        return redirect(request, Scope(str(created.fid)).page_url())

    async def get_list_edit(self, request: web.Request) -> web.Response:
        info = session_of(request)
        fid = _id(request, "fid")
        page = await self._page(request, info)
        reminder_list = next((x for x in page.lists if x.fid == fid), None)
        if reminder_list is None:
            return error_response(request, 404, MISSING_LIST)
        return self._list_dialog(
            request,
            info,
            title="Edit List",
            action=f"/reminders/lists/{fid}/edit",
            name=reminder_list.name,
            colour=reminder_list.colour,
            confirm="Done",
            locked=reminder_list.is_default,
        )

    async def post_list_edit(self, request: web.Request) -> web.Response:
        info = session_of(request)
        fid = _id(request, "fid")
        post = await request.post()
        name, colour = str(post.get("name", "")), str(post.get("colour", ""))
        outcome = await self._write(info, _edit_list, info.user_id, fid, name, colour)
        if outcome == "missing":
            return error_response(request, 404, MISSING_LIST)
        if outcome:
            return self._list_dialog(
                request,
                info,
                title="Edit List",
                action=f"/reminders/lists/{fid}/edit",
                name=name,
                colour=colour or model.DEFAULT_COLOUR,
                confirm="Done",
                error=NAME_PROBLEM if outcome == "name" else "The default list keeps its name.",
                locked=outcome == "default",
                status=422,
            )
        return redirect(request, Scope(str(fid)).page_url())

    async def get_list_delete(self, request: web.Request) -> web.Response:
        info = session_of(request)
        fid = _id(request, "fid")
        page = await self._page(request, info)
        reminder_list = next((x for x in page.lists if x.fid == fid), None)
        if reminder_list is None:
            return error_response(request, 404, MISSING_LIST)
        if reminder_list.is_default:
            return error_response(request, 409, "The default list cannot be deleted.")
        if not wants_fragment(request):
            return redirect(request, Scope(str(fid)).page_url())
        count = sum(1 for r in page.reminders if r.fid == fid)
        inner_lists, inner_reminders = await self._read(info, model.subtree_counts, fid)
        return html_response(
            delete_list_dialog(reminder_list, count, info.csrf_token, inner_lists, inner_reminders)
        )

    async def post_list_delete(self, request: web.Request) -> web.Response:
        info = session_of(request)
        outcome = await self._write(info, _delete_list, info.user_id, _id(request, "fid"))
        if outcome == "missing":
            return error_response(request, 404, MISSING_LIST)
        if outcome == "default":
            return error_response(request, 409, "The default list cannot be deleted.")
        if outcome == "protected":
            return error_response(
                request, 409, "This folder holds a folder that cannot be deleted."
            )
        return redirect(request, "/reminders")

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get("/reminders", self.get_reminders),
            web.get("/reminders/list", self.get_list),
            web.post("/reminders/new", self.post_new),
            web.get("/reminders/r/{mid}/edit", self.get_edit),
            web.post("/reminders/r/{mid}", self.post_save),
            web.post("/reminders/r/{mid}/complete", self.post_complete),
            web.get("/reminders/r/{mid}/delete", self.get_delete),
            web.post("/reminders/r/{mid}/delete", self.post_delete),
            web.get("/reminders/lists/new", self.get_list_new),
            web.post("/reminders/lists", self.post_list_create),
            web.get("/reminders/lists/{fid}/edit", self.get_list_edit),
            web.post("/reminders/lists/{fid}/edit", self.post_list_edit),
            web.get("/reminders/lists/{fid}/delete", self.get_list_delete),
            web.post("/reminders/lists/{fid}/delete", self.post_list_delete),
        ]


# ---- store functions run through dbwork (plain values in and out) -------------------------------


def _page_data(session: Any, mailbox_id: int, user_id: int, zone: Any) -> model.RemindersPage:
    return model.reminders_page(session, mailbox_id, user_id, zone)


def _complete(
    session: Any, mailbox_id: int, zone: Any, mid: int, complete: bool, change_number: int
) -> model.Saved:
    return model.set_completed(session, mailbox_id, zone, mid, complete, None, change_number)


def _create_list(
    session: Any, mailbox_id: int, user_id: int, name: str, colour: str
) -> model.ReminderList | None:
    return model.create_list(session, mailbox_id, user_id, name, colour)


def _edit_list(
    session: Any, mailbox_id: int, user_id: int, fid: int, name: str, colour: str
) -> str:
    return model.edit_list(session, mailbox_id, user_id, fid, name, colour)


def _delete_list(session: Any, mailbox_id: int, user_id: int, fid: int) -> str:
    return model.delete_list(session, mailbox_id, user_id, fid)


def routes(context: AppContext) -> list[web.RouteDef]:
    return RemindersRoutes(context).routes()
