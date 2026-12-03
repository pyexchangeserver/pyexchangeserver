"""A proposed time for ONE occurrence of a series is recorded on the organizer's side.

[MS-OXOCAL] 3.1.4.8.5.3: a Meeting Response that proposes a new time sets the attendee's
recipient row (PidTagRecipientProposed / ProposedStartTime / ProposedEndTime). 2.2.4.10.4: "This
value cannot be TRUE for attendees in a recurring series" -- and 2.2.4.10.5: the proposed start is
the one "to set as the value of the PidLidAppointmentStartWhole property for the single-instance
Meeting object or Exception object": a proposal for one occurrence lives on that occurrence. An
answer that proposes nothing undoes it, and so does the organizer moving that occurrence.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element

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
    item_id_of,
    new_uid,
    one,
    t,
)
from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.meetings import (
    attendee_proposals,
    occurrence_proposals,
    restart_responses,
)
from pyexchangeserver.store import Item, Mailbox, SpecialFolder, session_scope, user_by_address

SERIES = (
    "<t:Recurrence><t:DailyRecurrence><t:Interval>1</t:Interval></t:DailyRecurrence>"
    "<t:NumberedRecurrence><t:StartDate>2026-11-02Z</t:StartDate>"
    "<t:NumberOfOccurrences>5</t:NumberOfOccurrences></t:NumberedRecurrence></t:Recurrence>"
)
DAY2 = "20261103T100000Z"
DAY3 = "20261104T100000Z"
PROPOSED = ("20261103T140000Z", "20261103T150000Z")


async def _series(client) -> tuple[EwsClient, EwsClient, str]:  # type: ignore[no-untyped-def]
    """ORG organizes a daily series with ATT; ``(org, att, the organizer's master ItemId)``."""
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    _message, master = await create(
        org,
        cal_xml(
            uid=new_uid(),
            start="2026-11-02T10:00:00Z",
            end="2026-11-02T11:00:00Z",
            required=[ATT],
            recurrence=SERIES,
        ),
    )
    return org, att, master


async def _occurrence(who: EwsClient, master: str, index: int) -> Element:
    """GetItem of the ``index``-th occurrence (AllProperties): the CalendarItem."""
    response = await who.call(
        "<m:GetItem><m:ItemShape><t:BaseShape>AllProperties</t:BaseShape></m:ItemShape><m:ItemIds>"
        f'<t:OccurrenceItemId RecurringMasterId="{master}" InstanceIndex="{index}"/>'
        "</m:ItemIds></m:GetItem>"
    )
    node = response.find(f".//{t('CalendarItem')}")
    assert node is not None
    return node


def _proposed(item: Element) -> list[tuple[str | None, str | None]]:
    """Every attendee's (ProposedStart, ProposedEnd) on a served CalendarItem that has one."""
    return [
        (a.findtext(t("ProposedStart")), a.findtext(t("ProposedEnd")))
        for a in item.iter(t("Attendee"))
        if a.find(t("ProposedStart")) is not None
    ]


async def _master(who: EwsClient, master: str) -> Element:
    (message,) = await who.get_item(master)
    item = message.find(f".//{t('CalendarItem')}")
    assert item is not None
    return item


def _organizers_series(factory, address: str) -> tuple[Mailbox, Item]:  # type: ignore[no-untyped-def]
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        item = next(
            row
            for row in session.scalars(select(Item).where(Item.mailbox_id == mailbox.id)).all()
            if row.folder.special_role == SpecialFolder.CALENDAR.value
        )
        _ = list(item.properties), list(item.recipients)
        session.expunge(item)
        session.expunge(mailbox)
        return mailbox, item


def _deliver_response(
    factory,  # type: ignore[no-untyped-def]
    *,
    method: str,
    uid: str,
    occurrence: str | None,
    partstat: str,
    stamp: str,
    start: str = "20261103T100000Z",
    end: str = "20261103T110000Z",
) -> None:
    """ATT's REPLY / COUNTER for the meeting, into the organizer's Inbox (as the relay would)."""
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp=stamp,
        dtstart=start,
        dtend=end,
        summary="Planning",
        organizer=Party(email=ORG),
        attendees=[Party(email=ATT, partstat=partstat)],
        method=method,
        recurrence_id=occurrence,
    )
    raw = build_meeting_email(
        organizer=Party(email=ATT),
        attendees=[Party(email=ORG)],
        subject="Planning",
        vcalendar=vcalendar,
        method=method,
    )
    with session_scope(factory) as session:
        user = user_by_address(session, ORG)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        deliver(session, mailbox, raw)


