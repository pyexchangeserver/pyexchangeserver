"""EWS folder safety and hierarchy.

Each section pins one key. The fixture has two mailboxes -- alice (the owner of the folder a
request names with ``<t:Mailbox>``) and bob (the caller) -- so "the caller's own folder" is always
distinguishable from "the named mailbox's folder".
"""

from __future__ import annotations

import base64
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.etree.ElementTree import Element, fromstring

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.admin.cli import main as admin_main
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import (
    DISTINGUISHED_ROLE_BY_NAME,
    decode_folder_id,
    encode_folder_id,
    folder_for_reference,
)
from pyexchangeserver.ews.items import decode_item_id, encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.state import (
    SyncStateDecode,
    SyncStateKind,
    decode_item_sync_state,
    encode_item_sync_state,
    encode_sync_state,
)
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    DistinguishedFolderError,
    Folder,
    Item,
    Mailbox,
    NotificationSubscription,
    SpecialFolder,
    User,
    audit_folder_sets,
    child_folder_named,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    delete_item,
    folder_set_problems,
    init_schema,
    move_folder,
    roll_sync_epoch,
    session_scope,
    set_folder_permission,
    update_folder,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.store.special_folders import SPEC_BY_ROLE

ALICE = "alice@example.com"
BOB = "bob@example.com"

Env = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b6.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice A")
        create_user(session, BOB, "pw", display_name="Bob B")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _as(client: TestClient, address: str) -> EwsClient:
    return EwsClient(client, username=address, password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _codes(response: Element, name: str) -> list[str]:
    return [_code(m) for m in response.findall(f"{_m('ResponseMessages')}/{_m(name)}")]


def _mailbox_id(factory: sessionmaker[Session], address: str) -> int:
    with session_scope(factory) as session:
        mailbox_id = session.scalar(
            select(Mailbox.id)
            .join(User, Mailbox.owner_user_id == User.id)
            .where(User.primary_address == address)
        )
        assert mailbox_id is not None
        return mailbox_id


def _folder(factory: sessionmaker[Session], address: str, role: SpecialFolder) -> tuple[int, int]:
    """``(folder row id, fid)`` of ``address``'s ``role`` folder."""
    with session_scope(factory) as session:
        folder = folder_by_role(session, _mailbox_id(factory, address), role)
        assert folder is not None
        return folder.id, folder.fid


def _seed(
    factory: sessionmaker[Session], address: str, role: SpecialFolder, *subjects: str
) -> None:
    with session_scope(factory) as session:
        folder = folder_by_role(session, _mailbox_id(factory, address), role)
        assert folder is not None
        for subject in subjects:
            create_item(session, folder=folder, subject=subject)


def _subjects(factory: sessionmaker[Session], address: str, role: SpecialFolder) -> list[str]:
    with session_scope(factory) as session:
        folder = folder_by_role(session, _mailbox_id(factory, address), role)
        assert folder is not None
        return sorted(
            session.scalars(select(Item.subject).where(Item.folder_id == folder.id)).all()
        )


def _grant(
    factory: sessionmaker[Session], owner: str, role: SpecialFolder, grantee: str, rights: str
) -> None:
    with session_scope(factory) as session:
        folder = folder_by_role(session, _mailbox_id(factory, owner), role)
        assert folder is not None
        set_folder_permission(session, folder, rights, grantee)


def _ref(name: str, mailbox: str | None = None) -> str:
    """A t:DistinguishedFolderId, optionally targeting another mailbox with t:Mailbox."""
    if mailbox is None:
        return f'<t:DistinguishedFolderId Id="{name}"/>'
    return (
        f'<t:DistinguishedFolderId Id="{name}">'
        f"<t:Mailbox><t:EmailAddress>{mailbox}</t:EmailAddress></t:Mailbox>"
        "</t:DistinguishedFolderId>"
    )


async def _empty(client: EwsClient, ref: str, delete_type: str = "HardDelete") -> list[str]:
    response = await client.call(
        f'<m:EmptyFolder DeleteType="{delete_type}" DeleteSubFolders="false">'
        f"<m:FolderIds>{ref}</m:FolderIds></m:EmptyFolder>"
    )
    return _codes(response, "EmptyFolderResponseMessage")


# --------------------------------------------------------------------------- #
# A `<t:Mailbox>`-targeted DistinguishedFolderId never becomes the caller's own folder
# --------------------------------------------------------------------------- #


async def test_empty_folder_of_a_mailbox_the_caller_cannot_touch_spares_their_own(env: Env) -> None:
    """The audit's repro: bob names alice's Inbox and used to empty HIS OWN."""
    factory, client = env
    _seed(factory, ALICE, SpecialFolder.INBOX, "alice-1")
    _seed(factory, BOB, SpecialFolder.INBOX, "bob-1", "bob-2")
    codes = await _empty(_as(client, BOB), _ref("inbox", ALICE))
    assert codes == ["ErrorFolderNotFound"]
    assert _subjects(factory, BOB, SpecialFolder.INBOX) == ["bob-1", "bob-2"]
    assert _subjects(factory, ALICE, SpecialFolder.INBOX) == ["alice-1"]


async def test_empty_folder_of_a_shared_mailbox_acts_on_that_mailbox_only(env: Env) -> None:
    """With an Author grant bob's EmptyFolder reaches ALICE's Deleted Items; his own is untouched,
    and a soft delete lands in alice's Deleted Items, not bob's."""
    factory, client = env
    _grant(factory, ALICE, SpecialFolder.DELETED, BOB, "Author")
    _grant(factory, ALICE, SpecialFolder.INBOX, BOB, "Author")
    _seed(factory, ALICE, SpecialFolder.DELETED, "alice-trash")
    _seed(factory, ALICE, SpecialFolder.INBOX, "alice-mail")
    _seed(factory, BOB, SpecialFolder.DELETED, "bob-trash")
    bob = _as(client, BOB)
    assert await _empty(bob, _ref("deleteditems", ALICE)) == ["NoError"]
    assert _subjects(factory, ALICE, SpecialFolder.DELETED) == []
    assert _subjects(factory, BOB, SpecialFolder.DELETED) == ["bob-trash"]

    assert await _empty(bob, _ref("inbox", ALICE), "MoveToDeletedItems") == ["NoError"]
    assert _subjects(factory, ALICE, SpecialFolder.INBOX) == []
    assert _subjects(factory, ALICE, SpecialFolder.DELETED) == ["alice-mail"]
    assert _subjects(factory, BOB, SpecialFolder.DELETED) == ["bob-trash"]


async def test_a_read_only_grant_does_not_let_the_caller_empty_the_folder(env: Env) -> None:
    factory, client = env
    _grant(factory, ALICE, SpecialFolder.INBOX, BOB, "Reviewer")
    _seed(factory, ALICE, SpecialFolder.INBOX, "alice-mail")
    assert await _empty(_as(client, BOB), _ref("inbox", ALICE)) == ["ErrorFolderNotFound"]
    assert _subjects(factory, ALICE, SpecialFolder.INBOX) == ["alice-mail"]


@pytest.mark.parametrize("mailbox", ["nobody@example.com", ""])
async def test_a_mailbox_that_names_nothing_resolvable_is_not_the_callers_own(
    env: Env, mailbox: str
) -> None:
    """An unknown address, or a t:Mailbox with no usable address, is not found: it must not fall
    back to the caller's own folder of that name."""
    factory, client = env
    _seed(factory, BOB, SpecialFolder.INBOX, "bob-1")
    bob = _as(client, BOB)
    assert await _empty(bob, _ref("inbox", mailbox)) == ["ErrorFolderNotFound"]
    assert _subjects(factory, BOB, SpecialFolder.INBOX) == ["bob-1"]


async def test_naming_your_own_mailbox_still_means_your_own_folder(env: Env) -> None:
    factory, client = env
    _seed(factory, BOB, SpecialFolder.INBOX, "bob-1")
    assert await _empty(_as(client, BOB), _ref("inbox", BOB)) == ["NoError"]
    assert _subjects(factory, BOB, SpecialFolder.INBOX) == []


async def test_move_folder_and_copy_folder_never_use_the_callers_own_folders(env: Env) -> None:
    """Source and destination alike: a t:Mailbox of another mailbox without a grant is not found
    (the destination -> ErrorMoveCopyFailed, the batch's per-folder answer), and nothing moves."""
    factory, client = env
    bob = _as(client, BOB)
    (made,) = await bob.create_folder("msgfolderroot", "Projects")
    projects = made.find(f".//{_t('FolderId')}")
    assert projects is not None
    projects_id = projects.get("Id")
    assert projects_id is not None

    # Source in alice's mailbox: not found. (It used to be bob's own Drafts.)
    for op in ("MoveFolder", "CopyFolder"):
        response = await bob.call(
            f"<m:{op}><m:ToFolderId>{_ref('inbox')}</m:ToFolderId>"
            f"<m:FolderIds>{_ref('drafts', ALICE)}</m:FolderIds></m:{op}>"
        )
        assert _codes(response, f"{op}ResponseMessage") == ["ErrorFolderNotFound"]
    # Destination in alice's mailbox: not resolvable (it used to be bob's own Inbox).
    for op in ("MoveFolder", "CopyFolder"):
        response = await bob.call(
            f"<m:{op}><m:ToFolderId>{_ref('inbox', ALICE)}</m:ToFolderId>"
            f'<m:FolderIds><t:FolderId Id="{projects_id}"/></m:FolderIds></m:{op}>'
        )
        assert _codes(response, f"{op}ResponseMessage") == ["ErrorMoveCopyFailed"]
    bob_mailbox_id = _mailbox_id(factory, BOB)
    with session_scope(factory) as session:
        names = {
            f.display_name
            for f in session.scalars(select(Folder).where(Folder.mailbox_id == bob_mailbox_id))
        }
        assert "Projects" in names
        inbox = folder_by_role(session, bob_mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        children = session.scalars(
            select(Folder.display_name).where(
                Folder.mailbox_id == inbox.mailbox_id, Folder.parent_fid == inbox.fid
            )
        ).all()
        assert children == []  # nothing was moved or copied under bob's own Inbox


async def test_find_folder_lists_the_named_mailbox_or_nothing(env: Env) -> None:
    """Without a grant: not found (it used to list bob's own tree under alice's name). With a
    grant on the root: alice's tree, whose FolderIds are alice's -- minus what the ACL hides."""
    factory, client = env
    bob = _as(client, BOB)
    response = await bob.call(
        '<m:FindFolder Traversal="Shallow"><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape>'
        f"</m:FolderShape><m:ParentFolderIds>{_ref('msgfolderroot', ALICE)}</m:ParentFolderIds>"
        "</m:FindFolder>"
    )
    assert _codes(response, "FindFolderResponseMessage") == ["ErrorFolderNotFound"]

    _grant(factory, ALICE, SpecialFolder.ROOT, BOB, "Reviewer")
    _grant(factory, ALICE, SpecialFolder.NOTES, BOB, "None")
    response = await bob.call(
        '<m:FindFolder Traversal="Shallow"><m:FolderShape><t:BaseShape>Default</t:BaseShape>'
        f"</m:FolderShape><m:ParentFolderIds>{_ref('msgfolderroot', ALICE)}</m:ParentFolderIds>"
        "</m:FindFolder>"
    )
    assert _codes(response, "FindFolderResponseMessage") == ["NoError"]
    names = [n.text for n in response.iter(_t("DisplayName"))]
    assert "Inbox" in names and "Notes" not in names  # the ACL's None hides Notes
    alice_mailbox = _mailbox_id(factory, ALICE)
    decoded = [decode_folder_id(f.get("Id") or "") for f in response.iter(_t("FolderId"))]
    assert decoded and all(d is not None and d[0] == alice_mailbox for d in decoded)


async def test_subscribe_does_not_watch_the_callers_own_folder_for_another_mailbox(
    env: Env,
) -> None:
    factory, client = env
    bob = _as(client, BOB)
    response = await bob.call(
        "<m:Subscribe><m:PullSubscriptionRequest><t:FolderIds>"
        f"{_ref('inbox', ALICE)}</t:FolderIds><t:EventTypes><t:EventType>NewMailEvent"
        "</t:EventType></t:EventTypes><t:Timeout>10</t:Timeout></m:PullSubscriptionRequest>"
        "</m:Subscribe>"
    )
    assert _codes(response, "SubscribeResponseMessage") == ["ErrorFolderNotFound"]
    with session_scope(factory) as session:
        assert session.scalar(select(func.count()).select_from(NotificationSubscription)) == 0


async def test_mark_all_items_as_read_follows_the_named_mailbox(env: Env) -> None:
    factory, client = env
    _seed(factory, BOB, SpecialFolder.INBOX, "bob-1")
    bob = _as(client, BOB)
    body = (
        f"<m:MarkAllItemsAsRead><m:ReadFlag>true</m:ReadFlag><m:FolderIds>{_ref('inbox', ALICE)}"
        "</m:FolderIds></m:MarkAllItemsAsRead>"
    )
    assert _codes(await bob.call(body), "MarkAllItemsAsReadResponseMessage") == [
        "ErrorFolderNotFound"
    ]
    with session_scope(factory) as session:
        assert session.scalar(select(Item.is_read).where(Item.subject == "bob-1")) is False


async def test_move_item_and_copy_item_destinations_are_not_the_callers_own(env: Env) -> None:
    factory, client = env
    _seed(factory, BOB, SpecialFolder.DRAFTS, "bob-draft")
    bob = _as(client, BOB)
    (found,) = await bob.find_item("drafts", shape="IdOnly")
    item_id = found.find(f".//{_t('ItemId')}")
    assert item_id is not None and item_id.get("Id")
    for op in ("MoveItem", "CopyItem"):
        response = await bob.call(
            f"<m:{op}><m:ToFolderId>{_ref('inbox', ALICE)}</m:ToFolderId>"
            f'<m:ItemIds><t:ItemId Id="{item_id.get("Id")}"/></m:ItemIds></m:{op}>'
        )
        # A destination that is not there is ErrorFolderNotFound (this said ErrorMoveCopyFailed).
        assert _codes(response, f"{op}ResponseMessage") == ["ErrorFolderNotFound"]
    assert _subjects(factory, BOB, SpecialFolder.INBOX) == []
    assert _subjects(factory, BOB, SpecialFolder.DRAFTS) == ["bob-draft"]


async def test_the_resolver_never_falls_through_without_an_access_context(env: Env) -> None:
    """The root cause: with `access=None` a reference naming another mailbox was resolved in the
    caller's own. Pinned at the function every operation reaches folders through."""
    factory, _client = env
    bob_mailbox_id = _mailbox_id(factory, BOB)
    with session_scope(factory) as session:
        bob_mailbox = session.get(Mailbox, bob_mailbox_id)
        assert bob_mailbox is not None
        other = fromstring(
            f'<DistinguishedFolderId Id="inbox"><Mailbox><EmailAddress>{ALICE}</EmailAddress>'
            "</Mailbox></DistinguishedFolderId>"
        )
        own = fromstring(
            f'<DistinguishedFolderId Id="inbox"><Mailbox><EmailAddress>{BOB}</EmailAddress>'
            "</Mailbox></DistinguishedFolderId>"
        )
        plain = fromstring('<DistinguishedFolderId Id="inbox"/>')
        assert folder_for_reference(session, bob_mailbox, other) is None
        assert folder_for_reference(session, bob_mailbox, own) is not None
        assert folder_for_reference(session, bob_mailbox, plain) is not None


async def test_a_folder_never_moves_or_copies_between_mailboxes(env: Env) -> None:
    """With a grant that lets bob reach alice's Inbox, moving/copying HIS folder there is
    ErrorCrossMailboxMoveCopy -- not a move that reads alice's fid in bob's mailbox (fids are
    per-mailbox counters, so the same number is a different folder), nor a copy that silently
    recreates the folder in alice's mailbox."""
    factory, client = env
    _grant(factory, ALICE, SpecialFolder.INBOX, BOB, "Author")
    bob = _as(client, BOB)
    (made,) = await bob.create_folder("msgfolderroot", "Projects")
    projects = made.find(f".//{_t('FolderId')}")
    assert projects is not None
    for op in ("MoveFolder", "CopyFolder"):
        response = await bob.call(
            f"<m:{op}><m:ToFolderId>{_ref('inbox', ALICE)}</m:ToFolderId>"
            f'<m:FolderIds><t:FolderId Id="{projects.get("Id")}"/></m:FolderIds></m:{op}>'
        )
        assert _codes(response, f"{op}ResponseMessage") == ["ErrorCrossMailboxMoveCopy"]
    alice_mailbox_id = _mailbox_id(factory, ALICE)
    with session_scope(factory) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Folder)
                .where(Folder.mailbox_id == alice_mailbox_id, Folder.display_name == "Projects")
            )
            == 0
        )


