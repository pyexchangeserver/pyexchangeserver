"""The standard-folder set (m3c-01): every folder a personal mailbox has among Exchange's
DistinguishedFolderIdNameType names, even as an empty placeholder.

macOS 27 Mail (``AppleExchangeWebServices/844 Mail``) hard-fails when a folder it expects is
missing, and the owner's rule is that the clients are right to: the spec calls many of these
optional, but the set is provisioned anyway. This file pins the three groups
(``special_folders``): the PROVISIONED ones every mailbox has from creation (and the startup upgrade
gives an older one), the ON-DEMAND ones created the first time the owner resolves the name over
EWS, and the 11 names whose folder exists on real Exchange only with an optional feature on, which
stay ``ErrorFolderNotFound``. Every new folder is EWS-only: ActiveSync sees no difference.

The expectation tables below are literals on purpose -- written from the Exchange
standard folder set and the owner's decision, not derived from the code under test.
"""

from __future__ import annotations

import base64
import logging
import re
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from defusedxml import ElementTree as SafeET
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.eas.wbxml import encode
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import DISTINGUISHED_ROLE_BY_NAME, folder_for_distinguished_name
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.security import hash_password
from pyexchangeserver.store import (
    DEFAULT_FOLDERS,
    Folder,
    Mailbox,
    SpecialFolder,
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    ensure_mailbox_root,
    ensure_provisioned_folders,
    ensure_standard_folder,
    init_schema,
    session_scope,
    set_delegate,
    upgrade_mailbox_roots,
    upgrade_mailboxes,
)
from pyexchangeserver.store.ids import allocate_change_number, allocate_object_id
from pyexchangeserver.store.special_folders import (
    CREATABLE_ROLES,
    EWS_ONLY_ROLES,
    HIDDEN_ROLES,
    ON_DEMAND_FOLDERS,
    PROVISIONED_FOLDERS,
    SPEC_BY_ROLE,
    STANDARD_FOLDERS,
    FolderSpec,
    is_hidden_folder,
)

FIXTURES = Path(__file__).parents[1] / "fixtures"
GET_BATCH = FIXTURES / "mail844-getfolder-batch.req.xml"
XSD = Path(__file__).parents[1] / "schemas" / "ews" / "MS-OXWSCDATA-types.xsd"
ALICE = "alice@example.com"

#: (EWS name, DisplayName, parent EWS name, FolderClass or None for none, hidden, t:*Folder tag).
PROVISIONED = [
    ("journal", "Journal", "msgfolderroot", "IPF.Journal", False, "Folder"),
    ("syncissues", "Sync Issues", "msgfolderroot", "IPF.Note", False, "Folder"),
    ("conflicts", "Conflicts", "syncissues", "IPF.Note", False, "Folder"),
    ("localfailures", "Local Failures", "syncissues", "IPF.Note", False, "Folder"),
    ("serverfailures", "Server Failures", "syncissues", "IPF.Note", False, "Folder"),
    ("recoverableitemsroot", "Recoverable Items", "root", None, True, "Folder"),
    ("recoverableitemsdeletions", "Deletions", "recoverableitemsroot", None, True, "Folder"),
    ("recoverableitemsversions", "Versions", "recoverableitemsroot", None, True, "Folder"),
    ("recoverableitemspurges", "Purges", "recoverableitemsroot", None, True, "Folder"),
    (
        "recoverableitemsdiscoveryholds",
        "DiscoveryHolds",
        "recoverableitemsroot",
        None,
        True,
        "Folder",
    ),
]
ON_DEMAND = [
    ("conversationhistory", "Conversation History", "msgfolderroot", "IPF.Note", False, "Folder"),
    (
        "recipientcache",
        "Recipient Cache",
        "contacts",
        "IPF.Contact.RecipientCache",
        True,
        "ContactsFolder",
    ),
    (
        "quickcontacts",
        "Quick Contacts",
        "contacts",
        "IPF.Contact.MOC.QuickContacts",
        True,
        "ContactsFolder",
    ),
    (
        "imcontactlist",
        "IM Contact List",
        "contacts",
        "IPF.Contact.MOC.ImContactList",
        True,
        "ContactsFolder",
    ),
    ("todosearch", "To-Do Search", "searchfolders", "IPF.Task", True, "TasksFolder"),
    ("favorites", "Favorites", "root", "IPF.Note", True, "Folder"),
    ("mycontacts", "MyContacts", "root", "IPF.Note", True, "Folder"),
    ("peopleconnect", "PeopleConnect", "root", None, True, "Folder"),
    ("mecontact", "MeContact", "root", "IPF.Contact", True, "ContactsFolder"),
    ("personmetadata", "PersonMetadata", "root", "IPF.Contact", True, "ContactsFolder"),
    ("directory", "Directory", "root", None, True, "Folder"),
    ("adminauditlogs", "AdminAuditLogs", "root", None, True, "Folder"),
]
#: Names whose folder real Exchange has only with an optional feature on: still not found.
KEEP_NOT_FOUND = [
    "archiveroot",
    "archivemsgfolderroot",
    "archivedeleteditems",
    "archiveinbox",
    "archiverecoverableitemsroot",
    "archiverecoverableitemsdeletions",
    "archiverecoverableitemsversions",
    "archiverecoverableitemspurges",
    "archiverecoverableitemsdiscoveryholds",
    "voicemail",
    "publicfoldersroot",
]
#: The folders of the original default set (and the two roots) that already resolved.
ALREADY_RESOLVED = [
    "root",
    "msgfolderroot",
    "inbox",
    "drafts",
    "deleteditems",
    "sentitems",
    "outbox",
    "junkemail",
    "calendar",
    "contacts",
    "tasks",
    "notes",
    "searchfolders",
]

PROVISIONED_NAMES = [row[0] for row in PROVISIONED]
ON_DEMAND_NAMES = [row[0] for row in ON_DEMAND]
#: Of the provisioned ones, those in the IPM subtree (an unscoped SyncFolderHierarchy lists them).
PROVISIONED_IPM = [row for row in PROVISIONED if row[2] in ("msgfolderroot", "syncissues")]

HIDDEN_URI = '<t:ExtendedFieldURI PropertyTag="0x10f4" PropertyType="Boolean"/>'
ENTRY_ID_URI = '<t:ExtendedFieldURI PropertyTag="0xfff" PropertyType="Binary"/>'


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


# --------------------------------------------------------------------------------------------- #
# Fixtures and helpers
# --------------------------------------------------------------------------------------------- #


@dataclass(slots=True)
class Env:
    factory: sessionmaker[Session]
    ews: TestClient
    eas: TestClient


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'standard.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw")  # the account that asks
        create_user(session, "ctrl@example.com", "pw")  # a control that never asks
        boss = create_user(session, "boss@example.com", "pw")
        asst = create_user(session, "asst@example.com", "pw")
        carol = create_user(session, "carol@example.com", "pw")
        create_user(session, "dave@example.com", "pw")  # no relationship to anyone
        session.flush()
        assert boss.mailbox is not None
        set_delegate(session, boss.mailbox, asst, can_impersonate=True)  # asst may act as boss
        set_delegate(session, boss.mailbox, carol, can_impersonate=False)  # carol is a delegate
    ews = TestClient(TestServer(build_ews_app(factory)))
    eas = TestClient(TestServer(build_eas_app(factory)))
    await ews.start_server()
    await eas.start_server()
    try:
        yield Env(factory, ews, eas)
    finally:
        await eas.close()
        await ews.close()
        engine.dispose()


