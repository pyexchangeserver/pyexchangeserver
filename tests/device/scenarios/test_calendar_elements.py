"""What the iPhone is told about a calendar item beyond what its author wrote.

- a Mac event reaches the phone with the elements Exchange always sends;
- a phone's Add is answered with the UID the server minted and a meeting comes back whole;
- an occurrence property deleted on the Mac is served as an empty tag;
- ResponseRequested / DisallowNewTimeProposal on a meeting and a name for every attendee;
- a monthly/yearly series carries a CalendarType, and keeps the one the device sent;
- a series with a count is not also served with an end date;
- an Add re-sent under a new ClientId is recognised by its ClientUid.
"""

from __future__ import annotations

import json

from sqlalchemy import select

from pyexchangeserver.eas.dataclasses.calendar import CLIENT_UID_KEY, EXCEPTIONS_KEY
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import Item, ItemProperty, Mailbox, SpecialFolder, session_scope
from pyexchangeserver.store.service import folder_by_role
from scenarios.devices import (
    OccurrenceEdit,
    World,
    event,
    meeting,
    occurrence_edit,
    recurring_event,
)

START, END = "20260727T090000Z", "20260727T100000Z"  # a Monday
WEEKLY = {"Type": "1", "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "0"}


def _text(parent: Element, tag: str) -> str:
    found = parent.find(tag)
    assert found is not None and found.text is not None, f"missing <{tag}>"
    return found.text


def _child(parent: Element, tag: str) -> Element:
    found = parent.find(tag)
    assert found is not None, f"missing <{tag}>"
    return found


def _calendar_items(world: World) -> list[Item]:
    with session_scope(world.server.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        items = list(session.scalars(select(Item).where(Item.folder_id == calendar.id)))
        for item in items:
            _ = item.properties  # load before the session closes
            session.expunge(item)
        return items


def _props(item: Item) -> dict[str, str | None]:
    return {p.prop_key: p.value_text for p in item.properties}


async def _add(
    world: World, data: Element, client_id: str, *, from_key: str | None = None
) -> Element:
    """Add through the phone's own EAS client and return the Responses>Add element.

    ``from_key`` presents an older SyncKey (a retransmit of a request whose answer was lost)."""
    folder = world.iphone.folder_id("Calendar")
    key = from_key if from_key is not None else world.iphone._keys[folder]
    commands = Element("AirSync", "Commands")
    add = commands.add(Element("AirSync", "Add"))
    add.add(Element("AirSync", "ClientId", text=client_id))
    add.add(data)
    collection = await world.iphone.eas.sync(folder, key, commands=commands, body_type=1)
    if from_key is None:
        world.iphone._keys[folder] = _text(collection, "SyncKey")
    return _child(_child(collection, "Responses"), "Add")


async def _served(world: World) -> list[Element]:
    """What a phone that starts over is sent: the ApplicationData of every Add."""
    folder = world.iphone.folder_id("Calendar")
    key = _text(await world.iphone.eas.sync(folder, "0"), "SyncKey")
    read = await world.iphone.eas.sync(folder, key, body_type=1)
    commands = _child(read, "Commands")
    return [_child(add, "ApplicationData") for add in commands.children]


# --------------------------------------------------------------------------- #
# A Mac event: the elements Exchange always sends
# --------------------------------------------------------------------------- #


async def test_b2_a_mac_event_reaches_the_iphone_with_the_elements_exchange_always_sends(
    world: World,
) -> None:
    """The audit's repro (exp e8/e16): a Mac event that sets only a subject and times arrived with
    only DtStamp/StartTime/EndTime/UID -- no AllDayEvent, BusyStatus, Sensitivity, MeetingStatus
    or organizer, so a phone that reads a missing BusyStatus as Free showed the slot open."""
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Dentist</t:Subject>"
        "<t:Start>2026-07-27T09:00:00Z</t:Start><t:End>2026-07-27T10:00:00Z</t:End>",
    )

    (item,) = (await world.iphone.sync("Calendar")).added

    assert item.fields["AllDayEvent"] == "0"
    assert item.fields["BusyStatus"] == "2"
    assert item.fields["Sensitivity"] == "0"
    assert item.fields["MeetingStatus"] == "0"
    assert item.fields["OrganizerEmail"] == world.address
    assert item.fields["UID"] and item.fields["DtStamp"]
    # a plain appointment is not a meeting: nothing asks anyone for a response
    assert "ResponseRequested" not in item.fields
    assert "DisallowNewTimeProposal" not in item.fields


async def test_b2_what_the_mac_set_is_not_overridden_by_the_defaults(world: World) -> None:
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Away day</t:Subject><t:Sensitivity>Private</t:Sensitivity>"
        "<t:LegacyFreeBusyStatus>Free</t:LegacyFreeBusyStatus>"
        "<t:Start>2026-07-27T09:00:00Z</t:Start><t:End>2026-07-27T10:00:00Z</t:End>",
    )

    (item,) = (await world.iphone.sync("Calendar")).added

    assert item.fields["BusyStatus"] == "0"  # Free, as the Mac said
    assert item.fields["Sensitivity"] == "2"  # Private


