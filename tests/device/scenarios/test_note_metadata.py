"""A Mac note keeps the colour, size and position macOS Notes sets on it.

macOS Notes writes the look of a note as ExtendedProperties on the item ([MS-OXONOTE] 2.2.1:
PidLidNoteColor 0x8B00, PidLidNoteWidth 0x8B02, PidLidNoteHeight 0x8B03, PidLidNoteX 0x8B04,
PidLidNoteY 0x8B05, all PtypInteger32 in PSETID_Note) and reads them back on its next sync. The
server used to accept and drop them on CreateItem ("cosmetic", scenario N08 pinned it), so a note
came back plain. Exchange stores any extended property a client sets on any item
([MS-OXWSXPROP]); a note is no exception. The iPhone (EAS Notes) knows nothing of them and must not
lose them when it edits the note.
"""

from __future__ import annotations

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_M, NS_T
from scenarios.devices import EwsItem, World, mac_update_ok

NOTE_SET = "0006200E-0000-0000-c000-000000000046"
#: (PropertyId, name, value) -- what the Mac sets.
LOOK = {
    35584: ("Color", "3"),
    35586: ("Width", "320"),
    35587: ("Height", "240"),
    35588: ("X", "120"),
    35589: ("Y", "88"),
}


def _uri(prop_id: int) -> str:
    return (
        f'<t:ExtendedFieldURI PropertyId="{prop_id}" PropertySetId="{NOTE_SET}" '
        'PropertyType="Integer"/>'
    )


def _xprop(prop_id: int, value: str) -> str:
    return f"<t:ExtendedProperty>{_uri(prop_id)}<t:Value>{value}</t:Value></t:ExtendedProperty>"


def _look_xml(overrides: dict[int, str] | None = None) -> str:
    values = {pid: value for pid, (_name, value) in LOOK.items()}
    values.update(overrides or {})
    return "".join(_xprop(pid, value) for pid, value in values.items())


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


async def _create_note(world: World, subject: str, look: str | None = None) -> EwsItem:
    await world.mac.create(
        "Item",
        "<t:ItemClass>IPM.StickyNote</t:ItemClass>"
        f"<t:Subject>{subject}</t:Subject>"
        '<t:Body BodyType="HTML">&lt;html&gt;&lt;body&gt;milk&lt;/body&gt;&lt;/html&gt;</t:Body>'
        + (_look_xml() if look is None else look),
    )
    return await world.mac.item("notes", subject)