def _ews(env: Env, user: str = "alice") -> EwsClient:
    return EwsClient(env.ews, username=f"{user}@example.com", password="pw")


def _eas(env: Env, user: str = "alice", device: str = "iPhone1") -> EasClient:
    return EasClient(env.eas, username=f"{user}@example.com", password="pw", device_id=device)


def _code(message: Element) -> str:
    return message.findtext(_m("ResponseCode")) or ""


def _only_folder(message: Element) -> Element:
    folders = message.find(_m("Folders"))
    assert folders is not None and len(folders) == 1, _code(message)
    return folders[0]


def _folder_id(folder: Element) -> str:
    identifier = folder.find(_t("FolderId"))
    assert identifier is not None and identifier.get("Id")
    return identifier.get("Id") or ""


def _parent_id(folder: Element) -> str | None:
    parent = folder.find(_t("ParentFolderId"))
    return parent.get("Id") if parent is not None else None


def _hidden(folder: Element) -> bool:
    for prop in folder.findall(_t("ExtendedProperty")):
        uri = prop.find(_t("ExtendedFieldURI"))
        if uri is not None and uri.get("PropertyTag", "").lower() == "0x10f4":
            return prop.findtext(_t("Value")) == "true"
    raise AssertionError("no PidTagAttributeHidden in the answer")


async def _get(client: EwsClient, name: str) -> Element:
    """The one folder GetFolder answers for a distinguished name (AllProperties, with 0x10F4)."""
    body = (
        "<m:GetFolder><m:FolderShape><t:BaseShape>AllProperties</t:BaseShape>"
        f"<t:AdditionalProperties>{HIDDEN_URI}{ENTRY_ID_URI}</t:AdditionalProperties>"
        "</m:FolderShape>"
        f'<m:FolderIds><t:DistinguishedFolderId Id="{name}"/></m:FolderIds></m:GetFolder>'
    )
    response = await client.call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetFolderResponseMessage')}")
    assert _code(message) == "NoError", (name, _code(message))
    return _only_folder(message)


async def _code_of(client: EwsClient, name: str) -> str:
    (message,) = await client.get_folder(name, shape="IdOnly")
    return _code(message)


def _mailbox(session: Session, address: str) -> Mailbox:
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=address)))
    assert mailbox is not None
    return mailbox


def _rows(factory: sessionmaker[Session], user: str = "alice") -> dict[str, Folder]:
    """The mailbox's folders by special role (detached; only columns are read)."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session, f"{user}@example.com")
        rows = {
            f.special_role: f
            for f in session.scalars(select(Folder).where(Folder.mailbox_id == mailbox.id))
            if f.special_role is not None
        }
        session.expunge_all()
        return rows


def _all_rows(factory: sessionmaker[Session], user: str = "alice") -> list[Folder]:
    with session_scope(factory) as session:
        mailbox = _mailbox(session, f"{user}@example.com")
        rows = list(session.scalars(select(Folder).where(Folder.mailbox_id == mailbox.id)))
        session.expunge_all()
        return rows


def _full_snapshot(
    factory: sessionmaker[Session], user: str = "alice"
) -> dict[int, tuple[object, ...]]:
    """(parent, name, class, role, created_cn, change_number) of every folder, by fid."""
    return {
        f.fid: (
            f.parent_fid,
            f.display_name,
            f.folder_class,
            f.special_role,
            f.created_cn,
            f.change_number,
        )
        for f in _all_rows(factory, user)
    }


def _counters(factory: sessionmaker[Session], user: str = "alice") -> tuple[int, int]:
    with session_scope(factory) as session:
        mailbox = _mailbox(session, f"{user}@example.com")
        session.refresh(mailbox)
        return mailbox.next_object_id, mailbox.next_change_number


def _names(elements: list[Element]) -> list[str]:
    return [e.findtext(_t("DisplayName")) or "" for e in elements]


async def _sync(
    client: EwsClient, state: str | None = None, scope: str | None = None
) -> tuple[list[Element], str]:
    """(the changes of a SyncFolderHierarchy, its new SyncState)."""
    (message,) = await client.sync_folder_hierarchy(state, sync_folder_id=scope)
    assert _code(message) == "NoError", _code(message)
    changes = message.find(_m("Changes"))
    assert changes is not None
    return list(changes), message.findtext(_m("SyncState")) or ""


def _created_names(changes: list[Element]) -> list[str]:
    assert all(c.tag == _t("Create") for c in changes)
    return [c[0].findtext(_t("DisplayName")) or "" for c in changes]


# --------------------------------------------------------------------------------------------- #
# The registry: one source of truth for where a folder lives
# --------------------------------------------------------------------------------------------- #


def test_the_registry_matches_the_decided_tables() -> None:
    """The specs say what the owner's tables say (ews name, display name, parent, class, hidden)."""
    for table, specs in ((PROVISIONED, PROVISIONED_FOLDERS), (ON_DEMAND, ON_DEMAND_FOLDERS)):
        assert [row[0] for row in table] == [spec.ews_name for spec in specs]
        for (name, display, parent, klass, hidden, _tag), spec in zip(table, specs, strict=True):
            assert spec.display_name == display, name
            assert spec.folder_class == (klass or ""), name
            assert spec.hidden is hidden, name
            assert spec.eas_type is None, name  # EWS-only
            assert spec.role.value == name  # the stored role is the EWS name
            assert DISTINGUISHED_ROLE_BY_NAME[parent] is spec.parent, name
    assert {spec.role for spec in (*PROVISIONED_FOLDERS, *ON_DEMAND_FOLDERS)} <= EWS_ONLY_ROLES


def test_a_parent_always_precedes_its_children_in_a_group() -> None:
    for group in (PROVISIONED_FOLDERS, ON_DEMAND_FOLDERS):
        seen = {spec.role for spec in DEFAULT_FOLDERS}
        seen |= {SpecialFolder.ROOT, SpecialFolder.MAILBOX_ROOT}
        if group is ON_DEMAND_FOLDERS:
            seen |= {spec.role for spec in PROVISIONED_FOLDERS}
        for spec in group:
            assert spec.parent in seen, spec.role
            seen.add(spec.role)


def test_non_ipm_is_derived_from_the_parent_chain() -> None:
    """There is one source of truth for the tree: ``non_ipm`` follows ``parent`` all the way up."""
    non_ipm = {spec.ews_name for spec in STANDARD_FOLDERS if spec.non_ipm}
    assert non_ipm == {
        "searchfolders",
        "todosearch",  # under the Finder
        "recoverableitemsroot",
        "recoverableitemsdeletions",
        "recoverableitemsversions",
        "recoverableitemspurges",
        "recoverableitemsdiscoveryholds",
        "favorites",
        "mycontacts",
        "peopleconnect",
        "mecontact",
        "personmetadata",
        "directory",
        "adminauditlogs",
    }
    ipm = {spec.ews_name for spec in STANDARD_FOLDERS if not spec.non_ipm}
    assert {"journal", "conflicts", "recipientcache", "inbox"} <= ipm  # nested ones too
    standalone = FolderSpec(SpecialFolder.INBOX, "x", "IPF.Note", 2, "inbox")
    assert standalone.parent is SpecialFolder.ROOT and not standalone.non_ipm