# --------------------------------------------------------------------------- #
# The distinguished folders cannot be moved or destroyed (a rename is fine)
# --------------------------------------------------------------------------- #


def _state(factory: sessionmaker[Session], address: str, role: SpecialFolder) -> tuple[object, ...]:
    """``(parent_fid, change_number, display_name)``: what a refused change must leave alone."""
    mailbox_id = _mailbox_id(factory, address)
    with session_scope(factory) as session:
        folder = folder_by_role(session, mailbox_id, role)
        assert folder is not None
        return folder.parent_fid, folder.change_number, folder.display_name


def _id_of(message: Element) -> str:
    found = message.find(f".//{_t('FolderId')}")
    assert found is not None and found.get("Id")
    return found.get("Id") or ""


def _problems(factory: sessionmaker[Session], address: str) -> list[str]:
    mailbox_id = _mailbox_id(factory, address)
    with session_scope(factory) as session:
        return folder_set_problems(session, mailbox_id)


@pytest.mark.parametrize(
    "role",
    [
        SpecialFolder.INBOX,
        SpecialFolder.DRAFTS,
        SpecialFolder.DELETED,
        SpecialFolder.CALENDAR,
        SpecialFolder.CONTACTS,
        SpecialFolder.SERVER_FAILURES,  # a provisioned standard folder is as fixed as a default
    ],
)
async def test_move_folder_refuses_a_distinguished_folder(env: Env, role: SpecialFolder) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    (made,) = await alice.create_folder("msgfolderroot", "Archive2")
    before = _state(factory, ALICE, role)
    (message,) = await alice.move_folder(SPEC_BY_ROLE[role].ews_name, to_folder=_id_of(made))
    assert (message.get("ResponseClass"), _code(message)) == (
        "Error",
        "ErrorMoveDistinguishedFolder",
    )
    assert _state(factory, ALICE, role) == before


async def test_the_audit_repro_cannot_lose_the_inbox(env: Env) -> None:
    """MoveFolder(Inbox -> Archive2) then DeleteFolder(Archive2) used to destroy the Inbox for
    good (and inbound delivery with it). Now the first step is refused, so the second only
    deletes the empty folder."""
    factory, client = env
    alice = _as(client, ALICE)
    (made,) = await alice.create_folder("msgfolderroot", "Archive2")
    (moved,) = await alice.move_folder("inbox", to_folder=_id_of(made))
    assert _code(moved) == "ErrorMoveDistinguishedFolder"
    (deleted,) = await alice.delete_folder(_id_of(made), delete_type="HardDelete")
    assert _code(deleted) == "NoError"
    (inbox,) = await alice.get_folder("inbox")
    assert _code(inbox) == "NoError"
    assert _problems(factory, ALICE) == []


async def test_update_folder_renames_a_distinguished_folder(env: Env) -> None:
    """set1-03: Exchange identifies a default folder by role, not name, and macOS Reminders syncs
    its default list's name with UpdateFolder -- so a rename succeeds (it used to be refused as
    ErrorAccessDenied, which made the client fail loudly). The folder keeps its role and place."""
    factory, client = env
    alice = _as(client, ALICE)
    before = _state(factory, ALICE, SpecialFolder.INBOX)
    (got,) = await alice.get_folder("inbox", shape="IdOnly")
    (message,) = await alice.update_folder(_id_of(got), display_name="Archive2")
    assert (message.get("ResponseClass"), _code(message)) == ("Success", "NoError")
    after = _state(factory, ALICE, SpecialFolder.INBOX)
    assert after[0] == before[0] and after[2] == "Archive2"  # same parent, new name
    assert after[1] != before[1]  # a change number was spent: sync reports it
    (still,) = await alice.get_folder("inbox", shape="IdOnly")
    assert _id_of(still) == _id_of(got)  # the role still resolves, to the same folder id
    # Saying the name it already has is no error; a user folder renames freely.
    (same,) = await alice.update_folder(_id_of(got), display_name="Archive2")
    assert _code(same) == "NoError"
    (made,) = await alice.create_folder("msgfolderroot", "Projects")
    (renamed,) = await alice.update_folder(_id_of(made), display_name="Projects 2")
    assert _code(renamed) == "NoError"


def _drafts_under_a_user_folder(factory: sessionmaker[Session]) -> str:
    """The state an earlier build could leave: Drafts moved under a user folder. Returns that
    folder's FolderId."""
    mailbox_id = _mailbox_id(factory, ALICE)
    with session_scope(factory) as session:
        root = folder_by_role(session, mailbox_id, SpecialFolder.ROOT)
        drafts = folder_by_role(session, mailbox_id, SpecialFolder.DRAFTS)
        assert root is not None and drafts is not None
        holder = Folder(
            mailbox_id=mailbox_id,
            fid=9_000,
            parent_fid=root.fid,
            display_name="Holder",
            folder_class="IPF.Note",
            created_cn=9_000,
            change_number=9_000,
        )
        session.add(holder)
        session.flush()
        drafts.parent_fid = holder.fid
        create_item(session, folder=holder, subject="in holder")
    return encode_folder_id(mailbox_id, 9_000)


def _count(factory: sessionmaker[Session], model: type, *conditions: ColumnElement[bool]) -> int:
    with session_scope(factory) as session:
        return session.scalar(select(func.count()).select_from(model).where(*conditions)) or 0


@pytest.mark.parametrize("delete_type", ["HardDelete", "SoftDelete", "MoveToDeletedItems"])
async def test_delete_folder_refuses_a_subtree_holding_a_distinguished_folder(
    env: Env, delete_type: str
) -> None:
    factory, client = env
    holder_id = _drafts_under_a_user_folder(factory)
    _seed(factory, ALICE, SpecialFolder.DRAFTS, "a draft")
    (message,) = await _as(client, ALICE).delete_folder(holder_id, delete_type=delete_type)
    assert (message.get("ResponseClass"), _code(message)) == (
        "Error",
        "ErrorDeleteDistinguishedFolder",
    )
    assert _count(factory, Folder, Folder.fid == 9_000) == 1
    assert _subjects(factory, ALICE, SpecialFolder.DRAFTS) == ["a draft"]


