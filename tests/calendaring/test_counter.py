"""A response that proposes a new time keeps its own response type.

[MS-OXOCAL] 3.1.4.8.4.1: a proposal goes "along with the response, whether Accept, Tentatively
Accept, or Decline"; 3.1.4.8.5.3: recording it leaves the response recorded as it was;
[MS-OXCICAL] 2.1.3.1.1.1 / 2.1.3.1.1.20.2.3: a COUNTER's PARTSTAT is exported from the Meeting
Response's class. MS-OXWSMTGS S01_TC02 R139.
"""

from __future__ import annotations

import asyncio

import pytest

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

# --------------------------------------------------------------------------- M2

PROPOSAL = ("2026-11-03T14:00:00Z", "2026-11-03T15:00:00Z")


async def _organizer_sees(org, uid: str):  # type: ignore[no-untyped-def]
    """(the attendee's ResponseType on the organizer's meeting, the organizer's response mails)."""
    meeting = await one(org, "calendar", "IPM.Appointment")
    attendee = meeting.find(f"{t('RequiredAttendees')}/{t('Attendee')}")
    assert attendee is not None
    responses = await folder_items(org, "inbox", "IPM.Schedule.Meeting.Resp")
    return attendee.findtext(t("ResponseType")), responses


async def _propose(att, verb: str, request_id: str) -> None:  # type: ignore[no-untyped-def]
    start, end = PROPOSAL
    if verb == "ProposeNewTime":
        (message,) = await att.propose_new_time(request_id, start, end)
    else:
        message = (
            await {
                "AcceptItem": lambda: att.accept_item(
                    request_id, proposed_start=start, proposed_end=end
                ),
                "TentativelyAcceptItem": lambda: att.accept_item(
                    request_id, tentative=True, proposed_start=start, proposed_end=end
                ),
                "DeclineItem": lambda: att.decline_item(
                    request_id, proposed_start=start, proposed_end=end
                ),
            }[verb]()
        )[0]
    assert message.get("ResponseClass") == "Success", verb


@pytest.mark.parametrize(
    ("verb", "seen", "klass"),
    [
        # [MS-OXOCAL] 3.1.4.8.4.1: the proposal goes ALONG WITH the response, whichever it is;
        # 3.1.4.8.5.3: recording the proposal does not change the response recorded.
        ("AcceptItem", "Accept", "IPM.Schedule.Meeting.Resp.Pos"),
        ("TentativelyAcceptItem", "Tentative", "IPM.Schedule.Meeting.Resp.Tent"),
        ("DeclineItem", "Decline", "IPM.Schedule.Meeting.Resp.Neg"),
        # (Outlook's bare "Propose New Time" is a tentative response.)
        ("ProposeNewTime", "Tentative", "IPM.Schedule.Meeting.Resp.Tent"),
    ],
)
async def test_m2_a_response_with_a_proposal_keeps_its_own_response_type(
    duo: Fixture,  # noqa: F811
    verb: str,
    seen: str,
    klass: str,
) -> None:
    """MS-OXWSMTGS S01_TC02 R139: AcceptItem + ProposedStart/End is an Accept, not a Tentative."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    uid = new_uid()
    await create(org, cal_xml(uid=uid, required=[ATT], allow_new_time=True))
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    await _propose(att, verb, item_id_of(request))

    status, responses = await _organizer_sees(org, uid)
    assert status == seen
    assert responses, "the organizer was sent no response"
    assert {r.findtext(t("ItemClass")) for r in responses} == {klass}
    proposals = [r for r in responses if r.findtext(t("ProposedStart"))]
    assert len(proposals) == 1
    assert proposals[0].findtext(t("ProposedStart")) == PROPOSAL[0]
    assert proposals[0].findtext(t("ProposedEnd")) == PROPOSAL[1]


async def test_m2_the_organizers_meeting_lists_the_proposal_beside_the_response(
    duo: Fixture,  # noqa: F811
) -> None:
    """[MS-OXOCAL] 3.1.4.8.5.3 / [MS-OXWSMTGS] AttendeeType (2013+): ResponseType and
    ProposedStart / ProposedEnd, together."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(org, cal_xml(uid=new_uid(), required=[ATT], allow_new_time=True))
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    await _propose(att, "AcceptItem", item_id_of(request))

    meeting = await one(org, "calendar", "IPM.Appointment")
    attendee = meeting.find(f"{t('RequiredAttendees')}/{t('Attendee')}")
    assert attendee is not None
    assert [child.tag.rsplit("}", 1)[-1] for child in attendee] == [
        "Mailbox",
        "ResponseType",
        "LastResponseTime",
        "ProposedStart",
        "ProposedEnd",
    ]
    assert attendee.findtext(t("ProposedStart")) == PROPOSAL[0]
    assert attendee.findtext(t("ProposedEnd")) == PROPOSAL[1]

    # An Exchange 2010 caller has no such elements in its schema: it is not sent them.
    old = ews_as(client, ORG, "Exchange2010_SP2")
    (message,) = await old.get_item(item_id_of(meeting), shape="AllProperties")
    served = message.find(f".//{t('RequiredAttendees')}/{t('Attendee')}")
    assert served is not None and served.find(t("ProposedStart")) is None
    assert served.findtext(t("ResponseType")) == "Accept"