def test_every_standard_role_is_hidden_exactly_as_decided() -> None:
    decided_hidden = {row[0] for row in (*PROVISIONED, *ON_DEMAND) if row[4]}
    assert {role for role in HIDDEN_ROLES if role != "mailboxroot"} == decided_hidden
    assert is_hidden_folder("mailboxroot")  # research 27 row 13: the mailbox root is hidden
    assert not is_hidden_folder("root")  # the IPM root is not
    assert not is_hidden_folder("journal") and not is_hidden_folder(None)
    assert {spec.role for spec in (*PROVISIONED_FOLDERS, *ON_DEMAND_FOLDERS)} == CREATABLE_ROLES
    assert set(SPEC_BY_ROLE) == {spec.role for spec in STANDARD_FOLDERS}


def _xsd_names() -> list[str]:
    text = XSD.read_text(encoding="utf-8")
    block = re.search(
        r'<xs:simpleType name="DistinguishedFolderIdNameType">(.*?)</xs:simpleType>', text, re.S
    )
    assert block is not None
    return re.findall(r'<xs:enumeration value="([^"]+)"\s*/>', block.group(1))


def test_the_46_distinguished_names_are_partitioned_with_nothing_left_over() -> None:
    """Every name the schema defines either resolves to a role (35) or is one of the 11 that real
    Exchange has only with an optional feature on (archive*, voicemail, publicfoldersroot)."""
    names = _xsd_names()
    assert len(names) == 46
    resolving = {n for n in names if n in DISTINGUISHED_ROLE_BY_NAME}
    assert resolving == set(ALREADY_RESOLVED) | set(PROVISIONED_NAMES) | set(ON_DEMAND_NAMES)
    assert len(resolving) == 35
    assert set(names) - resolving == set(KEEP_NOT_FOUND)
    assert len(KEEP_NOT_FOUND) == 11


# --------------------------------------------------------------------------------------------- #
# A fresh mailbox: the provisioned set
# --------------------------------------------------------------------------------------------- #


def test_a_new_mailbox_gets_the_provisioned_set_after_everything_that_was_there(
    session: Session,
) -> None:
    """The IPM root and the eleven defaults keep ids/change numbers 1..12 (the EAS folder ids
    and the transcripts that pin them), the mailbox root is 13 (m3b-01), and the ten provisioned
    folders follow, in spec order -- so a parent always has the lower id."""
    create_user(session, ALICE, "pw")
    rows = list(session.scalars(select(Folder).order_by(Folder.fid)))
    by_role = {f.special_role: f for f in rows}
    ordered = [SpecialFolder.ROOT.value, *(spec.role.value for spec in DEFAULT_FOLDERS)]
    assert [by_role[role].fid for role in ordered] == list(range(1, 13))
    assert [by_role[role].created_cn for role in ordered] == list(range(1, 13))
    assert by_role["mailboxroot"].fid == by_role["mailboxroot"].created_cn == 13
    assert [by_role[name].fid for name in PROVISIONED_NAMES] == list(range(14, 24))
    assert [by_role[name].created_cn for name in PROVISIONED_NAMES] == list(range(14, 24))
    assert len(rows) == 23
    assert all(f.created_cn == f.change_number for f in rows)
    mailbox = session.scalar(select(Mailbox))
    assert mailbox is not None
    assert (mailbox.next_object_id, mailbox.next_change_number) == (24, 24)

    fid_of = {role: f.fid for role, f in by_role.items()}
    for name, display, parent, klass, _hidden, _tag in PROVISIONED:
        row = by_role[name]
        assert (row.display_name, row.folder_class) == (display, klass or ""), name
        expected_parent = {
            "msgfolderroot": "root",
            "root": "mailboxroot",
        }.get(parent, parent)
        assert row.parent_fid == fid_of[expected_parent], name
    # None of the on-demand ones exists until asked.
    assert not {f.special_role for f in rows} & set(ON_DEMAND_NAMES)


@pytest.mark.parametrize(("name", "display", "parent", "klass", "hidden", "tag"), PROVISIONED)
async def test_get_folder_answers_every_provisioned_name(
    env: Env, name: str, display: str, parent: str, klass: str | None, hidden: bool, tag: str
) -> None:
    client = _ews(env)
    folder = await _get(client, name)
    assert folder.tag == _t(tag), name
    assert folder.findtext(_t("DisplayName")) == display
    assert folder.findtext(_t("FolderClass")) == klass  # None = element omitted
    assert _hidden(folder) is hidden
    assert _parent_id(folder) == _folder_id(await _get(client, parent))
    assert folder.findtext(_t("TotalCount")) == "0"
    # Idempotent and stable: the same folder every time, no new row.
    again = await _get(client, name.upper())
    assert _folder_id(again) == _folder_id(folder)
    assert sum(1 for f in _all_rows(env.factory) if f.special_role == name) == 1


async def test_the_mailbox_root_is_hidden_and_the_ipm_root_is_not(env: Env) -> None:
    client = _ews(env)
    top = await _get(client, "root")
    ipm = await _get(client, "msgfolderroot")
    assert _hidden(top) is True
    assert _hidden(ipm) is False
    assert top.find(_t("ParentFolderId")) is None
    assert _parent_id(ipm) == _folder_id(top)


async def test_the_sync_issues_children_sit_under_sync_issues(env: Env) -> None:
    client = _ews(env)
    sync_issues = await _get(client, "syncissues")
    (found,) = await client.find_folder("syncissues", "Shallow", shape="Default")
    children = list(found.iter(_t("Folders")))[0]
    assert sorted(_names(list(children))) == ["Conflicts", "Local Failures", "Server Failures"]
    assert {_parent_id(c) for c in children} == {_folder_id(sync_issues)}
    assert sync_issues.findtext(_t("ChildFolderCount")) == "3"


async def test_the_recoverable_items_tree_hangs_off_the_mailbox_root(env: Env) -> None:
    client = _ews(env)
    top = await _get(client, "root")
    items = await _get(client, "recoverableitemsroot")
    assert _parent_id(items) == _folder_id(top)
    (found,) = await client.find_folder("recoverableitemsroot", "Shallow")
    children = list(found.iter(_t("Folders")))[0]
    assert sorted(_names(list(children))) == ["Deletions", "DiscoveryHolds", "Purges", "Versions"]
    assert all(_hidden_default(c) for c in children)
    assert items.findtext(_t("ChildFolderCount")) == "4"
    # `root`'s own children: the IPM root, the Finder, Recoverable Items -- nothing else yet.
    (shallow,) = await client.find_folder("root", "Shallow")
    assert sorted(_names(list(list(shallow.iter(_t("Folders")))[0]))) == [
        "Finder",
        "Recoverable Items",
        "Top of Information Store",
    ]


