"""The older meeting request leaves the Inbox when its update arrives.

Exchange's calendar attendant (``RemoveOldMeetingMessages``) moves the request a newer one
replaces to Deleted Items, so the invitation and its update are not both waiting to be answered.
The iPhone is told by a Delete in its Inbox; the Mac by a Delete in SyncFolderItems; the old one
is recoverable in Deleted Items.
"""

from __future__ import annotations

from scenarios.devices import World

UID = "b14-m3-old-requests"


async def test_m3_the_iphone_sees_the_old_request_go_and_the_update_come(world: World) -> None:
    world.deliver_request(uid=UID, location="Room 1")
    (first,) = await world.iphone.sync("Inbox")
    await world.iphone.sync("Calendar")

    world.deliver_request(uid=UID, sequence=1, location="Room 2")  # the organizer's update

    inbox = await world.iphone.sync("Inbox")
    assert inbox.deleted == [first.server_id]
    (update,) = inbox.added
    assert update.subject == "Design review"
    assert [i.server_id for i in world.iphone.view("Inbox")] == [update.server_id]
    (old,) = await world.iphone.sync("Deleted Items")  # recoverable, read, under a new id
    assert old.subject == "Design review" and old.get("Read") == "1"
    assert old.server_id != first.server_id


async def test_m3_the_mac_sees_the_same_inbox(world: World) -> None:
    world.deliver_request(uid=UID)
    world.deliver_request(uid=UID, sequence=1, location="Room 2")
    world.deliver_request(uid="b14-m3-other", summary="Something else")

    inbox = await world.mac.items("inbox")
    assert sorted(i.fields.get("Location", "") for i in inbox) == [
        "",
        "Room 2",
    ]
    trash = await world.mac.items("deleteditems")
    assert [i.item_class for i in trash] == ["IPM.Schedule.Meeting.Request"]
    assert trash[0].is_read


async def test_m3_answering_the_update_still_answers_the_meeting(world: World) -> None:
    world.deliver_request(uid=UID)
    world.deliver_request(uid=UID, sequence=1, location="Room 2")
    (update,) = await world.iphone.sync("Inbox")
    await world.iphone.sync("Calendar")

    result = await world.iphone.respond(update.server_id, 1)

    assert result["Status"] == "1"
    assert (await world.iphone.sync("Inbox")).deleted == [update.server_id]
    assert world.relayed()[-1].method == "REPLY"
