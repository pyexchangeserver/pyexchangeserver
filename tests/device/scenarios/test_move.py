"""Move a mail to another folder (Archive) on one device, the other device follows.

Catalogue: Mail, "Move to folder / Archive". The Mac creates the Archive folder (catalogue M11), the
phone learns it with FolderSync, then each device moves the mail and the other one sees it arrive
in the new folder and leave the old one.
"""

from __future__ import annotations

from scenarios.devices import World


async def test_m08_move_on_the_iphone_is_visible_on_the_mac(world: World) -> None:
    await world.mac.create_folder("Archive")
    await world.iphone.refresh_folders()
    await world.deliver_mail("File this away")
    (mail,) = await world.iphone.sync("Inbox")

    await world.iphone.move(mail.server_id, "Inbox", "Archive")

    assert [i.subject for i in await world.mac.items("Archive")] == ["File this away"]
    assert await world.mac.items("inbox") == []


async def test_m08_move_on_the_mac_is_visible_on_the_iphone(world: World) -> None:
    await world.mac.create_folder("Archive")
    await world.iphone.refresh_folders()
    await world.deliver_mail("Later, in Archive")
    (mail,) = await world.iphone.sync("Inbox")
    await world.iphone.sync("Archive")  # the phone starts tracking the (empty) Archive

    await world.mac.move(await world.mac.item("inbox", "Later, in Archive"), "Archive")

    gone = await world.iphone.sync("Inbox")
    arrived = await world.iphone.sync("Archive")
    assert gone.deleted == [mail.server_id]
    assert [i.subject for i in arrived.added] == ["Later, in Archive"]
    assert world.iphone.view("Inbox") == []