def _hidden_default(folder: Element) -> bool:
    return folder.findtext(_t("DisplayName")) in {
        "Deletions",
        "DiscoveryHolds",
        "Purges",
        "Versions",
    }


async def test_unscoped_sync_lists_the_ipm_ones_and_leaves_recoverable_items_out(env: Env) -> None:
    changes, _state = await _sync(_ews(env))
    names = _created_names(changes)
    expected = {s.display_name for s in DEFAULT_FOLDERS if not s.non_ipm}
    expected |= {row[1] for row in PROVISIONED_IPM}
    assert sorted(names) == sorted(expected)
    assert {"Journal", "Sync Issues", "Conflicts", "Local Failures", "Server Failures"} <= set(
        names
    )
    for hidden in ("Recoverable Items", "Deletions", "Versions", "Purges", "DiscoveryHolds"):
        assert hidden not in names
    # A parent is created before its children in the response.
    assert names.index("Sync Issues") < min(
        names.index(n) for n in ("Conflicts", "Local Failures", "Server Failures")
    )


async def test_sync_rooted_at_the_mailbox_root_has_the_whole_tree(env: Env) -> None:
    changes, _state = await _sync(_ews(env), scope="root")
    names = _created_names(changes)
    assert {"Recoverable Items", "Deletions", "Versions", "Purges", "DiscoveryHolds"} <= set(names)
    assert {"Finder", "Top of Information Store", "Journal", "Sync Issues"} <= set(names)
    assert len(names) == 22  # every row but the mailbox root itself
    # Rooted at Recoverable Items: its four children only.
    sub, _ = await _sync(_ews(env), scope="recoverableitemsroot")
    assert sorted(_created_names(sub)) == ["Deletions", "DiscoveryHolds", "Purges", "Versions"]


async def test_the_recorded_mail_844_hierarchy_now_includes_the_visible_new_folders(
    env: Env,
) -> None:
    """The recorded request has no SyncFolderId: the IPM subtree, with the Journal and the Sync
    Issues family but no non-IPM folder; every folder is a Create whose parent is in the answer."""
    token = base64.b64encode(f"{ALICE}:pw".encode()).decode("ascii")
    fixture = FIXTURES / "mail844-syncfolderhierarchy.req.xml"
    response = await env.ews.post(
        EWS_PATH,
        data=fixture.read_bytes(),
        headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml; charset=utf-8"},
    )
    assert response.status == 200
    root = SafeET.fromstring(await response.read())
    changes = root.find(f".//{_m('Changes')}")
    assert changes is not None
    folders = [c[0] for c in changes]
    names = _names(folders)
    assert "Journal" in names and "Sync Issues" in names and "Recoverable Items" not in names
    ids = {_folder_id(f) for f in folders}
    top = await _get(_ews(env), "msgfolderroot")
    for folder in folders:
        assert _parent_id(folder) in ids | {_folder_id(top)}
        assert _hidden(folder) is False  # every visible one reports 0x10F4 = false


# --------------------------------------------------------------------------------------------- #
# Serializer: every class gets a sensible element, and every response validates
# --------------------------------------------------------------------------------------------- #


async def test_every_standard_folder_serializes_in_every_shape(env: Env) -> None:
    """Default, AllProperties and IdOnly for every standard name: a schema-valid answer (the
    conftest hook validates each response against the XSDs) with the element type the table says,
    and ``t:FolderClass`` omitted exactly for the classless ones."""
    client = _ews(env)
    for name in ON_DEMAND_NAMES:  # create the on-demand ones so all 22 can be read back
        await _code_of(client, name)
    for name, _display, _parent, klass, _hidden_flag, tag in (*PROVISIONED, *ON_DEMAND):
        for shape in ("IdOnly", "Default", "AllProperties"):
            (message,) = await client.get_folder(name, shape=shape)
            folder = _only_folder(message)
            assert folder.tag == _t(tag), (name, shape)
            if shape != "IdOnly":
                assert (folder.find(_t("FolderClass")) is not None) is (klass is not None), name
    # And through FindFolder (the serializer is shared, the response wrapper is not).
    (found,) = await client.find_folder("root", "Deep")
    tags = {c.tag for c in list(found.iter(_t("Folders")))[0]}
    assert tags <= {_t("Folder"), _t("ContactsFolder"), _t("TasksFolder"), _t("CalendarFolder")}


# --------------------------------------------------------------------------------------------- #
# On demand
# --------------------------------------------------------------------------------------------- #


@pytest.mark.parametrize(("name", "display", "parent", "klass", "hidden", "tag"), ON_DEMAND)
async def test_an_on_demand_folder_appears_when_its_owner_asks(
    env: Env, name: str, display: str, parent: str, klass: str | None, hidden: bool, tag: str
) -> None:
    assert name not in _rows(env.factory)  # not provisioned
    client = _ews(env)
    folder = await _get(client, name)
    assert folder.tag == _t(tag)
    assert folder.findtext(_t("DisplayName")) == display
    assert folder.findtext(_t("FolderClass")) == klass
    assert _hidden(folder) is hidden
    assert _parent_id(folder) == _folder_id(await _get(client, parent)), name
    row = _rows(env.factory)[name]
    assert row.created_cn == row.change_number
    assert row.change_number > max(
        f.change_number for f in _all_rows(env.factory) if f.fid != row.fid
    )
    # Idempotent: asking again (and in another spelling) is the same single row.
    assert _folder_id(await _get(client, name.upper())) == _folder_id(folder)
    assert sum(1 for f in _all_rows(env.factory) if f.special_role == name) == 1


async def test_nothing_on_demand_exists_before_it_is_asked_for(env: Env) -> None:
    client = _ews(env)
    await client.sync_folder_hierarchy()
    await client.sync_folder_hierarchy(sync_folder_id="root")
    await client.find_folder("root", "Deep")
    await client.get_folder("inbox", "msgfolderroot", "root", "searchfolders", "journal")
    assert not set(_rows(env.factory)) & set(ON_DEMAND_NAMES)
    assert {f.special_role for f in _all_rows(env.factory)} == (
        {"root", "mailboxroot"}
        | {spec.role.value for spec in DEFAULT_FOLDERS}
        | set(PROVISIONED_NAMES)
    )


async def test_asking_for_all_of_them_in_one_batch_creates_each_once(env: Env) -> None:
    client = _ews(env)
    messages = await client.get_folder(*ON_DEMAND_NAMES, *ON_DEMAND_NAMES, shape="IdOnly")
    assert [_code(m) for m in messages] == ["NoError"] * (2 * len(ON_DEMAND_NAMES))
    half = len(ON_DEMAND_NAMES)
    assert [_folder_id(_only_folder(m)) for m in messages[:half]] == [
        _folder_id(_only_folder(m)) for m in messages[half:]
    ]
    for name in ON_DEMAND_NAMES:
        assert sum(1 for f in _all_rows(env.factory) if f.special_role == name) == 1


