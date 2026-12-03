"""Company, job title, department, URL, IM addresses: round-trip.

Catalogue: Contacts, "Company, job title, department, URL, IM addresses" -> the IM addresses
(ImAddress1-3 on the Mac, Contacts2 IMAddress/IMAddress2/IMAddress3 on the phone) were not
mapped at all.
"""

from __future__ import annotations

from scenarios.devices import (
    World,
    card,
    ews_entries,
    mac_update_ok,
    set_indexed,
)


async def test_k05_mac_contact_with_im_addresses_reaches_the_iphone(world: World) -> None:
    await world.mac.create(
        "Contact",
        "<t:GivenName>Grace</t:GivenName><t:CompanyName>US Navy</t:CompanyName>"
        "<t:BusinessHomePage>https://navy.example</t:BusinessHomePage>"
        "<t:Department>Computing</t:Department>"
        "<t:ImAddresses>"
        '<t:Entry Key="ImAddress1">grace@im.example</t:Entry>'
        '<t:Entry Key="ImAddress2">grace.hopper</t:Entry>'
        '<t:Entry Key="ImAddress3">ghopper3</t:Entry>'
        "</t:ImAddresses>"
        "<t:JobTitle>Rear Admiral</t:JobTitle><t:Surname>Hopper</t:Surname>",
    )

    (phone,) = await world.iphone.sync("Contacts")
    assert phone.get("CompanyName") == "US Navy"
    assert phone.get("WebPage") == "https://navy.example"
    assert phone.get("Department") == "Computing"
    assert phone.get("JobTitle") == "Rear Admiral"
    assert [phone.get(tag) for tag in ("IMAddress", "IMAddress2", "IMAddress3")] == [
        "grace@im.example",
        "grace.hopper",
        "ghopper3",
    ]

    (on_mac,) = await world.mac.items("contacts")
    assert ews_entries(on_mac, "ImAddresses") == {
        "ImAddress1": "grace@im.example",
        "ImAddress2": "grace.hopper",
        "ImAddress3": "ghopper3",
    }


async def test_k05_iphone_contact_with_im_addresses_reaches_the_mac(world: World) -> None:
    await world.iphone.add(
        "Contacts",
        card(
            {
                "FirstName": "Alan",
                "LastName": "Turing",
                "CompanyName": "Bletchley",
                "IMAddress": "alan@im.example",
                "IMAddress2": "turing.a",
            }
        ),
    )

    (on_mac,) = await world.mac.items("contacts")
    assert on_mac.fields["CompanyName"] == "Bletchley"
    assert ews_entries(on_mac, "ImAddresses") == {
        "ImAddress1": "alan@im.example",
        "ImAddress2": "turing.a",
    }


async def test_k05_editing_one_im_address_on_the_mac(world: World) -> None:
    await world.mac.create(
        "Contact",
        '<t:GivenName>Grace</t:GivenName><t:ImAddresses><t:Entry Key="ImAddress1">old</t:Entry>'
        "</t:ImAddresses>",
    )
    await world.iphone.sync("Contacts")
    (on_mac,) = await world.mac.items("contacts")

    await mac_update_ok(
        world.mac,
        on_mac,
        set_indexed(
            "contacts:ImAddress",
            "ImAddress1",
            '<t:ImAddresses><t:Entry Key="ImAddress1">new</t:Entry></t:ImAddresses>',
        ),
    )

    (phone,) = (await world.iphone.sync("Contacts")).changed
    assert phone.get("IMAddress") == "new"
