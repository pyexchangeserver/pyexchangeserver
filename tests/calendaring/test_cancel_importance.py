"""A meeting cancellation (and a response) states its own importance.

[MS-OXCICAL] 2.1.3.1.1.20.17 / .32 / .43: the PidTagImportance of an imported iCalendar object is
X-MICROSOFT-CDO-IMPORTANCE (0 / 1 / 2), else PRIORITY (1-4 high, 5 normal, 6-9 low, 0 unset) --
whatever the METHOD. B15 F6 applied it to the REQUEST message and the attendee's copy only; seen on
staging, a ``PRIORITY:1`` CANCEL filed with Importance Normal (Outlook sends its cancellations
High). The cancellation, a COUNTER and a REPLY now carry it too (EWS ``t:Importance``, EAS
``email:Importance``), and the attendee's calendar copy keeps the importance of its REQUEST.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from meeting_fidelity_support import (
    ATT,
    ORG,
    Fixture,
    duo,  # noqa: F401  (the fixture)
    ews_as,
    one,
    t,
)
from pyexchangeserver.content.imip import (
    MeetingReply,
    Party,
    build_meeting_email,
    build_vcalendar,
    extract_meeting_cancellation,
    extract_meeting_counter,
    extract_meeting_reply,
)
from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import Item, Mailbox, session_scope, user_by_address

CAROL = Party(email="carol@remote.example", name="Carol")
STATED = ("PRIORITY:", "X-MICROSOFT-CDO-IMPORTANCE:", "X-MICROSOFT-MSNCALENDAR-IMPORTANCE:")


def _ical(
    method: str,
    *riders: str,
    uid: str = "k1",
    sequence: int = 0,
    organizer: Party = CAROL,
    attendees: tuple[Party, ...] | None = None,
) -> str:
    """A calendar whose importance riders are exactly ``riders`` (the builder's own dropped)."""
    base = build_vcalendar(
        uid=uid,
        dtstamp="20261101T080000Z",
        dtstart="20261102T100000Z",
        dtend="20261102T110000Z",
        summary="Planning",
        organizer=organizer,
        attendees=list(attendees if attendees is not None else (Party(email=ATT),)),
        method=method,
        sequence=sequence,
    ).split("\r\n")
    tail = ["END:VEVENT", "END:VCALENDAR", ""]
    assert base[-3:] == tail
    head = [ln for ln in base[:-3] if not ln.startswith(STATED)]
    return "\r\n".join([*head, *riders, *tail])


def _file(
    factory,  # type: ignore[no-untyped-def]
    vcalendar: str,
    *,
    method: str,
    to: str = ATT,
    sender: Party = CAROL,
) -> None:
    raw = build_meeting_email(
        organizer=sender,
        attendees=[Party(email=to)],
        subject="Planning",
        vcalendar=vcalendar,
        method=method,
    )
    with session_scope(factory) as session:
        user = user_by_address(session, to)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        deliver(session, mailbox, raw)


# --------------------------------------------------------------------------- #
# What the parsers hand over
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("riders", "expected"),
    [
        (["PRIORITY:1"], "2"),
        (["PRIORITY:4"], "2"),
        (["PRIORITY:5"], "1"),
        (["PRIORITY:9"], "0"),
        (["X-MICROSOFT-CDO-IMPORTANCE:2"], "2"),
        (["X-MICROSOFT-CDO-IMPORTANCE:0", "PRIORITY:1"], "0"),  # the CDO property wins
        (["X-MICROSOFT-MSNCALENDAR-IMPORTANCE:2", "PRIORITY:9"], "2"),
        ([], None),
        (["PRIORITY:0"], None),  # unset
    ],
)
def test_k1_each_method_reads_the_importance_off_both_spellings(
    riders: list[str], expected: str | None
) -> None:
    cancel = extract_meeting_cancellation(
        build_meeting_email(
            organizer=CAROL,
            attendees=[Party(email=ATT)],
            subject="Planning",
            vcalendar=_ical("CANCEL", *riders),
            method="CANCEL",
        )
    )
    counter = extract_meeting_counter(
        build_meeting_email(
            organizer=Party(email=ATT),
            attendees=[CAROL],
            subject="Planning",
            vcalendar=_ical("COUNTER", *riders, organizer=CAROL),
            method="COUNTER",
        )
    )
    reply = extract_meeting_reply(
        build_meeting_email(
            organizer=Party(email=ATT),
            attendees=[CAROL],
            subject="Planning",
            vcalendar=_ical("REPLY", *riders, attendees=(Party(email=ATT, partstat="ACCEPTED"),)),
            method="REPLY",
        )
    )
    assert cancel is not None and counter is not None and isinstance(reply, MeetingReply)
    assert cancel.get("importance") == expected
    assert counter.get("importance") == expected
    assert reply.importance == expected


