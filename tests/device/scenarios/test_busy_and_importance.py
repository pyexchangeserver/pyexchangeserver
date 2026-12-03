"""The iPhone is told the importance and the busy status an invitation states.

[MS-OXCICAL] 2.1.3.1.1.20.17 (PRIORITY / X-MICROSOFT-CDO-IMPORTANCE -> PidTagImportance) and
2.1.3.1.1.20.23 (STATUS -> the busy status when TRANSP and BUSYSTATUS give none): the request mail
carries ``email:Importance`` ([MS-ASEMAIL] 2.2.2.38) and the calendar copy opens as the organizer
intends it ([MS-ASCAL] 2.2.2.5 BusyStatus).
"""

from __future__ import annotations

from pyexchangeserver.content.imip import Party, build_vcalendar
from scenarios.devices import World

CAROL = "carol@remote.example"


def _invite(world: World, *riders: str) -> str:
    base = build_vcalendar(
        uid="b15-f6",
        dtstamp="20261101T080000Z",
        dtstart="20261102T100000Z",
        dtend="20261102T110000Z",
        summary="Planning",
        organizer=Party(email=CAROL, name="Carol"),
        attendees=[Party(email=world.address)],
    ).split("\r\n")
    head = [
        ln for ln in base[:-3] if not ln.startswith(("STATUS:", "TRANSP:", "PRIORITY:", "X-MICRO"))
    ]
    return "\r\n".join([*head, *riders, *base[-3:]])


async def test_f6_the_phone_is_told_the_importance_and_the_intended_status(world: World) -> None:
    world.deliver_ical(
        _invite(world, "PRIORITY:1", "STATUS:TENTATIVE"), subject="Planning", sender=CAROL
    )

    (mail,) = await world.iphone.sync("Inbox")
    (event,) = await world.iphone.sync("Calendar")

    assert mail.get("Importance") == "2"
    assert event.get("BusyStatus") == "1"


async def test_f6_a_low_priority_invitation_is_low_and_a_free_one_is_free(world: World) -> None:
    world.deliver_ical(
        _invite(world, "PRIORITY:9", "TRANSP:TRANSPARENT"), subject="Planning", sender=CAROL
    )

    (mail,) = await world.iphone.sync("Inbox")
    (event,) = await world.iphone.sync("Calendar")

    assert mail.get("Importance") == "0"
    assert event.get("BusyStatus") == "0"


async def test_f6_an_ordinary_invitation_is_normal(world: World) -> None:
    world.deliver_ical(_invite(world, "PRIORITY:5"), subject="Planning", sender=CAROL)

    (mail,) = await world.iphone.sync("Inbox")

    assert mail.get("Importance") == "1"


# The cancellation (and a response) states its own importance too ------------------


async def test_k1_the_phone_is_told_a_cancellation_is_high(world: World) -> None:
    """[MS-OXCICAL] 2.1.3.1.1.20.17: a PRIORITY:1 CANCEL is a High message (Outlook sends its
    cancellations High); a cancellation that says nothing is Normal."""
    for subject, riders in (("Canceled: High", ("PRIORITY:1",)), ("Canceled: Plain", ())):
        cancel = _invite(world, *riders).replace("METHOD:REQUEST", "METHOD:CANCEL")
        world.deliver_ical(cancel, subject=subject, sender=CAROL, method="CANCEL")

    mails = {m.get("Subject"): m for m in await world.iphone.sync("Inbox")}

    assert mails["Canceled: High"].get("Importance") == "2"
    assert mails["Canceled: Plain"].get("Importance") == "1"