async def test_empty_folder_with_subfolders_refuses_a_distinguished_folder_in_the_subtree(
    env: Env,
) -> None:
    """Refused whole -- the folder's own items are not removed first -- for the folder that holds
    one and for a root over it; without DeleteSubFolders the same folder just empties."""
    factory, client = env
    holder_id = _drafts_under_a_user_folder(factory)
    alice = _as(client, ALICE)
    (refused,) = await alice.empty_folder(holder_id, delete_subfolders=True)
    assert _code(refused) == "ErrorDeleteDistinguishedFolder"
    assert _count(factory, Item, Item.subject == "in holder") == 1
    (refused_root,) = await alice.empty_folder("msgfolderroot", delete_subfolders=True)
    assert _code(refused_root) == "ErrorDeleteDistinguishedFolder"
    (emptied,) = await alice.empty_folder(holder_id, delete_subfolders=False)
    assert _code(emptied) == "NoError"
    assert _count(factory, Item, Item.subject == "in holder") == 0


def test_the_store_itself_will_not_move_or_reclassify_a_distinguished_folder(env: Env) -> None:
    """The store's guard: a distinguished folder never moves and never changes its container
    class; it MAY be renamed (set1-03)."""
    factory, _client = env
    mailbox_id = _mailbox_id(factory, ALICE)
    with session_scope(factory) as session:
        inbox = folder_by_role(session, mailbox_id, SpecialFolder.INBOX)
        drafts = folder_by_role(session, mailbox_id, SpecialFolder.DRAFTS)
        assert inbox is not None and drafts is not None
        with pytest.raises(DistinguishedFolderError):
            move_folder(session, inbox, drafts.fid)
        with pytest.raises(DistinguishedFolderError):
            update_folder(session, inbox, folder_class="IPF.Contact")
        with pytest.raises(DistinguishedFolderError):  # a rename riding along with a re-class
            update_folder(session, inbox, display_name="Elsewhere", folder_class="IPF.Contact")
        assert (inbox.display_name, inbox.folder_class) == ("Inbox", "IPF.Note")  # nothing written
        update_folder(session, inbox, folder_class="IPF.Note")  # not a change
        update_folder(session, inbox, display_name="Elsewhere")
        assert (inbox.display_name, inbox.special_role) == ("Elsewhere", "inbox")


# ... and the guard that makes a mailbox whose default folders got lost detectable