async def test_m2_a_later_answer_without_a_proposal_withdraws_it(duo: Fixture) -> None:  # noqa: F811
    """[MS-OXOCAL] 3.1.4.8.5.3: a response with no proposal after one with it undoes the
    proposal."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(org, cal_xml(uid=new_uid(), required=[ATT], allow_new_time=True))
    request = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    await _propose(att, "TentativelyAcceptItem", item_id_of(request))
    meeting = await one(org, "calendar", "IPM.Appointment")
    assert meeting.find(f".//{t('Attendee')}/{t('ProposedStart')}") is not None

    # The attendee changes their mind from their calendar copy, proposing nothing; the REPLY
    # is a later message than the proposal.
    copy = await one(att, "calendar", "IPM.Appointment")
    await asyncio.sleep(1.1)  # (iMIP DTSTAMPs order answers to the second)
    (accepted,) = await att.accept_item(item_id_of(copy))
    assert accepted.get("ResponseClass") == "Success"

    meeting = await one(org, "calendar", "IPM.Appointment")
    attendee = meeting.find(f"{t('RequiredAttendees')}/{t('Attendee')}")
    assert attendee is not None
    assert attendee.findtext(t("ResponseType")) == "Accept"
    assert attendee.find(t("ProposedStart")) is None


@pytest.mark.parametrize(
    ("partstat", "seen", "klass"),
    [
        # Outlook's "Decline and Propose New Time" / "Accept ... propose" reach us through
        # Exchange as COUNTER with the response's own PARTSTAT ([MS-OXCICAL] 2.1.3.1.1.20.2.3).
        ("DECLINED", "Decline", "IPM.Schedule.Meeting.Resp.Neg"),
        ("ACCEPTED", "Accept", "IPM.Schedule.Meeting.Resp.Pos"),
        ("TENTATIVE", "Tentative", "IPM.Schedule.Meeting.Resp.Tent"),
        # no usable PARTSTAT: the bare proposal Outlook calls tentative
        ("NEEDS-ACTION", "Tentative", "IPM.Schedule.Meeting.Resp.Tent"),
    ],
)
async def test_m2_an_inbound_counter_records_the_partstat_it_carries(
    duo: Fixture,  # noqa: F811
    partstat: str,
    seen: str,
    klass: str,
) -> None:
    factory, client = duo
    org = ews_as(client, ORG)
    uid = new_uid()
    outsider = "gina@gmail.example"
    await create(org, cal_xml(uid=uid, required=[outsider], allow_new_time=True))
    deliver_imip(
        factory,
        ORG,
        method="COUNTER",
        uid=uid,
        sender=outsider,
        organizer=Party(email=ORG, name="Olivia Organizer"),
        attendees=[Party(email=outsider, partstat=partstat)],
        start="20261103T140000Z",
        end="20261103T150000Z",
    )
    status, responses = await _organizer_sees(org, uid)
    assert status == seen
    (response,) = responses
    assert response.findtext(t("ItemClass")) == klass
    assert response.findtext(t("ProposedStart")) == "2026-11-03T14:00:00Z"
    meeting = await one(org, "calendar", "IPM.Appointment")
    attendee = meeting.find(f"{t('RequiredAttendees')}/{t('Attendee')}")
    assert attendee is not None and attendee.findtext(t("ProposedEnd")) == "2026-11-03T15:00:00Z"
