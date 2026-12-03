"""Create a contact (name only) on one device, it appears on the other.

Catalogue: Contacts, "Create contact (name only) -> other device" (IPM.Contact).
"""

from __future__ import annotations

from scenarios.devices import World, contact


async def test_k01_contact_created_on_the_iphone_is_a_contact_on_the_mac(world: World) -> None:
    await world.iphone.add("Contacts", contact("Grace", "Hopper"))

    (card,) = await world.mac.items("contacts")
    assert card.item_class == "IPM.Contact"
    assert (card.fields["GivenName"], card.fields["Surname"]) == ("Grace", "Hopper")


async def test_k01_contact_created_on_the_mac_is_a_contact_on_the_iphone(world: World) -> None:
    await world.mac.create(
        "Contact", "<t:GivenName>Alan</t:GivenName><t:Surname>Turing</t:Surname>"
    )

    (added,) = await world.iphone.sync("Contacts")
    assert (added.get("FirstName"), added.get("LastName")) == ("Alan", "Turing")