async def test_on_demand_folders_reach_an_ews_client_as_creates(env: Env) -> None:
    client = _ews(env)
    changes, state = await _sync(client)
    assert changes
    await client.get_folder("conversationhistory", "recipientcache", "favorites", "todosearch")
    # The unscoped (IPM) view gains the two IPM ones; the non-IPM two are below `root`.
    delta, state = await _sync(client, state)
    assert sorted(_created_names(delta)) == ["Conversation History", "Recipient Cache"]
    recipient = next(c[0] for c in delta if c[0].findtext(_t("DisplayName")) == "Recipient Cache")
    assert recipient.tag == _t("ContactsFolder")
    quiet, _ = await _sync(client, state)
    assert quiet == []
    # A client of the whole mailbox sees all four.
    everything, _ = await _sync(client, scope="root")
    assert {"Conversation History", "Recipient Cache", "Favorites", "To-Do Search"} <= set(
        _created_names(everything)
    )
    # The To-Do Search folder is the Finder's, not the mailbox root's.
    finder_scope, _ = await _sync(client, scope="searchfolders")
    assert _created_names(finder_scope) == ["To-Do Search"]
    contacts_scope, _ = await _sync(client, scope="contacts")
    assert _created_names(contacts_scope) == ["Recipient Cache"]


async def test_on_demand_creation_does_not_touch_the_other_rows(env: Env) -> None:
    before = _full_snapshot(env.factory)
    await _ews(env).get_folder("quickcontacts", "adminauditlogs")
    after = _full_snapshot(env.factory)
    new = set(after) - set(before)
    assert len(new) == 2 and min(new) > max(before)
    assert {fid: v for fid, v in after.items() if fid not in new} == before


def _cross_mailbox(owner: str, name: str) -> str:
    return (
        "<m:GetFolder><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape></m:FolderShape>"
        f'<m:FolderIds><t:DistinguishedFolderId Id="{name}"><t:Mailbox>'
        f"<t:EmailAddress>{owner}@example.com</t:EmailAddress></t:Mailbox>"
        "</t:DistinguishedFolderId></m:FolderIds></m:GetFolder>"
    )


@pytest.mark.parametrize("asker", ["carol", "dave"])
@pytest.mark.parametrize("name", ON_DEMAND_NAMES)
async def test_another_mailboxs_lookup_never_creates_an_on_demand_folder(
    env: Env, asker: str, name: str
) -> None:
    """A delegate (carol) and a stranger (dave) both name boss's mailbox; neither read creates the
    folder there -- or in their own."""
    response = await _ews(env, asker).call(_cross_mailbox("boss", name))
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetFolderResponseMessage')}")
    assert (message.get("ResponseClass"), _code(message)) == ("Error", "ErrorFolderNotFound")
    assert name not in _rows(env.factory, "boss")
    assert name not in _rows(env.factory, asker)


async def test_naming_your_own_mailbox_is_your_own_and_impersonation_acts_as_the_target(
    env: Env,
) -> None:
    response = await _ews(env, "carol").call(_cross_mailbox("carol", "recipientcache"))
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetFolderResponseMessage')}")
    assert _code(message) == "NoError"
    assert "recipientcache" in _rows(env.factory, "carol")
    assert "recipientcache" not in _rows(env.factory, "boss")

    envelope = build_request_envelope(
        _cross_mailbox("boss", "recipientcache").replace(
            "<t:Mailbox><t:EmailAddress>boss@example.com</t:EmailAddress></t:Mailbox>", ""
        ),
        impersonate="boss@example.com",
    )
    token = base64.b64encode(b"asst@example.com:pw").decode("ascii")
    reply = await env.ews.post(
        EWS_PATH,
        data=envelope.encode("utf-8"),
        headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml; charset=utf-8"},
    )
    assert reply.status == 200 and b"NoError" in await reply.read()
    assert "recipientcache" in _rows(env.factory, "boss")
    assert "recipientcache" not in _rows(env.factory, "asst")


async def test_the_resolver_default_never_creates(env: Env) -> None:
    with session_scope(env.factory) as session:
        mailbox = _mailbox(session, "dave@example.com")
        for name in ON_DEMAND_NAMES:
            assert folder_for_distinguished_name(session, mailbox, name) is None
        assert folder_for_distinguished_name(session, mailbox, "archiveroot") is None
        assert (
            folder_for_distinguished_name(session, mailbox, "archiveroot", create_on_demand=True)
            is None
        )
    assert not set(_rows(env.factory, "dave")) & set(ON_DEMAND_NAMES)
    with session_scope(env.factory) as session:
        mailbox = _mailbox(session, "dave@example.com")
        first = folder_for_distinguished_name(session, mailbox, "favorites", create_on_demand=True)
        second = folder_for_distinguished_name(session, mailbox, "favorites", create_on_demand=True)
        assert first is not None and first is second
    assert "favorites" in _rows(env.factory, "dave")


async def test_a_users_own_folder_with_a_standard_name_is_not_mistaken_for_it(env: Env) -> None:
    """Matched by role, never by name."""
    client = _ews(env)
    (created,) = await client.create_folder("msgfolderroot", "Conversation History", "IPF.Note")
    assert _code(created) == "NoError"
    mine = created.find(f".//{_t('FolderId')}")
    assert mine is not None
    folder = await _get(client, "conversationhistory")
    assert _folder_id(folder) != mine.get("Id")
    assert sum(1 for f in _all_rows(env.factory) if f.display_name == "Conversation History") == 2


# --------------------------------------------------------------------------------------------- #
# The 11 names that stay not found
# --------------------------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", KEEP_NOT_FOUND)
async def test_the_feature_dependent_names_still_answer_folder_not_found(
    env: Env, name: str
) -> None:
    client = _ews(env)
    assert await _code_of(client, name) == "ErrorFolderNotFound"
    assert await _code_of(client, name) == "ErrorFolderNotFound"  # asking never creates it
    (found,) = await client.find_folder(name, "Shallow")
    assert _code(found) == "ErrorFolderNotFound"
    (sync,) = await client.sync_folder_hierarchy(sync_folder_id=name)
    assert _code(sync) == "ErrorFolderNotFound"
    assert name not in DISTINGUISHED_ROLE_BY_NAME
    assert not [f for f in _all_rows(env.factory) if (f.special_role or "").startswith("archive")]


async def test_the_recorded_mail_844_batch_still_answers_all_ten(env: Env) -> None:
    token = base64.b64encode(f"{ALICE}:pw".encode()).decode("ascii")
    response = await env.ews.post(
        EWS_PATH,
        data=GET_BATCH.read_bytes(),
        headers={
            "Authorization": f"Basic {token}",
            "Content-Type": "text/xml; charset=utf-8",
            "User-Agent": "AppleExchangeWebServices/844_Mail/3901.100.1.1.12",
        },
    )
    assert response.status == 200
    root = SafeET.fromstring(await response.read())
    container = root.find(f".//{_m('GetFolderResponse')}/{_m('ResponseMessages')}")
    assert container is not None
    messages = list(container)
    assert [(m.get("ResponseClass"), _code(m)) for m in messages] == [("Success", "NoError")] * 10