# --------------------------------------------------------------------------- #
# The stored cancellation, served over EWS
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("riders", "served"),
    [
        (["PRIORITY:1"], "High"),
        (["X-MICROSOFT-CDO-IMPORTANCE:2"], "High"),
        (["PRIORITY:9"], "Low"),
        (["PRIORITY:5"], "Normal"),
        ([], "Normal"),
        # the CDO property outranks PRIORITY ([MS-OXCICAL] 2.1.3.1.1.20.17 "otherwise")
        (["X-MICROSOFT-CDO-IMPORTANCE:1", "PRIORITY:1"], "Normal"),
    ],
)
async def test_k1_a_cancellation_is_filed_with_the_importance_it_states(
    duo: Fixture,  # noqa: F811
    riders: list[str],
    served: str,
) -> None:
    factory, client = duo
    att = ews_as(client, ATT)
    _file(factory, _ical("REQUEST"), method="REQUEST")
    _file(factory, _ical("CANCEL", *riders, sequence=1), method="CANCEL")

    cancellation = await one(att, "inbox", "IPM.Schedule.Meeting.Canceled")

    assert cancellation.findtext(t("Importance")) == served


async def test_k1_the_calendar_copy_keeps_the_importance_of_its_request(
    duo: Fixture,  # noqa: F811
) -> None:
    """The cancellation message is its own message: its priority does not rewrite the copy's."""
    factory, client = duo
    att = ews_as(client, ATT)
    _file(factory, _ical("REQUEST", "PRIORITY:9"), method="REQUEST")
    _file(factory, _ical("CANCEL", "PRIORITY:1", sequence=1), method="CANCEL")

    cancellation = await one(att, "inbox", "IPM.Schedule.Meeting.Canceled")
    copy = await one(att, "calendar", "IPM.Appointment")

    assert cancellation.findtext(t("Importance")) == "High"
    assert copy.findtext(t("Importance")) == "Low"
    assert (copy.findtext(t("Subject")) or "").startswith("Canceled:")


async def test_k1_a_high_cancellation_is_stored_once_with_both_spellings(
    duo: Fixture,  # noqa: F811
) -> None:
    """The EWS name and the MAPI long (what EAS reads), one row each."""
    factory, _client = duo
    _file(factory, _ical("REQUEST"), method="REQUEST")
    _file(factory, _ical("CANCEL", "PRIORITY:1", sequence=1), method="CANCEL")

    with session_scope(factory) as session:
        (cancelled,) = session.scalars(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Canceled")
        ).all()
        rows = {(p.prop_key, p.value_text) for p in cancelled.properties}
        keys = [p.prop_key for p in cancelled.properties]
    assert ("ews:msg:Importance", "High") in rows
    assert ("tag:0x0017", "2") in rows
    assert keys.count("ews:msg:Importance") == 1
    assert keys.count("tag:0x0017") == 1


async def test_k1_an_ordinary_cancellation_stores_no_importance_rows(
    duo: Fixture,  # noqa: F811
) -> None:
    factory, _client = duo
    _file(factory, _ical("REQUEST"), method="REQUEST")
    _file(factory, _ical("CANCEL", sequence=1), method="CANCEL")

    with session_scope(factory) as session:
        (cancelled,) = session.scalars(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Canceled")
        ).all()
        keys = {p.prop_key for p in cancelled.properties}
    assert "ews:msg:Importance" not in keys
    assert "tag:0x0017" not in keys


# --------------------------------------------------------------------------- #
# A response the organizer receives
# --------------------------------------------------------------------------- #


async def test_k1_a_counter_and_a_reply_carry_their_importance(
    duo: Fixture,  # noqa: F811
) -> None:
    factory, client = duo
    org = ews_as(client, ORG)
    organizer = Party(email=ORG, name="Olivia Organizer")
    attendee = Party(email=ATT, partstat="TENTATIVE")
    _file(
        factory,
        _ical("COUNTER", "PRIORITY:1", uid="c1", organizer=organizer, attendees=(attendee,)),
        method="COUNTER",
        to=ORG,
        sender=Party(email=ATT),
    )
    _file(
        factory,
        _ical(
            "REPLY",
            "X-MICROSOFT-CDO-IMPORTANCE:2",
            uid="r1",
            organizer=organizer,
            attendees=(Party(email=ATT, partstat="ACCEPTED"),),
        ),
        method="REPLY",
        to=ORG,
        sender=Party(email=ATT),
    )
    _file(
        factory,
        _ical(
            "REPLY",
            uid="r2",
            organizer=organizer,
            attendees=(Party(email=ATT, partstat="DECLINED"),),
        ),
        method="REPLY",
        to=ORG,
        sender=Party(email=ATT),
    )

    tentative = await one(org, "inbox", "IPM.Schedule.Meeting.Resp.Tent")
    accepted = await one(org, "inbox", "IPM.Schedule.Meeting.Resp.Pos")
    declined = await one(org, "inbox", "IPM.Schedule.Meeting.Resp.Neg")

    assert tentative.findtext(t("Importance")) == "High"
    assert accepted.findtext(t("Importance")) == "High"
    assert declined.findtext(t("Importance")) == "Normal"
