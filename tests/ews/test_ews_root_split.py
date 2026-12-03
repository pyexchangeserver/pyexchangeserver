"""EWS ``root`` and ``msgfolderroot`` are two folders, as on Exchange (m3b-01).

macOS 27 Mail (``AppleExchangeWebServices/844_Mail``) exits about a second after our
SyncFolderHierarchy response on every launch. Among the ways what it receives differed from real
Exchange: ``GetFolder root`` and ``GetFolder msgfolderroot`` returned the SAME FolderId (one row
answered both, named "IPM_SUBTREE", classed IPF.Note) and the non-IPM Finder sat inside the IPM
hierarchy, so it showed in an unscoped SyncFolderHierarchy and in FindFolder(msgfolderroot, Deep).
On Exchange ``root`` is the non-IPM mailbox root, ``msgfolderroot`` its child "Top of Information
Store" (no container class), the Finder is a child of ``root``, and every IPM folder's
ParentFolderId is ``msgfolderroot``'s id.

The three Mail 844 requests are replayed verbatim from ``tests/fixtures``.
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
from defusedxml import ElementTree as SafeET
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import DISTINGUISHED_ROLE_BY_NAME
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    DEFAULT_FOLDERS,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

FIXTURES = Path(__file__).parents[1] / "fixtures"
GET_ROOT = FIXTURES / "mail844-getfolder-root.req.xml"
GET_BATCH = FIXTURES / "mail844-getfolder-batch.req.xml"
SYNC_HIERARCHY = FIXTURES / "mail844-syncfolderhierarchy.req.xml"
MAIL_844_UA = "AppleExchangeWebServices/844_Mail/3901.100.1.1.12"
IPM_DEFAULTS = {spec.display_name for spec in DEFAULT_FOLDERS if not spec.non_ipm}
#: m3c-01: the provisioned IPM folders join the defaults in the IPM subtree -- the Journal and
#: Sync Issues directly under msgfolderroot, Sync Issues' three children one level below.
SYNC_ISSUES_CHILDREN = {"Conflicts", "Local Failures", "Server Failures"}
IPM_TOP_LEVEL = IPM_DEFAULTS | {"Journal", "Sync Issues"}
IPM_SUBTREE = IPM_TOP_LEVEL | SYNC_ISSUES_CHILDREN
#: The hidden non-IPM Recoverable Items tree, below the mailbox root only.
RECOVERABLE_ITEMS_TREE = {"Recoverable Items", "Deletions", "Versions", "Purges", "DiscoveryHolds"}
#: The DistinguishedFolderIds of the recorded ten-name batch, in the order Mail 844 sent them.
BATCH_NAMES = (
    "msgfolderroot",
    "inbox",
    "drafts",
    "sentitems",
    "deleteditems",
    "junkemail",
    "outbox",
    "notes",
    "tasks",
    "journal",
)


@dataclass(slots=True)
class Env:
    factory: sessionmaker[Session]
    ews: TestClient
    eas: TestClient


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'root.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    ews = TestClient(TestServer(build_ews_app(factory)))
    eas = TestClient(TestServer(build_eas_app(factory)))
    await ews.start_server()
    await eas.start_server()
    try:
        yield Env(factory, ews, eas)
    finally:
        await eas.close()
        await ews.close()


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _client(env: Env) -> EwsClient:
    return EwsClient(env.ews, username="alice@example.com", password="pw")


async def _post_fixture(env: Env, path: Path) -> Element:
    """POST a recorded Mail 844 request body as-is; return the response body's operation element."""
    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    response = await env.ews.post(
        EWS_PATH,
        data=path.read_bytes(),
        headers={
            "Authorization": f"Basic {token}",
            "Content-Type": "text/xml; charset=utf-8",
            "User-Agent": MAIL_844_UA,
        },
    )
    assert response.status == 200
    root = SafeET.fromstring(await response.read())
    body = root.find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
    assert body is not None and len(body) == 1
    return body[0]


def _kids(element: Element | None) -> list[Element]:
    assert element is not None
    return list(element)


def _folder_of(message: Element) -> Element:
    folders = message.find(_m("Folders"))
    assert folders is not None and len(folders) == 1
    return folders[0]


def _id_of(folder: Element) -> str:
    identifier = folder.find(_t("FolderId"))
    assert identifier is not None and identifier.get("Id")
    return identifier.get("Id") or ""


