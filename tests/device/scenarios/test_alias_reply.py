"""An invite sent to my alias is answered from the alias.

Catalogue: Calendar, "Invite to the alias address answered from the alias" -> "REPLY From = alias".
The organizer invited ``pyx.alias@...``; their attendee list has no ``user-a@...``. A REPLY from the
primary address is a stranger to it (Gmail shows the answer as from "someone else", an Exchange
organizer's tracking never ticks). The REPLY's ATTENDEE, its From and its envelope sender are now
the address the invitation named, when that address is one of the mailbox's own.
"""

from __future__ import annotations

from email.utils import parseaddr

from scenarios.devices import DEFAULT_ADDRESS, SECOND_ADDRESS, World

ALIAS = "pyx.alias@example.org"
UID = "c22-alias"


async def test_c22_an_alias_addressed_invite_is_answered_from_the_alias(world: World) -> None:
    world.add_alias(ALIAS)
    world.deliver_request(uid=UID, to=ALIAS, to_name="Pyx Alias")
    (request,) = await world.iphone.sync("Inbox")
    await world.iphone.sync("Calendar")

    await world.iphone.respond(request.server_id, 1)

    reply = world.relayed()[-1]
    assert reply.method == "REPLY"
    assert reply.attendees() == [ALIAS]
    assert parseaddr(str(reply.headers["From"]))[1] == ALIAS
    assert reply.envelope_from == ALIAS
    assert f"mailto:{DEFAULT_ADDRESS}" not in reply.ical


async def test_c22_a_primary_addressed_invite_is_still_answered_from_the_primary(
    world: World,
) -> None:
    world.add_alias(ALIAS)
    world.deliver_request(uid=UID)  # sent to user-a@
    (request,) = await world.iphone.sync("Inbox")
    await world.iphone.sync("Calendar")

    await world.iphone.respond(request.server_id, 1)

    reply = world.relayed()[-1]
    assert reply.attendees() == [DEFAULT_ADDRESS] and reply.envelope_from == DEFAULT_ADDRESS
    assert parseaddr(str(reply.headers["From"]))[1] == DEFAULT_ADDRESS


async def test_c22_the_alias_answer_ticks_the_organizers_attendee(world_ab: World) -> None:
    """End to end between two local people: user-b invites user-a's alias, user-a's phone accepts,
    and user-b's meeting shows THAT attendee as accepted (the REPLY matches the invited address)."""
    world_ab.add_alias(ALIAS)
    organizer = world_ab.others[SECOND_ADDRESS]
    messages = await organizer.ews.create_calendar_meeting(
        "Planning",
        "2026-07-27T09:00:00Z",
        "2026-07-27T10:00:00Z",
        required=[ALIAS],
        send_meeting_invitations="SendToAllAndSaveCopy",
    )
    assert messages[0].get("ResponseClass") == "Success"
    (request,) = await world_ab.iphone.sync("Inbox")

    await world_ab.iphone.respond(request.server_id, 1)

    planning = await organizer.item("calendar", "Planning")
    answers = {
        a.findtext(
            "{http://schemas.microsoft.com/exchange/services/2006/types}Mailbox/"
            "{http://schemas.microsoft.com/exchange/services/2006/types}EmailAddress"
        ): a.findtext("{http://schemas.microsoft.com/exchange/services/2006/types}ResponseType")
        for a in planning.node.iter(
            "{http://schemas.microsoft.com/exchange/services/2006/types}Attendee"
        )
    }
    assert answers == {ALIAS: "Accept"}
