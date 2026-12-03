"""Notes parity: the web model stores what EWS stores for the same change (macOS Notes
sends a generic ``t:Item`` of class IPM.StickyNote with an HTML body), and what it stores reads
back over EAS Sync (Type 1 plain, Type 2 HTML) and EWS GetItem (XSD-validated by the suite's hook).

Reference client: EWS (macOS Notes: CreateItem / UpdateItem; CreateFolder / DeleteFolder).
Documented differences, each asserted below:

* the Subject: macOS keeps the OLD title as Subject when a note is edited; the web sets
  it to the first line on every save, so the iPhone, which lists by Subject, shows the title;
* a note the web writes carries no note-appearance extended properties (colour, size, position)
  of its own: it never writes any, and it leaves a Mac note's untouched.
"""

from __future__ import annotations

import html
from dataclasses import dataclass

from sqlalchemy import select

from pyexchangeserver.store import Folder, Item, ItemProperty
from pyexchangeserver.web.apps.notes import model as m
from scenarios.devices import IPhone, iphone_eas, mac_update_ok, note, set_field

from .conftest import ADDRESS, Box, World


@dataclass
class Stored:
    mid: int
    message_class: str
    subject: str
    native_body_type: int | None
    body: str | None
    folder: str
    bag: dict[str, str | None]


def _notes(box: Box) -> list[Stored]:
    """Every note of the mailbox, oldest first."""
    with box.factory() as session:
        found = []
        for item in session.scalars(
            select(Item).where(
                Item.mailbox_id == box.mailbox_id, Item.message_class.like("IPM.StickyNote%")
            )
        ):
            bag = dict(
                session.execute(
                    select(ItemProperty.prop_key, ItemProperty.value_text).where(
                        ItemProperty.item_id == item.id
                    )
                )
                .tuples()
                .all()
            )
            folder = session.get(Folder, item.folder_id)
            assert folder is not None
            found.append(
                Stored(
                    item.mid,
                    item.message_class,
                    item.subject,
                    item.native_body_type,
                    item.body,
                    folder.display_name,
                    bag,
                )
            )
        return sorted(found, key=lambda s: s.mid)


def _same(a: Stored, b: Stored) -> dict[str, object]:
    return {
        "class": a.message_class == b.message_class,
        "subject": a.subject == b.subject,
        "native": a.native_body_type == b.native_body_type,
        "body": a.body == b.body,
        "folder": a.folder == b.folder,
        "bag": a.bag == b.bag,
    }


ALL_SAME = dict.fromkeys(("class", "subject", "native", "body", "folder", "bag"), True)

MAC_LOOK = (
    "<t:ExtendedProperty>"
    '<t:ExtendedFieldURI PropertyId="35584" PropertySetId="0006200E-0000-0000-c000-000000000046" '
    'PropertyType="Integer"/><t:Value>3</t:Value></t:ExtendedProperty>'
)


def _mac_note_xml(subject: str, document: str, look: str = "") -> str:
    return (
        "<t:ItemClass>IPM.StickyNote</t:ItemClass>"
        f"<t:Subject>{html.escape(subject, quote=False)}</t:Subject>"
        f'<t:Body BodyType="HTML">{html.escape(document, quote=False)}</t:Body>{look}'
    )


def _web_note(box: Box, fragment: str, fid: int = 0) -> m.Note:
    made = box.write(m.create_note, fid)
    assert made.note is not None
    saved = box.write(m.save_note, made.note.mid, made.note.change_number, fragment)
    assert saved.note is not None
    return saved.note


async def _eas_notes(world: World, body_type: int) -> dict[str, tuple[str, str]]:
    """What a second iPhone reads from Notes for ``body_type``: Subject -> (Type, Data)."""
    phone = IPhone(iphone_eas(world.server, ADDRESS, device_id=f"READER{body_type}"))
    await phone.bring_up()
    fid = phone.folders["Notes"]
    primed = await phone.eas.sync(fid, "0")
    key = primed.find("SyncKey")
    assert key is not None and key.text is not None
    listed = await phone.eas.sync(fid, key.text, body_type=body_type)
    found: dict[str, tuple[str, str]] = {}
    commands = listed.find("Commands")
    for add in commands.children if commands is not None else []:
        data = add.find("ApplicationData")
        assert data is not None
        subject, body = data.find("Subject"), data.find("Body")
        assert subject is not None and body is not None
        kind, text = body.find("Type"), body.find("Data")
        assert kind is not None and kind.text is not None
        found[subject.text or ""] = (kind.text, (text.text or "") if text is not None else "")
    return found


