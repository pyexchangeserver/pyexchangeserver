"""Mark read/unread on one device, the other device and the server agree.

Catalogue: Mail, "Mark read/unread on one device -> other device + server".
"""

from __future__ import annotations

from scenarios.devices import World


async def test_m06_read_on_the_iphone_is_read_on_the_mac(world: World) -> None:
    await world.deliver_mail("Quarterly numbers")
    (mail,) = await world.iphone.sync("Inbox")
    assert mail.get("Read") == "0"
    assert not (await world.mac.item("inbox", "Quarterly numbers")).is_read

    await world.iphone.set_read("Inbox", mail.server_id, True)

    assert (await world.mac.item("inbox", "Quarterly numbers")).is_read


async def test_m06_unread_on_the_mac_is_unread_on_the_iphone(world: World) -> None:
    await world.deliver_mail("Already seen", read=True)
    (mail,) = await world.iphone.sync("Inbox")
    assert mail.get("Read") == "1"

    await world.mac.mark_read(await world.mac.item("inbox", "Already seen"), False)

    (changed,) = (await world.iphone.sync("Inbox")).changed
    assert changed.server_id == mail.server_id and changed.get("Read") == "0"
    assert world.iphone.view("Inbox")[0].get("Read") == "0"