def _parent_of(folder: Element) -> str | None:
    parent = folder.find(_t("ParentFolderId"))
    return parent.get("Id") if parent is not None else None


async def _folder(client: EwsClient, name: str, shape: str = "Default") -> Element:
    (message,) = await client.get_folder(name, shape=shape)
    assert message.findtext(_m("ResponseCode")) == "NoError", name
    return _folder_of(message)


async def _listing(client: EwsClient, parent: str, traversal: str = "Shallow") -> list[Element]:
    (message,) = await client.find_folder(parent, traversal, shape="Default")
    assert message.findtext(_m("ResponseCode")) == "NoError"
    folders = message.find(f"{_m('RootFolder')}/{_t('Folders')}")
    assert folders is not None
    return list(folders)


def _names(folders: list[Element]) -> list[str]:
    return [f.findtext(_t("DisplayName")) or "" for f in folders]


# --------------------------------------------------------------------------------------------- #
# The Mail 844 requests, verbatim
# --------------------------------------------------------------------------------------------- #


async def test_mail_844_get_folder_root_is_not_msgfolderroot(env: Env) -> None:
    """``GetFolder root`` IdOnly (the recorded bytes) and the first answer of the recorded ten-name
    batch (``msgfolderroot``) are different folders -- they were the same FolderId."""
    root_answer = await _post_fixture(env, GET_ROOT)
    (root_message,) = _kids(root_answer.find(_m("ResponseMessages")))
    assert root_message.get("ResponseClass") == "Success"
    root_id = _id_of(_folder_of(root_message))

    batch = await _post_fixture(env, GET_BATCH)
    messages = _kids(batch.find(_m("ResponseMessages")))
    assert len(messages) == 10
    assert all(m.get("ResponseClass") == "Success" for m in messages)
    ipm_id = _id_of(_folder_of(messages[0]))
    assert ipm_id != root_id

    client = _client(env)
    assert root_id == _id_of(await _folder(client, "root", "IdOnly"))
    assert ipm_id == _id_of(await _folder(client, "msgfolderroot", "IdOnly"))
    # The other nine answers are the standard folders, each a child of msgfolderroot.
    for name, message in zip(BATCH_NAMES[1:], messages[1:], strict=True):
        folder = await _folder(client, name)
        assert _id_of(_folder_of(message)) == _id_of(folder), name
        assert _parent_of(folder) == ipm_id, name


async def test_mail_844_sync_folder_hierarchy_lists_only_the_ipm_subtree(env: Env) -> None:
    """The recorded request has no SyncFolderId: it syncs the IPM subtree. Finder, the roots and
    Recoverable-style system folders are not in it, and every folder hangs off msgfolderroot --
    never off ``root``."""
    answer = await _post_fixture(env, SYNC_HIERARCHY)
    (message,) = _kids(answer.find(_m("ResponseMessages")))
    assert message.get("ResponseClass") == "Success"
    changes = _kids(message.find(_m("Changes")))
    assert changes and all(change.tag == _t("Create") for change in changes)
    folders = [change[0] for change in changes]
    assert set(_names(folders)) == IPM_SUBTREE

    client = _client(env)
    ipm_id = _id_of(await _folder(client, "msgfolderroot", "IdOnly"))
    root_id = _id_of(await _folder(client, "root", "IdOnly"))
    sync_issues_id = _id_of(await _folder(client, "syncissues", "IdOnly"))
    # Every top-level folder hangs off msgfolderroot; Sync Issues' children off Sync Issues.
    assert {_parent_of(f) for f in folders if f.findtext(_t("DisplayName")) in IPM_TOP_LEVEL} == {
        ipm_id
    }
    assert {
        _parent_of(f) for f in folders if f.findtext(_t("DisplayName")) in SYNC_ISSUES_CHILDREN
    } == {sync_issues_id}
    assert root_id not in {_id_of(f) for f in folders} | {_parent_of(f) for f in folders}
    assert ipm_id not in {_id_of(f) for f in folders}  # the subtree's own root is not a member
    # The request asked for FolderClass: every listed folder carries one.
    assert all(f.findtext(_t("FolderClass")) for f in folders)


# --------------------------------------------------------------------------------------------- #
# The two roots
# --------------------------------------------------------------------------------------------- #


