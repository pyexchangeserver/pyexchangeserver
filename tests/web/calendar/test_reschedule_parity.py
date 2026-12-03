"""Parity for the Calendar writes ``test_parity`` reaches only through
``create_event`` / ``update_event``: the editor's own entry points (``submit_new``,
``submit_edit``), the drag (``reschedule``: move and resize) and the calendar-folder writes
(rename, delete).

Reference client: the Mac over EWS (CreateItem / UpdateItem of ``t:CalendarItem``; UpdateFolder /
DeleteFolder for a calendar). The same start twice, the same change once through the web function
and once through EWS, the stored bags and folder rows compared; the server-made values and the
Mac-only ones (``test_parity``'s ``SERVER_MADE``, ``MAC_ONLY``, ``ews:xprop:``) are left out.

``set_colour`` and ``set_visible`` write only the web's own preference rows (Exchange stores no
calendar colour or visibility, ``calendars.py``), so there is no EWS/EAS counterpart; they are in
``test_parity_coverage.WEB_OWN_STATE`` and tested in ``test_calendars.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, datetime, time
from pathlib import Path

import pytest_asyncio
from sqlalchemy import select

from apple_clients import iphone_eas, mac_ews
from inprocess_server import Account, InProcessServer
from pyexchangeserver.store import Folder, Item, session_scope
from pyexchangeserver.web.apps.calendar.calendars import (
    create_calendar,
    delete_calendar,
    rename_calendar,
)
from pyexchangeserver.web.apps.calendar.model import event_detail
from pyexchangeserver.web.apps.calendar.writes import reschedule, submit_edit, submit_new
from scenarios.devices import DEFAULT_ADDRESS, IPhone, Mac

from .test_parity import LONDON, Parity, comparable, macs_fields, web_event


@pytest_asyncio.fixture
async def parity(tmp_path: Path) -> AsyncIterator[Parity]:
    """``test_parity``'s world: one server, the iPhone, the Mac and the web write layer."""
    async with InProcessServer(tmp_path / "server", [Account(DEFAULT_ADDRESS)], web=True) as server:
        iphone = IPhone(iphone_eas(server, DEFAULT_ADDRESS))
        await iphone.bring_up()
        yield Parity(server, iphone, Mac(mac_ews(server, DEFAULT_ADDRESS)))


def _same(parity: Parity, web_title: str = "From the web") -> dict[str, str]:
    mac, web = comparable(parity.bag("From the Mac")), comparable(parity.bag(web_title))
    mac.pop("subject"), web.pop("subject")
    assert web == mac
    return web


async def _both_events(parity: Parity) -> int:
    """The Mac's event and the web's twin of it (22 October 2026, 15:00-15:30 London)."""
    await parity.mac.create("CalendarItem", macs_fields("From the Mac"))
    return parity.web_create(web_event("From the web", parity.calendar))


async def _mac_update(parity: Parity, **fields: str) -> None:
    macs = await parity.mac.item("calendar", "From the Mac")
    done = await parity.mac.ews.update_item(macs.item_id, fields)
    assert done[0].get("ResponseClass") == "Success"


def _web_reschedule(
    parity: Parity,
    mid: int,
    *,
    new_start: datetime | None = None,
    new_end: datetime | None = None,
) -> None:
    with session_scope(parity.server.factory) as session:
        detail = event_detail(session, parity.mailbox_id, parity.user_id, mid, "", LONDON)
        assert detail is not None
        result = reschedule(
            session,
            parity.mailbox_id,
            parity.user_id,
            mid,
            change_number=detail.form.change_number,
            occurrence="",
            viewer=LONDON,
            week_start=1,
            new_start=new_start,
            new_end=new_end,
        )
        assert result.ok, result


async def test_a_dragged_move_is_stored_as_the_macs_new_start_and_end(parity: Parity) -> None:
    mid = await _both_events(parity)
    # dragged to 21 October, 09:00 London (BST): the 30 minutes stay
    _web_reschedule(parity, mid, new_start=datetime(2026, 10, 21, 9, 0))
    await _mac_update(
        parity, **{"calendar:Start": "2026-10-21T08:00:00Z", "calendar:End": "2026-10-21T08:30:00Z"}
    )
    assert _same(parity)["eas:Calendar:StartTime"] == "20261021T080000Z"
    assert _same(parity)["eas:Calendar:EndTime"] == "20261021T083000Z"
    # the phone reads both with the same times
    seen = {i.subject: i for i in (await parity.iphone.sync("Calendar")).added}
    for tag in ("StartTime", "EndTime"):
        assert seen["From the web"].get(tag) == seen["From the Mac"].get(tag), tag


async def test_a_dragged_resize_is_stored_as_the_macs_new_end(parity: Parity) -> None:
    mid = await _both_events(parity)
    _web_reschedule(parity, mid, new_end=datetime(2026, 10, 22, 16, 45))  # 16:45 London = 15:45Z
    await _mac_update(parity, **{"calendar:End": "2026-10-22T15:45:00Z"})
    stored = _same(parity)
    assert (stored["eas:Calendar:StartTime"], stored["eas:Calendar:EndTime"]) == (
        "20261022T140000Z",
        "20261022T154500Z",
    )