async def test_b2_an_item_stored_without_the_elements_is_served_with_them(world: World) -> None:
    """The defaults are chosen at serve time, so events that already exist get them too."""
    await world.iphone.add("Calendar", event("Old", START, END, uid="b2-old"))
    with session_scope(world.server.factory) as session:
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert item is not None
        for prop in list(item.properties):
            if prop.prop_key.rsplit(":", 1)[-1] in ("BusyStatus", "AllDayEvent", "Sensitivity"):
                item.properties.remove(prop)

    (app,) = await _served(world)

    assert (_text(app, "AllDayEvent"), _text(app, "BusyStatus"), _text(app, "Sensitivity")) == (
        "0",
        "2",
        "0",
    )


# --------------------------------------------------------------------------- #
# A phone's Add is answered with the minted UID
# --------------------------------------------------------------------------- #


async def test_b2_a_calendar_add_is_answered_with_the_uid_the_server_minted(world: World) -> None:
    answer = await _add(world, meeting("Lunch", START, END), "b2-add-1")  # no UID from 16.x

    assert [c.tag for c in answer.children] == ["ClientId", "ServerId", "Status", "ApplicationData"]
    app = _child(answer, "ApplicationData")
    (item,) = _calendar_items(world)
    stored = _props(item)
    assert _text(app, "UID") == stored["eas:Calendar:UID"]
    assert _text(app, "DtStamp") == stored["eas:Calendar:DtStamp"]
    assert [c.tag for c in app.children] == ["UID", "DtStamp"]


async def test_b2_a_replayed_calendar_add_is_answered_with_the_same_uid(world: World) -> None:
    folder = world.iphone.folder_id("Calendar")
    before = world.iphone._keys[folder]
    first = await _add(world, meeting("Lunch", START, END), "b2-add-2")

    # the answer was lost: the phone sends the same request again, from the key it still holds
    again = await _add(world, meeting("Lunch", START, END), "b2-add-2", from_key=before)

    assert _text(again, "ServerId") == _text(first, "ServerId")
    assert _text(_child(again, "ApplicationData"), "UID") == _text(
        _child(first, "ApplicationData"), "UID"
    )
    assert len(_calendar_items(world)) == 1


async def test_b2_a_meeting_the_phone_adds_comes_back_whole_on_the_next_sync(world: World) -> None:
    """The phone sent an appointment; it now holds a meeting. The Add answer has the UID; the
    organizer, MeetingStatus 1 and its own ResponseType follow as a Change."""
    answer = await _add(
        world,
        meeting("Design review", START, END, attendees=["carol@remote.example"]),
        "b2-meet-1",
    )
    server_id = _text(answer, "ServerId")
    assert answer.find("ApplicationData") is not None

    result = await world.iphone.sync("Calendar")

    (changed,) = [item for item in result.changed if item.server_id == server_id]
    assert changed.fields["MeetingStatus"] == "1"
    assert changed.fields["ResponseType"] == "1"
    assert changed.fields["OrganizerEmail"] == world.address
    assert changed.fields["UID"]


