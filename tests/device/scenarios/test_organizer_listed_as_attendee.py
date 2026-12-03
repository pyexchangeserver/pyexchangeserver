"""An organizer listed among the attendees does not break their own meeting.

Catalogue: Calendar, "Organizer listed among attendees doesn't break the meeting" -> "MeetingStatus
stays organizer". Clients do list the organizer (Apple's "invite myself", a Gmail-synced guest
list, an alias of the organizer's own). The server used to deliver the invitation to the organizer
too; delivery then rewrote the organizer's own meeting into an attendee copy (MeetingStatus 1 -> 3)
and every later update or cancellation stopped. The organizer's addresses -- the primary and the
``user_address`` aliases -- are now left out of the fan-out (delivery AND relay queue, and the
invitation's ATTENDEE lines), while the stored attendee list keeps them for the clients to show.
"""

from __future__ import annotations

from sqlalchemy import select

from pyexchangeserver.store import (
    Item,
    Mailbox,
    Recipient,
    RecipientType,
    UserAddress,
    session_scope,
    user_by_address,
)
from scenarios.devices import DEFAULT_ADDRESS, SECOND_ADDRESS, World, meeting

GMAIL = "sam@gmail.example"
START, END = "20260727T090000Z", "20260727T100000Z"
ALIAS = "pyx.alias@example.org"


def _stored(world: World, subject: str) -> tuple[dict[str, str | None], list[str]]:
    """The organizer's stored item: its properties and the attendee addresses it lists."""
    with session_scope(world.server.factory) as session:
        user = user_by_address(session, DEFAULT_ADDRESS)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        item = session.scalar(
            select(Item).where(Item.mailbox_id == mailbox.id, Item.subject == subject)
        )
        assert item is not None
        attendees = session.scalars(
            select(Recipient.email_address)
            .where(Recipient.item_id == item.id, Recipient.recipient_type == RecipientType.TO)
            .order_by(Recipient.id)
        ).all()
        return {p.prop_key: p.value_text for p in item.properties}, list(attendees)


async def test_c21_the_organizer_is_not_invited_to_their_own_meeting(world_ab: World) -> None:
    await world_ab.iphone.add(
        "Calendar",
        meeting("Planning", START, END, attendees=[DEFAULT_ADDRESS, SECOND_ADDRESS, GMAIL]),
    )

    assert world_ab.inbox(DEFAULT_ADDRESS) == []  # no self-delivery
    (to_gmail,) = world_ab.relayed()
    assert to_gmail.to == [GMAIL]  # nor in the relay queue
    (to_b,) = world_ab.inbox(SECOND_ADDRESS)
    for mail in (to_b, to_gmail):
        assert mail.attendees() == [SECOND_ADDRESS, GMAIL]  # the organizer is the ORGANIZER line
        assert f"mailto:{DEFAULT_ADDRESS}" in mail.line("ORGANIZER")

    props, attendees = _stored(world_ab, "Planning")
    assert props["eas:Calendar:MeetingStatus"] == "1"  # still HER meeting
    assert attendees == [DEFAULT_ADDRESS, SECOND_ADDRESS, GMAIL]  # and the clients still see her
    organizer_copy = await world_ab.mac.item("calendar", "Planning")
    assert organizer_copy.fields["IsMeeting"] == "true"


async def test_c21_later_updates_and_the_cancel_still_go_out(world_ab: World) -> None:
    server_id = await world_ab.iphone.add(
        "Calendar", meeting("Planning", START, END, attendees=[DEFAULT_ADDRESS, GMAIL])
    )
    await world_ab.iphone.change(
        "Calendar",
        server_id,
        meeting(
            "Planning", "20260728T130000Z", "20260728T140000Z", attendees=[DEFAULT_ADDRESS, GMAIL]
        ),
    )
    assert [(m.method, m.to, m.sequence) for m in world_ab.relayed()] == [
        ("REQUEST", [GMAIL], 0),
        ("REQUEST", [GMAIL], 1),
    ]
    props, _attendees = _stored(world_ab, "Planning")
    assert props["eas:Calendar:MeetingStatus"] == "1"  # the pre-fix rewrite to 3 never happens

    await world_ab.iphone.delete("Calendar", server_id)
    cancel = world_ab.relayed()[-1]
    assert (cancel.method, cancel.to, cancel.sequence) == ("CANCEL", [GMAIL], 2)
    assert world_ab.inbox(DEFAULT_ADDRESS) == []
    props, _attendees = _stored(world_ab, "Planning")
    assert props["eas:Calendar:MeetingStatus"] == "5"  # organizer-cancelled, not 7


