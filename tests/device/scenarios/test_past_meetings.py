"""Deleting a meeting that is already over tells nobody.

Catalogue: Calendar, "Organizer: reschedule / add + remove attendee / cancel". Clearing last
week's meetings off the phone is housekeeping, not news: the attendees' copies are history, and a
CANCEL for a meeting that already happened would flag it as cancelled on their calendars. So an
EAS Sync Delete of an organizer meeting that has ended sends no CANCEL (a one-off whose EndTime
has passed; a series with a definite end whose last occurrence has ended; one occurrence that has
run), while the item is still deleted and the occurrence still recorded. A meeting that has not
ended is cancelled as before. (EWS DeleteItem is unchanged: there the client chooses, with
SendMeetingCancellations.)
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from pyexchangeserver import meetings
from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import SECOND_ADDRESS, World, meeting

GMAIL = "sam@gmail.example"
START, END = "20260727T090000Z", "20260727T100000Z"
THIRD_DOTTED = "2026-07-27T09:00:00.000Z"
NEXT_DOTTED = "2026-08-03T09:00:00.000Z"


def clock(monkeypatch: pytest.MonkeyPatch, *moment: int) -> None:
    """Freeze the server's clock at ``datetime(*moment)`` UTC."""
    monkeypatch.setattr(meetings, "_now", lambda: datetime(*moment, tzinfo=UTC))


def _one_off() -> Element:
    return meeting("Planning", START, END, attendees=[SECOND_ADDRESS, GMAIL], location="Boardroom")


def _weekly(*, occurrences: int | None = None, until: str | None = None) -> Element:
    data = meeting(
        "Weekly",
        "20260713T090000Z",
        "20260713T093000Z",
        attendees=[SECOND_ADDRESS, GMAIL],
        weekly=True,
    )
    recurrence = data.find("Recurrence")
    assert recurrence is not None
    if occurrences is not None:
        recurrence.add(Element("Calendar", "Occurrences", text=str(occurrences)))
    if until is not None:
        recurrence.add(Element("Calendar", "Until", text=until))
    return data


def _mail_count(world: World) -> tuple[int, int]:
    """(messages queued for Gmail, messages in user-b's Inbox)."""
    return len(world.relayed()), len(world.inbox(SECOND_ADDRESS))


async def test_c14_deleting_a_meeting_that_has_not_ended_still_cancels(
    world_ab: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    server_id = await world_ab.iphone.add("Calendar", _one_off())
    clock(monkeypatch, 2026, 7, 27, 9, 59)  # a minute before it ends
    await world_ab.iphone.delete("Calendar", server_id)
    assert world_ab.relayed()[-1].method == "CANCEL"
    assert world_ab.inbox(SECOND_ADDRESS)[-1].method == "CANCEL"


async def test_c14_deleting_a_finished_meeting_sends_nothing_but_deletes_it(
    world_ab: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    server_id = await world_ab.iphone.add("Calendar", _one_off())
    clock(monkeypatch, 2026, 7, 27, 10, 1)  # a minute after it ended
    await world_ab.iphone.delete("Calendar", server_id)

    assert _mail_count(world_ab) == (1, 1)  # still only the invitations
    assert (
        await world_ab.mac.items("calendar") == []
    )  # and it IS gone from the organizer's calendar
    # user-b's copy is history: it was not turned into a cancelled meeting.
    pyx_b = await world_ab.others[SECOND_ADDRESS].item("calendar", "Planning")
    assert pyx_b.fields["IsCancelled"] == "false"


async def test_c14_a_finished_series_with_a_definite_end_is_deleted_quietly(
    world_ab: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ended = await world_ab.iphone.add("Calendar", _weekly(until="20260727T090000Z"))
    counted = await world_ab.iphone.add("Calendar", _weekly(occurrences=3))
    clock(monkeypatch, 2026, 8, 20)  # weeks after the last Monday (27 July) of both
    before = _mail_count(world_ab)

    await world_ab.iphone.delete("Calendar", ended)
    await world_ab.iphone.delete("Calendar", counted)

    assert _mail_count(world_ab) == before
    assert await world_ab.mac.items("calendar") == []


async def test_c14_a_series_that_is_still_running_is_cancelled(
    world_ab: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = await world_ab.iphone.add("Calendar", _weekly(until="20260824T090000Z"))
    open_ended = await world_ab.iphone.add("Calendar", _weekly())
    clock(monkeypatch, 2026, 8, 20)  # before the Until; an open-ended series never ends
    before = len(world_ab.relayed())

    await world_ab.iphone.delete("Calendar", running)
    await world_ab.iphone.delete("Calendar", open_ended)

    assert [m.method for m in world_ab.relayed()[before:]] == ["CANCEL", "CANCEL"]


async def test_c14_an_occurrence_that_has_run_is_deleted_quietly_a_future_one_is_cancelled(
    world_ab: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    server_id = await world_ab.iphone.add("Calendar", _weekly())
    clock(monkeypatch, 2026, 7, 28)  # the 27 July occurrence is over, 3 August is not
    before = _mail_count(world_ab)

    await world_ab.iphone.delete("Calendar", server_id, instance_id=THIRD_DOTTED)
    assert _mail_count(world_ab) == before  # no CANCEL...
    mac = await world_ab.mac.item("calendar", "Weekly")  # ...but the exception IS recorded
    assert mac.deleted_occurrences() == ["2026-07-27T09:00:00Z"]

    await world_ab.iphone.delete("Calendar", server_id, instance_id=NEXT_DOTTED)
    cancel = world_ab.relayed()[-1]
    assert cancel.method == "CANCEL"
    assert cancel.line("RECURRENCE-ID:") == "RECURRENCE-ID:20260803T090000Z"


async def test_c14_ews_delete_is_unchanged_the_client_chooses(
    world_ab: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world_ab.iphone.add("Calendar", _one_off())
    clock(monkeypatch, 2026, 8, 20)  # long over
    on_the_mac = await world_ab.mac.item("calendar", "Planning")

    messages = await world_ab.mac.ews.delete_item(
        on_the_mac.item_id, delete_type="HardDelete", send_meeting_cancellations="SendOnlyToAll"
    )

    assert messages[0].get("ResponseClass") == "Success"
    assert world_ab.relayed()[-1].method == "CANCEL"  # the Mac asked for it, so it is sent