async def test_b2_a_plain_event_the_phone_adds_is_not_sent_back_to_it(world: World) -> None:
    await _add(world, meeting("Lunch", START, END), "b2-plain")
    result = await world.iphone.sync("Calendar")
    assert not result.added and not result.changed


# --------------------------------------------------------------------------- #
# ResponseRequested, DisallowNewTimeProposal and attendee names
# --------------------------------------------------------------------------- #


async def test_b2_a_meeting_asks_for_a_response_and_allows_a_counter_proposal(
    world: World,
) -> None:
    await world.iphone.add(
        "Calendar", meeting("Design review", START, END, attendees=["carol@remote.example"])
    )

    (app,) = await _served(world)

    assert _text(app, "ResponseRequested") == "1"
    assert _text(app, "DisallowNewTimeProposal") == "0"


async def test_b2_a_stored_disallow_new_time_proposal_is_served(world: World) -> None:
    await world.iphone.add(
        "Calendar", meeting("Design review", START, END, attendees=["carol@remote.example"])
    )
    with session_scope(world.server.factory) as session:
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert item is not None
        item.properties.append(
            ItemProperty(
                prop_key="eas:Calendar:DisallowNewTimeProposal", prop_type=0x1F, value_text="1"
            )
        )

    (app,) = await _served(world)

    assert _text(app, "DisallowNewTimeProposal") == "1"


async def test_b2_an_attendee_with_no_name_is_served_by_address(world: World) -> None:
    data = meeting("Design review", START, END, attendees=["carol@remote.example"])
    name = _child(_child(data, "Attendees").children[0], "Name")
    name.text = None  # the phone sent no display name
    await world.iphone.add("Calendar", data)

    (app,) = await _served(world)

    assert _text(_child(app, "Attendees").children[0], "Name") == "carol@remote.example"


# --------------------------------------------------------------------------- #
# CalendarType, and a count without an end date
# --------------------------------------------------------------------------- #


async def test_b2_a_monthly_series_is_served_with_a_calendar_type(world: World) -> None:
    await world.iphone.add(
        "Calendar",
        recurring_event(
            "Rent", START, END, uid="b2-monthly", recurrence={"Type": "2", "DayOfMonth": "27"}
        ),
    )

    (app,) = await _served(world)

    # [MS-ASCAL] 2.2.2.10: at least one CalendarType for Type 2, 3, 5 and 6; 0 is the default
    assert _text(_child(app, "Recurrence"), "CalendarType") == "0"


async def test_b2_the_calendar_type_and_leap_month_a_device_sent_are_kept(world: World) -> None:
    data = recurring_event(
        "Anniversary",
        START,
        END,
        uid="b2-yearly",
        recurrence={
            "Type": "5",
            "DayOfMonth": "27",
            "MonthOfYear": "7",
            "CalendarType": "1",
            "IsLeapMonth": "0",
        },
    )
    await _add(world, data, "b2-yearly")

    (app,) = await _served(world)

    recurrence = _child(app, "Recurrence")
    assert _text(recurrence, "CalendarType") == "1"
    assert _text(recurrence, "IsLeapMonth") == "0"


async def test_b2_a_weekly_series_has_no_calendar_type(world: World) -> None:
    await world.iphone.add(
        "Calendar", recurring_event("Standup", START, END, uid="b2-weekly", recurrence=WEEKLY)
    )

    (app,) = await _served(world)

    assert _child(app, "Recurrence").find("CalendarType") is None


