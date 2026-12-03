"""Phones: mobile, iPhone, home, work, main, other, faxes, pager: none dropped.

Catalogue: Contacts, "Phones ... none dropped". The Mac's EWS contact has 19 phone keys and
only 10 were mapped, so its "main" and "other" numbers (PrimaryPhone, OtherTelephone ...) were
silently dropped on create and an edit naming one failed the whole change. The twelve keys
ActiveSync has a tag for reach the phone; the other seven are kept for the Mac.
"""

from __future__ import annotations

from scenarios.devices import (
    World,
    card,
    ews_entries,
    mac_update_ok,
    set_indexed,
)

#: EWS key -> number, one per PhoneNumberKeyType the server serves (19).
ALL_PHONES = {
    "AssistantPhone": "+1 555 0101",
    "BusinessFax": "+1 555 0102",
    "BusinessPhone": "+1 555 0103",
    "BusinessPhone2": "+1 555 0104",
    "Callback": "+1 555 0105",
    "CarPhone": "+1 555 0106",
    "CompanyMainPhone": "+1 555 0107",
    "HomeFax": "+1 555 0108",
    "HomePhone": "+1 555 0109",
    "HomePhone2": "+1 555 0110",
    "Isdn": "+1 555 0111",
    "MobilePhone": "+1 555 0112",
    "OtherFax": "+1 555 0113",
    "OtherTelephone": "+1 555 0114",
    "Pager": "+1 555 0115",
    "PrimaryPhone": "+1 555 0116",
    "RadioPhone": "+1 555 0117",
    "Telex": "+1 555 0118",
    "TtyTddPhone": "+1 555 0119",
}

#: ... the ones ActiveSync has a tag for: EWS key -> the Contacts / Contacts2 tag.
ON_THE_PHONE = {
    "AssistantPhone": "AssistantPhoneNumber",
    "BusinessFax": "BusinessFaxNumber",
    "BusinessPhone": "BusinessPhoneNumber",
    "BusinessPhone2": "Business2PhoneNumber",
    "CarPhone": "CarPhoneNumber",
    "CompanyMainPhone": "CompanyMainPhone",
    "HomeFax": "HomeFaxNumber",
    "HomePhone": "HomePhoneNumber",
    "HomePhone2": "Home2PhoneNumber",
    "MobilePhone": "MobilePhoneNumber",
    "Pager": "PagerNumber",
    "RadioPhone": "RadioPhoneNumber",
}


def _entries(numbers: dict[str, str]) -> str:
    rows = "".join(f'<t:Entry Key="{key}">{number}</t:Entry>' for key, number in numbers.items())
    return f"<t:PhoneNumbers>{rows}</t:PhoneNumbers>"


async def test_k03_every_phone_the_mac_saves_reads_back_and_the_phone_gets_its_own(
    world: World,
) -> None:
    await world.mac.create(
        "Contact",
        "<t:GivenName>Grace</t:GivenName><t:Surname>Hopper</t:Surname>" + _entries(ALL_PHONES),
    )

    (on_mac,) = await world.mac.items("contacts")
    assert ews_entries(on_mac, "PhoneNumbers") == ALL_PHONES  # none dropped

    (phone,) = await world.iphone.sync("Contacts")
    assert {key: phone.get(tag) for key, tag in ON_THE_PHONE.items()} == {
        key: ALL_PHONES[key] for key in ON_THE_PHONE
    }


async def test_k03_phones_set_on_the_iphone_show_on_the_mac(world: World) -> None:
    await world.iphone.add(
        "Contacts",
        card(
            {"FirstName": "Alan", "LastName": "Turing"}
            | {tag: ALL_PHONES[key] for key, tag in ON_THE_PHONE.items()}
        ),
    )

    (on_mac,) = await world.mac.items("contacts")
    assert ews_entries(on_mac, "PhoneNumbers") == {key: ALL_PHONES[key] for key in ON_THE_PHONE}


async def test_k03_editing_the_main_and_other_numbers_on_the_mac(world: World) -> None:
    """The edit that used to be rejected whole: macOS Contacts saves a changed "main" and a new
    "other" number (and a company-main one the phone also shows) in one UpdateItem."""
    await world.mac.create(
        "Contact", "<t:GivenName>Grace</t:GivenName>" + _entries({"MobilePhone": "111"})
    )
    await world.iphone.sync("Contacts")
    (on_mac,) = await world.mac.items("contacts")

    await mac_update_ok(
        world.mac,
        on_mac,
        set_indexed(
            "contacts:PhoneNumber",
            "PrimaryPhone",
            '<t:PhoneNumbers><t:Entry Key="PrimaryPhone">222</t:Entry></t:PhoneNumbers>',
        ),
        set_indexed(
            "contacts:PhoneNumber",
            "OtherTelephone",
            '<t:PhoneNumbers><t:Entry Key="OtherTelephone">333</t:Entry></t:PhoneNumbers>',
        ),
        set_indexed(
            "contacts:PhoneNumber",
            "CompanyMainPhone",
            '<t:PhoneNumbers><t:Entry Key="CompanyMainPhone">444</t:Entry></t:PhoneNumbers>',
        ),
    )

    (after,) = await world.mac.items("contacts")
    assert ews_entries(after, "PhoneNumbers") == {
        "CompanyMainPhone": "444",
        "MobilePhone": "111",
        "OtherTelephone": "333",
        "PrimaryPhone": "222",
    }
    (phone,) = (await world.iphone.sync("Contacts")).changed
    assert phone.get("CompanyMainPhone") == "444" and phone.get("MobilePhoneNumber") == "111"
