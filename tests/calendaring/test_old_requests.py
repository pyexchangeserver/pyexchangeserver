"""A newer meeting request retires the older one for the same meeting.

Exchange's calendar attendant removes the meeting messages a newer one replaces
(``RemoveOldMeetingMessages``, on by default; MTGS S02_TC03 R277). What goes is what the
out-of-date rule calls out of date -- [MS-OXOCAL] 3.1.5.2: "a Meeting Request object or Meeting
Update object becomes out-of-date when a more recent version is received and processed" -- as a
soft move to Deleted Items, the way an answered request leaves.
"""

from __future__ import annotations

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
    first_item_id,
    folder_items,
    item_id_of,
    new_uid,
    one,
    t,
)
from pyexchangeserver.content.imip import Party
from pyexchangeserver.store import Item, SpecialFolder, session_scope

UPDATE = (
    '<m:UpdateItem MessageDisposition="SaveOnly" ConflictResolution="AlwaysOverwrite" '
    'SendMeetingInvitationsOrCancellations="SendToAllAndSaveCopy"><m:ItemChanges>'
    '<t:ItemChange><t:ItemId Id="{id}"/><t:Updates><t:SetItemField>'
    '<t:FieldURI FieldURI="calendar:Location"/><t:CalendarItem>'
    "<t:Location>{where}</t:Location></t:CalendarItem></t:SetItemField>"
    "</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
)


async def _update_location(client, item_id: str, where: str) -> None:  # type: ignore[no-untyped-def]
    response = await client.call(UPDATE.format(id=item_id, where=where))
    classes = {el.get("ResponseClass") for el in response.iter() if el.get("ResponseClass")}
    assert classes == {"Success"}


async def test_m3_the_update_replaces_the_original_in_the_inbox(duo: Fixture) -> None:  # noqa: F811
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    _message, org_id = await create(org, cal_xml(uid=new_uid(), required=[ATT], location="Room 1"))
    first = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    first_id = item_id_of(first)

    await _update_location(org, org_id, "Room 2")

    (current,) = await folder_items(att, "inbox", "IPM.Schedule.Meeting.Request")
    assert current.findtext(t("Location")) == "Room 2"
    assert current.findtext(t("IsOutOfDate")) == "false"
    (kept,) = await folder_items(att, "deleteditems", "IPM.Schedule.Meeting.Request")
    assert kept.findtext(t("Location")) == "Room 1"
    assert kept.findtext(t("IsRead")) == "true"  # it was retired, not left unread in the Trash
    assert kept.findtext(t("IsOutOfDate")) == "true"
    # a soft move gives it a new ItemId (the old one leaves the Inbox for every client)
    assert item_id_of(kept) != first_id
    (message,) = await att.get_item(first_id)
    assert message.get("ResponseClass") == "Error"


async def test_m3_three_versions_leave_only_the_newest(duo: Fixture) -> None:  # noqa: F811
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    _message, org_id = await create(org, cal_xml(uid=new_uid(), required=[ATT], location="A"))
    await _update_location(org, org_id, "B")
    await _update_location(org, org_id, "C")
    (current,) = await folder_items(att, "inbox", "IPM.Schedule.Meeting.Request")
    assert current.findtext(t("Location")) == "C"
    kept = await folder_items(att, "deleteditems", "IPM.Schedule.Meeting.Request")
    assert sorted(i.findtext(t("Location")) or "" for i in kept) == ["A", "B"]


async def test_m3_other_meetings_requests_stay(duo: Fixture) -> None:  # noqa: F811
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    _message, first_id = await create(
        org, cal_xml(uid=new_uid(), subject="One", required=[ATT], location="A")
    )
    await create(org, cal_xml(uid=new_uid(), subject="Two", required=[ATT]))
    await _update_location(org, first_id, "B")
    requests = await folder_items(att, "inbox", "IPM.Schedule.Meeting.Request")
    assert sorted(r.findtext(t("Subject")) or "" for r in requests) == ["One", "Two"]


