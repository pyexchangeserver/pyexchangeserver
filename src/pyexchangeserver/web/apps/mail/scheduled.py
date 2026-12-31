"""Mail: Send later and the Scheduled view (``docs/send-later.md``).

``POST /mail/compose/schedule``    like Send (the compose form's fields), plus ``when``: the
                                   date and time as ``<input type="datetime-local">``
                                   sends it, in the user's time zone; JSON ``{"ok",
                                   "scheduled": true, "when"}``, or ``422 {"error"}``
``GET  /mail/scheduled``           the user's scheduled messages, over the Inbox (a sheet), with a
                                   Cancel and an Edit button on each (and Dismiss on a failed one)
``POST /mail/scheduled/{id}/cancel``  the message goes back to Drafts; ``303`` to the list
``POST /mail/scheduled/{id}/edit``    the same, and ``303`` to the compose panel on the draft

Every query is by the signed-in session's own mailbox id: nobody sees, cancels or edits another
account's scheduled message, whatever id the request names (an id that is not theirs is a ``404``,
as one that does not exist). The checks that matter at the time of sending are the release's
(:mod:`pyexchangeserver.scheduledsend`), not these.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from aiohttp import web
from htpy import Element, Node, a, button, div, form, h3, input, li, p, span, ul
from sqlalchemy import select
from sqlalchemy.orm import Session

from ....config import Config
from ....scheduledsend import (
    HOOKS,
    MAX_AHEAD,
    PAST_GRACE,
    REFUSALS,
    Held,
    NotScheduledError,
    ScheduleRefusedError,
    cancel,
    hold,
    is_held,
    list_scheduled,
)
from ....store import Folder, Item, Mailbox, OutboundState, SpecialFolder
from ...core.components.icons import icon
from ...core.components.sheet import SheetSection, settings_sheet
from ...core.dates import long_date
from ...core.render import redirect
from ...core.security import CSRF_FIELD
from ...core.sessions import request_prefs, request_zone, session_of
from .actions_routes import parse_id
from .drafts import finalize_for_send, find_draft, message_id_for

if TYPE_CHECKING:
    from .routes import MailRoutes

logger = logging.getLogger(__name__)

#: What ``<input type="datetime-local">`` sends.
LOCAL_FORMAT = "%Y-%m-%dT%H:%M"


def parse_when(text: str, zone: ZoneInfo) -> datetime | None:
    """``datetime-local`` text in the user's zone as UTC; ``None`` for anything else. The local
    time is read in the user's zone (a time in a DST gap is the instant the clock would show it,
    one that occurs twice is its first), never in the server's: UTC is all that is kept."""
    text = text.strip()
    if len(text) < 16 or len(text) > 19:
        return None
    try:
        return datetime.strptime(text[:16], LOCAL_FORMAT).replace(tzinfo=zone).astimezone(UTC)
    except (ValueError, OverflowError):  # (year 9999 in a zone behind UTC does not fit)
        return None


@dataclass(frozen=True, slots=True)
class Scheduled:
    """The outcome of a schedule: ``status`` is ``ok``, ``gone`` (no such draft) or ``invalid``."""

    status: str
    error: str = ""
    due: datetime | None = None


def schedule_draft(
    session: Session,
    mailbox_id: int,
    mid: int,
    due: datetime,
    *,
    compose_id: str = "",
    config: Config | None = None,
    now: datetime | None = None,
) -> Scheduled:
    """Hold the draft ``mid`` of the mailbox until ``due`` (UTC), in the caller's transaction. It is
    given the Message-ID of its ``compose_id``, by which a second press finds it (a retry after an
    answer that was lost) as long as it waits and when it has gone. A draft made on a phone or a Mac
    has one of its own. A message that is held already gets the new time."""
    mailbox = session.get(Mailbox, mailbox_id)
    item = find_draft(session, mailbox_id, mid)
    if item is not None and compose_id:
        item.internet_message_id = message_id_for(session, compose_id, item)
    if item is None:
        item = _find_held(session, mailbox_id, mid)
    if mailbox is None or item is None:
        return Scheduled("gone")
    try:
        hold(session, mailbox, item, due=due, now=now, config=config)
    except ScheduleRefusedError as refused:
        return Scheduled("invalid", REFUSALS.get(refused.code, str(refused)))
    return Scheduled("ok", due=due)