async def test_root_is_the_non_ipm_mailbox_root(env: Env) -> None:
    client = _client(env)
    for shape in ("Default", "AllProperties"):
        top = await _folder(client, "root", shape)
        assert top.findtext(_t("DisplayName")) == "Root Container"
        assert top.find(_t("FolderClass")) is None  # no container class
        assert top.find(_t("ParentFolderId")) is None  # the top of the tree
        # msgfolderroot + the Finder + Recoverable Items (m3c-01)
        assert top.findtext(_t("ChildFolderCount")) == "3"


async def test_msgfolderroot_is_top_of_information_store(env: Env) -> None:
    client = _client(env)
    top_id = _id_of(await _folder(client, "root", "IdOnly"))
    for shape in ("Default", "AllProperties"):
        ipm = await _folder(client, "msgfolderroot", shape)
        assert ipm.findtext(_t("DisplayName")) == "Top of Information Store"
        assert ipm.find(_t("FolderClass")) is None  # not IPF.Note
        assert _parent_of(ipm) == top_id
        assert ipm.findtext(_t("TotalCount")) == "0"
        assert ipm.findtext(_t("ChildFolderCount")) == str(len(IPM_TOP_LEVEL))


def test_distinguished_names_map_to_the_two_roles() -> None:
    assert DISTINGUISHED_ROLE_BY_NAME["root"] is SpecialFolder.MAILBOX_ROOT
    assert DISTINGUISHED_ROLE_BY_NAME["msgfolderroot"] is SpecialFolder.ROOT
    assert DISTINGUISHED_ROLE_BY_NAME["searchfolders"] is SpecialFolder.SEARCH_FOLDERS_ROOT


async def test_the_names_are_case_insensitive(env: Env) -> None:
    client = _client(env)
    assert _id_of(await _folder(client, "ROOT", "IdOnly")) == _id_of(
        await _folder(client, "root", "IdOnly")
    )
    assert _id_of(await _folder(client, "MsgFolderRoot", "IdOnly")) == _id_of(
        await _folder(client, "msgfolderroot", "IdOnly")
    )


async def test_neither_root_can_be_deleted(env: Env) -> None:
    client = _client(env)
    for name in ("root", "msgfolderroot"):
        (message,) = await client.delete_folder(name)
        assert message.findtext(_m("ResponseCode")) == "ErrorDeleteDistinguishedFolder", name
        assert (await _folder(client, name, "IdOnly")) is not None


# --------------------------------------------------------------------------------------------- #
# FindFolder / GetFolder follow the real parent relations
# --------------------------------------------------------------------------------------------- #


async def test_find_folder_root_shallow_is_the_ipm_root_and_the_finder(env: Env) -> None:
    client = _client(env)
    folders = await _listing(client, "root")
    assert sorted(_names(folders)) == ["Finder", "Recoverable Items", "Top of Information Store"]
    root_id = _id_of(await _folder(client, "root", "IdOnly"))
    assert {_parent_of(f) for f in folders} == {root_id}


async def test_find_folder_msgfolderroot_deep_has_no_finder(env: Env) -> None:
    client = _client(env)
    folders = await _listing(client, "msgfolderroot", "Deep")
    assert set(_names(folders)) == IPM_SUBTREE
    assert len(folders) == len(IPM_SUBTREE)
    ipm_id = _id_of(await _folder(client, "msgfolderroot", "IdOnly"))
    # The top-level IPM folders hang off it (Sync Issues' children hang off Sync Issues).
    top = [f for f in folders if f.findtext(_t("DisplayName")) in IPM_TOP_LEVEL]
    assert {_parent_of(f) for f in top} == {ipm_id}


async def test_find_folder_root_deep_is_the_whole_tree(env: Env) -> None:
    client = _client(env)
    folders = await _listing(client, "root", "Deep")
    assert set(_names(folders)) == (
        IPM_SUBTREE | RECOVERABLE_ITEMS_TREE | {"Finder", "Top of Information Store"}
    )
    ids = [_id_of(f) for f in folders]
    assert len(ids) == len(set(ids))
    # Parents before children (the order a client building a tree needs).
    seen = {_id_of(await _folder(client, "root", "IdOnly"))}
    for folder in folders:
        assert _parent_of(folder) in seen, folder.findtext(_t("DisplayName"))
        seen.add(_id_of(folder))


