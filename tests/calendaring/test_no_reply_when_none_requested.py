"""No REPLY is mailed when the organizer asked for no response.

[MS-OXOCAL] 3.1.4.8.4: "The client SHOULD NOT send a Meeting Response object if ... The value of
the PidTagResponseRequested property on the Meeting Request object is set to FALSE" (the example
it gives: a very large number of attendees and an organizer who does not want the Inbox flooded)
or if the attendee is also the meeting organizer. [MS-OXCICAL] 2.1.3.1.1.20.2.5: the property is
TRUE when any ATTENDEE has RSVP=TRUE, else FALSE. The answer itself is still given: the calendar
copy, the request leaving the Inbox, the saved copy the MessageDisposition asks for. A new-time
PROPOSAL is the attendee's own request to the organizer ([MS-OXOCAL] 3.1.4.8.4.1, RFC 5546
3.2.7: COUNTER is independent of RSVP) and is still sent.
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
from pyexchangeserver.store import OutboundMessage, session_scope

REQUEST = "IPM.Schedule.Meeting.Request"
RESPONSE = "IPM.Schedule.Meeting.Resp"
CAROL = Party(email="carol@remote.example", name="Carol")


def _respond(kind: str, reference: str, disposition: str, extra: str = "") -> str:
    return (
        f'<m:CreateItem MessageDisposition="{disposition}"><m:Items><t:{kind}>'
        f'<t:ReferenceItemId Id="{reference}"/>{extra}</t:{kind}></m:Items></m:CreateItem>'
    )


def _classes(response) -> set[str | None]:  # type: ignore[no-untyped-def]
    return {el.get("ResponseClass") for el in response.iter() if el.get("ResponseClass")}


def _remote_mail(factory) -> list[OutboundMessage]:  # type: ignore[no-untyped-def]
    with session_scope(factory) as session:
        rows = session.scalars(select(OutboundMessage)).all()
        for row in rows:
            session.expunge(row)
        return list(rows)


async def _local_request(client, *, resp_req: bool) -> str:  # type: ignore[no-untyped-def]
    """ORG invites ATT; the id of the request in ATT's Inbox."""
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(org, cal_xml(uid=new_uid(), required=[ATT], resp_req=resp_req))
    return item_id_of(await one(att, "inbox", REQUEST))


@pytest.mark.parametrize("kind", ["AcceptItem", "TentativelyAcceptItem", "DeclineItem"])
@pytest.mark.parametrize("disposition", ["SendOnly", "SendAndSaveCopy"])
async def test_f2_ews_answers_mail_nothing_when_no_response_was_requested(
    duo: Fixture,  # noqa: F811
    kind: str,
    disposition: str,
) -> None:
    factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    reference = await _local_request(client, resp_req=False)

    response = await att.call(_respond(kind, reference, disposition))

    assert _classes(response) == {"Success"}
    assert await folder_items(org, "inbox", RESPONSE) == []  # the organizer hears nothing
    assert _remote_mail(factory) == []
    assert await folder_items(att, "inbox", REQUEST) == []  # ...but the request is answered
    copies = await folder_items(att, "calendar", "IPM.Appointment")
    if kind == "DeclineItem":
        assert copies == []
    else:
        (copy,) = copies
        expected = "Accept" if kind == "AcceptItem" else "Tentative"
        assert copy.findtext(t("MyResponseType")) == expected
    # The response item is created where the disposition says: a SendAndSaveCopy keeps its copy in
    # Sent Items, a SendOnly keeps none.
    kept = await folder_items(att, "sentitems", RESPONSE)
    assert len(kept) == (1 if disposition == "SendAndSaveCopy" else 0)