def cancel_scheduled(session: Session, mailbox_id: int, row_id: int) -> tuple[str, int | None]:
    """``(status, mid)`` of a cancel: ``ok`` and the draft's mid, ``sent`` (it went out before
    the cancel), or ``gone`` (not this mailbox's, or not there)."""
    try:
        item = cancel(session, mailbox_id, row_id)
    except NotScheduledError as err:
        return ("sent" if err.sent else "gone"), None
    return "ok", item.mid if item is not None else None


def unhold(session: Session, mailbox_id: int, mid: int, change_number: int | None) -> int | None:
    """Cancel the message ``mid`` that waits for its time, as :func:`cancel_scheduled` does, if it
    is the one the page was told of (``change_number``): it is a draft again. Returns the change
    number the draft has then, for the save that follows. When it has just gone out, or somebody
    else has cancelled or changed it, that is the page's own number, and the save says so."""
    item = _find_held(session, mailbox_id, mid)
    if item is None or item.change_number != change_number:
        return change_number
    waiting = (h for h in list_scheduled(session, mailbox_id) if h.mid == mid)
    row = next((h for h in waiting if h.state == OutboundState.SCHEDULED), None)
    if row is None or cancel_scheduled(session, mailbox_id, row.row_id)[0] != "ok":
        return change_number
    return item.change_number


def _find_held(session: Session, mailbox_id: int, mid: int) -> Item | None:
    """The message ``mid`` if it is held for its time."""
    item = session.scalar(
        select(Item)
        .join(Folder, Folder.id == Item.folder_id)
        .where(
            Item.mailbox_id == mailbox_id,
            Item.mid == mid,
            Folder.special_role == SpecialFolder.OUTBOX.value,
        )
    )
    return item if item is not None and is_held(session, item) else None


def scheduled_list(session: Session, mailbox_id: int) -> list[Held]:
    return list_scheduled(session, mailbox_id)


def has_item(session: Session, mailbox_id: int, mid: int) -> bool:
    return (
        session.scalar(select(Item.id).where(Item.mailbox_id == mailbox_id, Item.mid == mid))
        is not None
    )


# --------------------------------------------------------------------------------------------
# The view
# --------------------------------------------------------------------------------------------


def window_attributes(zone: ZoneInfo, now: datetime) -> tuple[str, str]:
    """The ``min`` and ``max`` of the time picker, in the user's zone (the server decides again)."""
    low = (now - PAST_GRACE).astimezone(zone).strftime(LOCAL_FORMAT)
    high = (now + MAX_AHEAD).astimezone(zone).strftime(LOCAL_FORMAT)
    return low, high


def _row(held: Held, zone: ZoneInfo, clock: str, csrf_token: str) -> Element:
    failed = held.state == "failed"
    when = long_date(held.due, zone, clock=clock)
    recipients = ", ".join(held.recipients) or "no recipients"
    actions: list[Node] = []
    if failed:
        actions.append(
            form(method="post", action=f"/mail/scheduled/{held.row_id}/cancel")[
                input(type="hidden", name=CSRF_FIELD, value=csrf_token),
                button(".button", type="submit")["Dismiss"],
            ]
        )
    else:
        actions.append(
            form(method="post", action=f"/mail/scheduled/{held.row_id}/edit")[
                input(type="hidden", name=CSRF_FIELD, value=csrf_token),
                button(".button", type="submit")[icon("pencil-line", class_="icon-small"), " Edit"],
            ]
        )
        actions.append(
            form(method="post", action=f"/mail/scheduled/{held.row_id}/cancel")[
                input(type="hidden", name=CSRF_FIELD, value=csrf_token),
                button(".button", type="submit")["Cancel sending"],
            ]
        )
    return li(".scheduled-row", {"data-failed": ""} if failed else {})[
        div(".scheduled-main")[
            span(".scheduled-subject")[held.subject or "(no subject)"],
            span(".secondary.scheduled-to")["To: ", recipients],
            span(".secondary.scheduled-when")[
                "Could not be sent (it was due " + when + "): " + held.error
                if failed
                else "Goes out " + when
            ],
        ],
        div(".scheduled-actions")[actions],
    ]


