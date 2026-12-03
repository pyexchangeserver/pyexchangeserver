"""UserConfiguration quartet ([MS-OXWSUSRCFG]).

Get/Create/Update/DeleteUserConfiguration persist a named config blob per folder
as a hidden (associated / FAI) item. The payloads (a typed dictionary, verbatim
base64 XmlData/BinaryData) round-trip through the ``ews:usrcfg:*`` property bag,
opaque and XML-escaped on emit. Because the backing item is associated it is
invisible to FindItem, EAS Sync, and default-scope SyncFolderItems — it appears
only under SyncFolderItems ``NormalAndAssociatedItems`` (the FAI visibility
sweep pins that from both protocols).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape, quoteattr

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as Wbxml
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient, TestClient]


@pytest_asyncio.fixture
async def apps(tmp_path: Path) -> AsyncIterator[Fixture]:
    """The EWS and EAS apps over one store (the FAI-invisibility sweep spans both)."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'usrcfg.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    ews = TestClient(TestServer(build_ews_app(factory)))
    eas = TestClient(TestServer(build_eas_app(factory)))
    await ews.start_server()
    await eas.start_server()
    try:
        yield factory, ews, eas
    finally:
        await ews.close()
        await eas.close()


# --------------------------------------------------------------------------- #
# XML helpers
# --------------------------------------------------------------------------- #


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _ews(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _eas(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _find(parent: Element, path: str) -> Element:
    node = parent.find(path)
    assert node is not None, f"missing {path}"
    return node


_XSI_NIL = (
    '<t:DictionaryValue xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:nil="true"/>'
)


def _dfid(name: str = "inbox") -> str:
    return f"<t:DistinguishedFolderId Id={quoteattr(name)}/>"


def _obj(tag: str, type_text: str, values: list[str]) -> str:
    vals = "".join(f"<t:Value>{escape(v)}</t:Value>" for v in values)
    return f"<t:{tag}><t:Type>{escape(type_text)}</t:Type>{vals}</t:{tag}>"


def _entry(key: str, value: str | None, *, val_type: str = "String") -> str:
    """A t:DictionaryEntry; ``value=None`` emits an xsi:nil DictionaryValue."""
    key_xml = _obj("DictionaryKey", "String", [key])
    value_xml = _XSI_NIL if value is None else _obj("DictionaryValue", val_type, [value])
    return f"<t:DictionaryEntry>{key_xml}{value_xml}</t:DictionaryEntry>"


def _entry_values(key: str, values: list[str], *, val_type: str) -> str:
    key_xml = _obj("DictionaryKey", "String", [key])
    value_xml = _obj("DictionaryValue", val_type, values)
    return f"<t:DictionaryEntry>{key_xml}{value_xml}</t:DictionaryEntry>"


def _dictionary(*entries: str) -> str:
    return f"<t:Dictionary>{''.join(entries)}</t:Dictionary>"


async def _create(c: EwsClient, name: str, *, payload: str = "", folder: str = "inbox") -> Element:
    body = (
        "<m:CreateUserConfiguration><m:UserConfiguration>"
        f"<t:UserConfigurationName Name={quoteattr(name)}>{_dfid(folder)}</t:UserConfigurationName>"
        f"{payload}"
        "</m:UserConfiguration></m:CreateUserConfiguration>"
    )
    response = await c.call(body)
    return _find(
        response, f"{_m('ResponseMessages')}/{_m('CreateUserConfigurationResponseMessage')}"
    )


async def _update(c: EwsClient, name: str, *, payload: str, folder: str = "inbox") -> Element:
    body = (
        "<m:UpdateUserConfiguration><m:UserConfiguration>"
        f"<t:UserConfigurationName Name={quoteattr(name)}>{_dfid(folder)}</t:UserConfigurationName>"
        f"{payload}"
        "</m:UserConfiguration></m:UpdateUserConfiguration>"
    )
    response = await c.call(body)
    return _find(
        response, f"{_m('ResponseMessages')}/{_m('UpdateUserConfigurationResponseMessage')}"
    )


async def _delete(c: EwsClient, name: str, *, folder: str = "inbox") -> Element:
    body = (
        "<m:DeleteUserConfiguration>"
        f"<m:UserConfigurationName Name={quoteattr(name)}>{_dfid(folder)}</m:UserConfigurationName>"
        "</m:DeleteUserConfiguration>"
    )
    response = await c.call(body)
    return _find(
        response, f"{_m('ResponseMessages')}/{_m('DeleteUserConfigurationResponseMessage')}"
    )


async def _get(
    c: EwsClient, name: str, *, properties: str = "All", folder: str = "inbox"
) -> Element:
    """GetUserConfigurationResponse is a bare ResponseMessageType (no wrapper)."""
    body = (
        "<m:GetUserConfiguration>"
        f"<m:UserConfigurationName Name={quoteattr(name)}>{_dfid(folder)}</m:UserConfigurationName>"
        f"<m:UserConfigurationProperties>{properties}</m:UserConfigurationProperties>"
        "</m:GetUserConfiguration>"
    )
    return await c.call(body)


def _code(message: Element) -> str:
    return _find(message, _m("ResponseCode")).text or ""


def _config(message: Element) -> Element:
    return _find(message, _m("UserConfiguration"))


# --------------------------------------------------------------------------- #
# Store helpers
# --------------------------------------------------------------------------- #


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert inbox is not None
        return str(inbox.fid)


def _config_mid(factory: sessionmaker[Session], name: str) -> int:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Configuration." + name))
        assert item is not None, f"no FAI config for {name}"
        assert item.is_associated is True
        return item.mid


# --------------------------------------------------------------------------- #
# Round-trip
# --------------------------------------------------------------------------- #


async def test_create_get_round_trip_preserves_dictionary_and_verbatim_xml(apps: Fixture) -> None:
    _factory, ews, _eas_client = apps
    c = _ews(ews)
    xml_b64 = "PHNldHRpbmdzIHZlcnNpb249IjEiLz4="  # arbitrary base64 payload
    payload = (
        _dictionary(
            _entry("display", "Compact", val_type="String"),
            _entry_values("cats", ["red", "green", "blue"], val_type="StringArray"),
            _entry("stamp", "2016-01-01T00:00:00Z", val_type="DateTime"),
            _entry("missing", None),
        )
        + f"<t:XmlData>{xml_b64}</t:XmlData>"
    )
    created = await _create(c, "RoamingSettings", payload=payload)
    assert created.get("ResponseClass") == "Success", _code(created)

    got = await _get(c, "RoamingSettings")
    assert got.get("ResponseClass") == "Success", _code(got)
    config = _config(got)
    # Name + folder echo.
    name_el = _find(config, _t("UserConfigurationName"))
    assert name_el.get("Name") == "RoamingSettings"
    assert name_el.find(_t("FolderId")) is not None
    # Dictionary entries in document order, nil preserved, StringArray multi-valued.
    entries = _find(config, _t("Dictionary")).findall(_t("DictionaryEntry"))
    keys = [_find(e, f"{_t('DictionaryKey')}/{_t('Value')}").text for e in entries]
    assert keys == ["display", "cats", "stamp", "missing"]
    cats = _find(entries[1], _t("DictionaryValue"))
    assert [v.text for v in cats.findall(_t("Value"))] == ["red", "green", "blue"]
    assert _find(cats, _t("Type")).text == "StringArray"
    nil = _find(entries[3], _t("DictionaryValue"))
    assert nil.get("{http://www.w3.org/2001/XMLSchema-instance}nil") == "true"
    # XmlData base64 verbatim.
    assert _find(config, _t("XmlData")).text == xml_b64


async def test_special_characters_round_trip_intact(apps: Fixture) -> None:
    _factory, ews, _eas_client = apps
    c = _ews(ews)
    hostile = 'a<b>&"c'
    payload = _dictionary(_entry("k", hostile, val_type="String"))
    created = await _create(c, 'Views"<&>', payload=payload)
    assert created.get("ResponseClass") == "Success", _code(created)

    got = await _get(c, 'Views"<&>')
    assert got.get("ResponseClass") == "Success", _code(got)
    config = _config(got)
    assert _find(config, _t("UserConfigurationName")).get("Name") == 'Views"<&>'
    value = _find(config, f"{_t('Dictionary')}/{_t('DictionaryEntry')}/{_t('DictionaryValue')}")
    assert _find(value, _t("Value")).text == hostile


async def test_properties_selector_matrix(apps: Fixture) -> None:
    _factory, ews, _eas_client = apps
    c = _ews(ews)
    payload = _dictionary(_entry("k", "v")) + "<t:XmlData>QUJD</t:XmlData>"
    assert (await _create(c, "Sel", payload=payload)).get("ResponseClass") == "Success"

    id_only = _config(await _get(c, "Sel", properties="Id"))
    assert id_only.find(_t("ItemId")) is not None
    assert id_only.find(_t("Dictionary")) is None
    assert id_only.find(_t("XmlData")) is None

    dict_only = _config(await _get(c, "Sel", properties="Dictionary"))
    assert dict_only.find(_t("ItemId")) is None
    assert dict_only.find(_t("Dictionary")) is not None
    assert dict_only.find(_t("XmlData")) is None

    every = _config(await _get(c, "Sel", properties="All"))
    assert every.find(_t("ItemId")) is not None
    assert every.find(_t("Dictionary")) is not None
    assert every.find(_t("XmlData")) is not None


async def test_duplicate_create_is_error_item_save(apps: Fixture) -> None:
    _factory, ews, _eas_client = apps
    c = _ews(ews)
    assert (await _create(c, "Dup")).get("ResponseClass") == "Success"
    again = await _create(c, "Dup")
    assert again.get("ResponseClass") == "Error"
    assert _code(again) == "ErrorItemSave"


async def test_update_replaces_dictionary_and_keeps_absent_xmldata(apps: Fixture) -> None:
    _factory, ews, _eas_client = apps
    c = _ews(ews)
    original = _dictionary(_entry("k", "old")) + "<t:XmlData>QUJD</t:XmlData>"
    assert (await _create(c, "Upd", payload=original)).get("ResponseClass") == "Success"

    replaced = _dictionary(_entry("k2", "new"))
    updated = await _update(c, "Upd", payload=replaced)
    assert updated.get("ResponseClass") == "Success", _code(updated)

    config = _config(await _get(c, "Upd"))
    key = _find(
        config, f"{_t('Dictionary')}/{_t('DictionaryEntry')}/{_t('DictionaryKey')}/{_t('Value')}"
    )
    assert key.text == "k2"  # dictionary replaced wholesale
    assert _find(config, _t("XmlData")).text == "QUJD"  # absent payload survived


async def test_delete_then_get_is_error_item_not_found(apps: Fixture) -> None:
    _factory, ews, _eas_client = apps
    c = _ews(ews)
    assert (await _create(c, "Gone")).get("ResponseClass") == "Success"
    deleted = await _delete(c, "Gone")
    assert deleted.get("ResponseClass") == "Success", _code(deleted)

    got = await _get(c, "Gone")
    assert got.get("ResponseClass") == "Error"
    assert _code(got) == "ErrorItemNotFound"


async def test_get_missing_config_is_error_item_not_found(apps: Fixture) -> None:
    _factory, ews, _eas_client = apps
    c = _ews(ews)
    got = await _get(c, "NeverCreated")
    assert got.get("ResponseClass") == "Error"
    assert _code(got) == "ErrorItemNotFound"


# --------------------------------------------------------------------------- #
# FAI visibility sweep
# --------------------------------------------------------------------------- #


def _sync_changes(message: Element) -> list[Element]:
    changes = message.find(_m("Changes"))
    assert changes is not None, "missing <m:Changes>"
    return list(changes)


def _sync_state(message: Element) -> str:
    state = message.find(_m("SyncState"))
    assert state is not None and state.text
    return state.text


async def _sync(c: EwsClient, fid: str, state: str | None, *, scope: str | None) -> Element:
    (message,) = await c.sync_folder_items(fid, state, scope=scope)
    assert message.get("ResponseClass") == "Success", _code(message)
    return message


async def test_config_invisible_to_finditem_and_default_sync(apps: Fixture) -> None:
    factory, ews, _eas_client = apps
    c = _ews(ews)
    inbox = "inbox"  # distinguished name for the EWS surfaces
    assert (await _create(c, "Hidden")).get("ResponseClass") == "Success"
    assert _config_mid(factory, "Hidden") > 0  # the FAI item exists in the store

    # FindItem never lists the FAI config.
    (found,) = await c.find_item(inbox)
    items = _find(found, f"{_m('RootFolder')}/{_t('Items')}")
    assert list(items) == []

    # Default-scope SyncFolderItems priming never emits a Create for it.
    default_prime = await _sync(c, inbox, None, scope=None)
    assert _sync_changes(default_prime) == []

    # NormalAndAssociatedItems priming DOES return it (exactly one Create).
    assoc_prime = await _sync(c, inbox, None, scope="NormalAndAssociatedItems")
    creates = _sync_changes(assoc_prime)
    assert [ch.tag for ch in creates] == [_t("Create")]
    assoc_state = _sync_state(assoc_prime)

    # Delete it: the tombstone surfaces ONLY under the associated scope.
    assert (await _delete(c, "Hidden")).get("ResponseClass") == "Success"
    default_after = await _sync(c, inbox, _sync_state(default_prime), scope=None)
    assert _sync_changes(default_after) == []
    assoc_after = await _sync(c, inbox, assoc_state, scope="NormalAndAssociatedItems")
    tombstones = _sync_changes(assoc_after)
    assert [ch.tag for ch in tombstones] == [_t("Delete")]


def _wtext(element: Wbxml, tag: str) -> str:
    node = element.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


async def test_config_invisible_to_eas_sync(apps: Fixture) -> None:
    factory, ews, eas_client = apps
    c = _ews(ews)
    e = _eas(eas_client)
    inbox = _inbox_fid(factory)

    # Prime EAS: the "0" handshake yields the first key; the inbox is empty, so a
    # content sync would be command-free (poll may come back as None -> keep key).
    key = _wtext(await e.sync(inbox, "0"), "SyncKey")
    primed = await e.sync_poll(inbox, key, body_type=1)
    if primed is not None:
        key = _wtext(primed, "SyncKey")

    # Creating the FAI config yields no EAS delta (FAI filtered from the live delta).
    assert (await _create(c, "Hidden")).get("ResponseClass") == "Success"
    assert await e.sync_poll(inbox, key, body_type=1) is None

    # Deleting it yields no EAS Delete (the tombstone is FAI, filtered from delta).
    assert (await _delete(c, "Hidden")).get("ResponseClass") == "Success"
    assert await e.sync_poll(inbox, key, body_type=1) is None