async def test_b2_a_reserved_calendar_type_is_status_6(world: World) -> None:
    data = recurring_event(
        "Odd",
        START,
        END,
        uid="b2-reserved",
        recurrence={"Type": "2", "DayOfMonth": "27", "CalendarType": "17"},
    )
    answer = await _add(world, data, "b2-reserved")
    assert _text(answer, "Status") == "6"
    assert _calendar_items(world) == []


async def test_b2_a_series_with_both_a_count_and_an_end_date_keeps_the_count(
    world: World,
) -> None:
    """[MS-ASCAL] 3.2.5.3: "the server MUST respect the value of the Occurrences element and
    ignore the value of the Until element."""
    await world.iphone.add(
        "Calendar",
        recurring_event(
            "Standup",
            START,
            END,
            uid="b2-both",
            recurrence={**WEEKLY, "Occurrences": "4", "Until": "20261231T000000Z"},
        ),
    )

    (app,) = await _served(world)

    recurrence = _child(app, "Recurrence")
    assert _text(recurrence, "Occurrences") == "4"
    assert recurrence.find("Until") is None
    (stored,) = _calendar_items(world)
    assert "until" not in json.loads(_props(stored)["eas:Calendar:_recurrence"] or "{}")


async def test_b2_a_row_stored_with_both_is_served_with_the_count_only(world: World) -> None:
    await world.iphone.add(
        "Calendar",
        recurring_event(
            "Standup", START, END, uid="b2-legacy", recurrence={**WEEKLY, "Occurrences": "4"}
        ),
    )
    with session_scope(world.server.factory) as session:
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert item is not None
        for prop in item.properties:
            if prop.prop_key == "eas:Calendar:_recurrence":
                stored = json.loads(prop.value_text or "{}")
                stored["until"] = "20261231T000000Z"  # what EWS or iMIP could have stored
                prop.value_text = json.dumps(stored)

    (app,) = await _served(world)

    recurrence = _child(app, "Recurrence")
    assert recurrence.find("Until") is None and _text(recurrence, "Occurrences") == "4"


async def test_b2_echoing_the_served_calendar_type_never_reads_as_a_new_pattern(
    world: World,
) -> None:
    """The server appends CalendarType 0 to a monthly series; a retitle that echoes it back must
    not look like a rewritten pattern and drop the occurrence edits the series holds."""
    server_id = await world.iphone.add(
        "Calendar",
        recurring_event(
            "Rent", START, END, uid="b2-echo", recurrence={"Type": "2", "DayOfMonth": "27"}
        ),
    )
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit("2026-08-27T09:00:00.000Z", Subject="August rent")
    )
    echo = recurring_event(
        "Rent (renamed)",
        START,
        END,
        uid="b2-echo",
        recurrence={"Type": "2", "DayOfMonth": "27", "CalendarType": "0"},
    )

    await world.iphone.change("Calendar", server_id, echo)

    (stored,) = _calendar_items(world)
    assert stored.subject == "Rent (renamed)"
    assert json.loads(_props(stored)[EXCEPTIONS_KEY] or "{}")  # the August edit survived


# --------------------------------------------------------------------------- #
# An Add re-sent under a new ClientId
# --------------------------------------------------------------------------- #


def _with_client_uid(data: Element, client_uid: str) -> Element:
    data.add(Element("Calendar", "ClientUid", text=client_uid))
    return data


async def test_b2_an_add_resent_under_a_new_client_id_is_recognised_by_its_client_uid(
    world: World,
) -> None:
    first = await _add(world, _with_client_uid(meeting("Lunch", START, END), "uid-A"), "id-1")
    second = await _add(world, _with_client_uid(meeting("Lunch", START, END), "uid-A"), "id-2")

    assert _text(second, "Status") == "1"
    assert _text(second, "ServerId") == _text(first, "ServerId")
    (only,) = _calendar_items(world)
    assert _props(only)[CLIENT_UID_KEY] == "uid-A"
    # ... and the phone, starting over, is told about ONE event, not two
    assert len(await _served(world)) == 1


