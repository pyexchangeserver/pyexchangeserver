"""Folder extended properties over EWS (m3a-01): PidTagEntryId (0x0FFF) and PidTagAttributeHidden
(0x10F4).

macOS 27 Mail (``AppleExchangeWebServices/844 Mail/3901.100.1.1.12``) exits about a second after our
SyncFolderHierarchy answer on every launch. Its request -- recorded verbatim in
``fixtures/mail844-syncfolderhierarchy.req.xml`` -- asks, on top of FolderClass and ParentFolderId,
for those two extended properties on every folder. Real Exchange always answers both; we answered
neither. These tests pin the answer: well-formed, schema-valid, in the right element slot, stable
forever for a mailbox, different per folder and per mailbox, and honest about what we cannot answer.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from xml.etree.ElementTree import Element, tostring

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from defusedxml import ElementTree as SafeET
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import schema_validation as sv
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.entryid import (
    EIT_PRIVATE_FOLDER,
    database_guid,
    decode_folder_entryid,
)
from pyexchangeserver.ews.extended_property import ExtendedFieldURI, names_tag, tag_number
from pyexchangeserver.ews.folders import decode_folder_id
from pyexchangeserver.ews.oxwsitemid import mailbox_guid
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    DEFAULT_FOLDERS,
    Folder,
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    special_folders,
)
from pyexchangeserver.store.special_folders import PROVISIONED_FOLDERS

FIXTURE = Path(__file__).parents[1] / "fixtures" / "mail844-syncfolderhierarchy.req.xml"
SOAP_BODY = "{http://schemas.xmlsoap.org/soap/envelope/}Body"

#: Every standard folder this server provisions (m3c-01: the defaults and the provisioned ones).
ALL_FOLDERS = (*DEFAULT_FOLDERS, *PROVISIONED_FOLDERS)
#: The ones inside the IPM subtree (not the non-IPM Finder and Recoverable Items tree): what an
#: unscoped SyncFolderHierarchy -- the recorded Mail 844 request sends no SyncFolderId -- lists
#: (m3b-02; m3c-01 adds the Journal and the Sync Issues family to the defaults).
IPM_FOLDERS = tuple(spec for spec in ALL_FOLDERS if not spec.non_ipm)
#: The hidden ones (PidTagAttributeHidden true): the Recoverable Items tree.
HIDDEN_NAMES = {spec.display_name for spec in ALL_FOLDERS if spec.hidden}

#: The two extended properties Mail 844 asks for, written the way it writes them.
ENTRY_ID_URI = '<t:ExtendedFieldURI PropertyTag="0xfff" PropertyType="Binary"/>'
HIDDEN_URI = '<t:ExtendedFieldURI PropertyTag="0x10f4" PropertyType="Boolean"/>'


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


@dataclass(slots=True)
class Env:
    db_path: Path
    factory: sessionmaker[Session]
    ews: TestClient


def _build_factory(db_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{db_path}")
    init_schema(engine)
    return create_session_factory(engine)


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    db_path = tmp_path / "props.db"
    factory = _build_factory(db_path)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        create_user(session, "bob@example.com", "pw")
    ews = TestClient(TestServer(build_ews_app(factory)))
    await ews.start_server()
    try:
        yield Env(db_path, factory, ews)
    finally:
        await ews.close()


async def _post(client: TestClient, body: bytes, user: str = "alice") -> bytes:
    token = base64.b64encode(f"{user}@example.com:pw".encode()).decode("ascii")
    headers = {"Authorization": f"Basic {token}", "Content-Type": "text/xml; charset=utf-8"}
    response = await client.post(EWS_PATH, data=body, headers=headers)
    assert response.status == 200
    payload = await response.read()
    assert sv.validate_ews(payload) == [], "the response must validate against Microsoft's XSDs"
    return payload


async def _call(client: TestClient, body_xml: str, user: str = "alice") -> Element:
    """POST one operation; return the ``m:*Response`` element (schema-checked on the way)."""
    payload = await _post(client, build_request_envelope(body_xml).encode("utf-8"), user)
    body = SafeET.fromstring(payload).find(SOAP_BODY)
    assert body is not None and len(body) == 1
    return body[0]


def _shape(base: str, *additional: str) -> str:
    extra = f"<t:AdditionalProperties>{''.join(additional)}</t:AdditionalProperties>"
    shown = extra if additional else ""
    return f"<m:FolderShape><t:BaseShape>{base}</t:BaseShape>{shown}</m:FolderShape>"


async def _sync(
    client: TestClient,
    base: str,
    *additional: str,
    user: str = "alice",
    scope: str | None = None,
) -> list[Element]:
    """The folders of a from-zero SyncFolderHierarchy, in the order the server sent them.

    Unscoped it is the IPM subtree (m3b-02); ``scope="root"`` names the mailbox root, whose
    descendants are every folder of the mailbox -- the IPM root, the defaults and the Finder.
    """
    sync_folder = (
        f'<m:SyncFolderId><t:DistinguishedFolderId Id="{scope}"/></m:SyncFolderId>'
        if scope is not None
        else ""
    )
    response = await _call(
        client,
        f"<m:SyncFolderHierarchy>{_shape(base, *additional)}{sync_folder}</m:SyncFolderHierarchy>",
        user,
    )
    changes = response.find(f".//{_m('Changes')}")
    assert changes is not None
    assert [c.tag for c in changes] == [_t("Create")] * len(changes)
    return [create[0] for create in changes]


def _mailbox_id(factory: sessionmaker[Session], address: str = "alice") -> int:
    with session_scope(factory) as session:
        mailbox = session.scalar(
            select(Mailbox).where(Mailbox.owner.has(primary_address=f"{address}@example.com"))
        )
        assert mailbox is not None
        return mailbox.id


def _properties(folder: Element) -> dict[tuple[str, str], str]:
    """{(PropertyTag as written, PropertyType): value} of a folder's ExtendedProperty children."""
    found: dict[tuple[str, str], str] = {}
    for prop in folder.findall(_t("ExtendedProperty")):
        uri = prop.find(_t("ExtendedFieldURI"))
        assert uri is not None
        key = (uri.get("PropertyTag", ""), uri.get("PropertyType", ""))
        assert key not in found, f"{key} answered twice"
        found[key] = prop.findtext(_t("Value")) or ""
    return found


