"""Related names (spouse, assistant, manager, children) and notes: round-trip.

Catalogue: Contacts, "Related names (spouse, assistant, manager, child), notes". None of them
was mapped over EWS: SpouseName, AssistantName, Manager, the Children list, OfficeLocation and
the profession had no table row.
"""

from __future__ import annotations

from scenarios.devices import (
    World,
    card,
    eas_strings,
    eas_text,
    ews_strings,
    mac_update_ok,
    set_field,
)


async def test_k07_related_names_set_on_the_mac_reach_the_iphone(world: World) -> None:
    await world.mac.create(
        "Contact",
        "<t:GivenName>Grace</t:GivenName>"
        '<t:Body BodyType="Text">Met at the 1952 conference.</t:Body>'
        "<t:AssistantName>Ada</t:AssistantName>"
        "<t:Children><t:String>Mary</t:String><t:String>Ann</t:String></t:Children>"
        "<t:Manager>Howard</t:Manager><t:OfficeLocation>Building 5</t:OfficeLocation>"
        "<t:Profession>Computer scientist</t:Profession><t:SpouseName>Vincent</t:SpouseName>"
        "<t:Surname>Hopper</t:Surname>",
    )

    (phone,) = await world.iphone.sync("Contacts")
    assert phone.get("AssistantName") == "Ada"
    assert phone.get("Spouse") == "Vincent"
    assert phone.get("ManagerName") == "Howard"
    assert phone.get("OfficeLocation") == "Building 5"
    assert eas_strings(phone, "Children") == ["Mary", "Ann"]
    assert "Met at the 1952 conference." in (eas_text(phone, "Body", "Data") or "")

    (on_mac,) = await world.mac.items("contacts")
    assert on_mac.fields["Profession"] == "Computer scientist"  # EWS-only, kept for the Mac
    assert ews_strings(on_mac, "Children") == ["Mary", "Ann"]


async def test_k07_related_names_set_on_the_iphone_reach_the_mac(world: World) -> None:
    await world.iphone.add(
        "Contacts",
        card(
            {
                "FirstName": "Alan",
                "LastName": "Turing",
                "AssistantName": "Joan",
                "Spouse": "Pat",
                "ManagerName": "Max",
                "OfficeLocation": "Hut 8",
            },
            children=["Sam", "Lee"],
        ),
    )

    (on_mac,) = await world.mac.items("contacts")
    assert on_mac.fields["AssistantName"] == "Joan"
    assert on_mac.fields["SpouseName"] == "Pat"
    assert on_mac.fields["Manager"] == "Max"
    assert on_mac.fields["OfficeLocation"] == "Hut 8"
    assert ews_strings(on_mac, "Children") == ["Sam", "Lee"]


async def test_k07_editing_the_children_and_spouse_on_the_mac(world: World) -> None:
    await world.iphone.add(
        "Contacts",
        card({"FirstName": "Alan", "Spouse": "Pat"}, children=["Sam"]),
    )
    (on_mac,) = await world.mac.items("contacts")

    await mac_update_ok(
        world.mac,
        on_mac,
        set_field("contacts:SpouseName", "<t:SpouseName>Pat T.</t:SpouseName>"),
        set_field(
            "contacts:Children",
            "<t:Children><t:String>Sam</t:String><t:String>Kit</t:String></t:Children>",
        ),
    )

    (phone,) = (await world.iphone.sync("Contacts")).changed
    assert eas_text(phone, "Spouse") == "Pat T."
    assert eas_strings(phone, "Children") == ["Sam", "Kit"]