# --------------------------------------------------------------------------------------------- #
# They are distinguished folders
# --------------------------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", [*PROVISIONED_NAMES, *ON_DEMAND_NAMES])
@pytest.mark.parametrize("delete_type", ["HardDelete", "SoftDelete", "MoveToDeletedItems"])
async def test_delete_folder_refuses_every_standard_folder(
    env: Env, name: str, delete_type: str
) -> None:
    client = _ews(env)
    before = await _get(client, name)
    (message,) = await client.delete_folder(name, delete_type=delete_type)
    assert _code(message) == "ErrorDeleteDistinguishedFolder"
    # And by its opaque id, which is how a client that listed the hierarchy would ask.
    (by_id,) = await client.delete_folder(_folder_id(before), delete_type=delete_type)
    assert _code(by_id) == "ErrorDeleteDistinguishedFolder"
    assert _folder_id(await _get(client, name)) == _folder_id(before)


async def test_empty_folder_with_subfolders_spares_the_standard_folders(env: Env) -> None:
    """EmptyFolder with DeleteSubFolders over msgfolderroot (and root) is refused whole with
    ErrorDeleteDistinguishedFolder -- every distinguished child survives, as for the original
    defaults. (It used to empty what it could and answer NoError.)"""
    client = _ews(env)
    await client.get_folder(*ON_DEMAND_NAMES, shape="IdOnly")
    before = {f.special_role for f in _all_rows(env.factory)}
    for parent in ("msgfolderroot", "root"):
        (message,) = await client.empty_folder(parent, delete_subfolders=True)
        assert _code(message) == "ErrorDeleteDistinguishedFolder"
    assert {f.special_role for f in _all_rows(env.factory)} == before


async def test_move_and_update_treat_the_new_roles_like_the_original_defaults(env: Env) -> None:
    """MoveFolder guards the distinguished folders: an Inbox cannot be moved, and the
    new roles inherit exactly that. UpdateFolder renames one like any other folder (a
    default folder is identified by role, not name). The answers are the same for a default and a
    provisioned folder."""
    client = _ews(env)
    (projects,) = await client.create_folder("msgfolderroot", "Projects")
    projects_id = projects.find(f".//{_t('FolderId')}")
    assert projects_id is not None

    default_rename = await client.update_folder(
        _folder_id(await _get(client, "drafts")), display_name="Renamed Drafts"
    )
    new_rename = await client.update_folder(
        _folder_id(await _get(client, "conflicts")), display_name="Renamed Conflicts"
    )
    assert _code(default_rename[0]) == _code(new_rename[0]) == "NoError"
    # ... and each is still THE folder of its role, under its new name.
    assert (await _get(client, "drafts")).findtext(_t("DisplayName")) == "Renamed Drafts"
    assert (await _get(client, "conflicts")).findtext(_t("DisplayName")) == "Renamed Conflicts"
    default_move = await client.move_folder("outbox", to_folder="inbox")
    new_move = await client.move_folder("serverfailures", to_folder="inbox")
    assert _code(default_move[0]) == _code(new_move[0]) == "ErrorMoveDistinguishedFolder"


# --------------------------------------------------------------------------------------------- #
# EAS sees no difference
# --------------------------------------------------------------------------------------------- #


def _eas_listing(response: WbxmlElement) -> list[tuple[str, str, str, str]]:
    """(ServerId, ParentId, DisplayName, Type) of every Add in a FolderSync response."""
    changes = response.find("Changes")
    assert changes is not None
    listing = []
    for add in changes.children:
        if add.tag != "Add":
            continue
        fields = {child.tag: child.text or "" for child in add.children}
        listing.append(
            (fields["ServerId"], fields["ParentId"], fields["DisplayName"], fields["Type"])
        )
    return sorted(listing)


def _wire(response: WbxmlElement | None) -> bytes:
    """The response as sent, but for the SyncKey's per-mint random nonce."""
    assert response is not None
    key = response.find("SyncKey")
    assert key is not None and key.text
    key.text = key.text.rsplit(".", 1)[0]
    return encode(response)


async def test_eas_folder_sync_is_the_same_with_every_standard_folder_present(env: Env) -> None:
    """Alice has every provisioned folder and (after this) every on-demand one; the control has
    only the provisioned. EAS lists exactly the original ten folders for both, with the same ids
    and types, and the device that synced first has nothing new to fetch."""
    control = _eas(env, "ctrl")
    expected = _eas_listing(await control.folder_sync("0"))
    assert len(expected) == 11  # the ten defaults + the virtual recipient-info cache

    key = (await _eas(env).folder_sync("0")).find("SyncKey")
    assert key is not None and key.text
    primed_key = key.text

    await _ews(env).get_folder(*ON_DEMAND_NAMES, shape="IdOnly")
    assert set(ON_DEMAND_NAMES) <= set(_rows(env.factory))

    fresh = EasClient(env.eas, username=ALICE, password="pw", device_id="Fresh1")
    listing = _eas_listing(await fresh.folder_sync("0"))
    assert listing == expected
    names = {name for _sid, _pid, name, _type in listing}
    for row in (*PROVISIONED, *ON_DEMAND):
        assert row[1] not in names
    assert {type_ for _sid, _pid, _name, type_ in listing} == {
        "2", "3", "4", "5", "6", "7", "8", "9", "10", "12", "19",
    }  # fmt: skip

    update = await _eas(env).folder_sync(primed_key)
    status = update.find("Status")
    assert status is not None and status.text == "1"
    changes = update.find("Changes")
    assert changes is None or not [c for c in changes.children if c.tag != "Count"]


async def test_eas_ping_does_not_report_a_standard_folder_as_a_hierarchy_change(env: Env) -> None:
    client = _eas(env)
    await client.folder_sync("0")
    inbox = _rows(env.factory)["inbox"].fid
    key = (await client.sync(str(inbox), "0")).find("SyncKey")
    assert key is not None and key.text
    await client.sync_poll(str(inbox), key.text, body_type=1)

    await _ews(env).get_folder(*ON_DEMAND_NAMES, shape="IdOnly")

    response = await client.ping((str(inbox), "Email"), heartbeat=1)
    status = response.find("Status")
    assert status is not None and status.text == "1"  # not 7: no FolderSync is required


async def test_eas_cannot_address_a_standard_folder(env: Env) -> None:
    """An EAS FolderDelete / FolderUpdate on one (a client cannot know the id, but a guessed one
    must not work) is refused like any special folder."""
    await _ews(env).get_folder(*ON_DEMAND_NAMES, shape="IdOnly")
    rows = _rows(env.factory)
    client = _eas(env)
    key = (await client.folder_sync("0")).find("SyncKey")
    assert key is not None and key.text
    for name in ("journal", "syncissues", "recoverableitemsroot", "recipientcache"):
        fid = str(rows[name].fid)
        response = await client.folder_delete(key.text, fid)
        status = response.find("Status")
        assert status is not None and status.text == "3", name
        again = response.find("SyncKey")
        if again is not None and again.text:
            key.text = again.text


# --------------------------------------------------------------------------------------------- #
# The startup upgrade
# --------------------------------------------------------------------------------------------- #