def _entry_id(folder: Element) -> bytes:
    value = _properties(folder)[("0xfff", "Binary")]
    return base64.b64decode(value, validate=True)


def _fid(folder: Element) -> int:
    folder_id = folder.find(_t("FolderId"))
    assert folder_id is not None
    decoded = decode_folder_id(folder_id.get("Id", ""))
    assert decoded is not None
    return decoded[1]


def _display(folder: Element) -> str:
    return folder.findtext(_t("DisplayName")) or ""


# --------------------------------------------------------------------------------------------- #
# The recorded Mail 844 SyncFolderHierarchy
# --------------------------------------------------------------------------------------------- #


async def _mail_844_creates(client: TestClient, user: str = "alice") -> list[Element]:
    payload = await _post(client, FIXTURE.read_bytes(), user)
    changes = SafeET.fromstring(payload).find(f".//{_m('Changes')}")
    assert changes is not None
    assert [c.tag for c in changes] == [_t("Create")] * len(IPM_FOLDERS)
    return [create[0] for create in changes]


async def test_mail_844_request_every_create_carries_both_properties(env: Env) -> None:
    mailbox_id = _mailbox_id(env.factory)
    folders = await _mail_844_creates(env.ews)
    assert len(folders) == len(IPM_FOLDERS)
    # The non-IPM Finder and Recoverable Items tree are outside the unscoped sync; a sync rooted
    # at `root` lists them too, with the same two properties, so every standard folder is still
    # covered.
    everything = await _sync(env.ews, "Default", ENTRY_ID_URI, HIDDEN_URI, scope="root")
    assert len(everything) == len(ALL_FOLDERS) + 1  # + the IPM root
    assert {"Finder", "Recoverable Items"} <= {_display(f) for f in everything}
    for folder in [*folders, *everything]:
        props = _properties(folder)
        # Exactly the two properties asked for, echoed with the PropertyTag spelling Mail sent.
        assert set(props) == {("0xfff", "Binary"), ("0x10f4", "Boolean")}, _display(folder)
        # Visible except the (non-IPM) Recoverable Items tree, which is hidden.
        hidden = "true" if _display(folder) in HIDDEN_NAMES else "false"
        assert props[("0x10f4", "Boolean")] == hidden, _display(folder)

        entry = decode_folder_entryid(_entry_id(folder))
        assert entry is not None, _display(folder)
        assert entry.folder_type == EIT_PRIVATE_FOLDER
        assert entry.provider_uid == mailbox_guid(mailbox_id)
        assert entry.database_guid == database_guid(mailbox_id)
        assert entry.global_counter == _fid(folder)  # the EntryID names this very folder


