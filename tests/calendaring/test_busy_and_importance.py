"""The busy status and the importance an invitation states, all the way to the copy.

[MS-OXCICAL] 2.1.3.1.1.20.34 / .31 / .25 / .23: the status the organizer intends the attendee's copy
to have is X-MICROSOFT-CDO-INTENDEDSTATUS, else the organizer's own status -- X-MICROSOFT-CDO-
BUSYSTATUS, else TRANSP (TRANSPARENT is Free), else STATUS (CANCELLED Free, TENTATIVE Tentative,
CONFIRMED Busy). 2.1.3.1.1.20.17 / .32 / .43: the importance is X-MICROSOFT-CDO-IMPORTANCE
(0 / 1 / 2), else PRIORITY (1-4 high, 5 normal, 6-9 low, 0 unset). The request message and the
attendee's copy carry them (EWS t:Importance / t:IntendedFreeBusyStatus, EAS email:Importance).
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from meeting_fidelity_support import (
    ATT,
    Fixture,
    duo,  # noqa: F401  (the fixture)
    ews_as,
    folder_items,
    item_id_of,
    one,
    t,
)
from pyexchangeserver.content.imip import (
    Party,
    build_meeting_email,
    build_vcalendar,
    importance_of_event,
    intended_busy_status,
    parse_vcalendar,
)
from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import Item, Mailbox, session_scope, user_by_address

CAROL = Party(email="carol@remote.example", name="Carol")
STATED = ("STATUS:", "TRANSP:", "PRIORITY:", "X-MICROSOFT-CDO-")


def _ical(*lines: str, uid: str = "f6", attendee: str = ATT, sequence: int = 0) -> str:
    """An invitation whose busy-status and importance riders are exactly ``lines``."""
    base = build_vcalendar(
        uid=uid,
        dtstamp="20261101T080000Z",
        dtstart="20261102T100000Z",
        dtend="20261102T110000Z",
        summary="Planning",
        organizer=CAROL,
        attendees=[Party(email=attendee)],
        sequence=sequence,
    ).split("\r\n")
    tail = ["END:VEVENT", "END:VCALENDAR", ""]
    assert base[-3:] == tail
    head = [ln for ln in base[:-3] if not ln.startswith(STATED)]
    return "\r\n".join([*head, *lines, *tail])


def _file(factory, vcalendar: str, to: str = ATT) -> Item:  # type: ignore[no-untyped-def]
    raw = build_meeting_email(
        organizer=CAROL,
        attendees=[Party(email=to)],
        subject="Planning",
        vcalendar=vcalendar,
    )
    with session_scope(factory) as session:
        user = user_by_address(session, to)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        session.flush()
        session.expunge(item)
        return item


# --------------------------------------------------------------------------- #
# The parser
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("intended", "busy", "transp", "status", "expected"),
    [
        # INTENDEDSTATUS > BUSYSTATUS > TRANSP > STATUS ([MS-OXCICAL] .34 / .31 / .25 / .23)
        ("FREE", "BUSY", "OPAQUE", "CONFIRMED", "0"),
        (None, "TENTATIVE", "TRANSPARENT", "CONFIRMED", "1"),
        (None, None, "TRANSPARENT", "CONFIRMED", "0"),
        (None, None, "OPAQUE", "TENTATIVE", "2"),
        # STATUS only when nothing else says
        (None, None, None, "TENTATIVE", "1"),
        (None, None, None, "CONFIRMED", "2"),
        (None, None, None, "CANCELLED", "0"),
        (None, None, None, "tentative", "1"),
        (None, None, None, "NONSENSE", "2"),
        (None, None, None, None, "2"),
    ],
)
def test_f6_the_intended_status_precedence(
    intended: str | None, busy: str | None, transp: str | None, status: str | None, expected: str
) -> None:
    assert intended_busy_status(intended, busy, transp, status) == expected


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (["STATUS:TENTATIVE"], "1"),
        (["STATUS:CONFIRMED"], "2"),
        (["TRANSP:TRANSPARENT"], "0"),
        (["TRANSP:TRANSPARENT", "STATUS:TENTATIVE"], "0"),
        (["X-MICROSOFT-CDO-BUSYSTATUS:OOF", "TRANSP:TRANSPARENT"], "3"),
        (["X-MICROSOFT-MSNCALENDAR-BUSYSTATUS:WORKINGELSEWHERE"], "4"),
        (
            ["X-MICROSOFT-CDO-BUSYSTATUS:TENTATIVE", "X-MICROSOFT-CDO-INTENDEDSTATUS:BUSY"],
            "2",
        ),
        ([], "2"),
    ],
)
def test_f6_an_invitation_states_the_status_it_intends(lines: list[str], expected: str) -> None:
    assert parse_vcalendar(_ical(*lines))["intendedbusy"] == expected


@pytest.mark.parametrize(
    ("priority", "cdo", "expected"),
    [
        ("1", None, "2"),
        ("2", None, "2"),
        ("4", None, "2"),
        ("5", None, "1"),
        ("6", None, "0"),
        ("9", None, "0"),
        ("0", None, None),  # (unset)
        ("10", None, None),
        ("high", None, None),
        (None, None, None),
        ("1", "0", "0"),  # X-MICROSOFT-CDO-IMPORTANCE wins ([MS-OXCICAL] .17)
        ("9", "2", "2"),
        ("1", "7", "2"),  # ...when it is one of its three values
        (None, "2", "2"),
    ],
)
def test_f6_the_importance_an_invitation_states(
    priority: str | None, cdo: str | None, expected: str | None
) -> None:
    assert importance_of_event(priority, cdo) == expected


def test_f6_the_parser_reads_importance_off_both_spellings() -> None:
    assert parse_vcalendar(_ical("PRIORITY:1"))["importance"] == "2"
    assert parse_vcalendar(_ical("PRIORITY:7"))["importance"] == "0"
    assert (
        parse_vcalendar(_ical("X-MICROSOFT-MSNCALENDAR-IMPORTANCE:0", "PRIORITY:1"))["importance"]
        == "0"
    )
    assert "importance" not in parse_vcalendar(_ical())


# --------------------------------------------------------------------------- #
# The request message and the attendee's copy
# --------------------------------------------------------------------------- #


async def test_f6_a_high_priority_invitation_is_high_on_the_request_and_the_copy(
    duo: Fixture,  # noqa: F811
) -> None:
    factory, client = duo
    att = ews_as(client, ATT)
    _file(factory, _ical("PRIORITY:1"))

    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    copy = await one(att, "calendar", "IPM.Appointment")

    assert request.findtext(t("Importance")) == "High"
    assert copy.findtext(t("Importance")) == "High"


async def test_f6_a_low_priority_and_an_ordinary_one(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    att = ews_as(client, ATT)
    _file(factory, _ical("PRIORITY:9", uid="low"))
    _file(factory, _ical("PRIORITY:5", uid="normal"))
    _file(factory, _ical(uid="none"))

    importances = {
        r.findtext(t("UID")): r.findtext(t("Importance"))
        for r in await folder_items(att, "calendar", "IPM.Appointment")
    }
    assert importances == {"low": "Low", "normal": "Normal", "none": "Normal"}
    requests = {
        r.findtext(t("Importance"))
        for r in await folder_items(att, "inbox", "IPM.Schedule.Meeting.Request")
    }
    assert requests == {"Low", "Normal"}


async def test_f6_an_update_restates_the_importance(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    att = ews_as(client, ATT)
    _file(factory, _ical("PRIORITY:1", uid="u", sequence=0))
    _file(factory, _ical("PRIORITY:9", uid="u", sequence=1))
    assert (await one(att, "calendar", "IPM.Appointment")).findtext(t("Importance")) == "Low"

    _file(factory, _ical(uid="u", sequence=2))  # no priority any more: ordinary

    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("Importance")) == "Normal"
    with session_scope(factory) as session:
        rows = session.scalars(select(Item).where(Item.message_class == "IPM.Appointment")).all()
        keys = [p.prop_key for p in rows[0].properties]
        assert keys.count("ews:msg:Importance") == 0


async def test_f6_accepting_keeps_the_importance(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    att = ews_as(client, ATT)
    _file(factory, _ical("PRIORITY:1"))
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")

    (accepted,) = await att.accept_item(item_id_of(request))

    assert accepted.get("ResponseClass") == "Success"
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("Importance")) == "High"
    assert copy.findtext(t("MyResponseType")) == "Accept"


async def test_f6_the_reply_echoes_the_priority(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    att = ews_as(client, ATT)
    _file(factory, _ical("PRIORITY:1"))
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")

    await att.accept_item(item_id_of(request))

    from pyexchangeserver.store import OutboundMessage

    with session_scope(factory) as session:
        reply = session.scalars(select(OutboundMessage)).one()
        assert b"PRIORITY:1" in bytes(reply.mime_blob).replace(b"\r", b"")


@pytest.mark.parametrize(
    ("lines", "placed", "accepted"),
    [
        (["STATUS:TENTATIVE"], "Tentative", "Tentative"),
        (["STATUS:CONFIRMED"], "Tentative", "Busy"),
        (["TRANSP:TRANSPARENT"], "Free", "Free"),
        (["TRANSP:TRANSPARENT", "STATUS:CONFIRMED"], "Free", "Free"),
        (["TRANSP:OPAQUE", "STATUS:TENTATIVE"], "Tentative", "Busy"),
        ([], "Tentative", "Busy"),
    ],
)
async def test_f6_the_copy_follows_the_status_the_invitation_states(
    duo: Fixture,  # noqa: F811
    lines: list[str],
    placed: str,
    accepted: str,
) -> None:
    """Placed Tentative unless the organizer intends Free, and the status it intends once the
    attendee accepts ([MS-OXOCAL] 3.1.4.7.2.2, 3.1.4.8.1)."""
    factory, client = duo
    att = ews_as(client, ATT)
    _file(factory, _ical(*lines))
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("LegacyFreeBusyStatus")) == placed

    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    await att.accept_item(item_id_of(request))

    assert (await one(att, "calendar", "IPM.Appointment")).findtext(
        t("LegacyFreeBusyStatus")
    ) == accepted
