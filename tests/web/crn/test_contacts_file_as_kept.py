"""A File As mapping the web form does not offer (here ``Empty``, which an EWS
client may state) survives a web save of the unchanged form, and a later name edit still composes
no FileAs for it ([MS-OXWSCONT] 3.1.4.1.2.4: ``Empty`` constructs nothing)."""

from __future__ import annotations

from pyexchangeserver.web.apps.contacts import model as m

from .conftest import World
from .test_contacts_parity import _bags


async def test_an_unoffered_empty_mapping_survives_a_web_save(world: World) -> None:
    box = world.box
    await world.mac.create(
        "Contact",
        "<t:FileAsMapping>Empty</t:FileAsMapping>"
        "<t:GivenName>Grace</t:GivenName><t:Surname>Hopper</t:Surname>",
    )
    (stored,) = _bags(box)
    assert stored.bag[m.FILE_AS_MAPPING_KEY] == "Empty"
    assert m.FILE_AS not in stored.bag
    contact = box.read(m.get_contact, stored.mid)
    data = m.input_of(contact)
    data.job_title = "Rear Admiral"
    saved = box.write(m.update_contact, stored.mid, contact.change_number, data)
    assert saved.contact is not None, saved.errors
    (after,) = _bags(box)
    assert after.bag[m.FILE_AS_MAPPING_KEY] == "Empty"
    assert m.FILE_AS not in after.bag
    # a later name edit recomposes nothing: Empty has no composition
    contact = box.read(m.get_contact, stored.mid)
    data = m.input_of(contact)
    data.first = "Amazing"
    saved = box.write(m.update_contact, stored.mid, contact.change_number, data)
    assert saved.contact is not None, saved.errors
    (later,) = _bags(box)
    assert later.bag[m.FILE_AS_MAPPING_KEY] == "Empty"
    assert m.FILE_AS not in later.bag


async def test_choosing_automatic_on_an_unoffered_mapping_with_a_file_as_clears_both(
    world: World,
) -> None:
    """Pins today's behaviour (true before the fix too): with a FileAs stored the form shows
    "keep", and an explicit "automatic" (or Remove file as) clears the FileAs and the mapping."""
    box = world.box
    await world.mac.create(
        "Contact",
        "<t:FileAs>Annie (work)</t:FileAs><t:FileAsMapping>Empty</t:FileAsMapping>"
        "<t:GivenName>Grace</t:GivenName><t:Surname>Hopper</t:Surname>",
    )
    (stored,) = _bags(box)
    assert stored.bag[m.FILE_AS] == "Annie (work)"
    assert stored.bag[m.FILE_AS_MAPPING_KEY] == "Empty"
    contact = box.read(m.get_contact, stored.mid)
    data = m.input_of(contact)
    assert data.file_as == m.FILE_AS_KEEP
    data.file_as = m.FILE_AS_AUTO
    saved = box.write(m.update_contact, stored.mid, contact.change_number, data)
    assert saved.contact is not None, saved.errors
    (after,) = _bags(box)
    assert m.FILE_AS not in after.bag
    assert m.FILE_AS_MAPPING_KEY not in after.bag
