"""Names: prefix/first/middle/last/suffix, nickname, phonetic.

Catalogue: Contacts, "Names ... all round-trip" -> nickname was the bug: EWS mapped t:Nickname
onto the contact's e-mail Alias, so a nickname typed on the Mac never reached the phone's
NickName and a phone's NickName never reached the Mac. Suffix (EWS Generation) and Initials
ride along. (Prefix and phonetic names have no EWS mapping yet: see the bundle-E report.)
"""

from __future__ import annotations

from scenarios.devices import (
    World,
    card,
    delete_field,
    eas_fields,
    mac_update_ok,
    set_field,
)


async def test_k02_names_set_on_the_mac_reach_the_iphone(world: World) -> None:
    await world.mac.create(
        "Contact",
        "<t:GivenName>Grace</t:GivenName><t:Initials>GBM</t:Initials>"
        "<t:MiddleName>Brewster</t:MiddleName><t:Nickname>Amazing Grace</t:Nickname>"
        "<t:Generation>Jr.</t:Generation><t:Surname>Hopper</t:Surname>",
    )

    (phone,) = await world.iphone.sync("Contacts")
    assert phone.get("FirstName") == "Grace"
    assert phone.get("MiddleName") == "Brewster"
    assert phone.get("LastName") == "Hopper"
    assert phone.get("Suffix") == "Jr."
    assert phone.get("NickName") == "Amazing Grace"  # not the Alias it used to land in
    assert phone.get("Alias") is None

    (card_on_mac,) = await world.mac.items("contacts")
    assert card_on_mac.fields["Nickname"] == "Amazing Grace"
    assert card_on_mac.fields["Initials"] == "GBM"
    assert card_on_mac.fields["Generation"] == "Jr."


async def test_k02_names_set_on_the_iphone_reach_the_mac(world: World) -> None:
    await world.iphone.add(
        "Contacts",
        card(
            {
                "FirstName": "Alan",
                "MiddleName": "Mathison",
                "LastName": "Turing",
                "Suffix": "OBE",
                "NickName": "Prof",
            }
        ),
    )

    (on_mac,) = await world.mac.items("contacts")
    assert on_mac.fields["GivenName"] == "Alan"
    assert on_mac.fields["MiddleName"] == "Mathison"
    assert on_mac.fields["Surname"] == "Turing"
    assert on_mac.fields["Generation"] == "OBE"
    assert on_mac.fields["Nickname"] == "Prof"


async def test_k02_a_nickname_saved_in_the_old_alias_row_still_reads(world: World) -> None:
    """Before the fix a Mac nickname was stored as the e-mail Alias. That data still shows as the
    nickname, and the next write of the nickname (or clearing it) takes the old row with it."""
    await world.iphone.add(
        "Contacts", card({"FirstName": "Old", "LastName": "Timer", "Alias": "Ollie"})
    )
    old = await world.mac.item("contacts", "Old Timer")  # a contact's Subject is its name
    assert old.fields["Nickname"] == "Ollie"

    await mac_update_ok(
        world.mac, old, set_field("contacts:Nickname", "<t:Nickname>Olly</t:Nickname>")
    )
    (phone,) = (await world.iphone.sync("Contacts")).changed
    assert eas_fields(phone)["NickName"] == "Olly"
    assert "Alias" not in eas_fields(phone)  # the old row was migrated, not left to shadow it

    (renamed,) = await world.mac.items("contacts")
    assert renamed.fields["Nickname"] == "Olly"


async def test_k02_clearing_the_nickname_on_the_mac_clears_it_everywhere(world: World) -> None:
    await world.mac.create(
        "Contact",
        "<t:GivenName>Grace</t:GivenName><t:Nickname>Gracie</t:Nickname><t:Surname>Hopper</t:Surname>",
    )
    await world.iphone.sync("Contacts")
    (on_mac,) = await world.mac.items("contacts")

    await mac_update_ok(world.mac, on_mac, delete_field("contacts:Nickname"))

    (phone,) = (await world.iphone.sync("Contacts")).changed
    assert "NickName" not in eas_fields(phone)
    (after,) = await world.mac.items("contacts")
    assert "Nickname" not in after.fields
