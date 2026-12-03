"""LegacyFreeBusyStatus NoData is storable and served faithfully on EWS.

[MS-OXWSCDATA] 2.2.5.17 LegacyFreeBusyType: NoData -- "there is no data for that recipient". The
MAPI status ([MS-OXOCAL] 2.2.1.2: 0..4) and [MS-ASCAL] BusyStatus 2.2.2.9 (0 Free .. 4 Working
elsewhere) have no such value, so for every reader but EWS an item marked NoData is Free (0): it
blocks nothing, the iMIP it mails says FREE / TRANSPARENT, the phone reads BusyStatus 0. MTGS
S02_TC02 R16502.
"""

from __future__ import annotations

from sqlalchemy import select

from meeting_fidelity_support import (
    ATT,
    ORG,
    Fixture,
    cal_xml,
    create,
    duo,  # noqa: F401  (the fixture)
    ews_as,
    get,
    new_uid,
    one,
    t,
)
from pyexchangeserver.meetings import calendar_prop
from pyexchangeserver.store import Item, session_scope


def _update(item_id: str, status: str) -> str:
    return (
        '<m:UpdateItem MessageDisposition="SaveOnly" ConflictResolution="AlwaysOverwrite" '
        'SendMeetingInvitationsOrCancellations="SendToNone"><m:ItemChanges>'
        f'<t:ItemChange><t:ItemId Id="{item_id}"/><t:Updates><t:SetItemField>'
        '<t:FieldURI FieldURI="calendar:LegacyFreeBusyStatus"/><t:CalendarItem>'
        f"<t:LegacyFreeBusyStatus>{status}</t:LegacyFreeBusyStatus></t:CalendarItem>"
        "</t:SetItemField></t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )


async def test_m9_nodata_is_stored_and_read_back(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    org = ews_as(client, ORG)
    message, item_id = await create(
        org, cal_xml(uid=new_uid(), legacy="NoData", required=[ATT]), "SendToNone"
    )
    assert message.get("ResponseClass") == "Success"
    _msg, item = await get(org, item_id)
    assert item is not None and item.findtext(t("LegacyFreeBusyStatus")) == "NoData"
    # ...Free for everything else: the stored status is the one EAS and iMIP understand
    with session_scope(factory) as session:
        stored = session.scalars(select(Item).where(Item.message_class == "IPM.Appointment")).one()
        assert calendar_prop(stored, "BusyStatus") == "0"


async def test_m9_a_later_status_replaces_it(duo: Fixture) -> None:  # noqa: F811
    _factory, client = duo
    org = ews_as(client, ORG)
    _message, item_id = await create(org, cal_xml(uid=new_uid(), legacy="NoData"), "SendToNone")

    for status in ("Busy", "Free", "NoData", "Tentative"):
        response = await org.call(_update(item_id, status))
        classes = {el.get("ResponseClass") for el in response.iter() if el.get("ResponseClass")}
        assert classes == {"Success"}
        _msg, item = await get(org, item_id)
        assert item is not None
        assert item.findtext(t("LegacyFreeBusyStatus")) == status, status


async def test_m9_nodata_does_not_block_time_or_go_to_the_attendees_as_busy(
    duo: Fixture,  # noqa: F811
) -> None:
    """Free/busy: the slot is Free. The invitation says FREE / TRANSPARENT (X-MICROSOFT-CDO-
    BUSYSTATUS has no NoData, [MS-OXCICAL] 2.1.3.1.1.20.31); the attendee's copy is Free."""
    factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    await create(
        org,
        cal_xml(
            uid=new_uid(),
            start="2026-11-04T10:00:00Z",
            end="2026-11-04T11:00:00Z",
            legacy="NoData",
            required=[ATT],
        ),
    )
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("LegacyFreeBusyStatus")) == "Free"
    (availability,) = await att.get_user_availability(
        ORG, start="2026-11-04T00:00:00Z", end="2026-11-05T00:00:00Z"
    )
    types = [e.text for e in availability.iter() if e.tag.endswith("BusyType")]
    assert types in ([], ["Free"])  # (nothing, or a Free row -- never Busy)
    with session_scope(factory) as session:
        request = session.scalars(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        ).one()
        assert request.mime_blob is not None
        assert b"X-MICROSOFT-CDO-BUSYSTATUS:FREE" in bytes(request.mime_blob).replace(b"\r", b"")
        assert b"TRANSP:TRANSPARENT" in bytes(request.mime_blob).replace(b"\r", b"")