def test_an_intact_mailbox_has_no_folder_set_problems_and_the_audit_is_silent(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    factory, _client = env
    caplog.set_level(logging.INFO, logger="pyexchangeserver.store.provisioning")
    assert _problems(factory, ALICE) == []
    assert audit_folder_sets(factory) == {}
    assert caplog.records == []


def test_a_lost_duplicated_or_displaced_default_folder_is_reported(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    factory, _client = env
    alice_mailbox_id = _mailbox_id(factory, ALICE)
    with session_scope(factory) as session:
        inbox = folder_by_role(session, alice_mailbox_id, SpecialFolder.INBOX)
        drafts = folder_by_role(session, alice_mailbox_id, SpecialFolder.DRAFTS)
        sent = folder_by_role(session, alice_mailbox_id, SpecialFolder.SENT)
        root = folder_by_role(session, alice_mailbox_id, SpecialFolder.ROOT)
        assert inbox and drafts and sent and root
        session.delete(inbox)  # the audit's loss: no Inbox at all
        drafts.parent_fid = sent.fid  # displaced: one DeleteFolder from being lost
        session.add(
            Folder(
                mailbox_id=alice_mailbox_id,
                fid=9_001,
                parent_fid=root.fid,
                display_name="Second Sent",
                folder_class="IPF.Note",
                special_role=SpecialFolder.SENT.value,
                created_cn=9_001,
                change_number=9_001,
            )
        )
    caplog.set_level(logging.ERROR, logger="pyexchangeserver.store.provisioning")
    problems = _problems(factory, ALICE)
    assert "missing the inbox folder" in problems
    assert any("drafts folder" in line and "not under" in line for line in problems)
    assert any("2 folders carry the sent role" in line for line in problems)
    assert _problems(factory, BOB) == []

    report = audit_folder_sets(factory)
    assert list(report) == [ALICE]
    (record,) = caplog.records
    assert record.levelno == logging.ERROR
    assert ALICE in record.getMessage() and "missing the inbox folder" in record.getMessage()


def test_check_folders_prints_the_damage_and_exits_nonzero(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    factory, _client = env
    url = str(factory.kw["bind"].url)  # the test database the fixture built
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    assert admin_main(["check-folders"]) == 0
    assert "every mailbox has its default folders" in capsys.readouterr().out
    alice_mailbox_id = _mailbox_id(factory, ALICE)
    with session_scope(factory) as session:
        inbox = folder_by_role(session, alice_mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        session.delete(inbox)
    assert admin_main(["check-folders"]) == 1
    out = capsys.readouterr().out
    assert ALICE in out and "missing the inbox folder" in out and BOB not in out


def test_the_server_says_so_at_startup_when_a_mailbox_lost_its_inbox(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    factory, _client = env
    url = str(factory.kw["bind"].url)
    alice_mailbox_id = _mailbox_id(factory, ALICE)
    with session_scope(factory) as session:
        inbox = folder_by_role(session, alice_mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        session.delete(inbox)
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    monkeypatch.setattr(server_main.web, "run_app", lambda _app, **_kw: None)
    caplog.set_level(logging.ERROR, logger="pyexchangeserver.store.provisioning")
    assert server_main.main([]) == 0  # damaged data never keeps the other mailboxes down
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and ALICE in errors[0] and "missing the inbox folder" in errors[0]


# --------------------------------------------------------------------------- #
# No two sibling folders share a name (ErrorFolderExists), ignoring case
# --------------------------------------------------------------------------- #


def _names_under(factory: sessionmaker[Session], address: str, role: SpecialFolder) -> list[str]:
    mailbox_id = _mailbox_id(factory, address)
    with session_scope(factory) as session:
        parent = folder_by_role(session, mailbox_id, role)
        assert parent is not None
        return sorted(
            session.scalars(
                select(Folder.display_name).where(
                    Folder.mailbox_id == mailbox_id, Folder.parent_fid == parent.fid
                )
            ).all()
        )


async def test_create_folder_refuses_a_name_a_sibling_has_even_in_another_case(env: Env) -> None:
    """A retried CreateFolder (Mail retries after a timeout) used to leave two."""
    factory, client = env
    alice = _as(client, ALICE)
    (first,) = await alice.create_folder("msgfolderroot", "Archive")
    assert _code(first) == "NoError"
    for again in ("Archive", "archive", "ARCHIVE", "  Archive  "):
        (message,) = await alice.create_folder("msgfolderroot", again)
        assert (message.get("ResponseClass"), _code(message)) == ("Error", "ErrorFolderExists")
    assert _names_under(factory, ALICE, SpecialFolder.ROOT).count("Archive") == 1
    assert [
        n for n in _names_under(factory, ALICE, SpecialFolder.ROOT) if n.lower() == "archive"
    ] == ["Archive"]
    # The same name under another parent, or a name that only looks similar, is fine.
    (elsewhere,) = await alice.create_folder("inbox", "Archive")
    (similar,) = await alice.create_folder("msgfolderroot", "Archive 2")
    assert (_code(elsewhere), _code(similar)) == ("NoError", "NoError")
    # A standard folder's name counts too: nothing else may be called Inbox next to it.
    (inbox_again,) = await alice.create_folder("msgfolderroot", "inbox")
    assert _code(inbox_again) == "ErrorFolderExists"


async def test_create_folder_batch_reports_the_duplicate_per_folder(env: Env) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    response = await alice.call(
        f"<m:CreateFolder><m:ParentFolderId>{_ref('msgfolderroot')}</m:ParentFolderId><m:Folders>"
        "<t:Folder><t:DisplayName>Twin</t:DisplayName></t:Folder>"
        "<t:Folder><t:DisplayName>TWIN</t:DisplayName></t:Folder>"
        "<t:Folder><t:DisplayName>Other</t:DisplayName></t:Folder>"
        "</m:Folders></m:CreateFolder>"
    )
    assert _codes(response, "CreateFolderResponseMessage") == [
        "NoError",
        "ErrorFolderExists",
        "NoError",
    ]


async def test_a_delegate_creating_in_a_shared_folder_meets_the_owners_siblings(env: Env) -> None:
    factory, client = env
    _grant(factory, ALICE, SpecialFolder.INBOX, BOB, "Author")
    (mine,) = await _as(client, ALICE).create_folder("inbox", "Shared")
    assert _code(mine) == "NoError"
    (theirs,) = await _as(client, BOB).create_folder(
        _id_of(await _get_one(client, ALICE)), "SHARED"
    )
    assert _code(theirs) == "ErrorFolderExists"


async def _get_one(client: TestClient, owner: str) -> Element:
    """The owner's Inbox as a GetFolder message (its FolderId is what a delegate is handed)."""
    (message,) = await _as(client, owner).get_folder("inbox", shape="IdOnly")
    return message


async def test_update_folder_refuses_a_rename_onto_a_sibling_but_not_a_case_change(
    env: Env,
) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    (one,) = await alice.create_folder("msgfolderroot", "Alpha")
    (two,) = await alice.create_folder("msgfolderroot", "Beta")
    (moved,) = await alice.create_folder("inbox", "Gamma")
    (onto,) = await alice.update_folder(_id_of(two), display_name="alpha")
    assert (onto.get("ResponseClass"), _code(onto)) == ("Error", "ErrorFolderExists")
    (case_only,) = await alice.update_folder(_id_of(one), display_name="ALPHA")
    assert _code(case_only) == "NoError"
    (other_parent,) = await alice.update_folder(_id_of(moved), display_name="Beta")
    assert _code(other_parent) == "NoError"  # Beta lives under the root, not under Inbox
    assert "ALPHA" in _names_under(factory, ALICE, SpecialFolder.ROOT)
    # A distinguished folder obeys the same sibling rule (set1-03): Drafts cannot become the
    # name Sent Items already has (it used to be refused as ErrorAccessDenied instead).
    (got,) = await alice.get_folder("drafts", shape="IdOnly")
    (inbox_rename,) = await alice.update_folder(_id_of(got), display_name="Sent Items")
    assert (inbox_rename.get("ResponseClass"), _code(inbox_rename)) == (
        "Error",
        "ErrorFolderExists",
    )


async def test_move_folder_and_copy_folder_refuse_a_name_the_destination_has(env: Env) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    (top,) = await alice.create_folder("msgfolderroot", "Reports")
    (inner,) = await alice.create_folder("inbox", "Reports")
    (free,) = await alice.create_folder("inbox", "Unique")
    # Reports (under the root) cannot move into / be copied into Inbox: Inbox has a Reports.
    (move,) = await alice.move_folder(_id_of(top), to_folder="inbox")
    assert (move.get("ResponseClass"), _code(move)) == ("Error", "ErrorFolderExists")
    (copy,) = await alice.copy_folder(_id_of(top), to_folder="inbox")
    assert (copy.get("ResponseClass"), _code(copy)) == ("Error", "ErrorFolderExists")
    # Copying a folder into its own parent would make a twin as well.
    (twin,) = await alice.copy_folder(_id_of(inner), to_folder="inbox")
    assert _code(twin) == "ErrorFolderExists"
    # A free name moves and copies as before; "moving" a folder to where it already is is a no-op.
    (ok_move,) = await alice.move_folder(_id_of(free), to_folder="drafts")
    (ok_copy,) = await alice.copy_folder(_id_of(inner), to_folder="drafts")
    (stay,) = await alice.move_folder(_id_of(inner), to_folder="inbox")
    assert (_code(ok_move), _code(ok_copy), _code(stay)) == ("NoError", "NoError", "NoError")
    assert _names_under(factory, ALICE, SpecialFolder.DRAFTS) == ["Reports", "Unique"]
    assert _names_under(factory, ALICE, SpecialFolder.INBOX) == ["Reports"]
    assert _names_under(factory, ALICE, SpecialFolder.ROOT).count("Reports") == 1


def test_child_folder_named_compares_ignoring_case_and_excludes_the_folder_itself(
    env: Env,
) -> None:
    factory, _client = env
    mailbox_id = _mailbox_id(factory, ALICE)
    with session_scope(factory) as session:
        root = folder_by_role(session, mailbox_id, SpecialFolder.ROOT)
        assert root is not None
        found = child_folder_named(session, mailbox_id, root.fid, "iNbOx")
        assert found is not None and found.special_role == SpecialFolder.INBOX.value
        assert (
            child_folder_named(session, mailbox_id, root.fid, "iNbOx", exclude_fid=found.fid)
            is None
        )
        assert child_folder_named(session, mailbox_id, root.fid, "no such") is None
        assert child_folder_named(session, mailbox_id, found.fid, "Inbox") is None  # other parent


# --------------------------------------------------------------------------- #
# MoveToDeletedItems of something already in Deleted Items deletes it
# --------------------------------------------------------------------------- #


def _item_id_of(factory: sessionmaker[Session], address: str, subject: str) -> str:
    mailbox_id = _mailbox_id(factory, address)
    with session_scope(factory) as session:
        item = session.scalar(
            select(Item).where(Item.mailbox_id == mailbox_id, Item.subject == subject)
        )
        assert item is not None
        return encode_item_id(mailbox_id, item.mid)


async def _delete_item(client: EwsClient, item_id: str, delete_type: str) -> str:
    (message,) = await client.delete_item(item_id, delete_type=delete_type)
    return _code(message)


async def test_delete_item_moves_to_deleted_items_once_then_deletes_for_good(env: Env) -> None:
    factory, client = env
    _seed(factory, ALICE, SpecialFolder.INBOX, "Mail one")
    alice = _as(client, ALICE)
    moved_id = _item_id_of(factory, ALICE, "Mail one")
    assert await _delete_item(alice, moved_id, "MoveToDeletedItems") == "NoError"
    assert _subjects(factory, ALICE, SpecialFolder.INBOX) == []
    assert _subjects(factory, ALICE, SpecialFolder.DELETED) == ["Mail one"]
    # Deleting it again from Deleted Items is permanent (it used to "succeed" and stay).
    again_id = _item_id_of(factory, ALICE, "Mail one")
    assert await _delete_item(alice, again_id, "MoveToDeletedItems") == "NoError"
    assert _subjects(factory, ALICE, SpecialFolder.DELETED) == []
    assert await _delete_item(alice, again_id, "MoveToDeletedItems") == "ErrorItemNotFound"


async def test_delete_item_from_a_folder_beneath_deleted_items_is_permanent_too(env: Env) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    (made,) = await alice.create_folder("deleteditems", "Old stuff")
    mailbox_id = _mailbox_id(factory, ALICE)
    with session_scope(factory) as session:
        nested = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox_id, Folder.display_name == "Old stuff"
            )
        )
        assert nested is not None
        create_item(session, folder=nested, subject="Nested")
    assert made is not None
    assert await _delete_item(
        alice, _item_id_of(factory, ALICE, "Nested"), "MoveToDeletedItems"
    ) == ("NoError")
    assert _count(factory, Item, Item.subject == "Nested") == 0


async def test_empty_folder_move_to_deleted_items_files_other_folders_but_empties_trash(
    env: Env,
) -> None:
    factory, client = env
    _seed(factory, ALICE, SpecialFolder.INBOX, "Inbox mail")
    _seed(factory, ALICE, SpecialFolder.DELETED, "Trash mail")
    alice = _as(client, ALICE)
    assert await _empty(alice, _ref("inbox"), "MoveToDeletedItems") == ["NoError"]
    assert _subjects(factory, ALICE, SpecialFolder.INBOX) == []
    assert _subjects(factory, ALICE, SpecialFolder.DELETED) == ["Inbox mail", "Trash mail"]
    assert await _empty(alice, _ref("deleteditems"), "MoveToDeletedItems") == ["NoError"]
    assert _subjects(factory, ALICE, SpecialFolder.DELETED) == []


async def test_delete_folder_move_to_deleted_items_is_permanent_from_inside_deleted_items(
    env: Env,
) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    (made,) = await alice.create_folder("msgfolderroot", "Projects")
    (deleted,) = await alice.delete_folder(_id_of(made), delete_type="MoveToDeletedItems")
    assert _code(deleted) == "NoError"
    assert _names_under(factory, ALICE, SpecialFolder.DELETED) == ["Projects"]
    # In Deleted Items now: deleting it again removes it (it used to answer NoError and stay).
    (again,) = await alice.delete_folder(_id_of(made), delete_type="MoveToDeletedItems")
    assert _code(again) == "NoError"
    assert _names_under(factory, ALICE, SpecialFolder.DELETED) == []
    (gone,) = await alice.get_folder(_id_of(made))
    assert _code(gone) == "ErrorItemNotFound"  # q1-04

    # A folder nested deeper under Deleted Items is deleted, not hoisted to a direct child.
    (outer,) = await alice.create_folder("deleteditems", "Outer")
    (inner,) = await alice.create_folder(_id_of(outer), "Inner")
    (removed,) = await alice.delete_folder(_id_of(inner), delete_type="MoveToDeletedItems")
    assert _code(removed) == "NoError"
    assert _names_under(factory, ALICE, SpecialFolder.DELETED) == ["Outer"]


async def test_a_delegate_soft_deleting_from_a_shared_folder_lands_in_the_owners_trash(
    env: Env,
) -> None:
    """The caller's own Deleted Items used to be the target, a cross-mailbox move the store
    refuses -- an HTTP 500."""
    factory, client = env
    _grant(factory, ALICE, SpecialFolder.INBOX, BOB, "Author")
    _seed(factory, ALICE, SpecialFolder.INBOX, "Shared mail")
    bob = _as(client, BOB)
    assert await _delete_item(
        bob, _item_id_of(factory, ALICE, "Shared mail"), "MoveToDeletedItems"
    ) == ("NoError")
    assert _subjects(factory, ALICE, SpecialFolder.INBOX) == []
    assert _subjects(factory, ALICE, SpecialFolder.DELETED) == ["Shared mail"]
    assert _subjects(factory, BOB, SpecialFolder.DELETED) == []


# --------------------------------------------------------------------------- #
# SyncFolderItems on a shared folder, the folder-bound SyncState, the window
# --------------------------------------------------------------------------- #


async def _sync_items(
    client: EwsClient,
    ref: str,
    state: str | None = None,
    *,
    ignore: tuple[str, ...] = (),
    window: str = "",
) -> Element:
    """One SyncFolderItems (IdOnly); the ``m:SyncFolderItemsResponseMessage``. ``window`` is the
    NumberOfDays / MaximumCount / MinimumCount elements, spelled in schema order."""
    state_xml = f"<m:SyncState>{state}</m:SyncState>" if state else ""
    ignore_xml = (
        "<m:Ignore>" + "".join(f'<t:ItemId Id="{value}"/>' for value in ignore) + "</m:Ignore>"
        if ignore
        else ""
    )
    response = await client.call(
        "<m:SyncFolderItems><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>"
        f"<m:SyncFolderId>{ref}</m:SyncFolderId>{state_xml}{ignore_xml}"
        f"<m:MaxChangesReturned>100</m:MaxChangesReturned>{window}</m:SyncFolderItems>"
    )
    (message,) = response.findall(
        f"{_m('ResponseMessages')}/{_m('SyncFolderItemsResponseMessage')}"
    )
    return message


def _sync_state_of(message: Element) -> str:
    state = message.find(_m("SyncState"))
    assert state is not None and state.text
    return state.text


def _changes(message: Element) -> list[tuple[str, str]]:
    """``(Create|Update|Delete, ItemId)`` per change."""
    changes = message.find(_m("Changes"))
    assert changes is not None
    result: list[tuple[str, str]] = []
    for child in changes:
        item_id = child.find(f".//{_t('ItemId')}")
        assert item_id is not None
        result.append((child.tag.rsplit("}", 1)[-1], item_id.get("Id") or ""))
    return result


def _owner_of(item_id: str) -> int | None:
    decoded = decode_item_id(item_id)
    return decoded[0] if decoded is not None else None


def _roll_epoch(factory: sessionmaker[Session], address: str) -> None:
    mailbox_id = _mailbox_id(factory, address)
    with session_scope(factory) as session:
        mailbox = session.get(Mailbox, mailbox_id)
        assert mailbox is not None
        roll_sync_epoch(session, mailbox)


async def test_sync_folder_items_on_a_shared_folder_speaks_for_the_owners_mailbox(
    env: Env,
) -> None:
    """Creates, Deletes, the Ignore list and the epoch in the state were the CALLER's mailbox's:
    a Delete carried an id that decodes to bob's own mailbox."""
    factory, client = env
    _grant(factory, ALICE, SpecialFolder.INBOX, BOB, "Reviewer")
    _seed(factory, ALICE, SpecialFolder.INBOX, "One", "Two")
    alice_mailbox_id = _mailbox_id(factory, ALICE)
    bob = _as(client, BOB)
    shared = _ref("inbox", ALICE)

    primed = await _sync_items(bob, shared)
    assert _code(primed) == "NoError"
    created = _changes(primed)
    assert [kind for kind, _ in created] == ["Create", "Create"]
    assert [_owner_of(item_id) for _, item_id in created] == [alice_mailbox_id] * 2
    state = _sync_state_of(primed)

    one_id = _item_id_of(factory, ALICE, "One")
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "One"))
        assert item is not None
        delete_item(session, item)
    deleted = await _sync_items(bob, shared, state)
    assert _changes(deleted) == [("Delete", one_id)]  # alice's id, the very one Create handed out

    # The Ignore list names alice's ids: an ignored item is not reported.
    _seed(factory, ALICE, SpecialFolder.INBOX, "Three", "Four")
    four = _item_id_of(factory, ALICE, "Four")
    after = await _sync_items(bob, shared, _sync_state_of(deleted), ignore=(four,))
    assert [item_id for _, item_id in _changes(after)] == [_item_id_of(factory, ALICE, "Three")]

    # ... and the state is stamped with ALICE's epoch: rolling bob's own changes nothing, rolling
    # alice's makes the state stale (a full prime, not a resume).
    _roll_epoch(factory, BOB)
    still = await _sync_items(bob, shared, _sync_state_of(after))
    assert _changes(still) == []
    _roll_epoch(factory, ALICE)
    reprimed = await _sync_items(bob, shared, _sync_state_of(after))
    assert len(_changes(reprimed)) == 3  # Two, Three, Four minus the deleted One: a full sync


async def test_sync_folder_items_of_a_folder_nobody_may_read_is_sync_folder_not_found(
    env: Env,
) -> None:
    factory, client = env
    bob = _as(client, BOB)
    for ref in (
        _ref("inbox", ALICE),
        '<t:FolderId Id="AAAA"/>',
        _ref("inbox", "nobody@example.com"),
    ):
        assert _code(await _sync_items(bob, ref)) == "ErrorSyncFolderNotFound"
    assert _code(await _sync_items(bob, _ref("inbox"))) == "NoError"  # own: unchanged


async def test_a_sync_state_belongs_to_its_folder(env: Env) -> None:
    factory, client = env
    _seed(factory, ALICE, SpecialFolder.INBOX, "In inbox")
    _seed(factory, ALICE, SpecialFolder.DRAFTS, "In drafts")
    alice = _as(client, ALICE)
    inbox_state = _sync_state_of(await _sync_items(alice, _ref("inbox")))
    drafts_state = _sync_state_of(await _sync_items(alice, _ref("drafts")))
    assert inbox_state != drafts_state
    # Each resumes against its own folder ...
    assert _code(await _sync_items(alice, _ref("inbox"), inbox_state)) == "NoError"
    assert _code(await _sync_items(alice, _ref("drafts"), drafts_state)) == "NoError"
    # ... and is refused by another, instead of silently skipping that folder's older items.
    assert (
        _code(await _sync_items(alice, _ref("drafts"), inbox_state)) == "ErrorInvalidSyncStateData"
    )
    assert (
        _code(await _sync_items(alice, _ref("inbox"), drafts_state)) == "ErrorInvalidSyncStateData"
    )


def test_the_item_sync_state_codec() -> None:
    bound = encode_item_sync_state("epoch", 7, 12)
    assert decode_item_sync_state(bound, "epoch", 12) == SyncStateDecode(SyncStateKind.RESUME, 7)
    assert decode_item_sync_state(bound, "epoch", 13).kind is SyncStateKind.INVALID
    assert decode_item_sync_state(bound, "other", 13).kind is SyncStateKind.PRIME  # stale epoch
    assert decode_item_sync_state(None, "epoch", 12).kind is SyncStateKind.PRIME
    assert decode_item_sync_state("", "epoch", 12).kind is SyncStateKind.PRIME
    # The unbound token an earlier build issued still resumes for any folder (no client resyncs).
    legacy = encode_sync_state("epoch", 9)
    assert decode_item_sync_state(legacy, "epoch", 12) == SyncStateDecode(SyncStateKind.RESUME, 9)
    assert decode_item_sync_state(legacy, "other", 12).kind is SyncStateKind.PRIME
    # Garbage -- including the Interop suite's "H4sIAAA==" -- is invalid, never a reprime.
    for junk in (
        "H4sIAAA==",
        "!!!",
        base64.urlsafe_b64encode(b"i1.epoch.x.12").decode(),
        base64.urlsafe_b64encode(b"i1.epoch.5").decode(),
        base64.urlsafe_b64encode(b"i1.epoch.-1.12").decode(),
        base64.urlsafe_b64encode(b"zz.epoch.1.12").decode(),
    ):
        assert decode_item_sync_state(junk, "epoch", 12).kind is SyncStateKind.INVALID, junk


def _seed_dated(
    factory: sessionmaker[Session], address: str, role: SpecialFolder, days_ago: dict[str, int]
) -> None:
    mailbox_id = _mailbox_id(factory, address)
    with session_scope(factory) as session:
        folder = folder_by_role(session, mailbox_id, role)
        assert folder is not None
        for subject, age in days_ago.items():
            create_item(
                session,
                folder=folder,
                subject=subject,
                date_received=datetime.now(UTC) - timedelta(days=age, hours=1),
            )


def _created_subjects(factory: sessionmaker[Session], address: str, message: Element) -> list[str]:
    by_id = {
        _item_id_of(factory, address, subject): subject
        for subject in _subjects(factory, address, SpecialFolder.INBOX)
    }
    return sorted(by_id[item_id] for kind, item_id in _changes(message) if kind == "Create")


async def test_sync_folder_items_honours_the_number_of_days_window(env: Env) -> None:
    factory, client = env
    _seed_dated(factory, ALICE, SpecialFolder.INBOX, {"today": 0, "week-old": 6, "ancient": 90})
    alice = _as(client, ALICE)
    ref = _ref("inbox")
    window = "<m:NumberOfDays>30</m:NumberOfDays>"
    assert _created_subjects(factory, ALICE, await _sync_items(alice, ref, window=window)) == [
        "today",
        "week-old",
    ]
    window = "<m:NumberOfDays>3</m:NumberOfDays>"
    assert _created_subjects(factory, ALICE, await _sync_items(alice, ref, window=window)) == [
        "today"
    ]
    # No window: everything. 0 is "no such limit", not "nothing".
    for window in ("", "<m:NumberOfDays>0</m:NumberOfDays>"):
        got = _created_subjects(factory, ALICE, await _sync_items(alice, ref, window=window))
        assert got == ["ancient", "today", "week-old"]


async def test_sync_folder_items_honours_maximum_and_minimum_count(env: Env) -> None:
    factory, client = env
    _seed_dated(
        factory,
        ALICE,
        SpecialFolder.INBOX,
        {"newest": 0, "second": 1, "third": 2, "fourth": 40, "fifth": 80},
    )
    alice = _as(client, ALICE)
    ref = _ref("inbox")

    async def subjects(window: str) -> list[str]:
        return _created_subjects(factory, ALICE, await _sync_items(alice, ref, window=window))

    # MaximumCount: at most that many of the most recently received.
    assert await subjects("<m:MaximumCount>2</m:MaximumCount>") == ["newest", "second"]
    # MinimumCount: at least that many of the latest, even outside NumberOfDays.
    assert await subjects("<m:NumberOfDays>10</m:NumberOfDays>") == ["newest", "second", "third"]
    assert await subjects(
        "<m:NumberOfDays>10</m:NumberOfDays><m:MinimumCount>4</m:MinimumCount>"
    ) == ["fourth", "newest", "second", "third"]
    # MaximumCount caps the union.
    assert await subjects(
        "<m:NumberOfDays>10</m:NumberOfDays><m:MaximumCount>2</m:MaximumCount>"
        "<m:MinimumCount>4</m:MinimumCount>"
    ) == ["newest", "second"]


async def test_the_window_filters_what_is_reported_not_deletes(env: Env) -> None:
    factory, client = env
    _seed_dated(factory, ALICE, SpecialFolder.INBOX, {"keep": 0, "old": 90})
    alice = _as(client, ALICE)
    ref = _ref("inbox")
    window = "<m:NumberOfDays>5</m:NumberOfDays>"
    state = _sync_state_of(await _sync_items(alice, ref, window=window))
    old_id = _item_id_of(factory, ALICE, "old")
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "old"))
        assert item is not None
        delete_item(session, item)
    deleted = await _sync_items(alice, ref, state, window=window)
    assert _changes(deleted) == [("Delete", old_id)]  # a Delete of something never sent is a no-op