def scheduled_content(
    rows: list[Held], zone: ZoneInfo, clock: str, csrf_token: str, *, note: str = ""
) -> Element:
    """The Scheduled sheet's body."""
    return div(".scheduled")[
        p(".settings-note", role="status")[note] if note else None,
        p(".settings-note")[
            "Messages you chose to send later. Times are in your time zone (",
            zone.key or "UTC",
            "). Each goes out within about a minute of its time.",
        ],
        ul(".scheduled-list")[[_row(held, zone, clock, csrf_token) for held in rows]]
        if rows
        else p(".scheduled-empty")["Nothing is scheduled."],
        h3(".visually-hidden")["Scheduled messages"],
        a(".button", href="/mail")["Back to Mail"],
    ]


# --------------------------------------------------------------------------------------------
# The routes
# --------------------------------------------------------------------------------------------

SCHEDULED_SECTION = SheetSection("scheduled", "Scheduled", "/mail/scheduled", "clock", "orange")


class ScheduledRoutes:
    def __init__(self, pages: MailRoutes) -> None:
        self.pages = pages
        self.dbwork = pages.dbwork
        # the release of a scheduled message (the relay's) finishes a web-composed one as the web's
        # Send does: it imports nothing of the web, so the web teaches it
        HOOKS.web_finalize = finalize_for_send

    async def _sheet(
        self, request: web.Request, *, note: str = "", status: int = 200
    ) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        rows = await self.dbwork.read(scheduled_list, info.mailbox_id, key=info.id_hash)
        content = scheduled_content(
            rows, request_zone(request), request_prefs(request).clock, info.csrf_token, note=note
        )
        sheet = settings_sheet(
            "Scheduled", (SCHEDULED_SECTION,), "scheduled", content, close_href="/mail"
        )
        return await self.pages.overlay_response(request, sheet, None, status=status)

    async def get_list(self, request: web.Request) -> web.Response:
        return await self._sheet(
            request,
            note="Cancelled: it is back in Drafts."
            if request.query.get("cancelled") == "1"
            else "",
        )

    async def _cancel(self, request: web.Request) -> tuple[str, int | None]:
        info = session_of(request)
        assert info.mailbox_id is not None
        row_id = parse_id(request.match_info["id"])
        if row_id is None:
            raise web.HTTPNotFound
        status, mid = await self.dbwork.write(
            cancel_scheduled, info.mailbox_id, row_id, key=info.id_hash
        )
        if status == "gone":
            raise web.HTTPNotFound
        return status, mid

    async def post_cancel(self, request: web.Request) -> web.Response:
        status, _mid = await self._cancel(request)
        if status == "sent":
            return await self._sheet(request, note="It has already been sent.")
        return redirect(request, "/mail/scheduled?cancelled=1")

    async def post_edit(self, request: web.Request) -> web.Response:
        status, mid = await self._cancel(request)
        if status == "sent" or mid is None:
            return await self._sheet(request, note="It has already been sent.")
        return redirect(request, f"/mail/compose?draft={mid}")

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get("/mail/scheduled", self.get_list),
            web.post("/mail/scheduled/{id}/cancel", self.post_cancel),
            web.post("/mail/scheduled/{id}/edit", self.post_edit),
        ]