async def test_mail_844_request_still_answers_what_it_always_did(env: Env) -> None:
    """ParentFolderId and FolderClass (the FieldURIs in the same AdditionalProperties) stay put."""
    folders = await _mail_844_creates(env.ews)
    for folder in folders:
        assert folder.find(_t("ParentFolderId")) is not None
        assert folder.findtext(_t("FolderClass"))
    assert sorted(_display(f) for f in folders) == sorted(s.display_name for s in IPM_FOLDERS)


async def test_extended_properties_sit_between_child_folder_count_and_unread_count(
    env: Env,
) -> None:
    """BaseFolderType order: ... ChildFolderCount, ExtendedProperty*, ManagedFolderInformation,
    EffectiveRights, ...; then the FolderType-only UnreadCount."""
    (inbox,) = [f for f in await _mail_844_creates(env.ews) if _display(f) == "Inbox"]
    tags = [child.tag for child in inbox]
    assert tags == [
        _t("FolderId"),
        _t("ParentFolderId"),
        _t("FolderClass"),
        _t("DisplayName"),
        _t("TotalCount"),
        _t("ChildFolderCount"),
        _t("ExtendedProperty"),
        _t("ExtendedProperty"),
        _t("UnreadCount"),
    ]


async def test_extended_properties_precede_effective_rights(env: Env) -> None:
    response = await _call(
        env.ews,
        "<m:GetFolder>"
        f"{_shape('Default', ENTRY_ID_URI, HIDDEN_URI)}"
        '<m:FolderIds><t:DistinguishedFolderId Id="inbox"/></m:FolderIds></m:GetFolder>',
    )
    folder = response.find(f".//{_t('Folder')}")
    assert folder is not None
    tags = [child.tag for child in folder]
    first = tags.index(_t("ExtendedProperty"))
    assert tags[first - 1] == _t("ChildFolderCount")
    assert tags[first + 2] == _t("EffectiveRights")


async def test_the_validator_would_catch_a_misplaced_extended_property(env: Env) -> None:
    """A control for the schema check the other tests lean on: the same response with the
    ExtendedProperty moved after UnreadCount is NOT valid."""
    payload = await _post(env.ews, FIXTURE.read_bytes())
    root = SafeET.fromstring(payload)
    inbox = next(f for f in root.iter(_t("Folder")) if _display(f) == "Inbox")
    for prop in inbox.findall(_t("ExtendedProperty")):
        inbox.remove(prop)
        inbox.append(prop)  # now after UnreadCount
    assert sv.validate_ews(tostring(root)) != []


async def test_entry_ids_are_stable_across_calls_and_a_server_restart(env: Env) -> None:
    first = {_display(f): _entry_id(f) for f in await _mail_844_creates(env.ews)}
    second = {_display(f): _entry_id(f) for f in await _mail_844_creates(env.ews)}
    assert first == second

    # A restart: a brand-new app and engine over the same database file, nothing carried over.
    restarted = TestClient(TestServer(build_ews_app(_build_factory(env.db_path))))
    await restarted.start_server()
    try:
        third = {_display(f): _entry_id(f) for f in await _mail_844_creates(restarted)}
    finally:
        await restarted.close()
    assert third == first


async def test_entry_ids_are_distinct_per_folder_and_per_mailbox(env: Env) -> None:
    # Every folder of the mailbox: the IPM root, the defaults (the Finder included) and the
    # provisioned standard folders (the Recoverable Items tree included).
    alice = {
        _display(f): _entry_id(f)
        for f in await _sync(env.ews, "Default", ENTRY_ID_URI, user="alice", scope="root")
    }
    bob = {
        _display(f): _entry_id(f)
        for f in await _sync(env.ews, "Default", ENTRY_ID_URI, user="bob", scope="root")
    }
    assert len(set(alice.values())) == len(alice) == len(ALL_FOLDERS) + 1  # one per folder
    assert len(set(bob.values())) == len(bob)
    # The same role in two mailboxes is a different EntryID (different ProviderUID/DatabaseGuid),
    # and no EntryID of one mailbox is an EntryID of the other.
    assert not set(alice.values()) & set(bob.values())
    for name in alice:
        a = decode_folder_entryid(alice[name])
        b = decode_folder_entryid(bob[name])
        assert a is not None and b is not None
        assert a.provider_uid != b.provider_uid
        assert a.database_guid != b.database_guid


