"""Notes parity for the two writes ``test_notes_parity`` does not reach:
``discard_if_empty`` (a new note that was left blank) and ``add_note`` (a note with a given stored
form; no page calls it, the dev seed and the tests do).

Reference clients: EWS (macOS Notes: CreateItem of a generic ``t:Item`` of class IPM.StickyNote,
DeleteItem ``HardDelete``) and EAS (the iPhone's plain-text note). The same start twice,
the same change through the web function and through the client, the stored columns and bags
compared. Ids and change numbers are server-made and not compared.
"""

from __future__ import annotations

from sqlalchemy import select

from pyexchangeserver.store import ItemTombstone
from pyexchangeserver.web.apps.notes import model as m
from scenarios.devices import note

from .conftest import Box, World
from .test_notes_parity import ALL_SAME, _mac_note_xml, _notes, _same


def _tombstones(box: Box) -> int:
    with box.factory() as session:
        return len(session.scalars(select(ItemTombstone.id)).all())


async def test_a_discarded_blank_note_goes_as_an_ews_hard_delete_takes_it(world: World) -> None:
    box = world.box
    blank = m.document_of(m.BLANK_FRAGMENT)
    await world.mac.create("Item", _mac_note_xml("", blank))
    made = box.write(m.create_note, 0).note
    assert made is not None
    # the blank note the web made is the blank note the Mac made
    mac, web = _notes(box)
    assert _same(mac, web) == ALL_SAME

    assert box.write(m.discard_if_empty, made.mid) is True
    (on_mac,) = await world.mac.items("notes")
    await world.mac.delete(on_mac, permanently=True)
    assert _notes(box) == []
    assert _tombstones(box) == 2, "both deletes leave their tombstone"
    assert box.write(m.discard_if_empty, made.mid) is False  # already gone


async def test_a_note_with_text_is_not_discarded(world: World) -> None:
    box = world.box
    made = box.write(m.create_note, 0).note
    assert made is not None
    saved = box.write(m.save_note, made.mid, made.change_number, "<div>Kept</div>")
    assert saved.note is not None
    assert box.write(m.discard_if_empty, made.mid) is False
    (kept,) = _notes(box)
    assert kept.subject == "Kept"
    assert [i.subject for i in await world.mac.items("notes")] == ["Kept"]
    assert [n.get("Subject") for n in (await world.iphone.sync("Notes")).added] == ["Kept"]


async def test_add_note_stores_a_macs_html_note_and_an_iphones_plain_note(world: World) -> None:
    box = world.box
    document = m.document_of("<h1>From the Mac</h1><div>two lines</div>")
    await world.mac.create("Item", _mac_note_xml("From the Mac", document))
    added = box.write(m.add_note, 0, subject="From the Mac", body=document, native=2)
    assert added is not None
    mac, web = _notes(box)
    assert _same(mac, web) == ALL_SAME and web.native_body_type == 2
    # the iPhone's note: a plain-text body, Subject is its first line
    await world.iphone.add("Notes", note("From the phone", "From the phone\nsecond line"))
    phone_made = _notes(box)[-1]
    assert phone_made.native_body_type == 1
    box.write(m.add_note, 0, subject="From the phone", body=phone_made.body or "", native=1)
    phone, web_plain = [n for n in _notes(box) if n.subject == "From the phone"]
    assert _same(phone, web_plain) == ALL_SAME
    # a folder that is not a notes folder is refused
    assert box.write(m.add_note, 10**9, subject="x", body="x", native=1) is None