async def test_c21_an_alias_of_the_organizer_counts_as_the_organizer(world_ab: World) -> None:
    with session_scope(world_ab.server.factory) as session:
        user = user_by_address(session, DEFAULT_ADDRESS)
        assert user is not None
        session.add(UserAddress(user_id=user.id, address=ALIAS))

    await world_ab.iphone.add(
        "Calendar",
        meeting(
            "Planning",
            START,
            END,
            # the alias in another case, the primary in yet another, plus one real guest
            attendees=[ALIAS.upper(), DEFAULT_ADDRESS.title(), SECOND_ADDRESS],
        ),
    )

    assert world_ab.inbox(DEFAULT_ADDRESS) == []
    assert world_ab.relayed() == []  # the alias is not "remote" either
    (to_b,) = world_ab.inbox(SECOND_ADDRESS)
    assert to_b.attendees() == [SECOND_ADDRESS]
    props, attendees = _stored(world_ab, "Planning")
    assert props["eas:Calendar:MeetingStatus"] == "1"
    assert len(attendees) == 3


async def test_c21_a_meeting_with_only_the_organizer_mails_nobody_and_keeps_sequence(
    world_ab: World,
) -> None:
    server_id = await world_ab.iphone.add(
        "Calendar", meeting("Planning", START, END, attendees=[DEFAULT_ADDRESS])
    )
    await world_ab.iphone.change(
        "Calendar",
        server_id,
        meeting("Planning", "20260728T130000Z", "20260728T140000Z", attendees=[DEFAULT_ADDRESS]),
    )
    await world_ab.iphone.delete("Calendar", server_id)
    assert world_ab.relayed() == [] and world_ab.inbox(DEFAULT_ADDRESS) == []


async def test_c21_adding_or_dropping_the_organizer_is_not_an_update(world_ab: World) -> None:
    server_id = await world_ab.iphone.add(
        "Calendar", meeting("Planning", START, END, attendees=[GMAIL])
    )
    await world_ab.iphone.change(
        "Calendar", server_id, meeting("Planning", START, END, attendees=[DEFAULT_ADDRESS, GMAIL])
    )
    await world_ab.iphone.change(
        "Calendar", server_id, meeting("Planning", START, END, attendees=[GMAIL])
    )
    assert len(world_ab.relayed()) == 1  # nothing an attendee can see changed
    props, _attendees = _stored(world_ab, "Planning")
    assert props.get("eas:Calendar:Sequence") in (None, "0")


async def test_c21_a_mac_organizer_listing_themself_is_left_out_too(world_ab: World) -> None:
    messages = await world_ab.mac.ews.create_calendar_meeting(
        "Planning",
        "2026-07-27T09:00:00Z",
        "2026-07-27T10:00:00Z",
        required=[DEFAULT_ADDRESS, GMAIL],
        send_meeting_invitations="SendToAllAndSaveCopy",
    )
    assert messages[0].get("ResponseClass") == "Success"

    assert world_ab.inbox(DEFAULT_ADDRESS) == []
    (to_gmail,) = world_ab.relayed()
    assert to_gmail.to == [GMAIL] and to_gmail.attendees() == [GMAIL]
    props, attendees = _stored(world_ab, "Planning")
    assert props["eas:Calendar:MeetingStatus"] == "1"
    assert attendees == [DEFAULT_ADDRESS, GMAIL]
