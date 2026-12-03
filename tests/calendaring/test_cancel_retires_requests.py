"""An inbound CANCEL retires the cancelled meeting's older requests.

Exchange's calendar attendant removes the meeting messages a newer one replaces
(``RemoveOldMeetingMessages``, on by default); a cancellation is a newer version of the meeting
([MS-OXOCAL] 3.1.5.3) and every request it follows is out of date ([MS-OXOCAL] 3.1.5.2: "a Meeting
Request object or Meeting Update object becomes out-of-date when a more recent version is received
and processed"). The invitation goes to Deleted Items the way an answered one and a replaced one
do: read, soft-moved under a new ItemId, so EWS and EAS both see it leave the Inbox.

A cancellation of one occurrence retires only the requests about that occurrence; a series
cancellation retires the series' requests and its occurrences' requests.
"""

from __future__ import annotations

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

REQUEST = "IPM.Schedule.Meeting.Request"
CANCELED = "IPM.Schedule.Meeting.Canceled"
CAROL = Party(email="carol@remote.example", name="Carol")
DAY1, DAY2 = "20261102T100000Z", "20261103T100000Z"


def _send(
    factory,  # type: ignore[no-untyped-def]
    uid: str,
    *,
    method: str = "REQUEST",
    sequence: int = 0,
    stamp: str = "20261101T080000Z",
    occurrence: str | None = None,
    start: str = "20261102T100000Z",
    rrule: str | None = None,
    to: str = ATT,
    organizer: Party = CAROL,
) -> None:
    deliver_imip(
        factory,
        to,
        method=method,
        uid=uid,
        sender=organizer.email,
        organizer=organizer,
        attendees=[Party(email=to)],
        sequence=sequence,
        dtstamp=stamp,
        recurrence_id=occurrence,
        rrule=rrule,
        start=start,
        end=start[:9] + "110000Z",
    )


async def test_f1_the_cancellation_replaces_the_invitation_in_the_inbox(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    att = ews_as(client, ATT)
    uid = new_uid()
    _send(factory, uid)
    first = await one(att, "inbox", REQUEST)
    first_id = item_id_of(first)

    _send(factory, uid, method="CANCEL", sequence=1, stamp="20261101T090000Z")

    assert await folder_items(att, "inbox", REQUEST) == []
    (cancellation,) = await folder_items(att, "inbox", CANCELED)
    assert cancellation.findtext(t("Subject")) == "Planning"
    (kept,) = await folder_items(att, "deleteditems", REQUEST)
    assert kept.findtext(t("IsRead")) == "true"  # retired, not left unread in the Trash
    assert item_id_of(kept) != first_id  # a soft move: the Inbox id leaves every client
    (message,) = await att.get_item(first_id)
    assert message.get("ResponseClass") == "Error"
    # the calendar copy is the cancelled meeting, exactly as before
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("IsCancelled")) == "true"


async def test_f1_a_cancellation_of_the_series_retires_the_series_and_its_occurrences(
    duo: Fixture,  # noqa: F811
) -> None:
    factory, client = duo
    att = ews_as(client, ATT)
    uid = new_uid()
    _send(factory, uid, rrule="FREQ=DAILY;COUNT=5")
    _send(factory, uid, sequence=1, stamp="20261101T090000Z", occurrence=DAY1, start=DAY1)
    _send(factory, uid, sequence=1, stamp="20261101T090500Z", occurrence=DAY2, start=DAY2)
    assert len(await folder_items(att, "inbox", REQUEST)) == 3

    _send(
        factory,
        uid,
        method="CANCEL",
        sequence=2,
        stamp="20261101T100000Z",
        rrule="FREQ=DAILY;COUNT=5",
    )

    assert await folder_items(att, "inbox", REQUEST) == []
    assert len(await folder_items(att, "deleteditems", REQUEST)) == 3
    assert len(await folder_items(att, "inbox", CANCELED)) == 1


async def test_f1_a_cancellation_of_one_occurrence_retires_only_that_occurrences_requests(
    duo: Fixture,  # noqa: F811
) -> None:
    factory, client = duo
    att = ews_as(client, ATT)
    uid = new_uid()
    _send(factory, uid, rrule="FREQ=DAILY;COUNT=5")
    _send(factory, uid, sequence=1, stamp="20261101T090000Z", occurrence=DAY1, start=DAY1)
    _send(factory, uid, sequence=1, stamp="20261101T090500Z", occurrence=DAY2, start=DAY2)

    _send(
        factory,
        uid,
        method="CANCEL",
        sequence=2,
        stamp="20261101T100000Z",
        occurrence=DAY1,
        start=DAY1,
    )

    inbox = await folder_items(att, "inbox", REQUEST)
    # the series' invitation (it still stands, one occurrence lighter) and day 2's stay
    assert sorted(i.findtext(t("Start")) or "" for i in inbox) == [
        "2026-11-02T10:00:00Z",  # (the series' own request: it starts on day 1)
        "2026-11-03T10:00:00Z",
    ]
    (gone,) = await folder_items(att, "deleteditems", REQUEST)
    assert gone.findtext(t("Start")) == "2026-11-02T10:00:00Z"
    assert gone.findtext(t("RecurrenceId")) == "2026-11-02T10:00:00Z"
    assert len(await folder_items(att, "inbox", CANCELED)) == 1