async def test_the_finder_is_a_child_of_root_and_still_resolves_by_name(env: Env) -> None:
    client = _client(env)
    finder = await _folder(client, "searchfolders")
    assert finder.findtext(_t("DisplayName")) == "Finder"
    assert _parent_of(finder) == _id_of(await _folder(client, "root", "IdOnly"))
    # Still empty and still EWS-only: FindFolder under it succeeds with nothing.
    assert await _listing(client, "searchfolders", "Deep") == []


async def test_every_default_folders_parent_is_msgfolderroot(env: Env) -> None:
    client = _client(env)
    ipm_id = _id_of(await _folder(client, "msgfolderroot", "IdOnly"))
    for name in ("inbox", "drafts", "sentitems", "deleteditems", "junkemail", "outbox"):
        assert _parent_of(await _folder(client, name)) == ipm_id, name
    for name in ("calendar", "contacts", "tasks", "notes"):
        assert _parent_of(await _folder(client, name)) == ipm_id, name


# --------------------------------------------------------------------------------------------- #
# Outside the IPM subtree: invisible to EAS
# --------------------------------------------------------------------------------------------- #


def _eas_names(changes: WbxmlElement | None) -> list[str]:
    assert changes is not None
    return [
        c.text or "" for add in changes.children for c in add.children if c.tag == "DisplayName"
    ]


async def test_a_folder_made_under_root_is_outside_the_ipm_subtree(env: Env) -> None:
    """EWS may create a folder directly under ``root`` (it lands outside the IPM subtree, hidden
    from mail clients, as on Exchange). It is found under ``root``, and is in NONE of: an
    unscoped SyncFolderHierarchy, FindFolder(msgfolderroot, Deep), ActiveSync FolderSync. A
    folder made under msgfolderroot is in all of them."""
    client = _client(env)
    (hidden,) = await client.create_folder("root", "Hidden Config")
    assert hidden.findtext(_m("ResponseCode")) == "NoError"
    (shown,) = await client.create_folder("msgfolderroot", "Shown Folder")
    assert shown.findtext(_m("ResponseCode")) == "NoError"

    assert "Hidden Config" in _names(await _listing(client, "root"))
    assert "Hidden Config" not in _names(await _listing(client, "msgfolderroot", "Deep"))
    assert "Shown Folder" in _names(await _listing(client, "msgfolderroot", "Deep"))

    (synced,) = await client.sync_folder_hierarchy()
    synced_names = {
        change[0].findtext(_t("DisplayName")) for change in _kids(synced.find(_m("Changes")))
    }
    assert "Shown Folder" in synced_names and "Hidden Config" not in synced_names

    phone = EasClient(env.eas, username="alice@example.com", password="pw")
    primed = await phone.folder_sync("0")
    eas_names = _eas_names(primed.find("Changes"))
    assert "Shown Folder" in eas_names and "Hidden Config" not in eas_names


async def test_eas_folder_sync_never_lists_the_roots_or_the_finder(env: Env) -> None:
    phone = EasClient(env.eas, username="alice@example.com", password="pw")
    names = _eas_names((await phone.folder_sync("0")).find("Changes"))
    assert {"Inbox", "Calendar", "Contacts", "Tasks", "Notes"} <= set(names)
    for hidden in ("Root Container", "Top of Information Store", "IPM_SUBTREE", "Finder"):
        assert hidden not in names


@pytest.mark.parametrize(
    ("destination", "tag"), [("root", "Delete"), ("searchfolders", "Delete"), ("inbox", "Update")]
)
async def test_a_folder_moved_out_of_the_ipm_subtree_is_deleted_for_an_eas_device(
    env: Env, destination: str, tag: str
) -> None:
    """EAS lists the IPM subtree only, so a user folder moved under ``root`` or the Finder is a
    Delete to a device that held it; one moved to another IPM folder is an Update."""
    client = _client(env)
    phone = EasClient(env.eas, username="alice@example.com", password="pw")
    (created,) = await client.create_folder("msgfolderroot", "Wanderer")
    wanderer_id = _id_of(_folder_of(created))
    primed = await phone.folder_sync("0")
    key = primed.find("SyncKey")
    assert key is not None and key.text and "Wanderer" in _eas_names(primed.find("Changes"))

    (moved,) = await client.move_folder(wanderer_id, to_folder=destination)
    assert moved.findtext(_m("ResponseCode")) == "NoError"
    after = await phone.folder_sync(key.text)
    changes = after.find("Changes")
    assert changes is not None
    assert [c.tag for c in changes.children if c.tag != "Count"] == [tag]
