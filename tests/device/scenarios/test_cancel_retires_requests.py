"""The invitation leaves the Inbox when its cancellation arrives.

Exchange's calendar attendant (``RemoveOldMeetingMessages``) removes the meeting messages a newer
one replaces, a cancellation included. The iPhone is told by a Delete in its Inbox, the Mac by a
Delete in SyncFolderItems; the invitation is recoverable in Deleted Items.
"""

from __future__ import annotations

from scenarios.devices import World

UID = "b15-f1-cancel"


async def test_f1_the_iphone_sees_the_invitation_go_and_the_cancellation_come(
    world: World,
) -> None:
    world.deliver_request(uid=UID, location="Room 1")
    (invitation,) = await world.iphone.sync("Inbox")
    await world.iphone.sync("Calendar")

    world.deliver_cancel(uid=UID, sequence=1)

    inbox = await world.iphone.sync("Inbox")
    assert inbox.deleted == [invitation.server_id]
    (cancellation,) = inbox.added
    assert cancellation.subject == "Canceled: Design review"
    assert [i.server_id for i in world.iphone.view("Inbox")] == [cancellation.server_id]
    (old,) = await world.iphone.sync("Deleted Items")  # recoverable, read, under a new id
    assert old.subject == "Design review" and old.get("Read") == "1"
    assert old.server_id != invitation.server_id
    # the calendar copy is the cancelled meeting, as it always was
    (event,) = (await world.iphone.sync("Calendar")).changed
    assert event.get("MeetingStatus") == "7"


async def test_f1_the_mac_sees_the_same_inbox(world: World) -> None:
    world.deliver_request(uid=UID)
    world.deliver_request(uid="b15-f1-other", summary="Something else")
    world.deliver_cancel(uid=UID, sequence=1)

    inbox = await world.mac.items("inbox")
    assert sorted(i.item_class for i in inbox) == [
        "IPM.Schedule.Meeting.Canceled",
        "IPM.Schedule.Meeting.Request",
    ]
    assert [i.fields.get("Subject") for i in inbox if i.item_class.endswith("Request")] == [
        "Something else"
    ]
    trash = await world.mac.items("deleteditems")
    assert [i.item_class for i in trash] == ["IPM.Schedule.Meeting.Request"]
    assert trash[0].is_read


async def test_f1_one_occurrence_cancelled_leaves_the_series_invitation(world: World) -> None:
    day1, day2 = "20261102T100000Z", "20261103T100000Z"
    world.deliver_request(uid=UID, start=day1, end="20261102T110000Z", rrule="FREQ=DAILY;COUNT=4")
    world.deliver_request(
        uid=UID,
        sequence=1,
        start=day1,
        end="20261102T120000Z",
        recurrence_id=day1,
        location="Room 9",
    )
    world.deliver_request(
        uid=UID,
        sequence=1,
        start=day2,
        end="20261103T120000Z",
        recurrence_id=day2,
        location="Room 9",
    )
    inbox = await world.iphone.sync("Inbox")
    assert len(inbox.added) == 3
    await world.iphone.sync("Calendar")

    world.deliver_cancel(
        uid=UID, sequence=2, start=day1, end="20261102T120000Z", recurrence_id=day1
    )

    after = await world.iphone.sync("Inbox")
    assert len(after.deleted) == 1  # only day 1's own invitation
    assert len(world.iphone.view("Inbox")) == 3  # series + day 2 + the cancellation
