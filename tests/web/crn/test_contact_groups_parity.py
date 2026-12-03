"""Contact-group parity, the writes ``test_contacts_parity`` leaves out: rename, delete
and removing members.

Reference client: EWS (``t:DistributionList``). EWS has no group update at all -- UpdateItem has no
write table for IPM.DistList (``updateitem.py``, the ``distributionlist:Members`` rejection, and no
``item:Subject`` for the class) -- so rename and member removal are compared by the END STATE: the
group the web changed (made over EWS, then changed through the web model) equals the group a
second EWS CreateItem makes with the new name / the remaining members, in its columns and property
bag. Delete is the same DeleteItem on both. Each result is read back over EWS (FindItem lists the
group; ExpandDL lists its members) and the iPhone, which never carries groups, is told nothing.

Not compared: ids, change numbers, timestamps (server-made).
"""

from __future__ import annotations

from sqlalchemy import select

from pyexchangeserver.ews.soap import NS_T
from pyexchangeserver.store import ItemTombstone
from pyexchangeserver.web.apps.contacts import model as m

from .conftest import World
from .test_contacts_parity import Stored, _bags

GRACE = ("Grace Hopper", "grace@navy.example")
ALAN = ("Alan Turing", "alan@bletchley.example")


def _members_xml(*people: tuple[str, str]) -> str:
    return "".join(
        f"<t:Member><t:Mailbox><t:Name>{name}</t:Name><t:EmailAddress>{address}</t:EmailAddress>"
        "</t:Mailbox></t:Member>"
        for name, address in people
    )


async def _make_group(world: World, name: str, *people: tuple[str, str]) -> None:
    await world.mac.create(
        "DistributionList",
        f"<t:Subject>{name}</t:Subject><t:Members>{_members_xml(*people)}</t:Members>",
    )


def _group(box, name: str) -> Stored:  # noqa: ANN001
    (found,) = [g for g in _bags(box, "IPM.DistList") if g.subject == name]
    return found


async def _expanded(world: World, name: str) -> list[str]:
    """ExpandDL over EWS: the addresses of the group ``name``'s members."""
    listed = [i for i in await world.mac.items("contacts") if i.subject == name]
    (message,) = await world.mac.ews.expand_dl(item_id=listed[0].item_id)
    assert message.get("ResponseClass") == "Success", message
    return sorted(
        e.text or "" for e in message.iter() if e.tag == f"{{{NS_T}}}EmailAddress" and e.text
    )


def _same_state(web: Stored, ews: Stored) -> None:
    assert (web.message_class, web.subject, web.native_body_type, web.body) == (
        ews.message_class,
        ews.subject,
        ews.native_body_type,
        ews.body,
    )
    assert web.bag == ews.bag


async def test_a_renamed_group_is_the_group_ews_makes_with_that_name(world: World) -> None:
    box = world.box
    await _make_group(world, "Navy", GRACE)
    renamed = box.write(m.rename_group, _group(box, "Navy").mid, "Fleet")
    assert renamed is not None and renamed.name == "Fleet"
    await _make_group(world, "Fleet", GRACE)  # what a second EWS client stores for that name
    first, second = [g for g in _bags(box, "IPM.DistList") if g.subject == "Fleet"]
    _same_state(first, second)
    assert list(first.bag) == ["ews:dlist:Members"]
    # the Mac lists it under the new name (ExpandDL still has its member); the phone is told
    # nothing about groups
    assert sorted(i.subject or "" for i in await world.mac.items("contacts")) == ["Fleet", "Fleet"]
    assert await _expanded(world, "Fleet") == [GRACE[1]]
    assert (await world.iphone.sync("Contacts")).added == []
    # a name a sibling group already has (any case) is refused, as on creation
    await _make_group(world, "Other", ALAN)
    assert box.write(m.rename_group, _group(box, "Other").mid, "fleet") is None


async def test_a_deleted_group_goes_as_an_ews_delete_takes_it(world: World) -> None:
    box = world.box
    await _make_group(world, "Web side", GRACE)
    await _make_group(world, "Mac side", GRACE)
    web_mid = _group(box, "Web side").mid
    assert box.write(m.delete_group, web_mid) is True
    (on_mac,) = [i for i in await world.mac.items("contacts") if i.subject == "Mac side"]
    done = await world.mac.ews.delete_item(on_mac.item_id, delete_type="HardDelete")
    assert done[0].get("ResponseClass") == "Success"
    assert _bags(box, "IPM.DistList") == []
    assert await world.mac.items("contacts") == []
    with box.factory() as session:
        gone = session.scalars(select(ItemTombstone.mid)).all()
    assert web_mid in gone and len(gone) == 2, "both deletes leave a tombstone"
    assert box.write(m.delete_group, web_mid) is False  # already gone
    assert (await world.iphone.sync("Contacts")).deleted == []


async def test_a_member_removed_by_address_leaves_the_group_ews_makes_without_them(
    world: World,
) -> None:
    box = world.box
    await _make_group(world, "Both", GRACE, ALAN)
    await _make_group(world, "Only Alan", ALAN)
    assert box.write(m.remove_from_group, _group(box, "Both").mid, "GRACE@navy.example") is True
    both, only_alan = _group(box, "Both"), _group(box, "Only Alan")
    assert both.bag == only_alan.bag
    assert await _expanded(world, "Both") == await _expanded(world, "Only Alan") == [ALAN[1]]
    # an address that is not a member changes nothing; a missing group is False
    before = _group(box, "Both")
    assert box.write(m.remove_from_group, before.mid, "nobody@x.example") is True
    assert _group(box, "Both").bag == before.bag
    assert box.write(m.remove_from_group, 10**9, "x@y.example") is False


async def test_a_contact_removed_from_a_group_takes_every_address_of_theirs(world: World) -> None:
    box = world.box
    grace = box.write(
        m.create_contact,
        m.ContactInput(
            first="Grace",
            last="Hopper",
            emails=[("EmailAddress1", GRACE[1]), ("EmailAddress2", "g@home.example")],
        ),
    ).contact
    await _make_group(world, "Three", GRACE, ("Grace at home", "g@home.example"), ALAN)
    await _make_group(world, "Only Alan", ALAN)
    group = _group(box, "Three")
    assert box.write(m.remove_contact_from_group, group.mid, grace.mid) is True
    assert _group(box, "Three").bag == _group(box, "Only Alan").bag
    assert await _expanded(world, "Three") == [ALAN[1]]
    assert box.write(m.remove_contact_from_group, group.mid, 10**9) is False
