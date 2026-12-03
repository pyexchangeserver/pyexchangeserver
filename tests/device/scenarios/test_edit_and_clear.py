"""Edit fields, clear a field, delete a contact, both directions.

Catalogue: Contacts, "Edit fields / clear a field / delete contact" -> "Mac whole-edit
rejection": one field in a Mac edit that the server had no table row for failed the WHOLE
UpdateItem, so every other field of the edit was lost with it.
"""

from __future__ import annotations

from scenarios.devices import (
    World,
    card,
    delete_field,
    eas_fields,
    ews_entries,
    mac_update_ok,
    set_field,
    set_indexed,
)


async def test_k08_a_mac_edit_with_newly_mapped_fields_applies_whole(world: World) -> None:
    await world.iphone.add("Contacts", card({"FirstName": "Alan", "LastName": "Turing"}))
    (on_mac,) = await world.mac.items("contacts")

    await mac_update_ok(
        world.mac,
        on_mac,
        set_field("contacts:GivenName", "<t:GivenName>Alan M.</t:GivenName>"),
        set_field("contacts:Nickname", "<t:Nickname>Prof</t:Nickname>"),
        set_field("contacts:SpouseName", "<t:SpouseName>Pat</t:SpouseName>"),
        set_field("contacts:Profession", "<t:Profession>Mathematician</t:Profession>"),
        set_indexed(
            "contacts:PhoneNumber",
            "OtherTelephone",
            '<t:PhoneNumbers><t:Entry Key="OtherTelephone">555</t:Entry></t:PhoneNumbers>',
        ),
    )

    (after,) = await world.mac.items("contacts")
    assert after.fields["GivenName"] == "Alan M."
    assert after.fields["Nickname"] == "Prof"
    assert after.fields["Profession"] == "Mathematician"
    assert ews_entries(after, "PhoneNumbers") == {"OtherTelephone": "555"}
    (phone,) = (await world.iphone.sync("Contacts")).changed
    assert (phone.get("FirstName"), phone.get("NickName"), phone.get("Spouse")) == (
        "Alan M.",
        "Prof",
        "Pat",
    )


async def test_k08_clearing_fields_on_the_mac_clears_them_on_the_iphone(world: World) -> None:
    await world.iphone.add(
        "Contacts",
        card(
            {
                "FirstName": "Alan",
                "Department": "Math",
                "Spouse": "Pat",
                "ManagerName": "Max",
                "IMAddress": "alan.im",
                "MobilePhoneNumber": "111",
                "Birthday": "1912-06-23T00:00:00.000Z",
            },
            children=["Sam"],
        ),
    )
    (on_mac,) = await world.mac.items("contacts")

    await mac_update_ok(
        world.mac,
        on_mac,
        delete_field("contacts:Department"),
        delete_field("contacts:SpouseName"),
        delete_field("contacts:Manager"),
        delete_field("contacts:Children"),
        delete_field("contacts:Birthday"),
        '<t:DeleteItemField><t:IndexedFieldURI FieldURI="contacts:PhoneNumber" '
        'FieldIndex="MobilePhone"/></t:DeleteItemField>',
        '<t:DeleteItemField><t:IndexedFieldURI FieldURI="contacts:ImAddress" '
        'FieldIndex="ImAddress1"/></t:DeleteItemField>',
    )

    (phone,) = (await world.iphone.sync("Contacts")).changed
    held = eas_fields(phone)
    assert held["FirstName"] == "Alan"
    for gone in (
        "Department",
        "Spouse",
        "ManagerName",
        "Child",
        "Birthday",
        "MobilePhoneNumber",
        "IMAddress",
    ):
        assert gone not in held, gone
    (after,) = await world.mac.items("contacts")
    assert after.item_class == "IPM.Contact" and "Department" not in after.fields


async def test_k08_clearing_a_field_on_the_iphone_clears_it_on_the_mac(world: World) -> None:
    server_id = await world.iphone.add(
        "Contacts",
        card({"FirstName": "Alan", "Spouse": "Pat", "ManagerName": "Max", "IMAddress": "a"}),
    )
    await world.iphone.change("Contacts", server_id, card({"FirstName": "Alan"}))

    (on_mac,) = await world.mac.items("contacts")
    assert on_mac.fields["GivenName"] == "Alan"
    for gone in ("SpouseName", "Manager"):
        assert gone not in on_mac.fields
    assert ews_entries(on_mac, "ImAddresses") == {}


async def test_k08_deleting_a_contact_on_each_device(world: World) -> None:
    server_id = await world.iphone.add("Contacts", card({"FirstName": "Alan"}))
    await world.iphone.delete("Contacts", server_id)
    assert await world.mac.items("contacts") == []

    await world.mac.create("Contact", "<t:GivenName>Grace</t:GivenName>")
    (added,) = await world.iphone.sync("Contacts")
    (on_mac,) = await world.mac.items("contacts")
    await world.mac.delete(on_mac)
    assert (await world.iphone.sync("Contacts")).deleted == [added.server_id]
