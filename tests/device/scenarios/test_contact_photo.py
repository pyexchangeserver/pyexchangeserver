"""A contact photo set / changed / removed on one device is on the other, incl. > 48 KB.

Catalogue: Contacts, "Photo set / change / remove, incl. > 48 KB from Mac". EAS caps a photo at
48 KB of base64 ([MS-ASCNTC] 2.2.2.58); macOS Contacts does not. EWS takes the Mac's photo
(up to 1 MiB), and the iPhone is served the contact without a photo it could not store.
"""

from __future__ import annotations

import base64

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import EwsItem, World, contact, set_contact_photo

SMALL = base64.b64encode(b"\xff\xd8small-photo\xff\xd9").decode("ascii")
BIG = base64.b64encode(b"\xff\xd8" + b"\x00" * (100 * 1024) + b"\xff\xd9").decode("ascii")


async def _grace_on_both(world: World) -> EwsItem:
    await world.iphone.add("Contacts", contact("Grace", "Hopper"))
    (card,) = await world.mac.items("contacts")
    return card


async def test_k09_photo_set_on_the_iphone_is_the_macs(world: World) -> None:
    await world.iphone.add("Contacts", _with_picture(SMALL))

    (card,) = await world.mac.items("contacts")
    assert card.fields.get("HasPicture") == "true"


async def test_k09_small_photo_set_on_the_mac_is_the_iphones(world: World) -> None:
    card = await _grace_on_both(world)

    assert await set_contact_photo(world.mac, card, SMALL) == "NoError"

    (changed,) = (await world.iphone.sync("Contacts")).changed
    assert changed.get("Picture") == SMALL


async def test_k09_photo_over_48kb_from_the_mac_is_taken_and_kept_off_the_iphone(
    world: World,
) -> None:
    card = await _grace_on_both(world)

    assert await set_contact_photo(world.mac, card, BIG) == "NoError"  # was ErrorInvalidArgument

    (changed,) = (await world.iphone.sync("Contacts")).changed
    assert changed.get("LastName") == "Hopper"  # the contact reaches the phone
    assert changed.get("Picture") is None  # without the photo it may not hold
    (card,) = await world.mac.items("contacts")
    assert card.fields.get("HasPicture") == "true"  # and the Mac keeps its photo


async def test_k09_an_iphone_edit_keeps_the_photo_the_phone_never_got(world: World) -> None:
    card = await _grace_on_both(world)
    await set_contact_photo(world.mac, card, BIG)
    (on_phone,) = (await world.iphone.sync("Contacts")).changed

    # The phone edits the contact and resends it WITHOUT a Picture (it never had one).
    edit = Element("AirSync", "ApplicationData")
    edit.add(Element("Contacts", "FirstName", text="Grace"))
    edit.add(Element("Contacts", "LastName", text="Hopper"))
    edit.add(Element("Contacts", "CompanyName", text="US Navy"))
    await world.iphone.change("Contacts", on_phone.server_id, edit)

    (card,) = await world.mac.items("contacts")
    assert card.fields.get("CompanyName") == "US Navy"
    assert card.fields.get("HasPicture") == "true"


async def test_k09_photo_removed_on_the_iphone_is_gone_on_the_mac(world: World) -> None:
    server_id = await world.iphone.add("Contacts", _with_picture(SMALL))
    assert (await world.mac.items("contacts"))[0].fields.get("HasPicture") == "true"

    edit = Element("AirSync", "ApplicationData")
    edit.add(Element("Contacts", "FirstName", text="Grace"))
    edit.add(Element("Contacts", "LastName", text="Hopper"))
    edit.add(Element("Contacts", "Picture"))  # the empty element clears it
    await world.iphone.change("Contacts", server_id, edit)

    (card,) = await world.mac.items("contacts")
    assert card.fields.get("HasPicture") in (None, "false")


def _with_picture(picture: str) -> Element:
    data = contact("Grace", "Hopper")
    data.add(Element("Contacts", "Picture", text=picture))
    return data
