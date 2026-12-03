"""An appointment of the user's own that shares an invitation's UID is never "the copy".

The calendar lookups used to match the first item with the UID, so a plain event the user made
(an invitation's .ics imported by hand, a Mac event that took the UID) was rewritten by an accepted
invitation, deleted by a declined one, cancelled by the organizer's CANCEL and mistaken for the
organizer's meeting by an attendee's REPLY. A meeting message is about a MEETING: the item with the
MeetingStatus meeting bit ([MS-ASCAL] 2.2.2.29) -- the attendee's copy this server placed (received
bit too) or the mailbox's own meeting ([MS-OXOCAL] 3.1.5.1: the Calendar object a message is about
is the Meeting object). The user's event is left exactly as it was.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from meeting_fidelity_support import (
    ATT,
    ORG,
    Fixture,
    cal_xml,
    create,
    deliver_imip,
    duo,  # noqa: F401  (the fixture)
    ews_as,
    folder_items,
    item_id_of,
    new_uid,
    one,
    t,
)
from pyexchangeserver.content.imip import Party
from pyexchangeserver.meetings import calendar_prop
from pyexchangeserver.store import Item, SpecialFolder, session_scope

REQUEST = "IPM.Schedule.Meeting.Request"
CAROL = Party(email="carol@remote.example", name="Carol")


async def _own_event(client, who: str, uid: str) -> str:  # type: ignore[no-untyped-def]
    """The user makes an event of their own that carries ``uid``; its ItemId."""
    _message, item_id = await create(
        ews_as(client, who),
        cal_xml(
            uid=uid,
            subject="My own event",
            start="2026-11-02T08:00:00Z",
            end="2026-11-02T08:30:00Z",
            location="My desk",
        ),
        "SendToNone",
    )
    return item_id


def _calendar_rows(factory, address: str) -> list[Item]:  # type: ignore[no-untyped-def]
    with session_scope(factory) as session:
        rows = session.scalars(
            select(Item).where(Item.message_class == "IPM.Appointment").order_by(Item.id)
        ).all()
        out = [
            r
            for r in rows
            if r.folder.special_role == SpecialFolder.CALENDAR.value
            and r.folder.mailbox.owner.primary_address == address
        ]
        for row in out:
            _ = list(row.properties)
            session.expunge(row)
        return out


def _view(row: Item) -> tuple[str, str | None, str | None, str | None]:
    return (
        row.subject,
        calendar_prop(row, "StartTime"),
        calendar_prop(row, "MeetingStatus"),
        calendar_prop(row, "Location"),
    )


async def test_f4_an_invitation_is_placed_beside_the_users_own_event(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    att = ews_as(client, ATT)
    uid = new_uid()
    await _own_event(client, ATT, uid)

    deliver_imip(
        factory,
        ATT,
        method="REQUEST",
        uid=uid,
        sender=CAROL.email,
        organizer=CAROL,
        attendees=[Party(email=ATT)],
        summary="Carol's meeting",
    )

    mine, copy = _calendar_rows(factory, ATT)
    assert _view(mine) == ("My own event", "20261102T080000Z", "0", "My desk")
    assert copy.subject == "Carol's meeting"
    assert calendar_prop(copy, "MeetingStatus") == "3"
    assert len(await folder_items(att, "calendar", "IPM.Appointment")) == 2


async def test_f4_accepting_the_invitation_leaves_the_users_own_event_alone(
    duo: Fixture,  # noqa: F811
) -> None:
    factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    uid = new_uid()
    await _own_event(client, ATT, uid)
    await create(org, cal_xml(uid=uid, subject="Planning", required=[ATT]))
    request = await one(att, "inbox", REQUEST)
    before = _view(_calendar_rows(factory, ATT)[0])

    (accepted,) = await att.accept_item(item_id_of(request))

    assert accepted.get("ResponseClass") == "Success"
    mine, copy = _calendar_rows(factory, ATT)
    assert _view(mine) == before  # untouched
    assert calendar_prop(mine, "ResponseType") is None
    assert copy.subject == "Planning"
    assert calendar_prop(copy, "ResponseType") == "3"
    assert calendar_prop(copy, "MeetingStatus") == "3"


async def test_f4_declining_the_invitation_does_not_delete_the_users_own_event(
    duo: Fixture,  # noqa: F811
) -> None:
    factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    uid = new_uid()
    await _own_event(client, ATT, uid)
    await create(org, cal_xml(uid=uid, subject="Planning", required=[ATT]))
    request = await one(att, "inbox", REQUEST)

    (declined,) = await att.decline_item(item_id_of(request))

    assert declined.get("ResponseClass") == "Success"
    (mine,) = _calendar_rows(factory, ATT)
    assert mine.subject == "My own event"
    assert calendar_prop(mine, "MeetingStatus") == "0"
    # (the invitation's own copy was removed by the decline, as it always was)
    assert await folder_items(att, "inbox", REQUEST) == []


@pytest.mark.parametrize("own_event_first", [False, True])
async def test_f4_a_cancellation_cancels_the_copy_not_the_users_own_event(
    duo: Fixture,  # noqa: F811
    own_event_first: bool,
) -> None:
    """Whichever of the two items came first, the CANCEL is about the invitation's copy."""
    factory, client = duo
    uid = new_uid()
    if own_event_first:
        await _own_event(client, ATT, uid)
    deliver_imip(
        factory,
        ATT,
        method="REQUEST",
        uid=uid,
        sender=CAROL.email,
        organizer=CAROL,
        attendees=[Party(email=ATT)],
        summary="Carol's meeting",
    )
    if not own_event_first:
        await _own_event(client, ATT, uid)

    deliver_imip(
        factory,
        ATT,
        method="CANCEL",
        uid=uid,
        sender=CAROL.email,
        organizer=CAROL,
        attendees=[Party(email=ATT)],
        summary="Carol's meeting",
        sequence=1,
        dtstamp="20261101T090000Z",
    )

    rows = _calendar_rows(factory, ATT)
    copy = next(r for r in rows if calendar_prop(r, "MeetingStatus") != "0")
    mine = next(r for r in rows if calendar_prop(r, "MeetingStatus") == "0")
    assert calendar_prop(copy, "MeetingStatus") == "7"  # cancelled
    assert copy.subject.startswith("Canceled:")
    assert _view(mine) == ("My own event", "20261102T080000Z", "0", "My desk")


