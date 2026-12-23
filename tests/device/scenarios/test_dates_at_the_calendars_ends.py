"""An invitation dated at the very ends of the calendar stops nobody.

Anybody can mail one: a series "until 31 December 9999" (some programs write that for "for ever"),
an event on that very day, a meeting of the year 1 with an alert before it, a birthday from before
1970. Code that adds a day to the last day, or takes a quarter of an hour from the first, has no
result to give, and one such message used to fail every Sync of the folder it sat in, the Mac's
reading of its calendar, everybody's look at the person's free time and the event's own page in
the browser. Each story below puts one of them beside ordinary mail and an ordinary appointment,
and then uses every device the way its owner does.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element as XmlElement

import pytest
from sqlalchemy import select

from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.store import Folder, Item, SpecialFolder, session_scope
from scenarios.devices import World, event, iphone_resolve, mac_availability

CAROL = "carol@remote.example"
UID = "club-1@remote.example"


def _invitation(*lines: str, title: str = "Club", sequence: int = 0) -> str:
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Example//EN",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            f"UID:{UID}",
            f"DTSTAMP:20260721T0930{sequence:02d}Z",
            f"SEQUENCE:{sequence}",
            f"SUMMARY:{title}",
            *lines,
            f"ORGANIZER:mailto:{CAROL}",
            "ATTENDEE;RSVP=TRUE:mailto:user-a@example.org",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )


def _moved_day(original: str, start: str, end: str) -> str:
    return _invitation(
        f"RECURRENCE-ID:{original}", f"DTSTART:{start}", f"DTEND:{end}", title="Club", sequence=1
    )


ALERT = ("BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-PT15M", "END:VALARM")

#: What arrives, one or two mails.
ODD: dict[str, list[str]] = {
    "a series to the last day, and a moved day": [
        _invitation(
            "DTSTART:20260727T200000Z",
            "DTEND:20260727T210000Z",
            "RRULE:FREQ=DAILY;UNTIL=99991231T235959Z",
        ),
        _moved_day("20260803T200000Z", "20260803T203000Z", "20260803T213000Z"),
    ],
    "an all-day event on the last day": [
        _invitation("DTSTART;VALUE=DATE:99991231", "DTEND:99991231T235959Z")
    ],
    "the last day, no end": [_invitation("DTSTART;VALUE=DATE:99991231")],
    "an hour before the end": [_invitation("DTSTART:99991231T233000Z", "DURATION:PT1H")],
    "a series that starts there": [
        _invitation("DTSTART:99991220T233000Z", "DURATION:PT1H", "RRULE:FREQ=DAILY")
    ],
    "the year 1, an alert before it": [
        _invitation("DTSTART:00010101T000000Z", "DTEND:00010101T010000Z", *ALERT)
    ],
    "a series of the year 1, and a moved day": [
        _invitation(
            "DTSTART:00010103T120000Z",
            "DTEND:00010103T130000Z",
            "RRULE:FREQ=DAILY;UNTIL=00010110T120000Z",
        ),
        _moved_day("00010105T120000Z", "00010105T123000Z", "00010105T133000Z"),
    ],
    "a birthday since 1950, and one year moved": [
        _invitation(
            "DTSTART:19500810T180000Z", "DTEND:19500810T190000Z", "RRULE:FREQ=YEARLY", title="Club"
        ),
        _moved_day("19510810T180000Z", "19510811T180000Z", "19510811T190000Z"),
    ],
}


@pytest.fixture(params=list(ODD))
def odd(request: pytest.FixtureRequest) -> list[str]:
    return ODD[request.param]


async def _beside_ordinary_things(world: World, mails: list[str]) -> None:
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Dentist</t:Subject>"
        "<t:Start>2026-07-27T09:00:00Z</t:Start><t:End>2026-07-27T10:00:00Z</t:End>",
    )
    for number, vcalendar in enumerate(mails):
        world.deliver_ical(vcalendar, subject=f"Club {number}", sender=CAROL)
    await world.deliver_mail("A letter", sender="dave@remote.example")


def _messages(response: XmlElement) -> list[tuple[str, str | None]]:
    """``(ResponseCode, Subject)`` of every message of a GetItem response."""
    return [
        (
            message.findtext(f"{{{NS_M}}}ResponseCode") or "",
            message.findtext(f"{{{NS_M}}}Items/*/{{{NS_T}}}Subject"),
        )
        for message in response.findall(f"{{{NS_M}}}ResponseMessages/*")
    ]


async def test_both_folders_go_on_syncing_to_the_iphone(world: World, odd: list[str]) -> None:
    await _beside_ordinary_things(world, odd)
    for folder in ("Inbox", "Calendar"):
        for _again in range(2):
            await world.iphone.sync(folder)
    assert "A letter" in {mail.subject for mail in world.iphone.view("Inbox")}
    assert "Dentist" in {entry.subject for entry in world.iphone.view("Calendar")}


async def test_an_event_made_on_the_iphone_reaches_the_mac(world: World, odd: list[str]) -> None:
    """The phone's new event travels in the Sync of the folder: it was rolled back with an answer
    that could not be built."""
    await _beside_ordinary_things(world, odd)
    lunch = event("Lunch with Dave", "20260728T110000Z", "20260728T120000Z", uid="lunch-1")
    await world.iphone.add("Calendar", lunch)
    assert "Lunch with Dave" in {entry.subject for entry in await world.mac.items("calendar")}


async def test_the_mac_reads_every_item_of_both_folders(world: World, odd: list[str]) -> None:
    await _beside_ordinary_things(world, odd)
    for folder in ("inbox", "calendar"):
        listed = await world.mac_2013.ews.call(
            "<m:SyncFolderItems><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>"
            f'<m:SyncFolderId><t:DistinguishedFolderId Id="{folder}"/></m:SyncFolderId>'
            "<m:MaxChangesReturned>100</m:MaxChangesReturned></m:SyncFolderItems>"
        )
        ids = [node.get("Id") for node in listed.iter(f"{{{NS_T}}}ItemId")]
        references = "".join(f'<t:ItemId Id="{item_id}"/>' for item_id in ids)
        response = await world.mac_2013.ews.call(
            "<m:GetItem><m:ItemShape><t:BaseShape>AllProperties</t:BaseShape>"
            "<t:AdditionalProperties>"
            '<t:FieldURI FieldURI="item:ReminderDueBy"/><t:FieldURI FieldURI="calendar:Start"/>'
            '<t:FieldURI FieldURI="calendar:End"/><t:FieldURI FieldURI="calendar:Recurrence"/>'
            "</t:AdditionalProperties></m:ItemShape>"
            f"<m:ItemIds>{references}</m:ItemIds></m:GetItem>"
        )
        read = _messages(response)
        assert len(read) == len(ids) and {code for code, _subject in read} == {"NoError"}, read
        assert ("Dentist" if folder == "calendar" else "A letter") in {row[1] for row in read}


async def test_everybody_still_sees_when_the_person_is_busy(
    world_ab: World, odd: list[str]
) -> None:
    await _beside_ordinary_things(world_ab, odd)
    (other,) = world_ab.others.values()
    rows, _digits = await mac_availability(
        other, world_ab.address, "2026-07-27T08:00:00", "2026-07-27T11:00:00"
    )
    assert [row[0].rstrip("Z") for row in rows] == ["2026-07-27T09:00:00"]
    (answer,) = await iphone_resolve(
        world_ab.iphone,
        [world_ab.address],
        start="2026-07-27T08:00:00.000Z",
        end="2026-07-27T11:00:00.000Z",
    )
    assert answer["AvailabilityStatus"] == "1"


async def test_the_browser_opens_and_offers_to_delete_the_event(
    web_world: World, odd: list[str]
) -> None:
    await _beside_ordinary_things(web_world, odd)
    assert web_world.browser is not None
    copies = [mid for mid, subject in _calendar_rows(web_world) if subject != "Dentist"]
    pages = ["/calendar?view=month&date=2026-07-27", "/mail"]
    pages += [f"/calendar/event/{mid}{tail}" for mid in copies for tail in ("", "/delete")]
    for page in pages:
        assert (await web_world.browser.client.get(page)).status == 200, page


async def test_the_invitation_can_be_declined_on_the_iphone(world: World, odd: list[str]) -> None:
    await _beside_ordinary_things(world, odd)
    await world.iphone.sync("Inbox")
    requests = [
        mail
        for mail in world.iphone.view("Inbox")
        if (mail.get("MessageClass") or "").endswith("Request")
    ]
    answer = await world.iphone.respond(requests[0].server_id, 3)
    assert answer["Status"] == "1"
    await world.iphone.sync("Calendar")
    assert {entry.subject for entry in world.iphone.view("Calendar")} == {"Dentist"}


#: The Monday club's neighbour: every day from 23:30 for an hour, "for ever". It has no last end.
FOR_EVER = _invitation(
    "DTSTART:20260727T233000Z", "DTEND:20260728T003000Z", "RRULE:FREQ=DAILY;UNTIL=99991231T235959Z"
)
LAST_DAY = "99991231T233000Z"


async def test_the_series_after_an_invitation_to_its_last_day(world: World) -> None:
    world.deliver_ical(
        _moved_day(LAST_DAY, LAST_DAY, "99991231T235900Z"), subject="Club", sender=CAROL
    )
    world.deliver_ical(FOR_EVER, subject="Club", sender=CAROL)
    (event,) = (await world.iphone.sync("Calendar")).added
    assert event.get("StartTime") == "20260727T233000Z"


@pytest.mark.parametrize("last", ["UNTIL=99991231T235959Z", "COUNT=5"])
async def test_an_update_of_a_day_that_has_no_end(world: World, last: str) -> None:
    """...of the series, or beyond it, once the guest has answered; and the answer on the Mac."""
    series = FOR_EVER.replace("UNTIL=99991231T235959Z", last)
    world.deliver_ical(series, subject="Club", sender=CAROL)
    (request,) = (await world.iphone.sync("Inbox")).added
    assert (await world.iphone.respond(request.server_id, 1))["Status"] == "1"
    day = _moved_day(LAST_DAY, "99991231T200000Z", "99991231T210000Z")
    world.deliver_ical(day, subject="Club, the last day", sender=CAROL)
    update = await world.mac_2013.item("inbox", "Club, the last day")
    answer = await world.mac_2013.ews.call(
        '<m:CreateItem MessageDisposition="SendAndSaveCopy"><m:Items><t:AcceptItem>'
        f'<t:ReferenceItemId Id="{update.item_id}"/></t:AcceptItem></m:Items></m:CreateItem>'
    )
    assert answer.findtext(f".//{{{NS_M}}}ResponseCode") == "NoError"


def _calendar_rows(world: World) -> list[tuple[int, str | None]]:
    """``(ServerId, title)`` of everything on the calendar, the unreadable included."""
    with session_scope(world.server.factory) as session:
        rows = session.execute(
            select(Item.mid, Item.subject)
            .join(Folder, Folder.id == Item.folder_id)
            .where(Folder.special_role == SpecialFolder.CALENDAR.value)
        ).all()
        return [(row.mid, row.subject) for row in rows]