@pytest.mark.parametrize(
    "window",
    [
        "<m:NumberOfDays>-1</m:NumberOfDays>",
        "<m:NumberOfDays>abc</m:NumberOfDays>",
        "<m:MaximumCount>-5</m:MaximumCount>",
        "<m:MinimumCount>1.5</m:MinimumCount>",
    ],
)
async def test_a_window_value_that_is_not_a_whole_number_is_refused(env: Env, window: str) -> None:
    factory, client = env
    assert _code(await _sync_items(_as(client, ALICE), _ref("inbox"), window=window)) == (
        "ErrorInvalidArgument"
    )


# --------------------------------------------------------------------------- #
# The folder property surface
# --------------------------------------------------------------------------- #


async def _get_with(
    client: EwsClient, name: str, *, shape: str = "IdOnly", uris: str = ""
) -> Element:
    """GetFolder ``name`` with ``uris`` (FieldURI / ExtendedFieldURI elements) as the extras;
    the single ``t:*Folder`` element (the response is XSD-checked by the suite hook)."""
    additional = f"<t:AdditionalProperties>{uris}</t:AdditionalProperties>" if uris else ""
    response = await client.call(
        f"<m:GetFolder><m:FolderShape><t:BaseShape>{shape}</t:BaseShape>{additional}"
        f"</m:FolderShape><m:FolderIds>{_ref(name)}</m:FolderIds></m:GetFolder>"
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetFolderResponseMessage')}")
    assert _code(message) == "NoError", _code(message)
    folders = message.find(_m("Folders"))
    assert folders is not None and len(folders) == 1
    return folders[0]


def _text_of(folder: Element, local: str) -> str | None:
    node = folder.find(_t(local))
    return node.text if node is not None else None


def _seed_classes(factory: sessionmaker[Session], role: SpecialFolder, *classes: str) -> None:
    mailbox_id = _mailbox_id(factory, ALICE)
    with session_scope(factory) as session:
        folder = folder_by_role(session, mailbox_id, role)
        assert folder is not None
        for index, message_class in enumerate(classes):
            create_item(
                session,
                folder=folder,
                subject=f"{message_class}-{index}",
                message_class=message_class,
            )


async def test_unread_count_counts_mail_not_drafts_or_pim_items(env: Env) -> None:
    """A saved draft and a Note both counted as unread (the store defaults a new item to unread)."""
    factory, client = env
    alice = _as(client, ALICE)
    _seed_classes(
        factory, SpecialFolder.INBOX, "IPM.Note", "IPM.Note", "IPM.Schedule.Meeting.Request"
    )
    _seed_classes(factory, SpecialFolder.DRAFTS, "IPM.Note", "IPM.Note")
    _seed_classes(factory, SpecialFolder.OUTBOX, "IPM.Note")
    _seed_classes(factory, SpecialFolder.NOTES, "IPM.StickyNote")
    _seed_classes(factory, SpecialFolder.CONTACTS, "IPM.Contact", "IPM.DistList")
    _seed_classes(factory, SpecialFolder.TASKS, "IPM.Task")
    _seed_classes(factory, SpecialFolder.CALENDAR, "IPM.Appointment")
    expected = {
        "inbox": ("3", "3"),  # mail and a meeting request are unread mail
        "drafts": ("2", "0"),
        "outbox": ("1", "0"),
        "notes": ("1", "0"),
        "tasks": ("1", "0"),
    }
    for name, counts in expected.items():
        folder = await _get_with(alice, name, shape="Default")
        assert (_text_of(folder, "TotalCount"), _text_of(folder, "UnreadCount")) == counts, name
    # Reading mail takes it out of the count, as ever.
    alice_mailbox_id = _mailbox_id(factory, ALICE)
    with session_scope(factory) as session:
        inbox = folder_by_role(session, alice_mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        for item in session.scalars(select(Item).where(Item.folder_id == inbox.id)):
            item.is_read = True
    assert _text_of(await _get_with(alice, "inbox", shape="Default"), "UnreadCount") == "0"


async def test_the_distinguished_folder_id_is_served_on_request(env: Env) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    uri = '<t:FieldURI FieldURI="folder:DistinguishedFolderId"/>'
    for name in ("inbox", "deleteditems", "calendar", "msgfolderroot", "root", "journal"):
        folder = await _get_with(alice, name, uris=uri)
        assert _text_of(folder, "DistinguishedFolderId") == name, name
    (made,) = await alice.create_folder("inbox", "Mine")
    mine = await alice.call(
        "<m:GetFolder><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape><t:AdditionalProperties>"
        f"{uri}</t:AdditionalProperties></m:FolderShape><m:FolderIds>"
        f'<t:FolderId Id="{_id_of(made)}"/></m:FolderIds></m:GetFolder>'
    )
    assert mine.find(f".//{_t('DistinguishedFolderId')}") is None  # a user folder has none
    # Only on request: the default shape is unchanged.
    plain = await _get_with(alice, "inbox", shape="AllProperties")
    assert plain.find(_t("DistinguishedFolderId")) is None


async def test_the_tail_of_each_folder_type_in_its_schema_order(env: Env) -> None:
    """SharingEffectiveRights on Calendar/Contacts, PermissionSet on Contacts/Tasks/Folder,
    UnreadCount on Tasks as well as the generic Folder -- each only where its type has it (the
    suite hook XSD-validates every answer, so a misplaced element would fail it)."""
    factory, client = env
    alice = _as(client, ALICE)
    sharing = '<t:FieldURI FieldURI="folder:SharingEffectiveRights"/>'
    permissions = '<t:FieldURI FieldURI="folder:PermissionSet"/>'
    unread = '<t:FieldURI FieldURI="folder:UnreadCount"/>'
    distinguished = '<t:FieldURI FieldURI="folder:DistinguishedFolderId"/>'
    everything = (
        sharing
        + permissions
        + unread
        + distinguished
        + ('<t:FieldURI FieldURI="folder:EffectiveRights"/>')
    )

    def tail(folder: Element) -> list[str]:
        names = [child.tag.rsplit("}", 1)[-1] for child in folder]
        return names[names.index("DistinguishedFolderId") :]

    calendar = await _get_with(alice, "calendar", uris=everything)
    assert tail(calendar) == ["DistinguishedFolderId", "SharingEffectiveRights"]
    assert _text_of(calendar, "SharingEffectiveRights") == "FullDetails"
    contacts = await _get_with(alice, "contacts", uris=everything)
    assert tail(contacts) == ["DistinguishedFolderId", "SharingEffectiveRights", "PermissionSet"]
    tasks = await _get_with(alice, "tasks", uris=everything)
    assert tail(tasks) == ["DistinguishedFolderId", "PermissionSet", "UnreadCount"]
    inbox = await _get_with(alice, "inbox", uris=everything)
    assert tail(inbox) == ["DistinguishedFolderId", "PermissionSet", "UnreadCount"]
    # The Tasks folder carries UnreadCount in the Default shape, like any FolderType.
    assert _text_of(await _get_with(alice, "tasks", shape="Default"), "UnreadCount") == "0"
    # Calendar and Contacts have none (their types do not have the element).
    assert (await _get_with(alice, "contacts", uris=unread)).find(_t("UnreadCount")) is None


async def test_the_uris_naming_properties_no_folder_here_has_are_accepted_and_unanswered(
    env: Env,
) -> None:
    factory, client = env
    uris = "".join(
        f'<t:FieldURI FieldURI="folder:{name}"/>'
        for name in (
            "ManagedFolderInformation",
            "PolicyTag",
            "ArchiveTag",
            "ReplicaList",
            "SearchParameters",
        )
    )
    folder = await _get_with(_as(client, ALICE), "inbox", uris=uris)
    assert [child.tag.rsplit("}", 1)[-1] for child in folder] == ["FolderId"]


async def test_folder_extended_properties_the_server_can_answer(env: Env) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    _seed_classes(factory, SpecialFolder.INBOX, "IPM.Note", "IPM.Note")
    await alice.create_folder("inbox", "Child")

    def uri(tag: str, kind: str) -> str:
        return f'<t:ExtendedFieldURI PropertyTag="{tag}" PropertyType="{kind}"/>'

    asked = [
        ("0x3001", "String", "Inbox"),
        ("0x3613", "String", "IPF.Note"),
        ("0x3601", "Integer", "1"),
        ("0x3602", "Integer", "2"),
        ("0x3603", "Integer", "2"),
        ("0x360a", "Boolean", "true"),
    ]
    folder = await _get_with(alice, "inbox", uris="".join(uri(t, k) for t, k, _ in asked))
    answers = set()
    for prop in folder.findall(_t("ExtendedProperty")):
        field = prop.find(_t("ExtendedFieldURI"))
        assert field is not None
        answers.add((field.get("PropertyTag"), prop.findtext(_t("Value"))))
    assert answers == {(tag, value) for tag, _, value in asked}
    # The roots are folder type 0; a folder with no subfolders says so; one with no class has no
    # PidTagContainerClass to answer.
    root = await _get_with(alice, "root", uris=uri("0x3601", "Integer"))
    assert root.findtext(f"{_t('ExtendedProperty')}/{_t('Value')}") == "0"
    leaf = await _get_with(alice, "drafts", uris=uri("0x360a", "Boolean"))
    assert leaf.findtext(f"{_t('ExtendedProperty')}/{_t('Value')}") == "false"
    no_class = await _get_with(alice, "msgfolderroot", uris=uri("0x3613", "String"))
    assert no_class.find(_t("ExtendedProperty")) is None


async def test_every_distinguished_name_is_a_valid_distinguished_folder_id_value(env: Env) -> None:
    """The element is an enum in the schema: each name the server can answer must be a member
    (the suite's XSD hook validates every response below)."""
    factory, client = env
    alice = _as(client, ALICE)
    uri = '<t:FieldURI FieldURI="folder:DistinguishedFolderId"/>'
    for name in sorted(DISTINGUISHED_ROLE_BY_NAME):
        folder = await _get_with(alice, name, uris=uri)
        assert _text_of(folder, "DistinguishedFolderId") == name, name


# --------------------------------------------------------------------------- #
# FindFolder: SoftDeleted, Restriction, paging
# --------------------------------------------------------------------------- #


async def _find_folder(
    client: EwsClient,
    *,
    parent: str = "msgfolderroot",
    traversal: str = "Deep",
    restriction: str = "",
    view: str = "",
) -> Element:
    """FindFolder; the response message (Default shape). ``view`` goes before ``restriction`` as
    the schema's xs:choice / Restriction order has it."""
    response = await client.call(
        f'<m:FindFolder Traversal="{traversal}"><m:FolderShape><t:BaseShape>Default</t:BaseShape>'
        f"</m:FolderShape>{view}{restriction}"
        f"<m:ParentFolderIds>{_ref(parent)}</m:ParentFolderIds></m:FindFolder>"
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('FindFolderResponseMessage')}")
    return message


def _found(message: Element) -> list[str]:
    return [n.text or "" for n in message.iter(_t("DisplayName"))]


def _root(message: Element) -> Element:
    root = message.find(_m("RootFolder"))
    assert root is not None
    return root


def _is_equal(uri: str, value: str) -> str:
    return (
        f'<m:Restriction><t:IsEqualTo><t:FieldURI FieldURI="{uri}"/>'
        f'<t:FieldURIOrConstant><t:Constant Value="{value}"/></t:FieldURIOrConstant>'
        "</t:IsEqualTo></m:Restriction>"
    )


async def test_find_folder_soft_deleted_traversal_is_an_empty_success(env: Env) -> None:
    """SoftDeleted is a valid traversal and there is no dumpster: nothing, not an error."""
    factory, client = env
    alice = _as(client, ALICE)
    message = await _find_folder(alice, traversal="SoftDeleted")
    assert (message.get("ResponseClass"), _code(message)) == ("Success", "NoError")
    root = _root(message)
    assert (root.get("TotalItemsInView"), root.get("IncludesLastItemInRange")) == ("0", "true")
    assert _found(message) == []
    # ... but the parent must still exist, and an unknown traversal is still refused.
    missing = await alice.call(
        '<m:FindFolder Traversal="SoftDeleted"><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape>'
        '</m:FolderShape><m:ParentFolderIds><t:FolderId Id="AAAA"/></m:ParentFolderIds>'
        "</m:FindFolder>"
    )
    # ("AAAA" is not an id of this server at all: ErrorInvalidIdMalformed, which this test had as
    # ErrorFolderNotFound -- a well-formed id of a folder that is gone stays ErrorFolderNotFound.)
    assert _codes(missing, "FindFolderResponseMessage") == ["ErrorInvalidIdMalformed"]
    bad = await _find_folder(alice, traversal="Sideways")
    assert _code(bad) == "ErrorInvalidArgument"


async def test_find_folder_restriction_returns_only_the_matches(env: Env) -> None:
    """The audit repro: Deep + IsEqualTo DisplayName "Inbox" returned all 15 folders."""
    factory, client = env
    alice = _as(client, ALICE)
    await alice.create_folder("inbox", "Receipts 2026")
    await alice.create_folder("drafts", "receipts old")
    matched = await _find_folder(alice, restriction=_is_equal("folder:DisplayName", "inbox"))
    assert _found(matched) == ["Inbox"]  # ignoring case, as the store compares names
    assert _root(matched).get("TotalItemsInView") == "1"
    contains = await _find_folder(
        alice,
        restriction=(
            '<m:Restriction><t:Contains ContainmentMode="Prefixed" '
            'ContainmentComparison="IgnoreCase"><t:FieldURI FieldURI="folder:DisplayName"/>'
            '<t:Constant Value="RECEIPTS"/></t:Contains></m:Restriction>'
        ),
    )
    assert sorted(_found(contains)) == ["Receipts 2026", "receipts old"]
    by_class = await _find_folder(
        alice, restriction=_is_equal("folder:FolderClass", "IPF.Appointment")
    )
    assert _found(by_class) == ["Calendar"]
    nothing = await _find_folder(alice, restriction=_is_equal("folder:DisplayName", "No Such"))
    assert (_found(nothing), _root(nothing).get("TotalItemsInView")) == ([], "0")


async def test_find_folder_restriction_combinations_and_properties(env: Env) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    _seed(factory, ALICE, SpecialFolder.INBOX, "a", "b", "c")
    await alice.create_folder("inbox", "Child")

    def expr(inner: str) -> str:
        return f"<m:Restriction>{inner}</m:Restriction>"

    name = '<t:FieldURI FieldURI="folder:DisplayName"/>'
    const = lambda v: f'<t:FieldURIOrConstant><t:Constant Value="{v}"/></t:FieldURIOrConstant>'  # noqa: E731
    count = '<t:FieldURI FieldURI="folder:TotalCount"/>'

    # And / Or / Not
    both = expr(
        f"<t:And><t:IsEqualTo>{name}{const('Inbox')}</t:IsEqualTo>"
        f"<t:IsGreaterThan>{count}{const('2')}</t:IsGreaterThan></t:And>"
    )
    assert _found(await _find_folder(alice, restriction=both)) == ["Inbox"]
    either = expr(
        f"<t:Or><t:IsEqualTo>{name}{const('Drafts')}</t:IsEqualTo>"
        f"<t:IsEqualTo>{name}{const('Sent Items')}</t:IsEqualTo></t:Or>"
    )
    assert sorted(_found(await _find_folder(alice, restriction=either))) == [
        "Drafts",
        "Sent Items",
    ]
    inverse = expr(f"<t:Not><t:IsGreaterThan>{count}{const('0')}</t:IsGreaterThan></t:Not>")
    empty = _found(await _find_folder(alice, restriction=inverse))
    assert "Inbox" not in empty and "Drafts" in empty
    # A number compares as a number; IsNotEqualTo; a property against another property.
    ge = expr(f"<t:IsGreaterThanOrEqualTo>{count}{const('3')}</t:IsGreaterThanOrEqualTo>")
    assert _found(await _find_folder(alice, restriction=ge)) == ["Inbox"]
    ne = expr(f"<t:IsNotEqualTo>{name}{const('Inbox')}</t:IsNotEqualTo>")
    assert "Inbox" not in _found(await _find_folder(alice, restriction=ne))
    same = expr(
        f"<t:IsEqualTo>{name}<t:FieldURIOrConstant>"
        '<t:FieldURI FieldURI="folder:DisplayName"/></t:FieldURIOrConstant></t:IsEqualTo>'
    )
    assert len(_found(await _find_folder(alice, restriction=same))) > 10  # every folder
    # Exists, and a property no folder has (never equal, never existing).
    exists = expr('<t:Exists><t:FieldURI FieldURI="folder:DistinguishedFolderId"/></t:Exists>')
    found = _found(await _find_folder(alice, restriction=exists))
    assert "Inbox" in found and "Child" not in found
    absent = expr('<t:Exists><t:FieldURI FieldURI="item:Subject"/></t:Exists>')
    assert _found(await _find_folder(alice, restriction=absent)) == []
    # The hidden flag (PidTagAttributeHidden) -- the documented way to list hidden folders.
    hidden = expr(
        '<t:IsEqualTo><t:ExtendedFieldURI PropertyTag="0x10f4" PropertyType="Boolean"/>'
        '<t:FieldURIOrConstant><t:Constant Value="true"/></t:FieldURIOrConstant></t:IsEqualTo>'
    )
    hidden_names = _found(await _find_folder(alice, parent="root", restriction=hidden))
    assert "Recoverable Items" in hidden_names and "Inbox" not in hidden_names
    # A folder's parent, by FolderId.
    (got,) = await alice.get_folder("inbox", shape="IdOnly")
    inbox_id = _id_of(got)
    under = expr(
        f'<t:IsEqualTo><t:FieldURI FieldURI="folder:ParentFolderId"/>{const(inbox_id)}'
        "</t:IsEqualTo>"
    )
    assert _found(await _find_folder(alice, restriction=under)) == ["Child"]


async def test_find_folder_restriction_errors(env: Env) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    wrong_type = _is_equal("folder:TotalCount", "many")
    assert (
        _code(await _find_folder(alice, restriction=wrong_type)) == "ErrorInvalidValueForProperty"
    )
    unknown = "<m:Restriction><t:Frobnicate/></m:Restriction>"
    assert _code(await _find_folder(alice, restriction=unknown)) == "ErrorInvalidArgument"
    two = "<m:Restriction><t:And/></m:Restriction>"
    assert _code(await _find_folder(alice, restriction=two)) == "ErrorInvalidArgument"
    leaf = '<t:Exists><t:FieldURI FieldURI="folder:DisplayName"/></t:Exists>'
    huge = f"<m:Restriction><t:Or>{leaf * 300}</t:Or></m:Restriction>"
    assert _code(await _find_folder(alice, restriction=huge)) == "ErrorRestrictionTooLong"


def _view(**attrs: object) -> str:
    return "<m:IndexedPageFolderView " + " ".join(f'{k}="{v}"' for k, v in attrs.items()) + "/>"


def _fractional(**attrs: object) -> str:
    return "<m:FractionalPageFolderView " + " ".join(f'{k}="{v}"' for k, v in attrs.items()) + "/>"


async def test_find_folder_indexed_paging(env: Env) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    everything = await _find_folder(alice)
    names = _found(everything)
    total = len(names)
    assert total > 6 and _root(everything).get("IndexedPagingOffset") is None

    first = await _find_folder(
        alice, view=_view(MaxEntriesReturned=3, Offset=0, BasePoint="Beginning")
    )
    root = _root(first)
    assert _found(first) == names[:3]
    assert (root.get("TotalItemsInView"), root.get("IncludesLastItemInRange")) == (
        str(total),
        "false",
    )
    assert root.get("IndexedPagingOffset") == "3"
    second = await _find_folder(
        alice, view=_view(MaxEntriesReturned=3, Offset=3, BasePoint="Beginning")
    )
    assert _found(second) == names[3:6] and _root(second).get("IndexedPagingOffset") == "6"
    last = await _find_folder(
        alice, view=_view(MaxEntriesReturned=total, Offset=total - 2, BasePoint="Beginning")
    )
    assert _found(last) == names[total - 2 :]
    assert _root(last).get("IncludesLastItemInRange") == "true"
    # From the End: the page ends `Offset` entries before the last one, in ascending order.
    tail = await _find_folder(alice, view=_view(MaxEntriesReturned=2, Offset=1, BasePoint="End"))
    assert _found(tail) == names[total - 3 : total - 1]
    assert _root(tail).get("IncludesLastItemInRange") == "false"
    head = await _find_folder(alice, view=_view(MaxEntriesReturned=100, Offset=0, BasePoint="End"))
    assert _found(head) == names and _root(head).get("IncludesLastItemInRange") == "true"
    # Past the end: empty, and the last page.
    beyond = await _find_folder(
        alice, view=_view(MaxEntriesReturned=3, Offset=total + 5, BasePoint="Beginning")
    )
    assert _found(beyond) == [] and _root(beyond).get("IncludesLastItemInRange") == "true"


async def test_find_folder_fractional_paging(env: Env) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    names = _found(await _find_folder(alice))
    total = len(names)
    half = await _find_folder(
        alice, view=_fractional(Numerator=1, Denominator=2, MaxEntriesReturned=3)
    )
    start = total * 1 // 2
    root = _root(half)
    assert _found(half) == names[start : start + 3]
    assert (root.get("NumeratorOffset"), root.get("AbsoluteDenominator")) == (
        str(start + 3),
        str(total),
    )
    assert root.get("TotalItemsInView") == str(total)
    # The server's own answer is the next request: it continues where this page stopped.
    nxt = await _find_folder(
        alice,
        view=_fractional(
            Numerator=root.get("NumeratorOffset"),
            Denominator=root.get("AbsoluteDenominator"),
            MaxEntriesReturned=2,
        ),
    )
    assert _found(nxt) == names[start + 3 : start + 5]
    whole = await _find_folder(alice, view=_fractional(Numerator=0, Denominator=4))
    assert _found(whole) == names and _root(whole).get("IncludesLastItemInRange") == "true"
    at_end = await _find_folder(
        alice, view=_fractional(Numerator=3, Denominator=3, MaxEntriesReturned=2)
    )
    assert _found(at_end) == [] and _root(at_end).get("IncludesLastItemInRange") == "true"


@pytest.mark.parametrize(
    ("view", "code"),
    [
        (_view(MaxEntriesReturned=0, Offset=0, BasePoint="Beginning"), "ErrorInvalidPagingMaxRows"),
        (
            _view(MaxEntriesReturned="x", Offset=0, BasePoint="Beginning"),
            "ErrorInvalidPagingMaxRows",
        ),
        (
            _view(MaxEntriesReturned=5, Offset=-1, BasePoint="Beginning"),
            "ErrorInvalidIndexedPagingParameters",
        ),
        (
            _view(MaxEntriesReturned=5, Offset="q", BasePoint="Beginning"),
            "ErrorInvalidIndexedPagingParameters",
        ),
        (
            _view(MaxEntriesReturned=5, Offset=0, BasePoint="Middle"),
            "ErrorInvalidIndexedPagingParameters",
        ),
        (_fractional(Numerator=3, Denominator=2), "ErrorInvalidFractionalPagingParameters"),
        (_fractional(Numerator=-1, Denominator=2), "ErrorInvalidFractionalPagingParameters"),
        (_fractional(Numerator=0, Denominator=0), "ErrorInvalidFractionalPagingParameters"),
        (_fractional(Numerator=1), "ErrorInvalidFractionalPagingParameters"),
        (
            _fractional(Numerator=0, Denominator=2, MaxEntriesReturned=0),
            "ErrorInvalidPagingMaxRows",
        ),
        (
            _view(Offset=0, BasePoint="Beginning") + _fractional(Numerator=0, Denominator=1),
            "ErrorInvalidArgument",
        ),
    ],
)
async def test_find_folder_refuses_an_unusable_paging_view(env: Env, view: str, code: str) -> None:
    factory, client = env
    assert _code(await _find_folder(_as(client, ALICE), view=view)) == code


async def test_find_folder_pages_the_restricted_result(env: Env) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    for index in range(5):
        await alice.create_folder("inbox", f"Month {index}")
    restriction = (
        '<m:Restriction><t:Contains ContainmentMode="Prefixed"><t:FieldURI '
        'FieldURI="folder:DisplayName"/><t:Constant Value="Month"/></t:Contains></m:Restriction>'
    )
    page = await _find_folder(
        alice,
        restriction=restriction,
        view=_view(MaxEntriesReturned=2, Offset=2, BasePoint="Beginning"),
    )
    root = _root(page)
    assert _found(page) == ["Month 2", "Month 3"]
    assert (root.get("TotalItemsInView"), root.get("IncludesLastItemInRange")) == ("5", "false")


async def test_find_folder_restriction_compares_identifiers_exactly(env: Env) -> None:
    """Names compare ignoring case, FolderIds and EntryIds (opaque base64) do not."""
    factory, client = env
    alice = _as(client, ALICE)
    await alice.create_folder("inbox", "Child")
    (got,) = await alice.get_folder("inbox", shape="IdOnly")
    inbox_id = _id_of(got)
    assert inbox_id != inbox_id.swapcase()

    def parent_is(value: str) -> str:
        return _is_equal("folder:ParentFolderId", value)

    assert _found(await _find_folder(alice, restriction=parent_is(inbox_id))) == ["Child"]
    assert _found(await _find_folder(alice, restriction=parent_is(inbox_id.swapcase()))) == []


# --------------------------------------------------------------------------- #
# CreateFolder and the body's DistinguishedFolderId / ExtendedProperty
# --------------------------------------------------------------------------- #


async def _create_raw(client: EwsClient, folder_xml: str, parent: str = "msgfolderroot") -> Element:
    response = await client.call(
        f"<m:CreateFolder><m:ParentFolderId>{_ref(parent)}</m:ParentFolderId>"
        f"<m:Folders>{folder_xml}</m:Folders></m:CreateFolder>"
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateFolderResponseMessage')}")
    return message


async def test_create_folder_naming_an_existing_distinguished_folder_is_folder_exists(
    env: Env,
) -> None:
    """The audit's duplicate "standard" folder: the body named conversationhistory, the server
    made a second folder with that name beside the real one."""
    factory, client = env
    alice = _as(client, ALICE)
    await alice.get_folder("conversationhistory", shape="IdOnly")  # the owner's first ask makes it
    before = _count(
        factory, Folder, Folder.special_role == SpecialFolder.CONVERSATION_HISTORY.value
    )
    message = await _create_raw(
        alice,
        "<t:Folder><t:DisplayName>Conversation History</t:DisplayName>"
        "<t:DistinguishedFolderId>conversationhistory</t:DistinguishedFolderId></t:Folder>",
    )
    assert (message.get("ResponseClass"), _code(message)) == ("Error", "ErrorFolderExists")
    assert before == 1
    assert _count(factory, Folder, Folder.display_name == "Conversation History") == 1
    # The provisioned Recoverable Items root exists too.
    recoverable = await _create_raw(
        alice,
        "<t:Folder><t:DisplayName>Recoverable Items 2</t:DisplayName>"
        "<t:DistinguishedFolderId>recoverableitemsroot</t:DistinguishedFolderId></t:Folder>",
    )
    assert _code(recoverable) == "ErrorFolderExists"


async def test_create_folder_makes_a_missing_distinguished_folder_with_its_role(env: Env) -> None:
    """Create-if-missing, as Skype does it: the folder is made AND is the distinguished one."""
    factory, client = env
    alice = _as(client, ALICE)
    assert _count(factory, Folder, Folder.special_role == SpecialFolder.ADMIN_AUDIT_LOGS.value) == 0
    message = await _create_raw(
        alice,
        "<t:Folder><t:DisplayName>AdminAuditLogs</t:DisplayName>"
        "<t:DistinguishedFolderId>adminauditlogs</t:DistinguishedFolderId></t:Folder>",
    )
    assert _code(message) == "NoError"
    assert _count(factory, Folder, Folder.special_role == SpecialFolder.ADMIN_AUDIT_LOGS.value) == 1
    # It now resolves by name (and a second create is "exists").
    (got,) = await alice.get_folder("adminauditlogs", shape="IdOnly")
    assert _code(got) == "NoError"
    again = await _create_raw(
        alice,
        "<t:Folder><t:DisplayName>AdminAuditLogs</t:DisplayName>"
        "<t:DistinguishedFolderId>adminauditlogs</t:DistinguishedFolderId></t:Folder>",
    )
    assert _code(again) == "ErrorFolderExists"


@pytest.mark.parametrize("name", ["inbox", "recipientcache", "voicemail", "nonsense", ""])
async def test_create_folder_refuses_a_body_name_it_cannot_make(env: Env, name: str) -> None:
    """Only conversationhistory / adminauditlogs / recoverableitemsroot may be named in a body
    ([MS-OXWSFOLD] 2.2.4.5); the audit's silent "ordinary folder called Inbox" is gone."""
    factory, client = env
    before = _count(factory, Folder, Folder.mailbox_id == _mailbox_id(factory, ALICE))
    message = await _create_raw(
        _as(client, ALICE),
        "<t:Folder><t:DisplayName>Whatever</t:DisplayName>"
        f"<t:DistinguishedFolderId>{name}</t:DistinguishedFolderId></t:Folder>",
    )
    assert (message.get("ResponseClass"), _code(message)) == ("Error", "ErrorInvalidArgument")
    assert _count(factory, Folder, Folder.mailbox_id == _mailbox_id(factory, ALICE)) == before


async def test_create_folder_refuses_extended_properties_it_cannot_store(env: Env) -> None:
    factory, client = env
    before = _count(factory, Folder, Folder.mailbox_id == _mailbox_id(factory, ALICE))
    message = await _create_raw(
        _as(client, ALICE),
        "<t:Folder><t:DisplayName>Tagged</t:DisplayName><t:ExtendedProperty>"
        '<t:ExtendedFieldURI DistinguishedPropertySetId="PublicStrings" PropertyName="Colour" '
        'PropertyType="String"/><t:Value>red</t:Value></t:ExtendedProperty></t:Folder>',
    )
    assert (message.get("ResponseClass"), _code(message)) == (
        "Error",
        "ErrorFolderSavePropertyError",
    )
    assert _count(factory, Folder, Folder.mailbox_id == _mailbox_id(factory, ALICE)) == before


# --------------------------------------------------------------------------- #
# UpdateFolder: empty names, FolderClass, the ChangeKey rule
# --------------------------------------------------------------------------- #


async def _update_raw(
    client: EwsClient,
    folder_id: str,
    field: str,
    typed: str,
    *,
    change_key: str | None = None,
    resolution: str | None = None,
) -> Element:
    ck = f' ChangeKey="{change_key}"' if change_key else ""
    attr = f' ConflictResolution="{resolution}"' if resolution else ""
    response = await client.call(
        f"<m:UpdateFolder{attr}><m:FolderChanges><t:FolderChange>"
        f'<t:FolderId Id="{folder_id}"{ck}/><t:Updates><t:SetFolderField>'
        f'<t:FieldURI FieldURI="{field}"/>{typed}</t:SetFolderField></t:Updates>'
        "</t:FolderChange></m:FolderChanges></m:UpdateFolder>"
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('UpdateFolderResponseMessage')}")
    return message


@pytest.mark.parametrize("name", ["", "   "])
async def test_update_folder_refuses_an_empty_name(env: Env, name: str) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    (made,) = await alice.create_folder("msgfolderroot", "Keeper")
    folder_id = made.find(f".//{_t('FolderId')}")
    assert folder_id is not None
    message = await _update_raw(
        alice,
        _id_of(made),
        "folder:DisplayName",
        f"<t:Folder><t:DisplayName>{name}</t:DisplayName></t:Folder>",
        change_key=folder_id.get("ChangeKey"),
    )
    assert (message.get("ResponseClass"), _code(message)) == ("Error", "ErrorInvalidArgument")
    assert "Keeper" in _names_under(factory, ALICE, SpecialFolder.ROOT)


async def test_update_folder_can_change_the_folder_class(env: Env) -> None:
    """FolderClass is updatable ([MS-OXWSFOLD] 3.1.4.8: any folder property); a user folder takes a
    new class and is then served as that kind of folder; a distinguished one keeps its."""
    factory, client = env
    alice = _as(client, ALICE)
    (made,) = await alice.create_folder("msgfolderroot", "Plans")
    folder_id = _id_of(made)
    message = await _update_raw(
        alice,
        folder_id,
        "folder:FolderClass",
        "<t:Folder><t:FolderClass>IPF.Appointment</t:FolderClass></t:Folder>",
        resolution="AlwaysOverwrite",
    )
    assert _code(message) == "NoError"
    (after,) = await alice.get_folder(folder_id)
    folder = after.find(f"{_m('Folders')}/*")
    assert folder is not None
    assert (folder.tag, _text_of(folder, "FolderClass")) == (
        _t("CalendarFolder"),
        "IPF.Appointment",
    )
    # An empty class, a distinguished folder's class, and a second field in one directive.
    empty = await _update_raw(
        alice,
        folder_id,
        "folder:FolderClass",
        "<t:Folder><t:FolderClass> </t:FolderClass></t:Folder>",
        resolution="AlwaysOverwrite",
    )
    assert _code(empty) == "ErrorInvalidArgument"
    (inbox,) = await alice.get_folder("inbox", shape="IdOnly")
    inbox_state = _state(factory, ALICE, SpecialFolder.INBOX)
    reclass = await _update_raw(
        alice,
        _id_of(inbox),
        "folder:FolderClass",
        "<t:Folder><t:FolderClass>IPF.Contact</t:FolderClass></t:Folder>",
        resolution="AlwaysOverwrite",
    )
    assert _code(reclass) == "ErrorAccessDenied"
    assert _state(factory, ALICE, SpecialFolder.INBOX) == inbox_state
    two = await _update_raw(
        alice,
        folder_id,
        "folder:FolderClass",
        "<t:Folder><t:FolderClass>IPF.Note</t:FolderClass><t:DisplayName>X</t:DisplayName></t:Folder>",
        resolution="AlwaysOverwrite",
    )
    assert _code(two) == "ErrorIncorrectUpdatePropertyCount"


async def test_update_folder_change_key_rule_is_the_strict_one_unless_always_overwrite(
    env: Env,
) -> None:
    """A stale ChangeKey is a conflict; AlwaysOverwrite lifts it."""
    factory, client = env
    alice = _as(client, ALICE)
    (made,) = await alice.create_folder("msgfolderroot", "Versioned")
    typed = "<t:Folder><t:DisplayName>Versioned 2</t:DisplayName></t:Folder>"
    stale = await _update_raw(alice, _id_of(made), "folder:DisplayName", typed, change_key="CK1")
    assert _code(stale) == "ErrorIrresolvableConflict"
    overwritten = await _update_raw(
        alice,
        _id_of(made),
        "folder:DisplayName",
        typed,
        change_key="CK1",
        resolution="AlwaysOverwrite",
    )
    assert _code(overwritten) == "NoError"


# --------------------------------------------------------------------------- #
# DeleteFolder MoveToDeletedItems renames on a name clash, as EmptyFolder does
# --------------------------------------------------------------------------- #


def _next_change_number(factory: sessionmaker[Session], address: str) -> int:
    with session_scope(factory) as session:
        value = session.scalar(
            select(Mailbox.next_change_number).where(Mailbox.id == _mailbox_id(factory, address))
        )
        assert value is not None
        return value


async def test_delete_folder_move_to_deleted_items_renames_on_a_name_clash(env: Env) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    (inbox_x,) = await alice.create_folder("inbox", "X")
    (trash_x,) = await alice.create_folder("deleteditems", "X")
    before = _next_change_number(factory, ALICE)
    (deleted,) = await alice.delete_folder(_id_of(inbox_x), delete_type="MoveToDeletedItems")
    assert _code(deleted) == "NoError"
    assert _names_under(factory, ALICE, SpecialFolder.DELETED) == ["X", "X (2)"]
    assert _names_under(factory, ALICE, SpecialFolder.INBOX) == []
    # the rename and the move are one change (one change number), as in EmptyFolder
    assert _next_change_number(factory, ALICE) == before + 1
    # the old "X" stays where it was, untouched
    (kept,) = await alice.get_folder(_id_of(trash_x))
    assert _code(kept) == "NoError"
    assert [n.text for n in kept.iter(_t("DisplayName"))] == ["X"]
    (moved,) = await alice.get_folder(_id_of(inbox_x))
    assert [n.text for n in moved.iter(_t("DisplayName"))] == ["X (2)"]
    # FindFolder and SyncFolderHierarchy show both
    (found,) = await alice.find_folder("deleteditems")
    assert sorted(n.text or "" for n in found.iter(_t("DisplayName"))) == ["X", "X (2)"]
    (synced,) = await alice.sync_folder_hierarchy(None)
    names = [n.text for n in synced.iter(_t("DisplayName"))]
    assert names.count("X") == 1 and names.count("X (2)") == 1


async def test_delete_folder_move_to_deleted_items_keeps_the_name_without_a_clash(
    env: Env,
) -> None:
    factory, client = env
    alice = _as(client, ALICE)
    (made,) = await alice.create_folder("inbox", "Y")
    (deleted,) = await alice.delete_folder(_id_of(made), delete_type="MoveToDeletedItems")
    assert _code(deleted) == "NoError"
    assert _names_under(factory, ALICE, SpecialFolder.DELETED) == ["Y"]