async def test_f4_a_cancellation_finds_no_copy_where_only_the_users_event_has_the_uid(
    duo: Fixture,  # noqa: F811
) -> None:
    factory, client = duo
    att = ews_as(client, ATT)
    uid = new_uid()
    await _own_event(client, ATT, uid)

    deliver_imip(
        factory,
        ATT,
        method="CANCEL",
        uid=uid,
        sender=CAROL.email,
        organizer=CAROL,
        attendees=[Party(email=ATT)],
        sequence=1,
    )

    (mine,) = _calendar_rows(factory, ATT)
    assert _view(mine) == ("My own event", "20261102T080000Z", "0", "My desk")
    assert len(await folder_items(att, "inbox", "IPM.Schedule.Meeting.Canceled")) == 1


async def test_f4_an_update_refreshes_the_copy_not_the_users_own_event(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    uid = new_uid()
    await _own_event(client, ATT, uid)
    for sequence in (0, 1):
        deliver_imip(
            factory,
            ATT,
            method="REQUEST",
            uid=uid,
            sender=CAROL.email,
            organizer=CAROL,
            attendees=[Party(email=ATT)],
            summary="Carol's meeting",
            sequence=sequence,
            dtstamp=f"2026110108000{sequence}Z",
            start=f"2026110{3 + sequence}T100000Z",
            end=f"2026110{3 + sequence}T110000Z",
        )

    mine, copy = _calendar_rows(factory, ATT)
    assert _view(mine) == ("My own event", "20261102T080000Z", "0", "My desk")
    assert calendar_prop(copy, "StartTime") == "20261104T100000Z"  # (one copy, refreshed)
    assert calendar_prop(copy, "Sequence") == "1"


async def test_f4_a_reply_is_recorded_on_the_meeting_not_on_the_users_event(
    duo: Fixture,  # noqa: F811
) -> None:
    """The organizer's own plain event with the same UID is not the meeting an attendee answers.
    (The plain event is made FIRST, so a first-match lookup would take it.)"""
    factory, client = duo
    org = ews_as(client, ORG)
    uid = new_uid()
    await _own_event(client, ORG, uid)
    await create(org, cal_xml(uid=uid, subject="Planning", required=[ATT]))

    deliver_imip(
        factory,
        ORG,
        method="REPLY",
        uid=uid,
        sender=ATT,
        organizer=Party(email=ORG),
        attendees=[Party(email=ATT, partstat="ACCEPTED")],
        dtstamp="20261101T120000Z",
    )

    meeting = [
        i
        for i in await folder_items(org, "calendar", "IPM.Appointment")
        if i.findtext(t("Subject")) == "Planning"
    ]
    (planning,) = meeting
    (attendee,) = planning.findall(f".//{t('RequiredAttendees')}/{t('Attendee')}")
    assert attendee.findtext(t("ResponseType")) == "Accept"
    mine = [
        i
        for i in await folder_items(org, "calendar", "IPM.Appointment")
        if i.findtext(t("Subject")) == "My own event"
    ]
    assert mine and mine[0].find(f".//{t('RequiredAttendees')}") is None


async def test_f4_an_invitation_message_names_its_own_copy(duo: Fixture) -> None:  # noqa: F811
    """GetItem of the request: its associated calendar item is the invitation's copy, and what
    the request says about the answer is that copy's, not the user's event's."""
    factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    uid = new_uid()
    await _own_event(client, ATT, uid)
    await create(org, cal_xml(uid=uid, subject="Planning", required=[ATT]))
    request = await one(att, "inbox", REQUEST)

    copy = next(
        i
        for i in await folder_items(att, "calendar", "IPM.Appointment")
        if i.findtext(t("Subject")) == "Planning"
    )
    assoc = request.find(t("AssociatedCalendarItemId"))
    assert assoc is not None and assoc.get("Id") == item_id_of(copy)


async def test_f4_a_rooms_conflict_check_counts_a_same_uid_event_of_its_own(
    duo: Fixture,  # noqa: F811
) -> None:
    """The room skips "the meeting's own copy" by UID when it checks for a conflict; an event on
    its calendar that merely shares the UID is not that copy, and it holds the slot."""
    from meeting_fidelity_support import ROOM

    _factory, client = duo
    org = ews_as(client, ORG)
    uid = new_uid()
    await create(
        ews_as(client, ROOM),
        cal_xml(
            uid=uid, subject="Maintenance", start="2026-11-02T10:00:00Z", end="2026-11-02T11:00:00Z"
        ),
        "SendToNone",
    )

    await create(org, cal_xml(uid=uid, subject="Planning", resources=[ROOM]))

    (answer,) = await folder_items(org, "inbox", "IPM.Schedule.Meeting.Resp")
    assert answer.findtext(t("ItemClass")) == "IPM.Schedule.Meeting.Resp.Neg"
