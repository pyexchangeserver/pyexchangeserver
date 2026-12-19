"""Calendar: the aiohttp handlers.

``routes(context)`` is called once, by ``web/apps/__init__.py``'s fixed list; the app's routes
are added here and nowhere else.

* ``GET /calendar`` -- the page (``view``, ``date``, ``q``, ``event``, ``edit``, ``new`` ...);
  ``?since=N`` is the live refresh (``204`` when nothing it shows changed).
* ``GET /calendar/event/{mid}`` (details), ``.../edit``, ``.../delete`` (the panel; ``?occ=`` names
  one occurrence of a series), ``GET /calendar/event/new`` (the editor for a new event).
* ``POST /calendar/event/new``, ``POST /calendar/event/{mid}``, ``POST .../{mid}/delete`` -- every
  form is a plain POST: ``303`` back to the page, or for htmx the page re-rendered
  (``422`` the editor again with its messages, ``409`` the newest version of an event that changed).
* ``POST /calendar/event/{mid}/move`` and ``.../resize`` (the drag), and
  ``POST /calendar/event/new`` with ``Accept: application/json`` (the drag that creates):
  answered in JSON, ``200`` saved,
  ``428`` the change would mail invitees and was not confirmed (``send_update=1``), ``409`` the
  event changed, ``404`` gone, ``422`` refused or invalid.
* ``GET /calendar/event/{mid}/check?cn=`` and ``GET /calendar/calendars/{fid}/check?cn=`` -- an open
  editor's "is it still the version I hold" (``204`` yes, else ``200`` ``changed`` / ``gone``): what
  ``live.js`` asks instead of guessing when the mailbox changed (``data-live-check``).
* ``GET /calendar/invitees?invitee_add=`` -- address suggestions as ``<option>``s.
* ``POST /calendar/invitations/{mid}/answer`` -- Accept / Maybe / Decline (``response``,
  ``send_reply``, ``comment``): ``303 /calendar``, or ``204`` + ``HX-Trigger: invitation-answered``.
* ``POST /calendar/calendars`` (new), ``.../{fid}`` (rename, colour), ``.../{fid}/visibility``,
  ``GET|POST .../{fid}/delete``.
* ``GET|POST /calendar/settings`` -- the settings sheet.

Every item id is looked up inside the signed-in user's own mailbox: another mailbox's id is a
plain 404, the same page a missing id gets.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from aiohttp import web
from htpy import p

from ...core.dbwork import DbWork
from ...core.panes import held_version_of, unchanged_response, version_check_response
from ...core.prefs import (
    CLOCK_KEY,
    CLOCKS,
    TIMEZONE_KEY,
    WEEK_START_KEY,
    delete_pref,
    get_prefs,
    set_pref,
    week_start_choices,
    zone_named,
)
from ...core.render import (
    html_response,
    is_htmx,
    is_relative_location,
    redirect,
    render_page,
    wants_fragment,
)
from ...core.sessions import SessionInfo, request_prefs, request_zone, session_of
from ..context import AppContext
from .answers import AnswerResult, answer_meeting
from .calendars import (
    CalendarResult,
    create_calendar,
    delete_calendar,
    event_count,
    rename_calendar,
    set_colour,
    set_visible,
)
from .digits import alert_of, is_number
from .forms import date_of, event_input_of, int_of, text_of, time_of
from .model import (
    ALERT_CHOICES,
    DEFAULT_ALERT_PREF,
    DEFAULT_CALENDAR_PREF,
    VIEWS,
    CalendarInfo,
    EventDetail,
    EventInput,
    PageData,
    ViewSpec,
    calendar_change_number,
    calendars_of,
    default_calendar,
    event_change_number,
    event_detail,
    invitee_suggestions,
    live_folder_fids,
    load_page,
    new_event_input,
    owner_label,
)
from .times import clamp_day, day_in_range
from .urls import event_key, page_url, split_event_key
from .views import (
    Confirm,
    PageContext,
    calendar_page,
    delete_calendar_dialog,
    delete_panel,
    details_panel,
    edit_panel,
    invitee_options,
    message_panel,
    settings_content,
    settings_overlay,
)
from .writes import SaveOutcome, WriteResult, delete_event, reschedule, submit_edit, submit_new

DEFAULT_VIEW = "week"


def utc_now() -> datetime:
    """The clock the page reads (a test replaces it)."""
    return datetime.now(UTC)


def _query_of(request: web.Request) -> dict[str, str]:
    """The page's parameters: the request's own query, else those of the page the htmx request
    came from (``HX-Current-URL``), so a panel link needs no copy of them."""
    found: dict[str, str] = {}
    current = request.headers.get("HX-Current-URL", "")
    if current:
        for key, values in parse_qs(urlsplit(current).query).items():
            found[key] = values[-1]
    found.update({key: value for key, value in request.query.items() if value != ""})
    return found


def _spec_of(params: dict[str, str], today: date) -> ViewSpec:
    view = params.get("view", DEFAULT_VIEW)
    return ViewSpec(
        view=view if view in VIEWS else DEFAULT_VIEW,
        day=clamp_day(date_of(params.get("date", "")) or today),
        query=params.get("q", "").strip()[:200],
    )


def _return_params(form: Any) -> dict[str, str]:
    """The page a form was posted from (a relative ``/calendar...`` URL in ``return_to``)."""
    target = text_of(form, "return_to")
    if not target.startswith("/calendar") or not is_relative_location(target):
        return {}
    return {key: values[-1] for key, values in parse_qs(urlsplit(target).query).items()}


def _answers_of(detail: EventDetail | None) -> dict[str, str]:
    """Each invitee's answer by address, for the editor's chips."""
    if detail is None:
        return {}
    return {i.email.lower(): i.answer for i in detail.invitees}


def _wants_json(request: web.Request) -> bool:
    return "application/json" in request.headers.get("Accept", "")


class CalendarRoutes:
    def __init__(self, context: AppContext) -> None:
        self.context = context
        self.dbwork: DbWork = context.dbwork

    # -- shared pieces ----------------------------------------------------------------------

    @staticmethod
    def _mailbox(request: web.Request) -> tuple[SessionInfo, int]:
        info = session_of(request)
        if info.mailbox_id is None:
            raise web.HTTPNotFound
        return info, info.mailbox_id

    async def _context(
        self,
        request: web.Request,
        spec: ViewSpec,
        *,
        panel_for: Callable[[PageContext], Any] | None = None,
        selected: str = "",
        sidebar_form: str = "",
        sidebar_error: str = "",
        needs: Callable[..., Any] | None = None,
    ) -> tuple[PageContext, Any]:
        """Read the page in one snapshot and build its context; ``needs(session)`` reads more in
        the same snapshot (an event's detail, the new-event defaults) and is returned beside it."""
        info, mailbox_id = self._mailbox(request)
        zone, prefs = request_zone(request), request_prefs(request)

        def load(session: Any) -> tuple[PageData, Any, str]:
            data = load_page(session, mailbox_id, info.user_id, spec, zone, prefs.week_start)
            return (
                data,
                (needs(session) if needs is not None else None),
                owner_label(session, info.user_id),
            )

        data, extra, owner = await self.dbwork.read(load, key=info.id_hash)
        ctx = PageContext(
            spec=spec,
            data=data,
            zone=zone,
            clock=prefs.clock,
            week_start=prefs.week_start,
            now=utc_now(),
            csrf_token=info.csrf_token,
            selected=selected,
            sidebar_form=sidebar_form,
            sidebar_error=sidebar_error,
            owner=owner,
        )
        if panel_for is not None:
            ctx = replace(ctx, panel=panel_for(ctx))
        return ctx, extra

    def _page(
        self, request: web.Request, ctx: PageContext, *, status: int = 200, overlay: Any = None
    ):
        return render_page(request, calendar_page(ctx, overlay=overlay), status=status)

    # -- the page -----------------------------------------------------------------------------

    async def get_calendar(self, request: web.Request) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        params = _query_of(request)
        today = utc_now().astimezone(request_zone(request)).date()
        spec = _spec_of(params, today)
        fids = await self.dbwork.read(live_folder_fids, mailbox_id, info.user_id, key=info.id_hash)
        if (
            unchanged := await unchanged_response(
                request, self.dbwork, mailbox_id, folder_fids=fids, key=info.id_hash
            )
        ) is not None:
            return unchanged
        key = params.get("event", "")
        sidebar_form = ""
        if params.get("new_calendar"):
            sidebar_form = "new"
        elif is_number(params.get("edit_calendar", "")):
            sidebar_form = f"edit:{params['edit_calendar']}"
        wanted = split_event_key(key)
        if wanted is None:
            ctx, _ = await self._context(request, spec, sidebar_form=sidebar_form)
            return self._page(request, ctx)
        return await self._with_event(
            request, spec, wanted, key=key, edit=bool(params.get("edit")), sidebar_form=sidebar_form
        )

    async def _with_event(
        self,
        request: web.Request,
        spec: ViewSpec,
        wanted: tuple[int, str],
        *,
        key: str,
        edit: bool = False,
        sidebar_form: str = "",
    ) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        zone = request_zone(request)

        def read_detail(session: Any) -> EventDetail | None:
            return event_detail(session, mailbox_id, info.user_id, wanted[0], wanted[1], zone)

        ctx, detail = await self._context(
            request, spec, selected=key, sidebar_form=sidebar_form, needs=read_detail
        )
        if detail is None:
            ctx = replace(ctx, panel=message_panel(_GONE, ctx), selected="")
            return self._page(request, ctx)
        ctx = replace(ctx, panel=self._panel_of(ctx, detail, edit=edit))
        return self._page(request, ctx)

    @staticmethod
    def _panel_of(ctx: PageContext, detail: EventDetail, *, edit: bool) -> Any:
        if edit and not detail.locked:
            return edit_panel(
                ctx,
                detail.form,
                mid=detail.mid,
                description=detail.repeat_text,
                repeats=detail.repeats,
                organizer=detail.organizer or ctx.owner,
                answers=_answers_of(detail),
            )
        return details_panel(detail, ctx)

    # -- the panel ------------------------------------------------------------------------------

    async def _panel_request(
        self, request: web.Request
    ) -> tuple[PageContext, EventDetail | None, ViewSpec, int, str]:
        """The shared start of the three panel GETs: the page parameters, the event, the context."""
        info, mailbox_id = self._mailbox(request)
        zone = request_zone(request)
        mid = request.match_info["mid"]
        if not is_number(mid):
            raise web.HTTPNotFound
        instance = request.query.get("occ", "")
        if split_event_key(event_key(int(mid), instance)) is None:
            raise web.HTTPNotFound
        params = _query_of(request)
        today = utc_now().astimezone(zone).date()
        spec = _spec_of(params, today)

        def read_detail(session: Any) -> EventDetail | None:
            return event_detail(session, mailbox_id, info.user_id, int(mid), instance, zone)

        if "date" not in params and not wants_fragment(request):
            # Opened by its own address: show the day the event is on.
            first = await self.dbwork.read(read_detail, key=info.id_hash)
            if first is not None:
                day = first.first_day if first.all_day else first.start.astimezone(zone).date()
                spec = replace(spec, day=day)
        ctx, detail = await self._context(
            request, spec, selected=event_key(int(mid), instance), needs=read_detail
        )
        if detail is None:  # nothing of the id may show in the answer (it names no event)
            ctx = replace(ctx, selected="")
        return ctx, detail, spec, int(mid), instance

    def _answer(
        self,
        request: web.Request,
        ctx: PageContext,
        panel: Any,
        *,
        status: int = 200,
    ) -> web.Response:
        """A panel as the answer to a panel request: the panel itself for htmx, else the page."""
        if wants_fragment(request):
            return html_response(panel, status=status)
        return self._page(request, replace(ctx, panel=panel), status=status)

    async def get_event(self, request: web.Request) -> web.Response:
        ctx, detail, _spec, _mid, _instance = await self._panel_request(request)
        if detail is None:
            return self._answer(request, ctx, message_panel(_GONE, ctx), status=404)
        return self._answer(request, ctx, details_panel(detail, ctx))

    async def get_event_edit(self, request: web.Request) -> web.Response:
        ctx, detail, _spec, _mid, _instance = await self._panel_request(request)
        if detail is None:
            return self._answer(request, ctx, message_panel(_GONE, ctx), status=404)
        return self._answer(request, ctx, self._panel_of(ctx, detail, edit=True))

    async def get_event_check(self, request: web.Request) -> web.Response:
        """An open event editor's check: is the event still the version the form holds."""
        info, mailbox_id = self._mailbox(request)
        mid = request.match_info["mid"]
        if not is_number(mid):
            raise web.HTTPNotFound
        current = await self.dbwork.read(
            event_change_number, mailbox_id, int(mid), key=info.id_hash
        )
        return version_check_response(current, held_version_of(request))

    async def get_event_delete(self, request: web.Request) -> web.Response:
        ctx, detail, _spec, _mid, _instance = await self._panel_request(request)
        if detail is None:
            return self._answer(request, ctx, message_panel(_GONE, ctx), status=404)
        if detail.locked and detail.role != "attendee" and not detail.beyond:
            return self._answer(request, ctx, details_panel(detail, ctx))
        return self._answer(request, ctx, delete_panel(detail, ctx))

    async def get_event_new(self, request: web.Request) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        zone = request_zone(request)
        params = _query_of(request)
        spec = _spec_of(params, utc_now().astimezone(zone).date())
        day = clamp_day(date_of(request.query.get("date", "")) or spec.day)
        start = time_of(request.query.get("start", ""))
        all_day = request.query.get("all_day") == "1"
        calendar = int_of(request.query.get("calendar", ""), 0) or None
        now = utc_now()

        def read_new(session: Any) -> EventInput:
            return new_event_input(
                session,
                mailbox_id,
                info.user_id,
                zone,
                day,
                start_time=start,
                all_day=all_day,
                calendar_fid=calendar,
                now=now,
            )

        ctx, data = await self._context(request, replace(spec, day=day), needs=read_new)
        return self._answer(request, ctx, edit_panel(ctx, data, mid=None, organizer=ctx.owner))

    # -- saving --------------------------------------------------------------------------------

    async def _saved(
        self,
        request: web.Request,
        spec: ViewSpec,
        result: WriteResult,
        *,
        instance: str = "",
        deleted: bool = False,
    ) -> web.Response:
        """The answer to a successful save: back to the page, the saved event selected."""
        info, mailbox_id = self._mailbox(request)
        zone = request_zone(request)
        key = "" if deleted or result.mid is None else event_key(result.mid, instance)
        spec_now = spec
        if not wants_fragment(request):
            return redirect(request, page_url(spec.view, spec.day, query=spec.query, event=key))
        wanted = split_event_key(key) if key else None

        def read_detail(session: Any) -> EventDetail | None:
            if wanted is None:
                return None
            return event_detail(session, mailbox_id, info.user_id, wanted[0], wanted[1], zone)

        ctx, detail = await self._context(request, spec_now, selected=key, needs=read_detail)
        if detail is not None:
            ctx = replace(ctx, panel=details_panel(detail, ctx, notes=result.notes))
        elif key:
            ctx = replace(ctx, selected="")
        return self._page(request, ctx)

    async def _editor_again(
        self,
        request: web.Request,
        spec: ViewSpec,
        data: EventInput,
        errors: dict[str, str],
        *,
        mid: int | None,
        confirm: Confirm | None = None,
        back_from_confirm: bool = False,
    ) -> web.Response:
        """The editor again with the values it was posted with: the form failed validation
        (``422``, ``errors``), asks "Send update to N invitees?" (``confirm``), or the person said
        Cancel to that question (``back_from_confirm``: nothing was written)."""
        info, mailbox_id = self._mailbox(request)
        zone = request_zone(request)

        def read_more(session: Any) -> EventDetail | None:
            if mid is None:
                return None
            return event_detail(session, mailbox_id, info.user_id, mid, data.occurrence, zone)

        ctx, detail = await self._context(request, spec, needs=read_more)
        panel = edit_panel(
            ctx,
            data,
            mid=mid,
            errors=errors,
            description=detail.repeat_text if detail else "",
            repeats=bool(detail and detail.repeats),
            organizer=(detail.organizer if detail else "") or ctx.owner,
            answers=_answers_of(detail),
            confirm=confirm,
        )
        response = self._answer(
            request, ctx, panel, status=200 if confirm or back_from_confirm else 422
        )
        if wants_fragment(request):
            response.headers["HX-Retarget"] = "#event-panel"
            response.headers["HX-Reswap"] = "outerHTML"
        return response

    async def _failed(
        self, request: web.Request, spec: ViewSpec, result: WriteResult, data: EventInput
    ) -> web.Response:
        """A save that was refused, conflicted or found nothing: say so in the panel."""
        info, mailbox_id = self._mailbox(request)
        zone = request_zone(request)
        mid = result.mid

        def read_detail(session: Any) -> EventDetail | None:
            if mid is None:
                return None
            return event_detail(session, mailbox_id, info.user_id, mid, data.occurrence, zone)

        ctx, detail = await self._context(
            request,
            spec,
            selected=event_key(mid, data.occurrence) if mid else "",
            needs=read_detail,
        )
        status = {"conflict": 409, "not-found": 404, "refused": 422}.get(result.status, 422)
        if result.status == "confirm" and detail is not None:
            # a delete that would mail the invitees: the panel that asks, its buttons the Send
            response = self._answer(request, ctx, delete_panel(detail, ctx))
            if wants_fragment(request):
                response.headers["HX-Retarget"] = "#event-panel"
                response.headers["HX-Reswap"] = "outerHTML"
            return response
        if result.status == "conflict" and detail is not None:
            panel = details_panel(
                detail,
                ctx,
                notice="This event changed somewhere else. This is the newest version.",
            )
        elif detail is not None:
            panel = details_panel(detail, ctx, notice=result.message)
        else:
            panel = message_panel(result.message or _GONE, ctx)
        response = self._answer(request, ctx, panel, status=status)
        if wants_fragment(request) and status in (409, 422):
            response.headers["HX-Retarget"] = "#event-panel"
            response.headers["HX-Reswap"] = "outerHTML"
        return response

    async def _submit(self, request: web.Request, mid: int | None) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        zone, prefs = request_zone(request), request_prefs(request)
        form = await request.post()
        spec = _spec_of(
            _return_params(form)
            | {key: text_of(form, key) for key in ("view", "date", "q") if text_of(form, key)},
            utc_now().astimezone(zone).date(),
        )
        data = event_input_of(form)
        if text_of(form, "cancel_update") == "1":
            # Cancel on "Send update to N invitees?": back to the editor, edits intact, no write
            return await self._editor_again(
                request, spec, data, {}, mid=mid, back_from_confirm=True
            )
        as_json = _wants_json(request)
        if mid is None and "calendar" not in form:
            data = await self._with_defaults(request, data, form)
        if mid is None:
            outcome: SaveOutcome = await self.dbwork.write(
                submit_new,
                mailbox_id,
                info.user_id,
                data,
                viewer=zone,
                week_start=prefs.week_start,
                clock=prefs.clock,
                key=info.id_hash,
            )
        else:
            outcome = await self.dbwork.write(
                submit_edit,
                mailbox_id,
                info.user_id,
                mid,
                data,
                viewer=zone,
                week_start=prefs.week_start,
                clock=prefs.clock,
                key=info.id_hash,
            )
        if outcome.errors:
            if as_json:
                return web.json_response(
                    {"status": "invalid", "errors": outcome.errors}, status=422
                )
            return await self._editor_again(request, spec, data, outcome.errors, mid=mid)
        assert outcome.result is not None
        if as_json:
            return await self._json_result(request, outcome.result, data.occurrence)
        if outcome.result.status == "confirm":
            asked = Confirm(outcome.result.invitees, outcome.result.kind)
            return await self._editor_again(request, spec, data, {}, mid=mid, confirm=asked)
        if not outcome.result.ok:
            return await self._failed(request, spec, outcome.result, data)
        return await self._saved(
            request,
            _showing(spec, data.start_date, prefs.week_start),
            outcome.result,
            instance=data.occurrence if mid is not None else "",
        )

    async def _with_defaults(self, request: web.Request, data: EventInput, form: Any) -> EventInput:
        """A new event posted with times only (the drag that creates): the default calendar and
        alert the editor would have offered."""
        info, mailbox_id = self._mailbox(request)
        zone = request_zone(request)
        day = data.start_date or utc_now().astimezone(zone).date()

        def read(session: Any) -> EventInput:
            return new_event_input(
                session, mailbox_id, info.user_id, zone, day, start_time=None, all_day=data.all_day
            )

        base = await self.dbwork.read(read, key=info.id_hash)
        data.calendar_fid = base.calendar_fid
        if "alert" not in form:
            data.alert = base.alert
        return data

    async def _json_result(
        self, request: web.Request, result: WriteResult, occurrence: str, *, deleted: bool = False
    ) -> web.Response:
        """The answer of a gesture (drag, quick create, undo): JSON, the status says what happened
        (see the module docstring). A saved event comes back with its new key and version."""
        if result.status == "confirm":
            body: dict[str, Any] = {
                "status": "confirm",
                "invitees": result.invitees,
                "kind": result.kind,
            }
            return web.json_response(body, status=428)
        if not result.ok:
            code = {"conflict": 409, "not-found": 404, "refused": 422}.get(result.status, 422)
            return web.json_response(
                {"status": result.status, "message": result.message}, status=code
            )
        body = {"status": "saved", "notes": list(result.notes)}
        if result.mid is not None and not deleted:
            info, mailbox_id = self._mailbox(request)
            zone = request_zone(request)
            mid = result.mid

            def read(session: Any) -> EventDetail | None:
                return event_detail(session, mailbox_id, info.user_id, mid, occurrence, zone)

            detail = await self.dbwork.read(read, key=info.id_hash)
            body["mid"] = mid
            body["key"] = event_key(mid, occurrence)
            body["change"] = detail.change_number if detail is not None else 0
        return web.json_response(body)

    async def post_event_new(self, request: web.Request) -> web.Response:
        return await self._submit(request, None)

    async def post_event(self, request: web.Request) -> web.Response:
        mid = request.match_info["mid"]
        if not is_number(mid):
            raise web.HTTPNotFound
        return await self._submit(request, int(mid))

    async def post_event_delete(self, request: web.Request) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        zone = request_zone(request)
        mid = request.match_info["mid"]
        if not is_number(mid):
            raise web.HTTPNotFound
        form = await request.post()
        spec = _spec_of(
            {key: text_of(form, key) for key in ("view", "date", "q") if text_of(form, key)},
            utc_now().astimezone(zone).date(),
        )
        scope = "this" if text_of(form, "scope") == "this" else "all"
        instance = text_of(form, "occ")
        result: WriteResult = await self.dbwork.write(
            delete_event,
            mailbox_id,
            info.user_id,
            int(mid),
            change_number=int_of(text_of(form, "change_number")),
            scope=scope,
            occurrence=instance,
            viewer=zone,
            send_update=text_of(form, "send_update") == "1",
            key=info.id_hash,
        )
        if _wants_json(request):
            return await self._json_result(request, result, instance, deleted=True)
        if result.ok:
            return await self._saved(request, spec, result, deleted=True)
        stand_in = EventInput(change_number=0, occurrence=instance)
        return await self._failed(request, spec, replace(result, mid=int(mid)), stand_in)

    # -- drag: move and resize ---------------------------------------------------------------

    async def _gesture(self, request: web.Request, *, moving: bool) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        zone, prefs = request_zone(request), request_prefs(request)
        mid = request.match_info["mid"]
        if not is_number(mid):
            raise web.HTTPNotFound
        form = await request.post()
        instance = text_of(form, "occ")
        if split_event_key(event_key(int(mid), instance)) is None:
            raise web.HTTPNotFound
        day = date_of(text_of(form, "start_date" if moving else "end_date"))
        clock_text = text_of(form, "start_time" if moving else "end_time")
        clock = time_of(clock_text) if clock_text else (time(0) if moving else None)
        if day is None or clock is None or not day_in_range(day):
            return web.json_response(
                {"status": "invalid", "message": "Say the day and the time."}, status=422
            )
        wanted = datetime.combine(day, clock)
        result: WriteResult = await self.dbwork.write(
            reschedule,
            mailbox_id,
            info.user_id,
            int(mid),
            change_number=int_of(text_of(form, "change_number")),
            occurrence=instance,
            viewer=zone,
            week_start=prefs.week_start,
            clock=prefs.clock,
            send_update=text_of(form, "send_update") == "1",
            new_start=wanted if moving else None,
            new_end=None if moving else wanted,
            key=info.id_hash,
        )
        return await self._json_result(request, result, instance)

    async def post_event_move(self, request: web.Request) -> web.Response:
        return await self._gesture(request, moving=True)

    async def post_event_resize(self, request: web.Request) -> web.Response:
        return await self._gesture(request, moving=False)

    # -- people to invite ------------------------------------------------------------------------

    async def get_invitees(self, request: web.Request) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        needle = request.query.get("invitee_add", "").strip()
        # the last address being typed, not the whole list
        needle = needle.replace(";", ",").rsplit(",", 1)[-1].strip()[:100]
        found = await self.dbwork.read(invitee_suggestions, mailbox_id, needle, key=info.id_hash)
        return html_response(invitee_options(found))

    # -- answering an invitation -------------------------------------------------------------------

    async def post_invitation_answer(self, request: web.Request) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        mid = request.match_info["mid"]
        if not is_number(mid):
            raise web.HTTPNotFound
        form = await request.post()
        instance = text_of(form, "occ") if text_of(form, "scope") == "this" else ""
        if split_event_key(event_key(int(mid), instance)) is None:
            raise web.HTTPNotFound
        result: AnswerResult = await self.dbwork.write(
            answer_meeting,
            mailbox_id,
            int(mid),
            text_of(form, "response"),
            send_reply=text_of(form, "send_reply") != "0",
            comment=text_of(form, "comment")[:500],
            instance=instance,
            key=info.id_hash,
        )
        if result.status == "not-found":
            raise web.HTTPNotFound
        if result.ok:
            if is_htmx(request):
                return web.Response(status=204, headers={"HX-Trigger": "invitation-answered"})
            return redirect(request, "/calendar")
        if is_htmx(request):
            return html_response(p(".form-error", role="alert")[result.message], status=422)
        zone = request_zone(request)
        spec = _spec_of({}, utc_now().astimezone(zone).date())
        ctx, _ = await self._context(request, spec)
        ctx = replace(ctx, panel=message_panel(result.message, ctx, title="Invitation"))
        return self._page(request, ctx, status=422)

    # -- calendars -------------------------------------------------------------------------------

    async def _after_calendar_form(
        self, request: web.Request, params: dict[str, str]
    ) -> web.Response:
        zone = request_zone(request)
        spec = _spec_of(params, utc_now().astimezone(zone).date())
        url = page_url(spec.view, spec.day, query=spec.query, event=params.get("event", ""))
        if wants_fragment(request):
            ctx, _ = await self._context(request, spec, selected=params.get("event", ""))
            return self._page(request, ctx)
        return redirect(request, url)

    async def _calendar_error(
        self, request: web.Request, params: dict[str, str], form_state: str, error: str
    ) -> web.Response:
        zone = request_zone(request)
        spec = _spec_of(params, utc_now().astimezone(zone).date())
        ctx, _ = await self._context(request, spec, sidebar_form=form_state, sidebar_error=error)
        return self._page(request, ctx, status=422)

    async def post_calendar_create(self, request: web.Request) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        form = await request.post()
        params = _return_params(form)
        result: CalendarResult = await self.dbwork.write(
            create_calendar,
            mailbox_id,
            info.user_id,
            text_of(form, "name"),
            text_of(form, "colour"),
            key=info.id_hash,
        )
        if not result.ok:
            return await self._calendar_error(request, params, "new", result.error)
        return await self._after_calendar_form(request, params)

    @staticmethod
    def _fid(request: web.Request) -> int:
        raw = request.match_info["fid"]
        if not is_number(raw):
            raise web.HTTPNotFound
        return int(raw)

    async def get_calendar_check(self, request: web.Request) -> web.Response:
        """The rename form's check: is the calendar folder still the version the form holds."""
        info, mailbox_id = self._mailbox(request)
        fid = self._fid(request)
        current = await self.dbwork.read(calendar_change_number, mailbox_id, fid, key=info.id_hash)
        return version_check_response(current, held_version_of(request))

    async def post_calendar_edit(self, request: web.Request) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        fid = self._fid(request)
        form = await request.post()
        params = _return_params(form)

        def edit(session: Any) -> CalendarResult:
            result = rename_calendar(session, mailbox_id, fid, text_of(form, "name"))
            if result.ok and text_of(form, "colour"):
                result = set_colour(session, mailbox_id, info.user_id, fid, text_of(form, "colour"))
            return result

        result: CalendarResult = await self.dbwork.write(edit, key=info.id_hash)
        if result.fid is None and result.error:
            raise web.HTTPNotFound
        if not result.ok:
            return await self._calendar_error(request, params, f"edit:{fid}", result.error)
        return await self._after_calendar_form(request, params)

    async def post_calendar_visibility(self, request: web.Request) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        fid = self._fid(request)
        form = await request.post()
        result: CalendarResult = await self.dbwork.write(
            set_visible,
            mailbox_id,
            info.user_id,
            fid,
            text_of(form, "visible") != "0",
            key=info.id_hash,
        )
        if result.fid is None:
            raise web.HTTPNotFound
        return await self._after_calendar_form(request, _return_params(form))

    async def _calendar_of(self, request: web.Request, fid: int) -> tuple[CalendarInfo, int]:
        info, mailbox_id = self._mailbox(request)

        def read(session: Any) -> tuple[CalendarInfo | None, int]:
            found = next(
                (c for c in calendars_of(session, mailbox_id, info.user_id) if c.fid == fid), None
            )
            return found, event_count(session, mailbox_id, fid)

        found, count = await self.dbwork.read(read, key=info.id_hash)
        if found is None:
            raise web.HTTPNotFound
        return found, count

    async def get_calendar_delete(self, request: web.Request) -> web.Response:
        fid = self._fid(request)
        calendar, count = await self._calendar_of(request, fid)
        zone = request_zone(request)
        spec = _spec_of(_query_of(request), utc_now().astimezone(zone).date())
        ctx, _ = await self._context(request, spec)
        return self._page(request, ctx, overlay=delete_calendar_dialog(calendar, count, ctx))

    async def post_calendar_delete(self, request: web.Request) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        fid = self._fid(request)
        form = await request.post()
        params = _return_params(form)
        calendar, count = await self._calendar_of(request, fid)
        result: CalendarResult = await self.dbwork.write(
            delete_calendar, mailbox_id, info.user_id, fid, key=info.id_hash
        )
        if result.error:
            zone = request_zone(request)
            spec = _spec_of(params, utc_now().astimezone(zone).date())
            ctx, _ = await self._context(request, spec)
            dialog = delete_calendar_dialog(calendar, count, ctx, error=result.error)
            return self._page(request, ctx, status=409, overlay=dialog)
        return await self._after_calendar_form(request, params)

    # -- settings --------------------------------------------------------------------------------

    async def _settings_page(
        self, request: web.Request, section: str, *, error: str = "", status: int = 200
    ) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        zone, prefs = request_zone(request), request_prefs(request)
        spec = _spec_of({}, utc_now().astimezone(zone).date())

        def read(session: Any) -> tuple[list[CalendarInfo], dict[str, str]]:
            return (
                calendars_of(session, mailbox_id, info.user_id),
                get_prefs(session, info.user_id, "calendar."),
            )

        ctx, (calendars, stored) = await self._context(request, spec, needs=read)
        alert = stored.get(DEFAULT_ALERT_PREF, "none")
        content = settings_content(
            section,
            week_start=prefs.week_start,
            clock=prefs.clock,
            timezone=zone.key,
            calendars=calendars,
            default_calendar=default_calendar(calendars, stored).fid if calendars else 0,
            default_alert=alert_of(alert),
            csrf_token=info.csrf_token,
            error=error,
        )
        overlay = settings_overlay(section, content, close_href=ctx.url)
        return self._page(request, ctx, status=status, overlay=overlay)

    async def get_settings(self, request: web.Request) -> web.Response:
        section = request.query.get("section", "appearance")
        return await self._settings_page(
            request, section if section in ("appearance", "formats", "events") else "appearance"
        )

    async def post_settings(self, request: web.Request) -> web.Response:
        info, mailbox_id = self._mailbox(request)
        form = await request.post()
        section = text_of(form, "section")
        problem = ""

        def save(session: Any) -> str:
            if section == "appearance":
                value = text_of(form, "week_start")
                offered = week_start_choices(request_prefs(request).week_start)
                if value not in {str(day) for day in offered}:
                    return "Choose Sunday, Monday or Saturday."
                set_pref(session, info.user_id, WEEK_START_KEY, value)
            elif section == "formats":
                clock, name = text_of(form, "clock"), text_of(form, "timezone")
                if clock not in CLOCKS:
                    return "Choose a 12-hour or a 24-hour clock."
                if zone_named(name) is None:
                    return "That time zone is not known."
                set_pref(session, info.user_id, CLOCK_KEY, clock)
                set_pref(session, info.user_id, TIMEZONE_KEY, name)
            elif section == "events":
                alert, default = text_of(form, "default_alert"), text_of(form, "default_calendar")
                if alert != "none" and not (
                    is_number(alert, max_len=6) and int(alert) in ALERT_CHOICES
                ):
                    return "Choose one of the alerts."
                if (
                    default
                    and is_number(default)
                    and any(
                        str(c.fid) == default
                        for c in calendars_of(session, mailbox_id, info.user_id)
                    )
                ):
                    set_pref(session, info.user_id, DEFAULT_CALENDAR_PREF, default)
                elif default:
                    return "Choose one of your calendars."
                if alert == "none":
                    delete_pref(session, info.user_id, DEFAULT_ALERT_PREF)
                else:
                    set_pref(session, info.user_id, DEFAULT_ALERT_PREF, alert)
            else:
                return "Unknown section."
            return ""

        problem = await self.dbwork.write(save, key=info.id_hash)
        if problem:
            return await self._settings_page(
                request,
                section if section in ("appearance", "formats", "events") else "appearance",
                error=problem,
                status=422,
            )
        return redirect(request, f"/calendar/settings?section={section}")

    # -- the table -------------------------------------------------------------------------------

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get("/calendar", self.get_calendar),
            web.get("/calendar/event/new", self.get_event_new),
            web.post("/calendar/event/new", self.post_event_new),
            web.get("/calendar/event/{mid}", self.get_event),
            web.post("/calendar/event/{mid}", self.post_event),
            web.get("/calendar/event/{mid}/edit", self.get_event_edit),
            web.get("/calendar/event/{mid}/check", self.get_event_check),
            web.get("/calendar/event/{mid}/delete", self.get_event_delete),
            web.post("/calendar/event/{mid}/delete", self.post_event_delete),
            web.post("/calendar/event/{mid}/move", self.post_event_move),
            web.post("/calendar/event/{mid}/resize", self.post_event_resize),
            web.get("/calendar/invitees", self.get_invitees),
            web.post("/calendar/invitations/{mid}/answer", self.post_invitation_answer),
            web.post("/calendar/calendars", self.post_calendar_create),
            web.post("/calendar/calendars/{fid}", self.post_calendar_edit),
            web.get("/calendar/calendars/{fid}/check", self.get_calendar_check),
            web.post("/calendar/calendars/{fid}/visibility", self.post_calendar_visibility),
            web.get("/calendar/calendars/{fid}/delete", self.get_calendar_delete),
            web.post("/calendar/calendars/{fid}/delete", self.post_calendar_delete),
            web.get("/calendar/settings", self.get_settings),
            web.post("/calendar/settings", self.post_settings),
        ]


_GONE = "This event was deleted elsewhere."


def _showing(spec: ViewSpec, day: date | None, week_start: int) -> ViewSpec:
    """The page to show after a save: the one it came from, moved to the event's day when that
    day is not on it."""
    if day is None or spec.query:
        return replace(spec, query="") if spec.query else spec
    first, after = spec.days(week_start)
    return spec if first <= day < after else replace(spec, day=day)


def routes(context: AppContext) -> list[web.RouteDef]:
    return CalendarRoutes(context).routes()