async def test_a_web_note_is_stored_as_an_ews_create_stores_it(world: World) -> None:
    box = world.box
    fragment = "<h1>Grocery</h1><div>Milk and <b>eggs</b></div>"
    await world.mac.create("Item", _mac_note_xml("Grocery", m.document_of(fragment)))
    _web_note(box, fragment)
    mac, web = _notes(box)
    assert _same(mac, web) == ALL_SAME
    assert web.native_body_type == 2 and web.folder == "Notes"
    assert web.body == "<html><body><h1>Grocery</h1><div>Milk and <b>eggs</b></div></body></html>"


async def test_a_web_save_is_stored_as_an_ews_update_stores_it(world: World) -> None:
    box = world.box
    old = m.document_of("<div>Old</div>")
    await world.mac.create("Item", _mac_note_xml("Old A", old, MAC_LOOK))
    await world.mac.create("Item", _mac_note_xml("Old B", old, MAC_LOOK))
    new = "<h1>Plan</h1><ul><li>One</li><li>Two</li></ul>"
    before = {s.subject: s for s in _notes(box)}
    # the Mac: UpdateItem of Subject and the HTML Body (with the new first line as Subject)
    mac_item = await world.mac.item("Notes", "Old A")
    await mac_update_ok(
        world.mac,
        mac_item,
        set_field("item:Subject", "<t:Subject>Plan</t:Subject>", element="Item"),
        set_field(
            "item:Body",
            f'<t:Body BodyType="HTML">{html.escape(m.document_of(new), quote=False)}</t:Body>',
            element="Item",
        ),
    )
    # the web: the same text through the editor's save, on the other note
    other = before["Old B"]
    current = box.read(m.get_note, other.mid)
    assert current is not None
    saved = box.write(m.save_note, other.mid, current.change_number, new)
    assert saved.note is not None
    after = {s.mid: s for s in _notes(box)}
    mac_after, web_after = after[before["Old A"].mid], after[other.mid]
    assert _same(mac_after, web_after) == ALL_SAME
    # the Mac's look is untouched; the only addition is the "edited" flag both writers set
    assert web_after.bag == {**other.bag, "ews:msg:Modified": "1"}
    assert any("35584" in key for key in web_after.bag)


async def test_a_web_save_sets_the_subject_where_the_mac_keeps_the_old_title(world: World) -> None:
    box = world.box
    await world.mac.create(
        "Item", _mac_note_xml("Old title", m.document_of("<div>Old title</div>"))
    )
    (stored,) = _notes(box)
    current = box.read(m.get_note, stored.mid)
    assert current is not None
    box.write(m.save_note, stored.mid, current.change_number, "<h1>New title</h1><div>text</div>")
    (after,) = _notes(box)
    assert after.subject == "New title"  # the Mac would have left "Old title"
    listed = await _eas_notes(world, 1)
    assert list(listed) == ["New title"]  # the iPhone lists by Subject


async def test_what_the_web_saves_reads_back_as_html_and_as_plain_text(world: World) -> None:
    box = world.box
    _web_note(box, "<h1>Trip</h1><div>Pack <b>boots</b></div><ul><li>Maps</li><li>Tea</li></ul>")
    html_read = await _eas_notes(world, 2)
    kind, data = html_read["Trip"]
    assert kind == "2"
    assert data == (
        "<html><body><h1>Trip</h1><div>Pack <b>boots</b></div>"
        "<ul><li>Maps</li><li>Tea</li></ul></body></html>"
    )  # verbatim
    plain = await _eas_notes(world, 1)
    kind, text = plain["Trip"]
    assert kind == "1" and "<" not in text
    assert text.splitlines()[0] == "Trip"
    assert "Pack boots" in text and "• Maps" in text and "• Tea" in text
    (item,) = await world.mac.items("Notes")
    assert item.subject == "Trip" and item.item_class == "IPM.StickyNote"
    body = item.node.find(".//{*}Body")
    assert body is not None and body.get("BodyType") == "HTML"


