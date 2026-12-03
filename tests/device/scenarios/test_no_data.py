"""The iPhone's BusyStatus for a meeting the Mac made NoData is 0 (Free).

[MS-ASCAL] 2.2.2.9 has no "no data"; an item with no free/busy data blocks nothing. If the phone
then sets a status of its own, the Mac reads that one (NoData goes with the Free it stood for).
"""

from __future__ import annotations

from scenarios.devices import World, mac_update_ok, set_field


async def test_m9_the_iphone_reads_nodata_as_free_and_its_own_change_wins(world: World) -> None:
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Open hold</t:Subject><t:Start>2026-07-27T09:00:00Z</t:Start>"
        "<t:End>2026-07-27T10:00:00Z</t:End>"
        "<t:LegacyFreeBusyStatus>NoData</t:LegacyFreeBusyStatus>",
    )
    mine = await world.mac.item("calendar", "Open hold")
    assert mine.fields["LegacyFreeBusyStatus"] == "NoData"

    (event,) = (await world.iphone.sync("Calendar")).added
    assert event.get("BusyStatus") == "0"

    # the phone marks it Busy: the Mac reads Busy, not the NoData it started as
    await world.iphone.change(
        "Calendar", event.server_id, _busy_change(event.server_id, event.fields)
    )
    again = await world.mac.item("calendar", "Open hold")
    assert again.fields["LegacyFreeBusyStatus"] == "Busy"

    # and the Mac can mark it NoData again
    await mac_update_ok(
        world.mac,
        again,
        set_field(
            "calendar:LegacyFreeBusyStatus",
            "<t:LegacyFreeBusyStatus>NoData</t:LegacyFreeBusyStatus>",
            element="CalendarItem",
        ),
        send="SendToNone",
    )
    assert (await world.mac.item("calendar", "Open hold")).fields[
        "LegacyFreeBusyStatus"
    ] == "NoData"


def _busy_change(server_id: str, fields: dict[str, str]):  # type: ignore[no-untyped-def]
    from scenarios.devices import event

    data = event("Open hold", "20260727T090000Z", "20260727T100000Z", uid=fields.get("UID", "u"))
    for child in data.children:
        if child.tag == "BusyStatus":
            child.text = "2"
    return data