async def test_m3_an_answered_request_is_not_retired_twice(duo: Fixture) -> None:  # noqa: F811
    """An answered request already went to Deleted Items: the update that follows finds
    nothing of it in the Inbox, and itself stays."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    _message, org_id = await create(org, cal_xml(uid=new_uid(), required=[ATT], location="A"))
    first = await one(att, "inbox", "IPM.Schedule.Meeting.Request")
    (accepted,) = await att.accept_item(item_id_of(first))
    assert accepted.get("ResponseClass") == "Success"
    assert await folder_items(att, "inbox", "IPM.Schedule.Meeting.Request") == []

    await _update_location(org, org_id, "B")

    (current,) = await folder_items(att, "inbox", "IPM.Schedule.Meeting.Request")
    assert current.findtext(t("Location")) == "B"
    (answered,) = await folder_items(att, "deleteditems", "IPM.Schedule.Meeting.Request")
    assert answered.findtext(t("Location")) == "A"


async def test_m3_a_late_older_request_replaces_nothing(duo: Fixture) -> None:  # noqa: F811
    """An older SEQUENCE that arrives after a newer one changes nothing -- the newer request
    stays, the stale one is filed (marked out of date), and nobody is retired for it."""
    factory, client = duo
    att = ews_as(client, ATT)
    uid = new_uid()
    organizer = Party(email="carol@remote.example", name="Carol")
    for sequence, stamp in ((1, "20261101T090000Z"), (0, "20261101T080000Z")):
        deliver_imip(
            factory,
            ATT,
            method="REQUEST",
            uid=uid,
            sender=organizer.email,
            organizer=organizer,
            attendees=[Party(email=ATT)],
            sequence=sequence,
            dtstamp=stamp,
        )
    requests = await folder_items(att, "inbox", "IPM.Schedule.Meeting.Request")
    assert len(requests) == 2
    assert {r.findtext(t("IsOutOfDate")) for r in requests} == {"true", "false"}
    assert await folder_items(att, "deleteditems", "IPM.Schedule.Meeting.Request") == []


async def test_m3_one_occurrence_request_versus_the_series(duo: Fixture) -> None:  # noqa: F811
    """A series request is not out of date because one occurrence was edited, and an occurrence
    request is retired only by a newer version of THAT occurrence (what IsOutOfDate says)."""
    factory, client = duo
    att = ews_as(client, ATT)
    uid = new_uid()
    organizer = Party(email="carol@remote.example", name="Carol")

    def send(
        sequence: int,
        stamp: str,
        *,
        occurrence: str | None = None,
        start: str = "",
        rrule: str | None = None,
    ) -> None:
        deliver_imip(
            factory,
            ATT,
            method="REQUEST",
            uid=uid,
            sender=organizer.email,
            organizer=organizer,
            attendees=[Party(email=ATT)],
            sequence=sequence,
            dtstamp=stamp,
            recurrence_id=occurrence,
            rrule=rrule,
            **({"start": start, "end": start[:9] + "110000Z"} if start else {}),
        )

    day1, day2 = "20261102T100000Z", "20261103T100000Z"
    send(0, "20261101T080000Z", rrule="FREQ=DAILY;COUNT=5")
    send(1, "20261101T090000Z", occurrence=day1, start="20261102T140000Z")
    send(1, "20261101T090500Z", occurrence=day2, start="20261103T140000Z")
    inbox = await folder_items(att, "inbox", "IPM.Schedule.Meeting.Request")
    assert len(inbox) == 3  # the series' request and the two occurrences' stay

    send(2, "20261101T100000Z", occurrence=day1, start="20261102T150000Z")
    inbox = await folder_items(att, "inbox", "IPM.Schedule.Meeting.Request")
    assert len(inbox) == 3  # (day 1's older request left, its newer one came)
    gone = await folder_items(att, "deleteditems", "IPM.Schedule.Meeting.Request")
    assert len(gone) == 1
    assert gone[0].findtext(t("Start")) == "2026-11-02T14:00:00Z"


async def test_m3_it_is_a_soft_move_with_change_tracking(duo: Fixture) -> None:  # noqa: F811
    """SyncFolderItems on the Inbox tells a Mac the old request left (a Delete) and the update
    arrived (a Create)."""
    _factory, client = duo
    org, att = ews_as(client, ORG), ews_as(client, ATT)
    _message, org_id = await create(org, cal_xml(uid=new_uid(), required=[ATT], location="A"))
    (first_sync,) = await att.sync_folder_items("inbox")
    state = first_sync.findtext("{*}SyncState") or ""
    creates = first_sync.findall(f".//{t('Create')}")
    assert len(creates) == 1
    old_id = first_item_id(creates[0])

    await _update_location(org, org_id, "B")

    (second_sync,) = await att.sync_folder_items("inbox", state)
    deletes = [d.get("Id") for d in second_sync.findall(f".//{t('Delete')}/{t('ItemId')}")]
    new_creates = second_sync.findall(f".//{t('Create')}")
    assert deletes == [old_id]
    assert len(new_creates) == 1


async def test_m3_nothing_is_deleted_for_good(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    org = ews_as(client, ORG)
    _message, org_id = await create(org, cal_xml(uid=new_uid(), required=[ATT], location="A"))
    await _update_location(org, org_id, "B")
    with session_scope(factory) as session:
        stored = session.scalars(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        ).all()
        in_inbox = [i for i in stored if i.folder.special_role == SpecialFolder.INBOX.value]
        in_trash = [i for i in stored if i.folder.special_role == SpecialFolder.DELETED.value]
        assert (len(in_inbox), len(in_trash)) == (1, 1)  # moved, not deleted
