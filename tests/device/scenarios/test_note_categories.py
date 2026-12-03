"""Note categories (and the Mac's note metadata).

Catalogue: Notes, "Note categories / colour metadata" -> ExtendedProperties kept. Categories
round-trip: iPhone Notes -> t:Categories on the Mac, and item:Categories set on the Mac -> the
phone's Notes:Categories. The Mac's note-appearance ExtendedProperties (colour, size, position) are
stored too and read back (B16-A4 -- they used to be accepted and dropped; the dedicated
scenarios are in ``test_note_metadata``).
"""

from __future__ import annotations

from pyexchangeserver.ews.soap import NS_T
from scenarios.devices import World, eas_strings, ews_strings, mac_update_ok, note, set_field

TAGS = "<t:Categories><t:String>Ideas</t:String><t:String>Work</t:String></t:Categories>"
APPEARANCE = (
    "<t:ExtendedProperty>"
    '<t:ExtendedFieldURI PropertyId="35584" PropertySetId="0006200E-0000-0000-c000-000000000046" '
    'PropertyType="Integer"/><t:Value>3</t:Value></t:ExtendedProperty>'
)


async def test_n08_categories_of_an_iphone_note_show_on_the_mac(world: World) -> None:
    await world.iphone.add("Notes", note("Plan", "Ship it", categories=["Ideas", "Work"]))

    on_mac = await world.mac.item("notes", "Plan")
    assert ews_strings(on_mac, "Categories") == ["Ideas", "Work"]


async def test_n08_categories_set_on_the_mac_show_on_the_iphone(world: World) -> None:
    await world.iphone.add("Notes", note("Plan", "Ship it"))
    on_mac = await world.mac.item("notes", "Plan")

    await mac_update_ok(world.mac, on_mac, set_field("item:Categories", TAGS, element="Item"))

    (changed,) = (await world.iphone.sync("Notes")).changed
    assert eas_strings(changed, "Categories") == ["Ideas", "Work"]


async def test_n08_a_mac_note_created_with_categories_and_note_metadata(world: World) -> None:
    await world.mac.create(
        "Item",
        "<t:ItemClass>IPM.StickyNote</t:ItemClass><t:Subject>Groceries</t:Subject>"
        '<t:Body BodyType="HTML">&lt;html&gt;&lt;body&gt;milk&lt;/body&gt;&lt;/html&gt;</t:Body>'
        f"{TAGS}{APPEARANCE}",
    )

    (added,) = await world.iphone.sync("Notes")
    assert added.subject == "Groceries"
    assert eas_strings(added, "Categories") == ["Ideas", "Work"]
    on_mac = await world.mac.item("notes", "Groceries")
    assert ews_strings(on_mac, "Categories") == ["Ideas", "Work"]
    # ... and the Mac's colour comes back on its next read of the note (B16-A4).
    response = await world.mac.ews.call(
        "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape><t:AdditionalProperties>"
        '<t:ExtendedFieldURI PropertyId="35584" '
        'PropertySetId="0006200E-0000-0000-c000-000000000046" PropertyType="Integer"/>'
        "</t:AdditionalProperties></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{on_mac.item_id}"/></m:ItemIds></m:GetItem>'
    )
    assert [v.text for v in response.iter(f"{{{NS_T}}}Value")] == ["3"]
