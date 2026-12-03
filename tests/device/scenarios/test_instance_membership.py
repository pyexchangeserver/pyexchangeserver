"""The iPhone's MeetingResponse names an occurrence the series really has.

An InstanceId that is not one of the series' occurrences (a second off a real one, a Wednesday on a
Tuesday series, a date at the end of the calendar) is Status 2 ([MS-ASCMD] "nonexistent instance"),
nothing is stored on the calendar copy and no REPLY is mailed, as the Mac (ErrorItemNotFound) and
the web (not found) already say. The occurrences the series does have are still answered: the keys
of an all-day series (floating, midnight) and of a zoned series either side of a clock change.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from pyexchangeserver.store import Item, ItemProperty, session_scope
from scenarios.devices import EasItem, World

ORGANIZER = "pat@example.com"
UID = "instance-membership-f14"


def _ical(dtstart: str, dtend: str, rrule: str, *, all_day: bool = False, tzid: str = "") -> str:
    def at(name: str, local: str) -> str:
        if all_day:
            return f"{name};VALUE=DATE:{local[:8]}"
        return f"{name};TZID={tzid}:{local}" if tzid else f"{name}:{local}Z"

    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "PRODID:-//Test//instance-membership//EN",
            "VERSION:2.0",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            f"UID:{UID}",
            "DTSTAMP:20261013T120000Z",
            at("DTSTART", dtstart),
            at("DTEND", dtend),
            "SUMMARY:Series",
            f"ORGANIZER;CN=Org:mailto:{ORGANIZER}",
            "ATTENDEE;CN=user-a;RSVP=TRUE;PARTSTAT=NEEDS-ACTION:mailto:user-a@example.org",
            f"RRULE:{rrule}",
            "SEQUENCE:0",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )


async def _series_on_the_phone(world: World, ical: str) -> EasItem:
    world.deliver_ical(ical, subject="Series", sender=ORGANIZER, sender_name="Org")
    await world.iphone.sync("Inbox")
    (series,) = await world.iphone.sync("Calendar")
    return series


def _replies(world: World) -> list[str]:
    return [m.ical for m in world.relayed() if m.method == "REPLY"]


def _exceptions(world: World) -> str | None:
    """The stored exceptions of the calendar copy (None: it has none)."""
    with session_scope(world.server.factory) as session:
        return session.scalar(
            select(ItemProperty.value_text)
            .join(Item, Item.id == ItemProperty.item_id)
            .where(
                Item.message_class == "IPM.Appointment",
                ItemProperty.prop_key == "eas:Calendar:_exceptions",
            )
        )


async def _refused(world: World, series: EasItem, instance: str) -> None:
    before = _exceptions(world)
    answer = await world.iphone.respond(
        series.server_id, 1, folder="Calendar", instance_id=instance
    )
    assert answer["Status"] == "2", (instance, answer)
    assert "CalendarId" not in answer
    assert _replies(world) == []  # the organizer was not mailed an answer for a made-up time
    assert _exceptions(world) == before  # and nothing was stored for it


async def test_f14_a_second_off_a_real_occurrence_is_not_an_occurrence(world: World) -> None:
    series = await _series_on_the_phone(
        world, _ical("20261020T100000", "20261020T110000", "FREQ=WEEKLY;COUNT=4;BYDAY=TU")
    )
    for instance in (
        "2026-10-27T10:00:01.000Z",  # a second late
        "2026-10-27T09:59:59.000Z",  # a second early
        "2026-10-28T10:00:00.000Z",  # a Wednesday
        "2026-10-13T10:00:00.000Z",  # before the series began
    ):
        await _refused(world, series, instance)
    # ...and the real ones are still answered
    answer = await world.iphone.respond(
        series.server_id, 1, folder="Calendar", instance_id="2026-10-27T10:00:00.000Z"
    )
    assert answer["Status"] == "1"
    assert len(_replies(world)) == 1


async def test_f14_an_occurrence_after_the_last_one_is_not_an_occurrence(world: World) -> None:
    series = await _series_on_the_phone(
        world, _ical("20261020T100000", "20261020T110000", "FREQ=WEEKLY;COUNT=2;BYDAY=TU")
    )
    await _refused(world, series, "2026-11-03T10:00:00.000Z")


async def test_f14_an_all_day_series_is_answered_on_its_floating_keys(world: World) -> None:
    series = await _series_on_the_phone(
        world,
        _ical("20261020", "20261021", "FREQ=WEEKLY;COUNT=3;BYDAY=TU", all_day=True),
    )
    await _refused(world, series, "2026-10-27T00:00:01.000Z")
    await _refused(world, series, "2026-10-28T00:00:00.000Z")
    answer = await world.iphone.respond(
        series.server_id, 1, folder="Calendar", instance_id="2026-10-27T00:00:00.000Z"
    )
    assert answer["Status"] == "1"
    assert len(_replies(world)) == 1


async def test_f14_a_zoned_series_is_answered_on_either_side_of_the_clock_change(
    world: World,
) -> None:
    """Tuesdays 11:00 London from 20 Oct 2026; the clocks go back on 25 Oct, so the 20th is 10:00Z
    and the 27th 11:00Z. Each is an occurrence at its own instant, and not at the other's."""
    series = await _series_on_the_phone(
        world,
        _ical(
            "20261020T110000",
            "20261020T120000",
            "FREQ=WEEKLY;COUNT=4;BYDAY=TU",
            tzid="Europe/London",
        ),
    )
    await _refused(world, series, "2026-10-27T10:00:00.000Z")  # last week's offset
    for instance in ("2026-10-20T10:00:00.000Z", "2026-10-27T11:00:00.000Z"):
        answer = await world.iphone.respond(
            series.server_id, 1, folder="Calendar", instance_id=instance
        )
        assert answer["Status"] == "1", instance
    assert len(_replies(world)) == 2


@pytest.mark.parametrize("instance", ["9999-12-31T23:59:59.000Z", "9999-12-31T00:00:00.000Z"])
async def test_f14_an_instance_at_the_end_of_the_calendar_is_status_2(
    world: World, instance: str
) -> None:
    series = await _series_on_the_phone(
        world, _ical("20261020T100000", "20261020T110000", "FREQ=WEEKLY;BYDAY=TU")
    )
    await _refused(world, series, instance)