def _legacy_user(session: Session, address: str, *, journal: bool = False) -> User:
    """A user whose mailbox is made EXACTLY as the ORIGINAL single-root provisioning did (the
    shape the live database holds): one root "IPM_SUBTREE"/IPF.Note, the Finder inside it, ids and
    change numbers 1..12. ``journal`` adds the Journal an m2 build created on demand (past every
    provisioned id, directly under the root)."""
    user = User(
        primary_address=address,
        password_hash=hash_password("pw"),
        display_name=address,
        given_name="",
        surname="",
        alias=address.split("@", 1)[0],
    )
    session.add(user)
    session.flush()
    mailbox = Mailbox(owner_user_id=user.id, mailbox_type="User")
    session.add(mailbox)
    session.flush()

    root_fid = allocate_object_id(session, mailbox.id)
    root_cn = allocate_change_number(session, mailbox.id)
    session.add(
        Folder(
            mailbox_id=mailbox.id,
            fid=root_fid,
            parent_fid=None,
            display_name="IPM_SUBTREE",
            folder_class="IPF.Note",
            special_role=SpecialFolder.ROOT.value,
            created_cn=root_cn,
            change_number=root_cn,
        )
    )
    for spec in DEFAULT_FOLDERS:
        cn = allocate_change_number(session, mailbox.id)
        session.add(
            Folder(
                mailbox_id=mailbox.id,
                fid=allocate_object_id(session, mailbox.id),
                parent_fid=root_fid,
                display_name=spec.display_name,
                folder_class=spec.folder_class,
                special_role=spec.role.value,
                created_cn=cn,
                change_number=cn,
            )
        )
    # A user folder and the m2 on-demand Journal, allocated afterwards like any later folder.
    for display, role, klass in (
        ("Projects", None, "IPF.Note"),
        *((("Journal", "journal", "IPF.Journal"),) if journal else ()),
    ):
        cn = allocate_change_number(session, mailbox.id)
        session.add(
            Folder(
                mailbox_id=mailbox.id,
                fid=allocate_object_id(session, mailbox.id),
                parent_fid=root_fid,
                display_name=display,
                folder_class=klass,
                special_role=role,
                created_cn=cn,
                change_number=cn,
            )
        )
    session.flush()
    return user


@pytest.fixture
def old_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """Two old-shape mailboxes: alice has an m2 on-demand Journal, bob does not."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'old.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        _legacy_user(session, ALICE, journal=True)
        _legacy_user(session, "bob@example.com")
    yield factory
    engine.dispose()


@pytest_asyncio.fixture
async def old_env(old_factory: sessionmaker[Session]) -> AsyncIterator[Env]:
    ews = TestClient(TestServer(build_ews_app(old_factory)))
    eas = TestClient(TestServer(build_eas_app(old_factory)))
    await ews.start_server()
    await eas.start_server()
    try:
        yield Env(old_factory, ews, eas)
    finally:
        await eas.close()
        await ews.close()


def test_the_upgrade_adds_the_provisioned_set_to_an_old_mailbox_exactly(
    old_factory: sessionmaker[Session],
) -> None:
    """The live-like database: one root, the Finder inside it, a user folder, an on-demand
    Journal. The upgrade gives it both roots and the missing provisioned folders -- nothing
    existing moves, nothing is duplicated, every new row follows every old one."""
    factory = old_factory
    before = _full_snapshot(factory)
    journal_before = _rows(factory)["journal"]
    old_max_fid = max(before)
    old_max_cn = max(v[-1] for v in before.values())

    assert upgrade_mailboxes(factory) == 2  # both mailboxes changed
    after = _full_snapshot(factory)
    rows = _rows(factory)

    # The Journal was recognised by role: still one, the very same row, untouched.
    assert sum(1 for f in _all_rows(factory) if f.special_role == "journal") == 1
    assert rows["journal"].fid == journal_before.fid
    assert after[journal_before.fid] == before[journal_before.fid]

    # Everything that existed is the same row, but for the two m3b moves (IPM root, Finder).
    moved = {rows["root"].fid, rows["searchfolders"].fid}
    assert {f: v for f, v in after.items() if f in before and f not in moved} == {
        f: v for f, v in before.items() if f not in moved
    }

    # New rows: past every old id and change number, one fresh change number each.
    new = {fid: v for fid, v in after.items() if fid not in before}
    assert set(new) == {rows[n].fid for n in PROVISIONED_NAMES if n != "journal"} | {
        rows["mailboxroot"].fid
    }
    assert min(new) > old_max_fid
    assert all(v[-1] > old_max_cn for v in new.values())
    assert all(v[4] == v[-1] for v in new.values())  # created_cn == change_number
    assert len({v[-1] for v in new.values()}) == len(new)

    fid_of = {role: f.fid for role, f in rows.items()}
    for name, display, parent, klass, _hidden_flag, _tag in PROVISIONED:
        row = rows[name]
        assert (row.display_name, row.folder_class) == (display, klass or ""), name
        wanted = {"msgfolderroot": "root", "root": "mailboxroot"}.get(parent, parent)
        assert row.parent_fid == fid_of[wanted], name
    # Parents precede children: allocated in spec order after the mailbox root.
    created_order = [rows[n].fid for n in PROVISIONED_NAMES if n != "journal"]
    assert created_order == sorted(created_order)

    # Counters moved by exactly what was allocated.
    assert _counters(factory)[0] == max(after) + 1


def test_the_upgrade_gives_a_mailbox_without_a_journal_one_too(
    old_factory: sessionmaker[Session],
) -> None:
    upgrade_mailboxes(old_factory)
    rows = _rows(old_factory, "bob")
    assert set(PROVISIONED_NAMES) <= set(rows)
    assert rows["journal"].folder_class == "IPF.Journal"
    assert rows["journal"].parent_fid == rows["root"].fid


def test_the_upgrade_is_idempotent_and_spends_nothing_the_second_time(
    old_factory: sessionmaker[Session],
) -> None:
    factory = old_factory
    assert upgrade_mailboxes(factory) == 2
    once = _full_snapshot(factory)
    counters = _counters(factory)
    assert upgrade_mailboxes(factory) == 0
    assert upgrade_mailboxes(factory) == 0
    assert _full_snapshot(factory) == once
    assert _counters(factory) == counters


def test_the_upgrade_is_a_noop_on_a_mailbox_the_new_code_provisioned(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw")
    before = _full_snapshot(factory)
    counters = _counters(factory)
    assert upgrade_mailboxes(factory) == 0
    assert _full_snapshot(factory) == before
    assert _counters(factory) == counters


def test_the_upgrade_after_the_roots_only_step_still_completes(
    old_factory: sessionmaker[Session],
) -> None:
    """A database an m3b build already upgraded (roots, no standard folders) is finished by the
    next start: the roots step finds nothing to do, the standard folders are added."""
    factory = old_factory
    assert upgrade_mailbox_roots(factory) == 2
    assert not (set(PROVISIONED_NAMES) - {"journal"}) & set(_rows(factory))
    assert upgrade_mailboxes(factory) == 2
    assert set(PROVISIONED_NAMES) <= set(_rows(factory))
    assert upgrade_mailboxes(factory) == 0


def test_the_upgrade_does_not_undo_a_rename_or_resurrect_a_moved_folder(
    old_factory: sessionmaker[Session],
) -> None:
    """Matched by role: a provisioned folder that exists is left exactly as the user has it."""
    factory = old_factory
    upgrade_mailboxes(factory)
    with session_scope(factory) as session:
        mailbox = _mailbox(session, ALICE)
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == "syncissues"
            )
        )
        assert folder is not None
        folder.display_name = "Renamed on purpose"
    counters = _counters(factory)
    assert upgrade_mailboxes(factory) == 0
    assert _rows(factory)["syncissues"].display_name == "Renamed on purpose"
    assert _counters(factory) == counters


def test_the_upgrade_rolls_a_failing_mailbox_back_whole_and_carries_on(
    old_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One transaction per mailbox: a failure after the standard folders were written also undoes
    the mailbox root (the first step) of that mailbox; the next start finishes the job."""
    from pyexchangeserver.store import provisioning

    real = provisioning.ensure_provisioned_folders
    calls: list[int] = []

    def flaky(session: Session, mailbox_id: int) -> list[Folder]:
        calls.append(mailbox_id)
        added = real(session, mailbox_id)
        if len(calls) == 1:
            raise RuntimeError("boom after writing")
        return added

    monkeypatch.setattr(provisioning, "ensure_provisioned_folders", flaky)
    before = _full_snapshot(old_factory)  # alice is the first mailbox
    counters = _counters(old_factory)
    assert upgrade_mailboxes(old_factory) == 1  # only bob's went through
    assert _full_snapshot(old_factory) == before  # nothing half-done: not even the roots
    assert _counters(old_factory) == counters
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    monkeypatch.setattr(provisioning, "ensure_provisioned_folders", real)
    assert upgrade_mailboxes(old_factory) == 1
    assert set(PROVISIONED_NAMES) <= set(_rows(old_factory))