async def _uid_of(org: EwsClient, master: str) -> str:
    return (await _master(org, master)).findtext(t("UID")) or ""


async def test_f3_a_proposal_for_one_occurrence_is_recorded_on_that_occurrence(
    duo: Fixture,  # noqa: F811
) -> None:
    """The Mac's "Propose New Time" on one occurrence of an invitation (the local path: the COUNTER
    is filed straight into the organizer's mailbox)."""
    _factory, client = duo
    org, att, master = await _series(client)
    copy = await one(att, "calendar", "IPM.Appointment")
    occurrence = (await _occurrence(att, item_id_of(copy), 2)).find(t("ItemId"))
    assert occurrence is not None

    (proposed,) = await att.propose_new_time(
        occurrence.get("Id", ""), "2026-11-03T14:00:00Z", "2026-11-03T15:00:00Z"
    )

    assert proposed.get("ResponseClass") == "Success"
    assert _proposed(await _occurrence(org, master, 2)) == [
        ("2026-11-03T14:00:00Z", "2026-11-03T15:00:00Z")
    ]
    # ...for that occurrence alone: the series ([MS-OXOCAL] 2.2.4.10.4) and the others take none
    assert _proposed(await _master(org, master)) == []
    assert _proposed(await _occurrence(org, master, 3)) == []
    assert _proposed(await _occurrence(org, master, 1)) == []


async def test_f3_an_accept_that_proposes_a_time_keeps_both(duo: Fixture) -> None:  # noqa: F811
    """ "Accept this occurrence, but at 14:00": the answer and the proposal both land."""
    factory, client = duo
    org, att, master = await _series(client)
    copy = await one(att, "calendar", "IPM.Appointment")
    occurrence = (await _occurrence(att, item_id_of(copy), 2)).find(t("ItemId"))
    assert occurrence is not None

    (accepted,) = await att.accept_item(
        occurrence.get("Id", ""),
        proposed_start="2026-11-03T14:00:00Z",
        proposed_end="2026-11-03T15:00:00Z",
    )

    assert accepted.get("ResponseClass") == "Success"
    assert _proposed(await _occurrence(org, master, 2)) == [
        ("2026-11-03T14:00:00Z", "2026-11-03T15:00:00Z")
    ]
    _mailbox, series = _organizers_series(factory, ORG)
    exceptions = next(p.value_text for p in series.properties if p.prop_key.endswith("_exceptions"))
    assert '"AttendeeStatus": 3' in (exceptions or "")  # (the Accept itself is recorded too)


