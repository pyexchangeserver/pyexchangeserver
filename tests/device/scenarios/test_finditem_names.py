"""A contact the phone created has a name on the Mac.

Bundle-J's first scenario found it: an EAS contact (First/Last only; iOS sends no FileAs and no
display name) came back from EWS FindItem -- and GetItem, the same serializer -- with no
``t:DisplayName`` and no ``t:FileAs``, so the Mac listed a nameless card. EWS now serves both,
computed the way Exchange does from the name parts, when nothing stored them. (Reading only: the
EAS side never gets a field the phone did not send.)
"""

from __future__ import annotations

from scenarios.devices import World, card


async def test_k01_find_item_carries_display_name_and_file_as(world: World) -> None:
    await world.iphone.add(
        "Contacts",
        card(
            {"FirstName": "Grace", "MiddleName": "Brewster", "LastName": "Hopper", "Suffix": "Jr."}
        ),
    )

    (found,) = await world.mac.items("contacts")
    assert found.fields["DisplayName"] == "Grace Brewster Hopper Jr."
    assert found.fields["FileAs"] == "Hopper, Grace"
    assert found.fields["GivenName"] == "Grace"


async def test_k01_get_item_carries_them_too(world: World) -> None:
    await world.iphone.add("Contacts", card({"FirstName": "Alan", "LastName": "Turing"}))
    (found,) = await world.mac.items("contacts")

    (message,) = await world.mac.ews.get_item(found.item_id)
    names = {c.tag.rsplit("}", 1)[-1]: c.text for c in message.iter() if c.text}
    assert (names["DisplayName"], names["FileAs"]) == ("Alan Turing", "Turing, Alan")


async def test_k01_one_name_or_only_a_company_still_has_a_name(world: World) -> None:
    await world.iphone.add("Contacts", card({"FirstName": "Plato"}))
    await world.iphone.add("Contacts", card({"CompanyName": "Acme Ltd"}))

    names = {
        card_.fields.get("CompanyName") or card_.fields["GivenName"]: card_
        for card_ in await world.mac.items("contacts")
    }
    assert (names["Plato"].fields["DisplayName"], names["Plato"].fields["FileAs"]) == (
        "Plato",
        "Plato",
    )
    acme = names["Acme Ltd"]
    assert (acme.fields["DisplayName"], acme.fields["FileAs"]) == ("Acme Ltd", "Acme Ltd")


async def test_k01_a_stored_file_as_is_never_replaced(world: World) -> None:
    await world.iphone.add(
        "Contacts", card({"FirstName": "Grace", "LastName": "Hopper", "FileAs": "Amazing Grace"})
    )

    (found,) = await world.mac.items("contacts")
    assert (found.fields["DisplayName"], found.fields["FileAs"]) == (
        "Amazing Grace",
        "Amazing Grace",
    )


async def test_k01_the_phone_is_not_given_a_file_as_it_never_sent(world: World) -> None:
    server_id = await world.iphone.add(
        "Contacts", card({"FirstName": "Grace", "LastName": "Hopper"})
    )
    await world.mac.items("contacts")  # the Mac reads (and, before the fix, nothing wrote)

    (held,) = (await world.iphone.resync("Contacts")).added
    assert held.server_id == server_id and "FileAs" not in held.fields  # R879: no synthesis on EAS


async def test_k01_a_nameless_contact_has_neither(world: World) -> None:
    await world.iphone.add("Contacts", card({"Email1Address": "x@y.example"}))

    (found,) = await world.mac.items("contacts")
    assert "DisplayName" not in found.fields and "FileAs" not in found.fields


async def test_k01_contacts_view_windows_the_phones_contacts_by_name(world: World) -> None:
    await world.iphone.add("Contacts", card({"FirstName": "Grace", "LastName": "Hopper"}))
    await world.iphone.add("Contacts", card({"FirstName": "Alan", "LastName": "Turing"}))

    (message,) = await world.mac.ews.find_item(
        "contacts", shape="AllProperties", contacts_view={"InitialName": "t", "FinalName": "tz"}
    )
    names = [c.text for c in message.iter() if c.tag.endswith("}Surname")]
    assert names == ["Turing"]
