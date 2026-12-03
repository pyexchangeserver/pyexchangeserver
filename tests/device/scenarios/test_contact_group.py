"""A contact group made on the Mac shows no blank contact on the iPhone.

Catalogue: Contacts, "Mac contact group -> iPhone shows no blank contact". A macOS Contacts group
is an ``IPM.DistList`` in the Contacts folder; EAS has no element for one, so it must stay off the
iPhone (Exchange keeps contact groups out of ActiveSync) while the Mac keeps seeing it.
"""

from __future__ import annotations

from scenarios.devices import World, contact

_MEMBERS = (
    "<t:Subject>Family</t:Subject><t:Members>"
    "<t:Member><t:Mailbox><t:Name>Bob</t:Name>"
    "<t:EmailAddress>bob@corp.example</t:EmailAddress></t:Mailbox></t:Member>"
    "</t:Members>"
)


async def test_k11_mac_group_is_not_a_blank_contact_on_the_iphone(world: World) -> None:
    await world.iphone.add("Contacts", contact("Grace", "Hopper"))
    await world.mac.create("DistributionList", _MEMBERS)

    downloaded = (await world.iphone.resync("Contacts")).added
    assert [(c.get("FirstName"), c.get("LastName")) for c in downloaded] == [("Grace", "Hopper")]

    on_the_mac = {c.item_class for c in await world.mac.items("contacts")}
    assert on_the_mac == {"IPM.Contact", "IPM.DistList"}  # the Mac still has its group


async def test_k11_a_group_made_after_the_phone_synced_never_reaches_it(world: World) -> None:
    await world.iphone.add("Contacts", contact("Grace", "Hopper"))
    await world.mac.create("DistributionList", _MEMBERS)

    result = await world.iphone.sync("Contacts")
    assert not result.added and not result.changed
    assert [c.get("FirstName") for c in world.iphone.view("Contacts")] == ["Grace"]


async def test_k11_contacts_made_on_either_side_still_flow_around_a_group(world: World) -> None:
    await world.mac.create("DistributionList", _MEMBERS)
    await world.mac.create(
        "Contact", "<t:GivenName>Alan</t:GivenName><t:Surname>Turing</t:Surname>"
    )

    (added,) = await world.iphone.sync("Contacts")
    assert (added.get("FirstName"), added.get("LastName")) == ("Alan", "Turing")
