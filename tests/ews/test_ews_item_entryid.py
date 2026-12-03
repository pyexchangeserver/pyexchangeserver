"""PidTagEntryId (0x0FFF, Binary) on EWS items (m3a-02): the Message EntryID of
[MS-OXCDATA] 2.2.4.2, served wherever an item shape's AdditionalProperties asks for it.

macOS 27 Mail asks for it on the folders first (m3a-01) and, very likely, on every item it then
syncs. It is computed, never stored: it names the item's parent folder and its own id, so a client
cannot set it, and everything a client *can* store as an extended property keeps working beside it.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.entryid import (
    EIT_PRIVATE_MESSAGE,
    database_guid,
    decode_message_entryid,
)
from pyexchangeserver.ews.folders import decode_folder_id
from pyexchangeserver.ews.items import decode_item_id
from pyexchangeserver.ews.oxwsitemid import mailbox_guid
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

ENTRY_ID_URI = '<t:ExtendedFieldURI PropertyTag="0xfff" PropertyType="Binary"/>'
PLAIN_URI = '<t:ExtendedFieldURI PropertyTag="0x3004" PropertyType="String"/>'
NAMED_URI = (
    '<t:ExtendedFieldURI DistinguishedPropertySetId="PublicStrings" PropertyName="Colour" '
    'PropertyType="String"/>'
)


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


@dataclass(slots=True)
class Env:
    db_path: Path
    factory: sessionmaker[Session]
    http: TestClient
    alice: EwsClient
    bob: EwsClient


def _build_factory(db_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{db_path}")
    init_schema(engine)
    return create_session_factory(engine)


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    db_path = tmp_path / "item-entryid.db"
    factory = _build_factory(db_path)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        create_user(session, "bob@example.com", "pw")
    http = TestClient(TestServer(build_ews_app(factory)))
    await http.start_server()
    try:
        yield Env(
            db_path,
            factory,
            http,
            EwsClient(http, username="alice@example.com", password="pw"),
            EwsClient(http, username="bob@example.com", password="pw"),
        )
    finally:
        await http.close()


async def _call(client: EwsClient, body_xml: str) -> Element:
    """One operation through the client; the response is schema-checked on the way (the autouse
    hook does it for every response, this makes the intent explicit for the interesting ones)."""
    return await client.call(body_xml)


def _item_shape(base: str, *additional: str) -> str:
    extra = f"<t:AdditionalProperties>{''.join(additional)}</t:AdditionalProperties>"
    shown = extra if additional else ""
    return f"<m:ItemShape><t:BaseShape>{base}</t:BaseShape>{shown}</m:ItemShape>"


async def _get(client: EwsClient, item_id: str, base: str, *additional: str) -> Element:
    response = await _call(
        client,
        f"<m:GetItem>{_item_shape(base, *additional)}"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>',
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    items = message.find(_m("Items"))
    assert items is not None and len(items) == 1
    return items[0]


async def _new_message(client: EwsClient, folder: str = "inbox", subject: str = "hello") -> str:
    (created,) = await client.create_item("SaveOnly", subject=subject, saved_folder=folder)
    assert created.get("ResponseClass") == "Success"
    item_id = created.find(f".//{_t('ItemId')}")
    assert item_id is not None
    return item_id.get("Id", "")


async def _folder_fid(client: EwsClient, name: str) -> int:
    (message,) = await client.get_folder(name, shape="IdOnly")
    folder_id = message.find(f".//{_t('FolderId')}")
    assert folder_id is not None
    decoded = decode_folder_id(folder_id.get("Id", ""))
    assert decoded is not None
    return decoded[1]


def _mailbox_id(factory: sessionmaker[Session], address: str = "alice") -> int:
    with session_scope(factory) as session:
        mailbox = session.scalar(
            select(Mailbox).where(Mailbox.owner.has(primary_address=f"{address}@example.com"))
        )
        assert mailbox is not None
        return mailbox.id


def _entry_id_of(item: Element, tag: str = "0xfff") -> bytes:
    for prop in item.findall(_t("ExtendedProperty")):
        uri = prop.find(_t("ExtendedFieldURI"))
        if uri is not None and uri.get("PropertyTag") == tag:
            assert uri.get("PropertyType") == "Binary"
            return base64.b64decode(prop.findtext(_t("Value")) or "", validate=True)
    raise AssertionError("no PidTagEntryId on the item")


def _new_item_id(message: Element) -> str:
    """The ItemId a Create/Move response message carries."""
    identifier = message.find(f".//{_t('ItemId')}")
    assert identifier is not None
    return identifier.get("Id", "")


def _item_id_of(item: Element) -> str:
    identifier = item.find(_t("ItemId"))
    assert identifier is not None
    return identifier.get("Id", "")


def _mid_of(item_id: str) -> int:
    decoded = decode_item_id(item_id)
    assert decoded is not None
    return decoded[1]


# --------------------------------------------------------------------------------------------- #
# GetItem
# --------------------------------------------------------------------------------------------- #


async def test_get_item_serves_the_message_entry_id(env: Env) -> None:
    item_id = await _new_message(env.alice, "inbox")
    inbox_fid = await _folder_fid(env.alice, "inbox")
    mailbox_id = _mailbox_id(env.factory)

    item = await _get(env.alice, item_id, "IdOnly", ENTRY_ID_URI)
    assert [c.tag for c in item] == [
        _t("ItemId"),
        _t("ExtendedProperty"),
    ]  # IdOnly + what was asked
    entry = decode_message_entryid(_entry_id_of(item))
    assert entry is not None
    assert entry.message_type == EIT_PRIVATE_MESSAGE
    assert entry.provider_uid == mailbox_guid(mailbox_id)
    assert entry.folder_database_guid == entry.message_database_guid == database_guid(mailbox_id)
    assert entry.folder_global_counter == inbox_fid  # the folder it resides in
    assert entry.message_global_counter == _mid_of(item_id)  # its own id


async def test_the_tag_is_echoed_in_whatever_spelling_the_client_used(env: Env) -> None:
    item_id = await _new_message(env.alice)
    for tag in ("0xfff", "0X0FFF", "4095"):
        uri = f'<t:ExtendedFieldURI PropertyTag="{tag}" PropertyType="Binary"/>'
        item = await _get(env.alice, item_id, "IdOnly", uri)
        assert decode_message_entryid(_entry_id_of(item, tag)) is not None


async def test_get_item_default_shape_places_it_in_the_item_type_sequence(env: Env) -> None:
    """The schema hook validates the order; this also pins where it lands on a Message."""
    item_id = await _new_message(env.alice)
    item = await _get(env.alice, item_id, "Default", ENTRY_ID_URI)
    tags = [c.tag for c in item]
    assert tags.index(_t("HasAttachments")) < tags.index(_t("ExtendedProperty"))
    assert tags.index(_t("ExtendedProperty")) < tags.index(_t("ConversationId"))
    assert decode_message_entryid(_entry_id_of(item)) is not None


@pytest.mark.parametrize(
    ("element", "fields"),
    [
        ("Contact", "<t:GivenName>Ada</t:GivenName>"),
        ("Task", "<t:Subject>Water the plants</t:Subject>"),
        (
            "CalendarItem",
            "<t:Subject>Lunch</t:Subject><t:Start>2026-11-02T12:00:00Z</t:Start>"
            "<t:End>2026-11-02T13:00:00Z</t:End>",
        ),
        ("PostItem", "<t:Subject>Notice</t:Subject>"),
    ],
)
async def test_every_item_class_serves_it(env: Env, element: str, fields: str) -> None:
    (created,) = await env.alice.create_pim_item(element, fields)
    assert created.get("ResponseClass") == "Success"
    item_id = _new_item_id(created)
    for base in ("IdOnly", "Default", "AllProperties"):
        item = await _get(env.alice, item_id, base, ENTRY_ID_URI)
        entry = decode_message_entryid(_entry_id_of(item))
        assert entry is not None, (element, base)
        assert entry.message_global_counter == _mid_of(item_id)


async def test_entry_ids_are_distinct_per_item_stable_and_per_mailbox(env: Env) -> None:
    first = await _new_message(env.alice, subject="one")
    second = await _new_message(env.alice, subject="two")
    theirs = await _new_message(env.bob, subject="one")
    ids = {}
    for name, client, item_id in (("a1", env.alice, first), ("a2", env.alice, second)):
        ids[name] = _entry_id_of(await _get(client, item_id, "IdOnly", ENTRY_ID_URI))
    ids["b1"] = _entry_id_of(await _get(env.bob, theirs, "IdOnly", ENTRY_ID_URI))
    assert len(set(ids.values())) == 3

    again = _entry_id_of(await _get(env.alice, first, "IdOnly", ENTRY_ID_URI))
    assert again == ids["a1"]
    a, b = decode_message_entryid(ids["a1"]), decode_message_entryid(ids["b1"])
    assert a is not None and b is not None
    assert a.provider_uid != b.provider_uid and a.message_database_guid != b.message_database_guid


async def test_entry_ids_survive_a_server_restart(env: Env) -> None:
    item_id = await _new_message(env.alice)
    before = _entry_id_of(await _get(env.alice, item_id, "IdOnly", ENTRY_ID_URI))
    restarted = TestClient(TestServer(build_ews_app(_build_factory(env.db_path))))
    await restarted.start_server()
    try:
        client = EwsClient(restarted, username="alice@example.com", password="pw")
        after = _entry_id_of(await _get(client, item_id, "IdOnly", ENTRY_ID_URI))
    finally:
        await restarted.close()
    assert after == before


async def test_moving_an_item_moves_the_folder_half_of_its_entry_id(env: Env) -> None:
    """The EntryID names the folder the message resides in ([MS-OXCDATA] 2.2.4.2): move it and the
    FolderGlobalCounter follows, while the message id half stays."""
    item_id = await _new_message(env.alice, "inbox")
    before = decode_message_entryid(
        _entry_id_of(await _get(env.alice, item_id, "IdOnly", ENTRY_ID_URI))
    )
    (moved,) = await env.alice.move_item(item_id, to_folder="deleteditems")
    assert moved.get("ResponseClass") == "Success"
    new_id = _new_item_id(moved)
    after = decode_message_entryid(
        _entry_id_of(await _get(env.alice, new_id, "IdOnly", ENTRY_ID_URI))
    )
    assert before is not None and after is not None
    assert before.folder_global_counter == await _folder_fid(env.alice, "inbox")
    assert after.folder_global_counter == await _folder_fid(env.alice, "deleteditems")
    assert after.message_global_counter == _mid_of(new_id)


# --------------------------------------------------------------------------------------------- #
# SyncFolderItems and FindItem
# --------------------------------------------------------------------------------------------- #


async def test_sync_folder_items_serves_it_on_creates_and_updates(env: Env) -> None:
    first = await _new_message(env.alice, subject="one")
    second = await _new_message(env.alice, subject="two")

    def sync_xml(state: str = "") -> str:
        return (
            f"<m:SyncFolderItems>{_item_shape('IdOnly', ENTRY_ID_URI)}"
            '<m:SyncFolderId><t:DistinguishedFolderId Id="inbox"/></m:SyncFolderId>'
            f"{state}<m:MaxChangesReturned>100</m:MaxChangesReturned></m:SyncFolderItems>"
        )

    response = await _call(env.alice, sync_xml())
    changes = response.find(f".//{_m('Changes')}")
    assert changes is not None and [c.tag for c in changes] == [_t("Create")] * 2
    served = {_item_id_of(c[0]): _entry_id_of(c[0]) for c in changes}
    for item_id in (first, second):
        direct = _entry_id_of(await _get(env.alice, item_id, "IdOnly", ENTRY_ID_URI))
        assert served[item_id] == direct
        entry = decode_message_entryid(direct)
        assert entry is not None and entry.message_global_counter == _mid_of(item_id)

    state = response.findtext(f".//{_m('SyncState')}") or ""
    await env.alice.update_item(first, {"item:Subject": "one, renamed"})
    again = await _call(env.alice, sync_xml(f"<m:SyncState>{state}</m:SyncState>"))
    changes = again.find(f".//{_m('Changes')}")
    assert changes is not None and [c.tag for c in changes] == [_t("Update")]
    assert _entry_id_of(changes[0][0]) == served[first]  # an edit never changes the EntryID


async def test_sync_folder_items_without_the_uri_is_unchanged(env: Env) -> None:
    await _new_message(env.alice)
    response = await _call(
        env.alice,
        f"<m:SyncFolderItems>{_item_shape('Default')}"
        '<m:SyncFolderId><t:DistinguishedFolderId Id="inbox"/></m:SyncFolderId>'
        "<m:MaxChangesReturned>10</m:MaxChangesReturned></m:SyncFolderItems>",
    )
    assert response.find(f".//{_t('ExtendedProperty')}") is None


async def test_find_item_serves_it(env: Env) -> None:
    first = await _new_message(env.alice, subject="one")
    second = await _new_message(env.alice, subject="two")
    response = await _call(
        env.alice,
        '<m:FindItem Traversal="Shallow">'
        f"{_item_shape('IdOnly', ENTRY_ID_URI)}"
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="inbox"/></m:ParentFolderIds>'
        "</m:FindItem>",
    )
    items = response.find(f".//{_t('Items')}")
    assert items is not None and len(items) == 2
    found = {_item_id_of(item): _entry_id_of(item) for item in items}
    for item_id in (first, second):
        direct = _entry_id_of(await _get(env.alice, item_id, "IdOnly", ENTRY_ID_URI))
        assert found[item_id] == direct


# --------------------------------------------------------------------------------------------- #
# Computed, not stored: what a client may and may not do
# --------------------------------------------------------------------------------------------- #


def _set_xprop(uri: str, value: str) -> str:
    return (
        f"<t:SetItemField>{uri}<t:Message>"
        f"<t:ExtendedProperty>{uri}<t:Value>{value}</t:Value></t:ExtendedProperty>"
        "</t:Message></t:SetItemField>"
    )


async def _update(client: EwsClient, item_id: str, change_xml: str) -> Element:
    (item,) = await client.get_item(item_id)
    identifier = item.find(f".//{_t('ItemId')}")
    assert identifier is not None
    response = await _call(
        client,
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        f'<m:ItemChanges><t:ItemChange><t:ItemId Id="{item_id}" '
        f'ChangeKey="{identifier.get("ChangeKey")}"/>'
        f"<t:Updates>{change_xml}</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>",
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('UpdateItemResponseMessage')}")
    return message


def _stored_extended_keys(factory: sessionmaker[Session]) -> set[str]:
    with session_scope(factory) as session:
        rows = session.scalars(select(Item)).all()
        return {p.prop_key for item in rows for p in item.properties if "xprop" in p.prop_key}


async def test_a_client_cannot_set_the_entry_id_with_update_item(env: Env) -> None:
    item_id = await _new_message(env.alice)
    before = _entry_id_of(await _get(env.alice, item_id, "IdOnly", ENTRY_ID_URI))
    message = await _update(env.alice, item_id, _set_xprop(ENTRY_ID_URI, "AAAA"))
    assert message.get("ResponseClass") == "Error"
    assert message.findtext(_m("ResponseCode")) == "ErrorInvalidPropertySet"
    assert _entry_id_of(await _get(env.alice, item_id, "IdOnly", ENTRY_ID_URI)) == before
    assert _stored_extended_keys(env.factory) == set()  # nothing was stored


async def test_a_client_cannot_delete_the_entry_id_with_update_item(env: Env) -> None:
    item_id = await _new_message(env.alice)
    message = await _update(
        env.alice, item_id, f"<t:DeleteItemField>{ENTRY_ID_URI}</t:DeleteItemField>"
    )
    assert message.get("ResponseClass") == "Error"
    assert message.findtext(_m("ResponseCode")) == "ErrorInvalidPropertySet"
    assert decode_message_entryid(
        _entry_id_of(await _get(env.alice, item_id, "IdOnly", ENTRY_ID_URI))
    )


async def test_a_refused_entry_id_write_rolls_back_the_whole_change(env: Env) -> None:
    """One ItemChange is atomic: an EntryId write alongside a subject edit applies neither."""
    item_id = await _new_message(env.alice, subject="original")
    change = (
        '<t:SetItemField><t:FieldURI FieldURI="item:Subject"/>'
        "<t:Message><t:Subject>changed</t:Subject></t:Message></t:SetItemField>"
    ) + _set_xprop(ENTRY_ID_URI, "AAAA")
    message = await _update(env.alice, item_id, change)
    assert message.get("ResponseClass") == "Error"
    assert (await _get(env.alice, item_id, "Default")).findtext(_t("Subject")) == "original"


async def test_a_create_item_extended_property_with_the_entry_id_tag_is_not_stored(
    env: Env,
) -> None:
    forged = base64.b64encode(b"forged entry id").decode("ascii")
    prop = f"<t:ExtendedProperty>{ENTRY_ID_URI}<t:Value>{forged}</t:Value></t:ExtendedProperty>"
    (created,) = await env.alice.create_pim_item(
        "Item", f"<t:ItemClass>IPM.Note</t:ItemClass><t:Subject>x</t:Subject>{prop}"
    )
    assert (
        created.get("ResponseClass") == "Success"
    )  # accepted and ignored: a compose is not failed
    item_id = _new_item_id(created)
    served = _entry_id_of(await _get(env.alice, item_id, "IdOnly", ENTRY_ID_URI))
    assert served != b"forged entry id"
    assert decode_message_entryid(served) is not None
    assert _stored_extended_keys(env.factory) == set()

    (contact,) = await env.alice.create_pim_item("Contact", f"<t:GivenName>Ada</t:GivenName>{prop}")
    assert contact.get("ResponseClass") == "Success"
    assert _stored_extended_keys(env.factory) == set()


async def test_other_extended_properties_still_round_trip_beside_the_entry_id(env: Env) -> None:
    item_id = await _new_message(env.alice)
    for uri, value in ((PLAIN_URI, "plain"), (NAMED_URI, "red")):
        message = await _update(env.alice, item_id, _set_xprop(uri, value))
        assert message.get("ResponseClass") == "Success"
    item = await _get(env.alice, item_id, "IdOnly", PLAIN_URI, ENTRY_ID_URI, NAMED_URI)
    values = []
    for prop in item.findall(_t("ExtendedProperty")):
        uri = prop.find(_t("ExtendedFieldURI"))
        assert uri is not None
        values.append(
            (uri.get("PropertyTag") or uri.get("PropertyName"), prop.findtext(_t("Value")))
        )
    assert [v[0] for v in values] == ["0x3004", "0xfff", "Colour"]  # request order
    assert values[0][1] == "plain" and values[2][1] == "red"
    assert decode_message_entryid(base64.b64decode(values[1][1] or "")) is not None


async def test_the_tag_with_another_type_is_an_ordinary_stored_property(env: Env) -> None:
    """Only the Binary PidTagEntryId is computed; 0x0FFF asked as a String is just a tag a client
    may store and read back, as before."""
    string_uri = '<t:ExtendedFieldURI PropertyTag="0xfff" PropertyType="String"/>'
    item_id = await _new_message(env.alice)
    message = await _update(env.alice, item_id, _set_xprop(string_uri, "mine"))
    assert message.get("ResponseClass") == "Success"
    item = await _get(env.alice, item_id, "IdOnly", string_uri)
    (prop,) = item.findall(_t("ExtendedProperty"))
    assert prop.findtext(_t("Value")) == "mine"
    binary = await _get(env.alice, item_id, "IdOnly", ENTRY_ID_URI)
    assert decode_message_entryid(_entry_id_of(binary)) is not None


async def test_an_item_asked_for_without_the_uri_carries_no_extended_property(env: Env) -> None:
    item_id = await _new_message(env.alice)
    for base in ("IdOnly", "Default", "AllProperties"):
        item = await _get(env.alice, item_id, base)
        assert item.find(_t("ExtendedProperty")) is None


async def test_the_entry_id_is_built_from_the_items_own_mailbox(env: Env) -> None:
    """The ProviderUID is the mailbox the item lives in."""
    bob_item = await _new_message(env.bob)
    bob_mailbox = _mailbox_id(env.factory, "bob")
    entry = decode_message_entryid(
        _entry_id_of(await _get(env.bob, bob_item, "IdOnly", ENTRY_ID_URI))
    )
    assert entry is not None and entry.provider_uid == mailbox_guid(bob_mailbox)