async def test_the_editors_save_of_a_new_event_is_the_macs_create_item(parity: Parity) -> None:
    await parity.mac.create("CalendarItem", macs_fields("From the Mac"))
    with session_scope(parity.server.factory) as session:
        outcome = submit_new(
            session,
            parity.mailbox_id,
            parity.user_id,
            web_event("From the web", parity.calendar),
            viewer=LONDON,
            week_start=1,
            clock="12",
        )
    assert outcome.errors is None and outcome.result is not None and outcome.result.ok
    assert _same(parity)["eas:Calendar:StartTime"] == "20261022T140000Z"
    # a form with a field wrong writes nothing, and says which
    with session_scope(parity.server.factory) as session:
        refused = submit_new(
            session,
            parity.mailbox_id,
            parity.user_id,
            web_event("Nowhere", 987654),  # a calendar this mailbox does not have
            viewer=LONDON,
            week_start=1,
            clock="12",
        )
    assert refused.result is None and refused.errors and "calendar" in refused.errors


async def test_the_editors_save_of_an_edit_is_the_macs_update_item(parity: Parity) -> None:
    mid = await _both_events(parity)
    with session_scope(parity.server.factory) as session:
        detail = event_detail(session, parity.mailbox_id, parity.user_id, mid, "", LONDON)
        assert detail is not None
        form = detail.form
        form.start_date, form.start_time = date(2026, 10, 23), time(11, 0)
        form.end_date, form.end_time = date(2026, 10, 23), time(12, 15)
        outcome = submit_edit(
            session,
            parity.mailbox_id,
            parity.user_id,
            mid,
            form,
            viewer=LONDON,
            week_start=1,
            clock="12",
        )
    assert outcome.errors is None and outcome.result is not None and outcome.result.ok
    await _mac_update(
        parity, **{"calendar:Start": "2026-10-23T10:00:00Z", "calendar:End": "2026-10-23T11:15:00Z"}
    )
    assert _same(parity)["eas:Calendar:StartTime"] == "20261023T100000Z"


def _calendar_rows(parity: Parity) -> dict[str, tuple[str, int | None, str | None]]:
    with session_scope(parity.server.factory) as session:
        return {
            f.display_name: (f.folder_class, f.parent_fid, f.special_role)
            for f in session.scalars(
                select(Folder).where(
                    Folder.mailbox_id == parity.mailbox_id, Folder.display_name.like("% cal")
                )
            )
        }


async def test_a_renamed_calendar_is_the_calendar_an_update_folder_renames(parity: Parity) -> None:
    await parity.mac.ews.create_folder("msgfolderroot", "Mac cal", "IPF.Appointment")
    with session_scope(parity.server.factory) as session:
        made = create_calendar(session, parity.mailbox_id, parity.user_id, "Web cal", "blue")
        assert made.fid is not None
    with session_scope(parity.server.factory) as session:
        assert rename_calendar(session, parity.mailbox_id, made.fid, "Web renamed cal").ok
    mac_id = await parity.mac.folder("Mac cal")
    done = await parity.mac.ews.update_folder(mac_id, display_name="Mac renamed cal")
    assert done[0].get("ResponseClass") == "Success"
    rows = _calendar_rows(parity)
    assert rows["Web renamed cal"] == rows["Mac renamed cal"]
    # a name a sibling has is refused by both
    with session_scope(parity.server.factory) as session:
        assert not rename_calendar(session, parity.mailbox_id, made.fid, "mac RENAMED cal").ok
    clash = await parity.mac.ews.update_folder(
        await parity.mac.folder("Mac renamed cal"), display_name="Web renamed cal"
    )
    assert clash[0].get("ResponseClass") == "Error"
    await parity.iphone.refresh_folders()
    assert {"Web renamed cal", "Mac renamed cal"} <= set(parity.iphone.folders)


async def test_a_deleted_calendar_goes_as_a_delete_folder_takes_it(parity: Parity) -> None:
    await parity.mac.ews.create_folder("msgfolderroot", "Mac cal", "IPF.Appointment")
    with session_scope(parity.server.factory) as session:
        made = create_calendar(session, parity.mailbox_id, parity.user_id, "Web cal", "blue")
        assert made.fid is not None
    parity.web_create(web_event("Doomed", made.fid))
    await parity.iphone.refresh_folders()
    with session_scope(parity.server.factory) as session:
        assert delete_calendar(session, parity.mailbox_id, parity.user_id, made.fid).ok
    done = await parity.mac.ews.delete_folder(await parity.mac.folder("Mac cal"))
    assert done[0].get("ResponseClass") == "Success"
    assert _calendar_rows(parity) == {}
    with session_scope(parity.server.factory) as session:
        assert not session.scalars(select(Folder).where(Folder.display_name.like("% cal"))).all()
        assert session.scalar(select(Item.id).where(Item.subject == "Doomed")) is None
    await parity.iphone.refresh_folders()
    assert not {"Web cal", "Mac cal"} & set(parity.iphone.folders)
    # the default calendar refuses, as a distinguished folder does over EWS
    with session_scope(parity.server.factory) as session:
        refused = delete_calendar(session, parity.mailbox_id, parity.user_id, parity.calendar)
    assert not refused.ok
    over_ews = await parity.mac.ews.delete_folder("calendar")
    assert over_ews[0].get("ResponseClass") == "Error"