async def _look(world: World, item: EwsItem | str) -> dict[int, str]:
    """The note's look as the Mac reads it: GetItem asking for the five properties."""
    item_id = item if isinstance(item, str) else item.item_id
    uris = "".join(_uri(pid) for pid in LOOK)
    response = await world.mac.ews.call(
        "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>"
        f"<t:AdditionalProperties>{uris}</t:AdditionalProperties></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message
    held: dict[int, str] = {}
    for prop in message.iter(_t("ExtendedProperty")):
        uri = prop.find(_t("ExtendedFieldURI"))
        value = prop.find(_t("Value"))
        assert uri is not None and value is not None and value.text is not None
        held[int(uri.get("PropertyId") or "0")] = value.text
    return held


def _set_extended(prop_id: int, value: str) -> str:
    return (
        f"<t:SetItemField>{_uri(prop_id)}<t:Item>{_xprop(prop_id, value)}</t:Item></t:SetItemField>"
    )


def _delete_extended(prop_id: int) -> str:
    return f"<t:DeleteItemField>{_uri(prop_id)}</t:DeleteItemField>"


EXPECTED = {pid: value for pid, (_name, value) in LOOK.items()}


async def test_a_mac_note_keeps_its_colour_size_and_position(world: World) -> None:
    item = await _create_note(world, "Groceries")
    assert await _look(world, item) == EXPECTED


async def test_a_note_without_a_look_has_none_to_read(world: World) -> None:
    item = await _create_note(world, "Plain", look="")
    assert await _look(world, item) == {}


async def test_the_look_is_in_every_read_the_mac_makes(world: World) -> None:
    """FindItem and SyncFolderItems carry them like GetItem does (the Mac syncs, it does not
    GetItem each note)."""
    item = await _create_note(world, "Groceries")
    uris = "".join(_uri(pid) for pid in LOOK)
    shape = (
        "<m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>"
        f"<t:AdditionalProperties>{uris}</t:AdditionalProperties></m:ItemShape>"
    )
    found = await world.mac.ews.call(
        f'<m:FindItem Traversal="Shallow">{shape}'
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="notes"/></m:ParentFolderIds></m:FindItem>'
    )
    synced = await world.mac.ews.call(
        f'<m:SyncFolderItems>{shape}<m:SyncFolderId><t:DistinguishedFolderId Id="notes"/>'
        "</m:SyncFolderId><m:MaxChangesReturned>10</m:MaxChangesReturned></m:SyncFolderItems>"
    )
    for response in (found, synced):
        values = {
            int(uri.get("PropertyId") or "0"): (prop.findtext(_t("Value")) or "")
            for prop in response.iter(_t("ExtendedProperty"))
            if (uri := prop.find(_t("ExtendedFieldURI"))) is not None
        }
        assert values == EXPECTED
    assert item.item_id


async def test_the_iphone_editing_the_note_does_not_drop_the_look(world: World) -> None:
    item = await _create_note(world, "Groceries")
    (added,) = (await world.iphone.sync("Notes")).added
    assert added.subject == "Groceries"

    change = Element("AirSync", "ApplicationData")
    change.add(Element("Notes", "Subject", text="Groceries (edited)"))
    await world.iphone.change("Notes", added.server_id, change)

    edited = await world.mac.item("notes", "Groceries (edited)")
    assert edited.item_id == item.item_id
    assert await _look(world, edited) == EXPECTED


async def test_a_mac_change_of_one_property_leaves_the_others(world: World) -> None:
    item = await _create_note(world, "Groceries")
    await world.iphone.sync("Notes")  # the phone holds the note
    await mac_update_ok(world.mac, item, _set_extended(35584, "5"))
    assert await _look(world, item) == {**EXPECTED, 35584: "5"}
    # A new colour is a change of the note: the phone is told (it shows no colour, but it must
    # not hold a version older than the Mac's).
    assert [i.subject for i in (await world.iphone.sync("Notes")).changed] == ["Groceries"]


async def test_the_mac_can_delete_one_property(world: World) -> None:
    item = await _create_note(world, "Groceries")
    await mac_update_ok(world.mac, item, _delete_extended(35588))
    assert await _look(world, item) == {k: v for k, v in EXPECTED.items() if k != 35588}


async def test_the_look_survives_a_copy(world: World) -> None:
    item = await _create_note(world, "Groceries")
    copied = await world.mac.ews.call(
        '<m:CopyItem><m:ToFolderId><t:DistinguishedFolderId Id="notes"/></m:ToFolderId>'
        f'<m:ItemIds><t:ItemId Id="{item.item_id}"/></m:ItemIds></m:CopyItem>'
    )
    new_id = copied.find(f".//{_t('ItemId')}")
    assert new_id is not None and new_id.get("Id") != item.item_id
    assert await _look(world, new_id.get("Id") or "") == EXPECTED
    assert await _look(world, item) == EXPECTED


async def test_a_conflicting_uri_on_a_note_is_still_refused(world: World) -> None:
    conflicting = (
        '<t:ExtendedProperty><t:ExtendedFieldURI PropertyId="35584" PropertyType="Integer" '
        'DistinguishedPropertySetId="PublicStrings" PropertyName="x"/><t:Value>1</t:Value>'
        "</t:ExtendedProperty>"
    )
    response = await world.mac.ews.create_pim_item(
        "Item",
        "<t:ItemClass>IPM.StickyNote</t:ItemClass><t:Subject>Bad</t:Subject>" + conflicting,
    )
    (message,) = response
    assert message.get("ResponseClass") == "Error"
    assert message.findtext(_m("ResponseCode")) == "ErrorInvalidExtendedProperty"
