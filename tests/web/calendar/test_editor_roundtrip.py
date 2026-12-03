"""Saving what the editor showed changes nothing (a no-op edit must not mail).

The editor posts a title and a location on ONE line (a browser strips line breaks from an
``<input type=text>``, and the server collapses whitespace), and the notes with their lines ends
normalised. A Mac or a phone may have stored them otherwise -- a location with a line break, a title
with a double space, notes with CRLF -- so the editor's own starting values must be read the same
way, or every save "changes" them: an alert-only edit of a meeting asks "Send update to N
invitees?" and, on Send, rewrites the location and mails a REQUEST."""

from __future__ import annotations

from datetime import date, time

import pytest

from pyexchangeserver.meetings import SCALAR_LOCATION_KEY
from pyexchangeserver.store import Mailbox, session_scope, update_item
from pyexchangeserver.web.apps.calendar.model import InviteeInput, event_item
from pyexchangeserver.web.apps.calendar.writes import apply_changes, create_event, location_changes

from ..harness import WebFactory
from ..helpers import parse
from .imip import queued
from .support import LONDON, CalendarWeb, calendar_web, default_fid, stored, timed

LOCATION = "Apple Park\n1 Apple Park Way, Cupertino"


def browser_fields(markup: str) -> list[tuple[str, str]]:
    """The editor's form as a browser submits it (text inputs lose their line breaks, a textarea
    sends CRLF line ends)."""
    root = parse(markup)
    (form,) = root.xpath("//form[contains(@class, 'event-form')]")
    fields: list[tuple[str, str]] = []
    for element in form.xpath(".//input | .//select | .//textarea"):
        name = element.get("name")
        if not name:
            continue
        if element.tag == "input":
            kind = (element.get("type") or "text").lower()
            if kind in ("checkbox", "radio") and element.get("checked") is None:
                continue
            value = element.get("value") or ""
            if kind in ("text", "hidden", "search"):
                value = value.replace("\r", "").replace("\n", "")
            fields.append((name, value))
        elif element.tag == "select":
            chosen = element.xpath("./option[@selected]") or element.xpath("./option")
            fields.append((name, chosen[0].get("value") or ""))
        else:
            fields.append((name, (element.text or "").replace("\n", "\r\n")))
    return fields


async def meeting_as_a_mac_stored_it(
    cal: CalendarWeb, *, subject: str = "Weekly sync", location: str = "", notes: str = ""
) -> int:
    """An organizer's meeting with one guest, whose title, location and notes are then rewritten
    the way a client that does not collapse whitespace writes them."""
    with session_scope(cal.harness.factory) as session:
        fid = default_fid(session, cal.account)
        mailbox = session.get(Mailbox, cal.account.mailbox_id)
        assert mailbox is not None
        data = timed("Weekly sync", date(2026, 10, 27), time(9), time(10), fid=fid)
        data.invitees = (InviteeInput("ann@example.invalid", "Ann"),)
        data.send_update = True
        result = create_event(session, mailbox, data, viewer=LONDON, week_start=0)
        assert result.ok and result.mid is not None
        mid = result.mid
    with session_scope(cal.harness.factory) as session:
        item = event_item(session, cal.account.mailbox_id, mid)
        assert item is not None
        if location:
            apply_changes(item, location_changes(location, None))
        update_item(
            session,
            item,
            subject=subject,
            **({"body": notes, "native_body_type": 1} if notes else {}),
        )
    return mid


async def the_editors_fields(cal: CalendarWeb, mid: int, **changes: str) -> list[tuple[str, str]]:
    editor = await cal.get(f"/calendar/event/{mid}/edit")
    assert editor.status == 200
    fields = [(k, v) for k, v in browser_fields(await editor.text()) if k not in changes]
    return [*fields, *changes.items()]


@pytest.mark.parametrize(
    ("subject", "location", "notes"),
    [
        ("Weekly sync", LOCATION, ""),
        ("Weekly  sync", "Room 1", ""),
        (" Weekly sync ", "Room 1", ""),
        ("Weekly sync", "Room 1", "Agenda\r\n\r\n- one\r\n- two\r\n"),
        ("Weekly sync", "Room\t1", "Agenda\rtwo"),
    ],
    ids=["multi-line-location", "double-space-title", "padded-title", "crlf-notes", "tab-and-cr"],
)
async def test_an_alert_only_edit_of_a_meeting_asks_nothing_and_rewrites_nothing(
    make_web: WebFactory, subject: str, location: str, notes: str
) -> None:
    cal = await calendar_web(make_web)
    mid = await meeting_as_a_mac_stored_it(cal, subject=subject, location=location, notes=notes)
    before = stored(cal.harness.factory, cal.account, mid)
    fields = await the_editors_fields(cal, mid, alert="15")  # the one change the person made
    response = await cal.post(f"/calendar/event/{mid}", fields)
    assert "Send update to" not in await response.text()
    assert response.status == 303
    after = stored(cal.harness.factory, cal.account, mid)
    assert after["subject"] == before["subject"]
    assert after["body"] == before["body"]
    assert after.get(SCALAR_LOCATION_KEY) == before.get(SCALAR_LOCATION_KEY)
    assert after["eas:Calendar:Reminder"] == "15"  # and the change itself was saved


async def test_saying_send_to_an_alert_only_edit_mails_nobody_and_keeps_the_location(
    make_web: WebFactory,
) -> None:
    cal = await calendar_web(make_web)
    mid = await meeting_as_a_mac_stored_it(cal, location=LOCATION)
    sent_before = len(queued(cal.harness.factory))
    fields = await the_editors_fields(cal, mid, alert="15", send_update="1")
    await cal.post(f"/calendar/event/{mid}", fields)
    after = stored(cal.harness.factory, cal.account, mid)
    assert after.get(SCALAR_LOCATION_KEY) == LOCATION
    assert queued(cal.harness.factory)[sent_before:] == []


async def test_the_editor_shows_a_stored_line_break_as_a_space(make_web: WebFactory) -> None:
    cal = await calendar_web(make_web)
    mid = await meeting_as_a_mac_stored_it(cal, subject="Weekly  sync", location=LOCATION)
    fields = dict(await the_editors_fields(cal, mid))
    assert fields["location"] == "Apple Park 1 Apple Park Way, Cupertino"
    assert fields["title"] == "Weekly sync"


async def test_a_real_change_of_the_location_still_asks_and_is_saved(make_web: WebFactory) -> None:
    cal = await calendar_web(make_web)
    mid = await meeting_as_a_mac_stored_it(cal, location=LOCATION)
    fields = await the_editors_fields(cal, mid, location="Infinite Loop")
    asked = await cal.post(f"/calendar/event/{mid}", fields)
    assert "Send update to 1 invitee?" in await asked.text()
    assert stored(cal.harness.factory, cal.account, mid).get(SCALAR_LOCATION_KEY) == LOCATION
    sent = await cal.post(f"/calendar/event/{mid}", [*fields, ("send_update", "1")])
    assert sent.status == 303
    assert stored(cal.harness.factory, cal.account, mid).get(SCALAR_LOCATION_KEY) == "Infinite Loop"
