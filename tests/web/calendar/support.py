"""Helpers of the Calendar tests: accounts, events made through the web's own write layer."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient
from lxml import html as lxml_html
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.meetings import make_meeting
from pyexchangeserver.store import (
    Mailbox,
    Recipient,
    RecipientType,
    create_user,
    session_scope,
)
from pyexchangeserver.web.apps.calendar.model import EventInput, calendars_of, event_item
from pyexchangeserver.web.apps.calendar.repeat import RepeatInput
from pyexchangeserver.web.apps.calendar.writes import create_event
from pyexchangeserver.web.core.prefs import set_pref

from ..harness import ORIGIN, WebFactory, WebHarness
from ..helpers import parse

LONDON = ZoneInfo("Europe/London")
AUCKLAND = ZoneInfo("Pacific/Auckland")


@dataclass(frozen=True)
class Account:
    user_id: int
    mailbox_id: int
    address: str


def default_fid(session: Session, account: Account) -> int:
    return next(
        c.fid for c in calendars_of(session, account.mailbox_id, account.user_id) if c.is_default
    )


def timed(
    title: str,
    day: date,
    start: time,
    end: time,
    *,
    fid: int,
    zone: str = "Europe/London",
    repeat: RepeatInput | None = None,
    location: str = "",
    alert: int | None = None,
    notes: str = "",
    busy: int = 2,
) -> EventInput:
    return EventInput(
        title=title,
        location=location,
        calendar_fid=fid,
        start_date=day,
        start_time=start,
        end_date=day,
        end_time=end,
        zone=zone,
        repeat=repeat or RepeatInput(),
        alert=alert,
        busy=busy,
        notes=notes,
    )


def all_day(
    title: str, first: date, last: date, *, fid: int, location: str = "", notes: str = ""
) -> EventInput:
    return EventInput(
        title=title,
        location=location,
        calendar_fid=fid,
        all_day=True,
        start_date=first,
        end_date=last,
        notes=notes,
    )


@dataclass(frozen=True)
class Saved:
    """An event made by :func:`save`."""

    mid: int
    fid: int
    notes: tuple[str, ...]


def save(
    factory: sessionmaker[Session], account: Account, data: EventInput, viewer: ZoneInfo = LONDON
) -> Saved:
    """``create_event`` in its own transaction; the event's mailbox is ``account``'s."""
    with session_scope(factory) as session:
        mailbox = session.get(Mailbox, account.mailbox_id)
        assert mailbox is not None
        result = create_event(session, mailbox, data, viewer=viewer, week_start=0)
        assert result.ok and result.mid is not None and result.fid is not None, result
        return Saved(result.mid, result.fid, result.notes)


# --------------------------------------------------------------------------------------------
# The web app, signed in as alice
# --------------------------------------------------------------------------------------------


@dataclass
class CalendarWeb:
    """A signed-in browser against the web app, and what it needs to post."""

    harness: WebHarness
    account: Account
    token: str

    @property
    def client(self) -> TestClient:
        return self.harness.client

    async def get(self, path: str, *, htmx: bool = False, **headers: str):  # noqa: ANN201
        extra = {"HX-Request": "true", **headers} if htmx else dict(headers)
        return await self.client.get(path, headers=extra, allow_redirects=False)

    async def post(
        self,
        path: str,
        data: dict[str, str] | list[tuple[str, str]] | None = None,
        *,
        htmx: bool = False,
        **headers: str,
    ):  # noqa: ANN201
        sent = {"Origin": ORIGIN, "X-CSRF-Token": self.token, **headers}
        if htmx:
            sent["HX-Request"] = "true"
        return await self.client.post(path, data=data or {}, headers=sent, allow_redirects=False)

    async def page(self, path: str) -> lxml_html.HtmlElement:
        response = await self.get(path)
        assert response.status == 200, (path, response.status)
        return parse(await response.text())


async def calendar_web(
    make_web: WebFactory,
    *,
    zone: str = "Europe/London",
    clock: str = "12",
    week_start: int = 0,
) -> CalendarWeb:
    harness = await make_web()
    assert harness.user is not None
    with session_scope(harness.factory) as session:
        set_pref(session, harness.user.user_id, "timezone", zone)
        set_pref(session, harness.user.user_id, "clock", clock)
        set_pref(session, harness.user.user_id, "week_start", str(week_start))
    account = Account(harness.user.user_id, harness.user.mailbox_id, harness.user.address)
    return CalendarWeb(harness, account, await harness.csrf_token(harness.client))


def by_class(root: lxml_html.HtmlElement, name: str) -> list[lxml_html.HtmlElement]:
    """Every element that has the class ``name``."""
    return root.xpath(f"//*[contains(concat(' ', normalize-space(@class), ' '), ' {name} ')]")


def texts(root: lxml_html.HtmlElement, name: str) -> list[str]:
    """The whitespace-collapsed text of every element with the class ``name``."""
    return [" ".join(element.text_content().split()) for element in by_class(root, name)]


def add_user(factory: sessionmaker[Session], address: str, name: str = "") -> Account:
    """A second user (their mailbox is made with them)."""
    with session_scope(factory) as session:
        user = create_user(session, address, "pw", display_name=name or address.split("@")[0])
        session.flush()
        assert user.mailbox is not None
        return Account(user.id, user.mailbox.id, user.primary_address)


def invite(
    factory: sessionmaker[Session], organizer: Account, mid: int, *attendees: Account
) -> None:
    """Turn an event into the organizer's meeting with these attendees (the shared fan-out the
    phone and the Mac use): their Inboxes get the request and their calendars a tentative copy."""
    with session_scope(factory) as session:
        mailbox = session.get(Mailbox, organizer.mailbox_id)
        assert mailbox is not None
        item = event_item(session, organizer.mailbox_id, mid)
        assert item is not None
        for who in attendees:
            item.recipients.append(
                Recipient(
                    recipient_type=RecipientType.TO,
                    email_address=who.address,
                    display_name=who.address.split("@")[0].title(),
                    attendee_type=1,
                )
            )
        session.flush()
        make_meeting(session, mailbox, item)
        session.flush()


def event_form(fid: int, **fields: str) -> dict[str, str]:
    """The editor's fields as the browser posts them (a timed event on 20 Oct 2026, 9:00-10:00)."""
    base = {
        "title": "Standup",
        "location": "",
        "calendar": str(fid),
        "start_date": "2026-10-20",
        "start_time": "09:00",
        "end_date": "2026-10-20",
        "end_time": "10:00",
        "zone": "Europe/London",
        "repeat": "never",
        "alert": "none",
        "busy": "2",
        "notes": "",
        "scope": "all",
        "view": "week",
        "date": "2026-10-20",
        "change_number": "0",
        "occ": "",
    }
    return {**base, **fields}


def stored(factory: sessionmaker[Session], who: Account, mid: int) -> dict[str, str]:
    """An item's property bag, plus ``subject``, ``body`` and ``change_number`` as rows of it."""
    with session_scope(factory) as session:
        item = event_item(session, who.mailbox_id, mid)
        assert item is not None
        bag = {p.prop_key: p.value_text or "" for p in item.properties}
        bag["subject"] = item.subject
        bag["body"] = item.body or ""
        bag["native_body_type"] = str(item.native_body_type or "")
        bag["change_number"] = str(item.change_number)
        return bag