async def test_f2_ews_save_only_still_saves_the_draft(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    reference = await _local_request(client, resp_req=False)

    response = await att.call(_respond("AcceptItem", reference, "SaveOnly"))

    assert _classes(response) == {"Success"}
    assert await folder_items(org, "inbox", RESPONSE) == []
    assert len(await folder_items(att, "drafts", RESPONSE)) == 1
    assert len(await folder_items(att, "calendar", "IPM.Appointment")) == 1


async def test_f2_ews_a_remote_organizer_is_mailed_nothing(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    att = ews_as(client, ATT)
    deliver_imip(
        factory,
        ATT,
        method="REQUEST",
        uid=new_uid(),
        sender=CAROL.email,
        organizer=CAROL,
        attendees=[Party(email=ATT)],
        response_requested=False,
    )
    request = await one(att, "inbox", REQUEST)
    assert request.findtext(t("IsResponseRequested")) == "false"

    (accepted,) = await att.accept_item(item_id_of(request))

    assert accepted.get("ResponseClass") == "Success"
    assert _remote_mail(factory) == []
    assert len(await folder_items(att, "calendar", "IPM.Appointment")) == 1


async def test_f2_ews_a_requested_response_is_mailed_as_before(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    reference = await _local_request(client, resp_req=True)

    (accepted,) = await att.accept_item(reference)

    assert accepted.get("ResponseClass") == "Success"
    assert len(await folder_items(org, "inbox", RESPONSE)) == 1
    assert len(await folder_items(att, "sentitems", RESPONSE)) == 1


async def test_f2_ews_answering_from_the_calendar_copy_is_the_same_answer(
    duo: Fixture,  # noqa: F811
) -> None:
    """The Mac answers from the event, not the request message: the copy carries what the
    organizer asked (M1), so the same rule applies."""
    factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await _local_request(client, resp_req=False)
    copy = await one(att, "calendar", "IPM.Appointment")

    (declined,) = await att.decline_item(item_id_of(copy))

    assert declined.get("ResponseClass") == "Success"
    assert await folder_items(org, "inbox", RESPONSE) == []
    assert await folder_items(att, "inbox", REQUEST) == []


async def test_f2_ews_a_proposed_new_time_is_still_sent(duo: Fixture) -> None:  # noqa: F811
    """ProposeNewTime is the attendee's own request to the organizer, not a reply to be spared."""
    factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    reference = await _local_request(client, resp_req=False)

    (proposed,) = await att.propose_new_time(
        reference, "2026-11-02T14:00:00Z", "2026-11-02T15:00:00Z"
    )

    assert proposed.get("ResponseClass") == "Success"
    (counter,) = await folder_items(org, "inbox", RESPONSE)
    assert counter.findtext(t("ProposedStart")) == "2026-11-02T14:00:00Z"


async def test_f2_ews_an_answer_that_proposes_a_time_sends_only_the_proposal(
    duo: Fixture,  # noqa: F811
) -> None:
    """Accept + a new time: the REPLY is spared, the COUNTER (carrying the Accept) goes."""
    factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    reference = await _local_request(client, resp_req=False)

    (accepted,) = await att.accept_item(
        reference, proposed_start="2026-11-02T14:00:00Z", proposed_end="2026-11-02T15:00:00Z"
    )

    assert accepted.get("ResponseClass") == "Success"
    (counter,) = await folder_items(org, "inbox", RESPONSE)
    assert counter.findtext(t("ProposedStart")) == "2026-11-02T14:00:00Z"
    assert counter.findtext(t("ItemClass")) == "IPM.Schedule.Meeting.Resp.Pos"


async def test_f2_ews_a_room_still_answers_the_request_it_books(duo: Fixture) -> None:  # noqa: F811
    """The room's booking attendant is the server answering for a resource, not a client sparing
    the organizer a reply: it always says whether the room took the slot."""
    from meeting_fidelity_support import ROOM

    factory, client = duo
    org = ews_as(client, ORG)
    await create(org, cal_xml(uid=new_uid(), resources=[ROOM], resp_req=False))

    replies = await folder_items(org, "inbox", RESPONSE)

    assert len(replies) == 1
    assert replies[0].findtext(t("ItemClass")) == "IPM.Schedule.Meeting.Resp.Pos"


async def test_f2_ews_the_organizer_answering_their_own_meeting_mails_nobody(
    duo: Fixture,  # noqa: F811
) -> None:
    """[MS-OXOCAL] 3.1.4.8.4: no Meeting Response when "the attendee is also the meeting
    organizer" (a copy of the organizer's own invitation that looped back)."""
    factory, client = duo
    org = ews_as(client, ORG)
    uid = new_uid()
    await create(org, cal_xml(uid=uid, required=[ATT]))
    me = Party(email=ORG, name="Olivia Organizer")
    deliver_imip(
        factory,
        ORG,
        method="REQUEST",
        uid=uid,
        sender=ORG,
        organizer=me,
        attendees=[Party(email=ATT)],
    )
    looped = await one(org, "inbox", REQUEST)

    (accepted,) = await org.accept_item(item_id_of(looped))

    assert accepted.get("ResponseClass") == "Success"
    assert await folder_items(org, "inbox", RESPONSE) == []
    assert _remote_mail(factory) == []