def test_the_upgrade_logs_one_line_per_mailbox_changed(
    old_factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="pyexchangeserver.store.provisioning")
    upgrade_mailboxes(old_factory)
    lines = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert len(lines) == 2
    assert sum(ALICE in line for line in lines) == 1
    assert all("Sync Issues" in line and "Recoverable Items" in line for line in lines)
    caplog.clear()
    upgrade_mailboxes(old_factory)
    assert [r for r in caplog.records if r.name == "pyexchangeserver.store.provisioning"] == []


def test_main_runs_the_full_upgrade_before_it_serves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    url = f"sqlite+pysqlite:///{tmp_path / 'main.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        _legacy_user(session, ALICE, journal=True)
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    caplog.set_level(logging.INFO, logger="pyexchangeserver.store.provisioning")
    seen_at_serve: list[set[str]] = []

    def run_app(_app: web.Application, **_kw: object) -> None:
        seen_at_serve.append(set(_rows(factory)))

    monkeypatch.setattr(server_main.web, "run_app", run_app)
    assert server_main.main([]) == 0
    assert set(PROVISIONED_NAMES) | {"mailboxroot"} <= seen_at_serve[0]
    assert len([r for r in caplog.records if ALICE in r.getMessage()]) == 1
    caplog.clear()
    assert server_main.main([]) == 0  # a second start finds nothing to do
    assert [r for r in caplog.records if r.name == "pyexchangeserver.store.provisioning"] == []
    engine.dispose()


def test_ensure_helpers_directly(old_factory: sessionmaker[Session]) -> None:
    factory = old_factory
    with session_scope(factory) as session:
        mailbox = _mailbox(session, "bob@example.com")
        # No roots yet: Recoverable Items has no mailbox root to attach to; a default is never made.
        assert ensure_standard_folder(session, mailbox.id, SpecialFolder.RECOVERABLE_ITEMS) is None
        assert (
            ensure_standard_folder(session, mailbox.id, SpecialFolder.INBOX) is not None
        )  # exists
        ensure_mailbox_root(session, mailbox.id)
        # A child created first brings its missing parent along.
        child = ensure_standard_folder(session, mailbox.id, SpecialFolder.CONFLICTS)
        assert child is not None
        parent = ensure_standard_folder(session, mailbox.id, SpecialFolder.SYNC_ISSUES)
        assert parent is not None and child.parent_fid == parent.fid and parent.fid < child.fid
        added = ensure_provisioned_folders(session, mailbox.id)
        assert {f.special_role for f in added} == set(PROVISIONED_NAMES) - {
            "conflicts",
            "syncissues",
        }
        assert ensure_provisioned_folders(session, mailbox.id) == []


async def test_an_eas_device_sees_nothing_change_across_the_upgrade(old_env: Env) -> None:
    """The iPhone's FolderSync is byte-identical across the upgrade -- the priming baseline for a
    new device and the incremental answer for one that synced before -- and its Ping does not ask
    for a FolderSync (Status 7)."""
    env = old_env
    phone = _eas(env, "alice", "iPhone1")
    primed_before = await phone.folder_sync("0")
    key_el = primed_before.find("SyncKey")
    assert key_el is not None and key_el.text
    key = key_el.text
    quiet_before = _wire(await phone.folder_sync(key))
    listing_before = _eas_listing(primed_before)
    primed_wire = _wire(primed_before)

    assert upgrade_mailboxes(env.factory) == 2

    assert _wire(await phone.folder_sync(key)) == quiet_before
    newcomer = await _eas(env, "alice", "iPhone2").folder_sync("0")
    assert _eas_listing(newcomer) == listing_before
    assert _wire(newcomer) == primed_wire
    names = {name for _sid, _pid, name, _type in listing_before}
    for row in PROVISIONED:
        assert row[1] not in names
    # The Projects folder the user made before the upgrade keeps its id.
    assert "Projects" in names

    inbox = _rows(env.factory)["inbox"].fid
    first = await phone.sync(str(inbox), "0")
    inbox_key = first.find("SyncKey")
    assert inbox_key is not None and inbox_key.text
    await phone.sync_poll(str(inbox), inbox_key.text, body_type=1)
    ping = await phone.ping((str(inbox), "Email"), heartbeat=1)
    status = ping.find("Status")
    assert status is not None and status.text == "1"


async def test_an_ews_client_holding_a_pre_upgrade_state_is_told_the_new_folders(
    old_env: Env,
) -> None:
    """A client that synced the unscoped hierarchy before the upgrade (the old ``s1`` state) gets,
    after it: the Finder's Delete (m3b) and one Create per new IPM folder -- Sync Issues and its
    three children (the Journal it already knew) -- and nothing of the non-IPM tree."""
    env = old_env
    client = _ews(env)
    (before,) = await client.sync_folder_hierarchy()
    assert before.find(_m("Changes")) is not None
    state = before.findtext(_m("SyncState")) or ""
    assert state
    upgrade_mailboxes(env.factory)
    (after,) = await client.sync_folder_hierarchy(state)
    changes = after.find(_m("Changes"))
    assert changes is not None
    creates = [c[0].findtext(_t("DisplayName")) for c in changes if c.tag == _t("Create")]
    assert sorted(n or "" for n in creates) == [
        "Conflicts",
        "Local Failures",
        "Server Failures",
        "Sync Issues",
    ]
    assert not [c for c in changes if c.tag == _t("Update")]
    deleted = [c for c in changes if c.tag == _t("Delete")]
    assert len(deleted) == 1  # the Finder, m3b-01
    # The same client, rooted at `root`, finds the Recoverable Items tree.
    all_changes, _ = await _sync(client, scope="root")
    assert {"Recoverable Items", "Deletions"} <= set(_created_names(all_changes))