async def test_f3_a_later_answer_with_no_proposal_undoes_it(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    org, _att, master = await _series(client)
    uid = await _uid_of(org, master)
    _deliver_response(
        factory,
        method="COUNTER",
        uid=uid,
        occurrence=DAY2,
        partstat="TENTATIVE",
        stamp="20261101T100000Z",
        start=PROPOSED[0],
        end=PROPOSED[1],
    )
    assert len(_proposed(await _occurrence(org, master, 2))) == 1

    # an answer that is no later than the proposal (the REPLY that rode with it) undoes nothing
    _deliver_response(
        factory,
        method="REPLY",
        uid=uid,
        occurrence=DAY2,
        partstat="TENTATIVE",
        stamp="20261101T100000Z",
    )
    assert len(_proposed(await _occurrence(org, master, 2))) == 1

    # a LATER answer that proposes nothing does ([MS-OXOCAL] 3.1.4.8.5.3)
    _deliver_response(
        factory,
        method="REPLY",
        uid=uid,
        occurrence=DAY2,
        partstat="ACCEPTED",
        stamp="20261101T110000Z",
    )
    assert _proposed(await _occurrence(org, master, 2)) == []


async def test_f3_each_occurrence_keeps_its_own_proposal(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    org, _att, master = await _series(client)
    uid = await _uid_of(org, master)
    for day, start in ((DAY2, "20261103T140000Z"), (DAY3, "20261104T160000Z")):
        _deliver_response(
            factory,
            method="COUNTER",
            uid=uid,
            occurrence=day,
            partstat="TENTATIVE",
            stamp="20261101T100000Z",
            start=start,
            end=start[:9] + "170000Z",
        )

    second = _proposed(await _occurrence(org, master, 2))
    third = _proposed(await _occurrence(org, master, 3))
    assert second == [("2026-11-03T14:00:00Z", "2026-11-03T17:00:00Z")]
    assert third == [("2026-11-04T16:00:00Z", "2026-11-04T17:00:00Z")]

    # undoing one leaves the other
    _deliver_response(
        factory,
        method="REPLY",
        uid=uid,
        occurrence=DAY2,
        partstat="DECLINED",
        stamp="20261101T120000Z",
    )
    assert _proposed(await _occurrence(org, master, 2)) == []
    assert len(_proposed(await _occurrence(org, master, 3))) == 1


async def test_f3_an_outdated_proposal_is_not_recorded(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    org, _att, master = await _series(client)
    uid = await _uid_of(org, master)
    _deliver_response(
        factory,
        method="REPLY",
        uid=uid,
        occurrence=DAY2,
        partstat="ACCEPTED",
        stamp="20261101T120000Z",
    )

    # a proposal older than the answer already recorded for the occurrence
    _deliver_response(
        factory,
        method="COUNTER",
        uid=uid,
        occurrence=DAY2,
        partstat="TENTATIVE",
        stamp="20261101T100000Z",
        start=PROPOSED[0],
        end=PROPOSED[1],
    )

    assert _proposed(await _occurrence(org, master, 2)) == []


async def test_f3_a_proposal_for_an_instant_with_no_occurrence_is_discarded(
    duo: Fixture,  # noqa: F811
) -> None:
    """An instant the series has no occurrence at is nothing's occurrence: the proposal is not
    kept ([MS-OXOCAL] 3.1.4.8.5.2 discards a response to an instance that is not there)."""
    factory, client = duo
    org, _att, master = await _series(client)
    uid = await _uid_of(org, master)
    _deliver_response(
        factory,
        method="COUNTER",
        uid=uid,
        occurrence="20261103T103000Z",  # no occurrence starts then
        partstat="TENTATIVE",
        stamp="20261101T100000Z",
        start=PROPOSED[0],
        end=PROPOSED[1],
    )
    _mailbox, series = _organizers_series(factory, ORG)
    assert occurrence_proposals(series, "20261103T103000Z") == {}
    assert attendee_proposals(series) == {}


async def test_f3_a_whole_series_proposal_is_still_not_kept(duo: Fixture) -> None:  # noqa: F811
    """The earlier rule stands: "this value cannot be TRUE for attendees in a recurring series"."""
    factory, client = duo
    org, _att, master = await _series(client)
    uid = await _uid_of(org, master)
    _deliver_response(
        factory,
        method="COUNTER",
        uid=uid,
        occurrence=None,
        partstat="TENTATIVE",
        stamp="20261101T100000Z",
        start=PROPOSED[0],
        end=PROPOSED[1],
    )

    assert _proposed(await _master(org, master)) == []
    _mailbox, series = _organizers_series(factory, ORG)
    assert attendee_proposals(series) == {}


async def test_f3_moving_the_occurrence_voids_its_proposal(duo: Fixture) -> None:  # noqa: F811
    """A new time proposed for the old one is as void as the answer it came with."""
    factory, client = duo
    org, _att, master = await _series(client)
    uid = await _uid_of(org, master)
    for day, start in ((DAY2, "20261103T140000Z"), (DAY3, "20261104T160000Z")):
        _deliver_response(
            factory,
            method="COUNTER",
            uid=uid,
            occurrence=day,
            partstat="TENTATIVE",
            stamp="20261101T100000Z",
            start=start,
            end=start[:9] + "170000Z",
        )

    with session_scope(factory) as session:
        user = user_by_address(session, ORG)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        series = next(
            row
            for row in session.scalars(select(Item).where(Item.mailbox_id == mailbox.id)).all()
            if row.folder.special_role == SpecialFolder.CALENDAR.value
        )
        restart_responses(series, frozenset({ORG}), instance_id=DAY2)

    assert _proposed(await _occurrence(org, master, 2)) == []
    assert len(_proposed(await _occurrence(org, master, 3))) == 1


async def test_f3_a_single_meeting_keeps_its_own_proposal(duo: Fixture) -> None:  # noqa: F811
    """A single, non-recurring meeting keeps B14's behaviour: the proposal is the meeting's."""
    factory, client = duo
    org = ews_as(client, ORG)
    uid = new_uid()
    _message, meeting = await create(org, cal_xml(uid=uid, required=[ATT]))
    deliver_imip(
        factory,
        ORG,
        method="COUNTER",
        uid=uid,
        sender=ATT,
        organizer=Party(email=ORG),
        attendees=[Party(email=ATT, partstat="TENTATIVE")],
        start="20261103T140000Z",
        end="20261103T150000Z",
        dtstamp="20261101T100000Z",
    )

    assert _proposed(await _master(org, meeting)) == [
        ("2026-11-03T14:00:00Z", "2026-11-03T15:00:00Z")
    ]