async def test_a_user_created_folder_gets_its_own_entry_id_and_is_not_hidden(env: Env) -> None:
    client = EwsClient(env.ews, username="alice@example.com", password="pw")
    (created,) = await client.create_folder("inbox", "Receipts")
    new_id = created.find(f".//{_t('FolderId')}")
    assert new_id is not None
    folders = await _sync(env.ews, "Default", ENTRY_ID_URI, HIDDEN_URI)
    (receipts,) = [f for f in folders if _display(f) == "Receipts"]
    props = _properties(receipts)
    assert props[("0x10f4", "Boolean")] == "false"
    entry = decode_folder_entryid(_entry_id(receipts))
    assert entry is not None and entry.global_counter == _fid(receipts)
    assert _entry_id(receipts) not in {_entry_id(f) for f in folders if f is not receipts}


# --------------------------------------------------------------------------------------------- #
# PidTagAttributeHidden follows the role
# --------------------------------------------------------------------------------------------- #


async def test_hidden_follows_the_special_role(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    # No default folder is hidden (the Finder is the one non-IPM folder a client still sees)...
    assert not any(spec.hidden for spec in DEFAULT_FOLDERS)
    # ...but the answer is derived from the role, so a hidden system folder is one flag away.
    monkeypatch.setattr(special_folders, "HIDDEN_ROLES", frozenset({"outbox", "searchfolders"}))
    # Rooted at `root`, so the (non-IPM) Finder is among the folders. Nothing but the id is needed
    # to answer.
    folders = await _sync(env.ews, "IdOnly", HIDDEN_URI, scope="root")
    mailbox_id = _mailbox_id(env.factory)
    with session_scope(env.factory) as session:
        role_of = {
            row.fid: row.special_role
            for row in session.scalars(select(Folder).where(Folder.mailbox_id == mailbox_id))
        }
    answers = {role_of[_fid(f)]: _properties(f)[("0x10f4", "Boolean")] for f in folders}
    assert answers["outbox"] == "true"
    assert answers["searchfolders"] == "true"
    assert {role: value for role, value in answers.items() if value == "true"} == {
        "outbox": "true",
        "searchfolders": "true",
    }
    assert answers["inbox"] == answers["calendar"] == "false"


def test_folder_spec_hidden_defaults_to_false() -> None:
    spec = special_folders.FolderSpec(
        special_folders.SpecialFolder.INBOX, "Inbox", "IPF.Note", 2, "inbox"
    )
    assert spec.hidden is False
    assert special_folders.is_hidden_folder(None) is False
    assert special_folders.is_hidden_folder("inbox") is False


# --------------------------------------------------------------------------------------------- #
# GetFolder and FindFolder honor them too
# --------------------------------------------------------------------------------------------- #


async def test_get_folder_honors_both_properties_in_every_shape(env: Env) -> None:
    mailbox_id = _mailbox_id(env.factory)
    for base in ("IdOnly", "Default", "AllProperties"):
        response = await _call(
            env.ews,
            "<m:GetFolder>"
            f"{_shape(base, ENTRY_ID_URI, HIDDEN_URI)}"
            '<m:FolderIds><t:DistinguishedFolderId Id="calendar"/></m:FolderIds></m:GetFolder>',
        )
        folder = response.find(f".//{_t('CalendarFolder')}")
        assert folder is not None, base
        props = _properties(folder)
        assert props[("0x10f4", "Boolean")] == "false", base
        entry = decode_folder_entryid(_entry_id(folder))
        assert entry is not None and entry.global_counter == _fid(folder), base
        assert entry.provider_uid == mailbox_guid(mailbox_id)
        if base == "IdOnly":  # the id and exactly what was asked for
            assert [c.tag for c in folder] == [
                _t("FolderId"),
                _t("ExtendedProperty"),
                _t("ExtendedProperty"),
            ]


async def test_get_folder_without_the_uris_is_unchanged(env: Env) -> None:
    response = await _call(
        env.ews,
        f"<m:GetFolder>{_shape('Default')}"
        '<m:FolderIds><t:DistinguishedFolderId Id="inbox"/></m:FolderIds></m:GetFolder>',
    )
    folder = response.find(f".//{_t('Folder')}")
    assert folder is not None
    assert folder.find(_t("ExtendedProperty")) is None


async def test_get_folder_entry_id_matches_the_sync_one(env: Env) -> None:
    synced = {_fid(f): _entry_id(f) for f in await _sync(env.ews, "Default", ENTRY_ID_URI)}
    response = await _call(
        env.ews,
        "<m:GetFolder>"
        f"{_shape('IdOnly', ENTRY_ID_URI)}"
        '<m:FolderIds><t:DistinguishedFolderId Id="sentitems"/></m:FolderIds></m:GetFolder>',
    )
    folder = response.find(f".//{_t('Folder')}")
    assert folder is not None
    assert synced[_fid(folder)] == _entry_id(folder)


async def test_find_folder_honors_both_properties(env: Env) -> None:
    response = await _call(
        env.ews,
        '<m:FindFolder Traversal="Shallow">'
        f"{_shape('Default', ENTRY_ID_URI, HIDDEN_URI)}"
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="msgfolderroot"/></m:ParentFolderIds>'
        "</m:FindFolder>",
    )
    folders = list(response.iter(_t("Folders")))[0]
    assert len(folders) >= len(DEFAULT_FOLDERS) - 1
    seen = set()
    for folder in folders:
        props = _properties(folder)
        assert props[("0x10f4", "Boolean")] == "false", _display(folder)
        entry = decode_folder_entryid(_entry_id(folder))
        assert entry is not None and entry.global_counter == _fid(folder)
        seen.add(_entry_id(folder))
    assert len(seen) == len(folders)


async def test_sync_folder_hierarchy_updates_carry_them_too(env: Env) -> None:
    """A later SyncFolderHierarchy answers a changed folder as a t:Update with the properties.
    (The changed folder is a user's own: a distinguished folder such as the Inbox cannot be
    renamed, which this test used to lean on.)"""
    client = EwsClient(env.ews, username="alice@example.com", password="pw")
    (made,) = await client.create_folder("msgfolderroot", "Projects")
    made_id = made.find(f".//{_t('FolderId')}")
    assert made_id is not None
    first = await _call(
        env.ews, f"<m:SyncFolderHierarchy>{_shape('Default', ENTRY_ID_URI)}</m:SyncFolderHierarchy>"
    )
    state = first.findtext(f".//{_m('SyncState')}")
    assert state
    await client.update_folder(made_id.get("Id", ""), display_name="Projects renamed")

    second = await _call(
        env.ews,
        "<m:SyncFolderHierarchy>"
        f"{_shape('Default', ENTRY_ID_URI, HIDDEN_URI)}"
        f"<m:SyncState>{state}</m:SyncState></m:SyncFolderHierarchy>",
    )
    changes = second.find(f".//{_m('Changes')}")
    assert changes is not None and [c.tag for c in changes] == [_t("Update")]
    updated = changes[0][0]
    assert _display(updated) == "Projects renamed"
    props = _properties(updated)
    assert props[("0x10f4", "Boolean")] == "false"
    original = {_fid(f): _entry_id(f) for f in await _sync(env.ews, "IdOnly", ENTRY_ID_URI)}
    assert _entry_id(updated) == original[_fid(updated)]  # a rename never changes the EntryID


# --------------------------------------------------------------------------------------------- #
# Spellings of the tag, and what we cannot answer
# --------------------------------------------------------------------------------------------- #


@pytest.mark.parametrize("tag", ["0xfff", "0x0FFF", "0X0fff", "0xFFF", "4095", "04095"])
async def test_every_spelling_of_the_tag_is_answered_and_echoed_as_written(
    env: Env, tag: str
) -> None:
    uri = f'<t:ExtendedFieldURI PropertyTag="{tag}" PropertyType="Binary"/>'
    folders = await _sync(env.ews, "IdOnly", uri)
    for folder in folders:
        props = _properties(folder)
        assert list(props) == [(tag, "Binary")]
        entry = decode_folder_entryid(base64.b64decode(props[(tag, "Binary")]))
        assert entry is not None and entry.global_counter == _fid(folder)


@pytest.mark.parametrize("tag", ["0x10F4", "0x10f4", "4340"])
async def test_the_hidden_tag_in_hex_or_decimal(env: Env, tag: str) -> None:
    uri = f'<t:ExtendedFieldURI PropertyTag="{tag}" PropertyType="Boolean"/>'
    for folder in await _sync(env.ews, "IdOnly", uri):
        assert _properties(folder) == {(tag, "Boolean"): "false"}


async def test_properties_we_have_no_value_for_are_omitted_without_error(env: Env) -> None:
    unknown = [
        # Another tag (PidTagComment -- the server answers 0x3001 PidTagDisplayName and the other
        # folder column tags, so this used to be 0x3001), a named property, and the
        # right tag asked for as the wrong type.
        '<t:ExtendedFieldURI PropertyTag="0x3004" PropertyType="String"/>',
        '<t:ExtendedFieldURI DistinguishedPropertySetId="PublicStrings" '
        'PropertyName="Anything" PropertyType="String"/>',
        '<t:ExtendedFieldURI PropertyTag="0xfff" PropertyType="String"/>',
        '<t:ExtendedFieldURI PropertyTag="0x10f4" PropertyType="Integer"/>',
        # A URI whose attributes conflict names nothing at all.
        '<t:ExtendedFieldURI PropertyTag="0xfff" PropertyName="x" PropertyType="Binary"/>',
    ]
    folders = await _sync(env.ews, "Default", *unknown)
    assert len(folders) == len(IPM_FOLDERS)
    assert all(f.find(_t("ExtendedProperty")) is None for f in folders)

    # Mixed in with the two we do know: only those are answered, in request order.
    mixed = await _sync(env.ews, "Default", unknown[0], HIDDEN_URI, unknown[1], ENTRY_ID_URI)
    for folder in mixed:
        assert list(_properties(folder)) == [("0x10f4", "Boolean"), ("0xfff", "Binary")]


async def test_a_property_asked_for_twice_is_answered_once(env: Env) -> None:
    folders = await _sync(env.ews, "IdOnly", ENTRY_ID_URI, ENTRY_ID_URI)
    for folder in folders:
        assert len(folder.findall(_t("ExtendedProperty"))) == 1


async def test_the_folder_field_uris_in_the_same_shape_are_honored_on_every_folder_operation(
    env: Env,
) -> None:
    """AdditionalProperties FieldURIs now apply to FindFolder and SyncFolderHierarchy as they
    always did to GetFolder: an IdOnly base shape plus folder:DisplayName returns the name."""
    uri = '<t:FieldURI FieldURI="folder:DisplayName"/>'
    for folder in await _sync(env.ews, "IdOnly", uri):
        assert _display(folder)
        assert folder.find(_t("FolderClass")) is None
    response = await _call(
        env.ews,
        f'<m:FindFolder Traversal="Shallow">{_shape("IdOnly", uri)}'
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="msgfolderroot"/></m:ParentFolderIds>'
        "</m:FindFolder>",
    )
    assert all(_display(f) for f in list(response.iter(_t("Folders")))[0])


def test_the_fixture_is_the_recorded_request() -> None:
    """Guard the fixture against an accidental edit: it is Mail 844's bytes, not ours."""
    text = FIXTURE.read_text(encoding="utf-8")
    assert 'PropertyTag="0xfff" PropertyType="Binary"' in text
    assert 'PropertyTag="0x10f4" PropertyType="Boolean"' in text
    assert "Exchange2007_SP1" in text
    assert 'FieldURI="folder:ParentFolderId"' in text and 'FieldURI="folder:FolderClass"' in text


@pytest.mark.parametrize(
    ("text", "number"),
    [
        ("0xfff", 0xFFF),
        ("0x0FFF", 0xFFF),
        ("0X0fff", 0xFFF),
        ("4095", 0xFFF),
        ("04095", 0xFFF),
        ("0x10F4", 0x10F4),
        ("0xFFFF", 0xFFFF),
        ("0x10000", None),  # beyond a 16-bit property tag
        ("-1", None),
        ("fff", None),  # a bare hex without the prefix is not a PropertyTagType
        ("", None),
        ("junk", None),
    ],
)
def test_tag_number_reads_every_spelling_the_schema_allows(text: str, number: int | None) -> None:
    assert tag_number(ExtendedFieldURI(property_tag=text, property_type="Binary")) == number


def test_tag_number_is_none_for_a_named_property_and_names_tag_checks_the_type() -> None:
    named = ExtendedFieldURI(
        distinguished_property_set_id="PublicStrings", property_name="x", property_type="Binary"
    )
    assert tag_number(named) is None
    assert not names_tag(named, 0xFFF, "Binary")
    tagged = ExtendedFieldURI(property_tag="0xfff", property_type="Binary")
    assert names_tag(tagged, 0xFFF, "Binary")
    assert not names_tag(tagged, 0xFFF, "String")
    assert not names_tag(tagged, 0x10F4, "Binary")