async def test_an_iphone_note_opens_saves_as_html_and_still_reads_right_on_the_phone(
    world: World,
) -> None:
    box = world.box
    await world.iphone.add("Notes", note("Shopping", "Shopping\nMilk\n\nEggs & flour"))
    (stored,) = _notes(box)
    assert stored.native_body_type == 1  # what the iPhone wrote
    opened = box.read(m.get_note, stored.mid)
    assert opened is not None and opened.is_plain
    assert (
        opened.html
        == "<div>Shopping</div><div>Milk</div><div><br></div><div>Eggs &amp; flour</div>"
    )
    assert _notes(box)[0].native_body_type == 1  # opening writes nothing
    # an edit makes it an HTML note, as a Mac edit would
    saved = box.write(
        m.save_note, stored.mid, opened.change_number, opened.html + "<div>Bread</div>"
    )
    assert saved.note is not None and not saved.note.is_plain
    assert _notes(box)[0].native_body_type == 2
    plain = await _eas_notes(world, 1)
    kind, text = plain["Shopping"]
    assert kind == "1"
    assert text.split("\n") == ["Shopping", "Milk", "", "Eggs & flour", "Bread"]
    result = await world.iphone.sync("Notes")  # the phone that wrote it gets the change
    assert [i.subject for i in result.changed] == ["Shopping"]


async def test_what_the_mac_writes_lists_on_the_web(world: World) -> None:
    box = world.box
    await world.mac.create(
        "Item",
        _mac_note_xml(
            "Weekend",
            "<html><body><div><h1>Weekend</h1></div><div>Hike <i>early</i></div></body></html>",
            MAC_LOOK,
        ),
    )
    page = box.read(lambda s, mb: m.notes_page(s, mb))
    (row,) = page.rows
    assert row.title == "Weekend" and row.snippet == "Hike early" and row.folder == "Notes"
    opened = box.read(m.get_note, row.mid)
    assert opened is not None and not opened.is_plain
    assert opened.html == "<div><h1>Weekend</h1></div><div>Hike <i>early</i></div>"


async def test_web_folders_are_note_folders_the_phone_and_the_mac_see(world: World) -> None:
    box = world.box
    made = box.write(m.create_notes_folder, "Recipes")
    assert made is not None
    await world.iphone.refresh_folders()
    assert "Recipes" in world.iphone.folders
    assert await world.mac.folder("Recipes")
    note_in_folder = _web_note(box, "<h1>Pancakes</h1>", made.fid)
    assert note_in_folder.folder == "Recipes"
    assert box.write(m.rename_notes_folder, made.fid, "Baking") == ""
    await world.iphone.refresh_folders()
    assert world.iphone.folders["Baking"] == world.iphone.folders["Recipes"]  # renamed in place
    assert box.write(m.delete_notes_folder, made.fid) == ""
    await world.iphone.refresh_folders()
    assert "Baking" not in world.iphone.folders and "Recipes" not in world.iphone.folders
    default = box.read(lambda s, mb: m.notes_page(s, mb).folders[0])
    assert default.is_default
    assert box.write(m.delete_notes_folder, default.fid) == "default"  # the default folder refuses
    assert box.write(m.rename_notes_folder, default.fid, "Mine") == "default"


async def test_a_web_delete_and_move_reach_the_phone_and_the_mac(world: World) -> None:
    box = world.box
    folder = box.write(m.create_notes_folder, "Archive")
    assert folder is not None
    kept = _web_note(box, "<h1>Move me</h1>")
    gone = _web_note(box, "<h1>Delete me</h1>")
    assert {i.subject for i in await world.mac.items("Notes")} == {"Move me", "Delete me"}
    assert box.write(m.delete_note, gone.mid) is True
    moved = box.write(m.move_note, kept.mid, folder.fid)
    assert moved.note is not None and moved.note.mid != kept.mid and moved.note.folder == "Archive"
    assert [i.subject for i in await world.mac.items("Archive")] == ["Move me"]
    assert await world.mac.items("Notes") == []