async def test_f1_a_late_older_cancellation_retires_nothing(duo: Fixture) -> None:  # noqa: F811
    """A cancellation of an older version than the copy holds changes nothing (filed, not applied),
    so it replaces nothing."""
    factory, client = duo
    att = ews_as(client, ATT)
    uid = new_uid()
    _send(factory, uid, sequence=2, stamp="20261101T100000Z")

    _send(factory, uid, method="CANCEL", sequence=1, stamp="20261101T090000Z")

    assert len(await folder_items(att, "inbox", REQUEST)) == 1
    assert await folder_items(att, "deleteditems", REQUEST) == []
    copy = await one(att, "calendar", "IPM.Appointment")
    assert copy.findtext(t("IsCancelled")) == "false"


async def test_f1_a_request_newer_than_the_cancellation_stays(duo: Fixture) -> None:  # noqa: F811
    """What is retired is what the cancellation follows: an occurrence's request of a later
    version than the series' cancellation is not an invitation the cancellation cancels."""
    factory, client = duo
    att = ews_as(client, ATT)
    uid = new_uid()
    _send(factory, uid, rrule="FREQ=DAILY;COUNT=5")
    _send(factory, uid, sequence=3, stamp="20261101T120000Z", occurrence=DAY1, start=DAY1)

    _send(
        factory,
        uid,
        method="CANCEL",
        sequence=2,
        stamp="20261101T100000Z",
        rrule="FREQ=DAILY;COUNT=5",
    )

    (newer,) = await folder_items(att, "inbox", REQUEST)
    assert newer.findtext(t("RecurrenceId")) == "2026-11-02T10:00:00Z"
    (older,) = await folder_items(att, "deleteditems", REQUEST)
    assert older.findtext(t("RecurrenceId")) is None  # the series' own request left


async def test_f1_other_meetings_requests_stay(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    att = ews_as(client, ATT)
    one_uid, other_uid = new_uid(), new_uid()
    _send(factory, one_uid)
    _send(factory, other_uid, start="20261104T100000Z")

    _send(factory, one_uid, method="CANCEL", sequence=1, stamp="20261101T090000Z")

    (stays,) = await folder_items(att, "inbox", REQUEST)
    assert stays.findtext(t("Start")) == "2026-11-04T10:00:00Z"
    assert len(await folder_items(att, "deleteditems", REQUEST)) == 1


async def test_f1_an_answered_request_is_not_retired_twice(duo: Fixture) -> None:  # noqa: F811
    factory, client = duo
    att = ews_as(client, ATT)
    uid = new_uid()
    _send(factory, uid)
    first = await one(att, "inbox", REQUEST)
    (accepted,) = await att.accept_item(item_id_of(first))
    assert accepted.get("ResponseClass") == "Success"
    (answered,) = await folder_items(att, "deleteditems", REQUEST)
    answered_id = item_id_of(answered)

    _send(factory, uid, method="CANCEL", sequence=1, stamp="20261101T090000Z")

    (still,) = await folder_items(att, "deleteditems", REQUEST)
    assert item_id_of(still) == answered_id  # (an answered request keeps the id it had)
    assert len(await folder_items(att, "inbox", CANCELED)) == 1


async def test_f1_the_organizers_own_meeting_is_not_touched(duo: Fixture) -> None:  # noqa: F811
    """A request and a cancellation of a meeting this mailbox organizes (a copy that looped back)
    are nobody's news: they stay in the Inbox, and the meeting stays."""
    factory, client = duo
    org = ews_as(client, ORG)
    uid = new_uid()
    await create(org, cal_xml(uid=uid, required=[ATT]))
    me = Party(email=ORG, name="Olivia Organizer")
    _send(factory, uid, to=ORG, organizer=me)
    _send(factory, uid, method="CANCEL", sequence=1, stamp="20261101T090000Z", to=ORG, organizer=me)

    assert len(await folder_items(org, "inbox", REQUEST)) == 1
    assert await folder_items(org, "deleteditems", REQUEST) == []
    meeting = await one(org, "calendar", "IPM.Appointment")
    assert meeting.findtext(t("IsCancelled")) == "false"


async def test_f1_it_is_change_tracked_for_a_mac(duo: Fixture) -> None:  # noqa: F811
    """SyncFolderItems on the Inbox: the invitation is a Delete, the cancellation a Create."""
    factory, client = duo
    att = ews_as(client, ATT)
    uid = new_uid()
    _send(factory, uid)
    (first_sync,) = await att.sync_folder_items("inbox")
    state = first_sync.findtext("{*}SyncState") or ""
    (create_el,) = first_sync.findall(f".//{t('Create')}")
    old_id = item_id_of(create_el[0])

    _send(factory, uid, method="CANCEL", sequence=1, stamp="20261101T090000Z")

    (second_sync,) = await att.sync_folder_items("inbox", state)
    deletes = [d.get("Id") for d in second_sync.findall(f".//{t('Delete')}/{t('ItemId')}")]
    assert deletes == [old_id]
    assert len(second_sync.findall(f".//{t('Create')}")) == 1