async def test_b2_the_new_client_id_is_remembered_too(world: World) -> None:
    await _add(world, _with_client_uid(meeting("Lunch", START, END), "uid-A"), "id-1")
    await _add(world, _with_client_uid(meeting("Lunch", START, END), "uid-A"), "id-2")
    third = await _add(world, _with_client_uid(meeting("Lunch", START, END), "uid-B"), "id-2")
    # id-2 is a known ClientId now: its answer is the recorded one, whatever the body says
    assert _text(third, "Status") == "1"
    assert len(_calendar_items(world)) == 1


async def test_b2_a_different_client_uid_is_a_different_event(world: World) -> None:
    await _add(world, _with_client_uid(meeting("Lunch", START, END), "uid-A"), "id-1")
    await _add(world, _with_client_uid(meeting("Lunch", START, END), "uid-B"), "id-2")
    assert len(_calendar_items(world)) == 2


async def test_b2_the_client_uid_is_never_served(world: World) -> None:
    await _add(world, _with_client_uid(meeting("Lunch", START, END), "uid-A"), "id-1")

    (app,) = await _served(world)

    assert app.find("ClientUid") is None


async def test_b2_a_deleted_event_is_not_resurrected_by_its_client_uid(world: World) -> None:
    first = await _add(world, _with_client_uid(meeting("Lunch", START, END), "uid-A"), "id-1")
    await world.iphone.delete("Calendar", _text(first, "ServerId"))

    second = await _add(world, _with_client_uid(meeting("Lunch", START, END), "uid-A"), "id-2")

    assert _text(second, "ServerId") != _text(first, "ServerId")
    assert len(_calendar_items(world)) == 1  # the new one (the old sits in Deleted Items)


# --------------------------------------------------------------------------- #
# An occurrence property deleted on the Mac
# --------------------------------------------------------------------------- #


async def test_b2_a_property_deleted_from_one_occurrence_is_sent_as_an_empty_tag(
    world: World,
) -> None:
    """[MS-ASCAL] 3.2.5.3.2: "the server MUST send an empty tag for this element". The series has
    a location, notes and guests; the third occurrence has none of them (the phone cleared them),
    and the phone must not go on inheriting them."""
    data = meeting(
        "Standup",
        START,
        END,
        location="Boardroom",
        notes="Weekly agenda",
        attendees=["carol@remote.example"],
        weekly=True,
    )
    server_id = await world.iphone.add("Calendar", data)

    cleared = Element("AirSync", "ApplicationData")
    cleared.add(Element("AirSyncBase", "Location"))  # an empty location
    body = cleared.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    cleared.add(Element("Calendar", "Attendees"))  # no guests
    await world.iphone.change(
        "Calendar", server_id, OccurrenceEdit("2026-08-10T09:00:00.000Z", cleared)
    )

    (app,) = await _served(world)

    (exception,) = _child(app, "Exceptions").children
    location = _child(exception, "Location")
    assert location.children == [] and not location.text
    assert _child(exception, "Attendees").children == []
    body_out = _child(exception, "Body")
    assert _text(body_out, "Type") == "1" and body_out.find("Data") is None
    # the series itself still has them
    assert _text(_child(app, "Location"), "DisplayName") == "Boardroom"
    assert len(_child(app, "Attendees").children) == 1


async def test_b2_an_occurrence_edit_that_keeps_its_location_is_not_cleared(world: World) -> None:
    data = meeting("Standup", START, END, location="Boardroom", weekly=True)
    server_id = await world.iphone.add("Calendar", data)
    await world.iphone.change(
        "Calendar", server_id, occurrence_edit("2026-08-10T09:00:00.000Z", Subject="Moved")
    )

    (app,) = await _served(world)

    (exception,) = _child(app, "Exceptions").children
    assert exception.find("Location") is None  # inherits the series' (nothing was deleted)
    assert _text(exception, "Subject") == "Moved"
