"""A contact photo set / changed / removed on one device is on the other, incl. > 48 KB.

Catalogue: Contacts, "Photo set / change / remove, incl. > 48 KB from Mac". EAS caps a photo at
48 KB of base64 ([MS-ASCNTC] 2.2.2.58); macOS Contacts does not. EWS takes the Mac's photo
(up to 1 MiB), and the iPhone is served the contact without a photo it could not store.
"""

from __future__ import annotations

import base64

import pytest
from lxml import html

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_T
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
    assert changed.get("Picture") == ""  # and says it has no photo: the phone may not hold this one
    (card,) = await world.mac.items("contacts")
    assert card.fields.get("HasPicture") == "true"  # and the Mac keeps its photo


@pytest.mark.parametrize("sends_an_empty_picture", [True, False])
async def test_k09_an_iphone_edit_keeps_the_photo_the_phone_never_got(
    world: World, sends_an_empty_picture: bool
) -> None:
    card = await _grace_on_both(world)
    await set_contact_photo(world.mac, card, BIG)
    (on_phone,) = (await world.iphone.sync("Contacts")).changed

    # The phone edits the contact and resends the whole card. It never had the photo, so its card
    # has none, which iOS says with an empty Picture; another client leaves the element out.
    edit = Element("AirSync", "ApplicationData")
    edit.add(Element("Contacts", "FirstName", text="Grace"))
    edit.add(Element("Contacts", "LastName", text="Hopper"))
    edit.add(Element("Contacts", "CompanyName", text="US Navy"))
    if sends_an_empty_picture:
        edit.add(Element("Contacts", "Picture"))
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


async def _removed_in_webmail(world: World, server_id: str) -> None:
    assert world.browser is not None
    page = html.fromstring(await (await world.browser.get(f"/contacts/c/{server_id}/edit")).text())
    (form,) = [f for f in page.forms if f.xpath(".//input[@name='first']")]
    fields = [(n, v) for n, v in form.form_values() if n not in ("photo_action", "csrf_token")]
    answer = await world.browser.post(
        f"/contacts/c/{server_id}", [*fields, ("photo_action", "remove")]
    )
    assert answer.status < 400, (await answer.text())[:500]


async def _removed_on_the_mac(world: World, server_id: str) -> None:
    (card,) = await world.mac.items("contacts")
    (message,) = await world.mac.ews.get_item(card.item_id)
    photo = next(message.iter(f"{{{NS_T}}}AttachmentId"))
    await world.mac.ews.delete_attachment(photo.get("Id") or "")


async def _replaced_on_the_mac_by_a_big_one(world: World, server_id: str) -> None:
    (card,) = await world.mac.items("contacts")
    assert await set_contact_photo(world.mac, card, BIG) == "NoError"


@pytest.mark.parametrize(
    ("elsewhere", "photo_left"),
    [
        pytest.param(_removed_in_webmail, False, id="removed-in-webmail"),
        pytest.param(_removed_on_the_mac, False, id="removed-on-the-mac"),
        pytest.param(_replaced_on_the_mac_by_a_big_one, True, id="replaced-by-a-big-one"),
    ],
)
async def test_k09_the_iphone_hears_that_its_photo_is_gone_and_does_not_bring_it_back(
    web_world: World, elsewhere, photo_left: bool
) -> None:
    """A phone keeps a photo it is told nothing about, and sends it back with its next edit."""
    world = web_world
    server_id = await world.iphone.add("Contacts", _with_picture(SMALL))
    await elsewhere(world, server_id)

    (told,) = (await world.iphone.sync("Contacts")).changed
    assert told.get("Picture") == ""

    edit = Element("AirSync", "ApplicationData")  # the whole card, as the phone now has it
    edit.add(Element("Contacts", "FirstName", text="Grace"))
    edit.add(Element("Contacts", "LastName", text="Hopper"))
    edit.add(Element("Contacts", "MobilePhoneNumber", text="+44 20 7946 0000"))
    edit.add(Element("Contacts", "Picture"))
    await world.iphone.change("Contacts", server_id, edit)
    (card,) = await world.mac.items("contacts")
    assert (card.fields.get("HasPicture") == "true") == photo_left


def _with_picture(picture: str) -> Element:
    data = contact("Grace", "Hopper")
    data.add(Element("Contacts", "Picture", text=picture))
    return data
