"""SyncFolderHierarchy honours ``m:SyncFolderId`` and binds its SyncState to the scope (m3b-02).

[MS-OXWSSYNC] 3.1.4.1.3.6: ``SyncFolderId`` is "the target folder for the operation". The changes
are for the folders BELOW it (its descendants, never the folder itself -- the Interop suite syncs
the Inbox, creates two subfolders in it and expects exactly those as Creates). With no
SyncFolderId the sync is of the IPM subtree (``msgfolderroot``), the one-line policy
``DEFAULT_SYNC_SCOPE`` in ``ews/operations/syncfolderhierarchy.py``. A folder that leaves the
scope (deleted, moved out -- alone or inside a moved subtree) is a Delete, one that enters it a
Create; the SyncState says which scope it was issued for and which folders the client holds, so
replaying it against another scope is ErrorInvalidSyncStateData, never a wrong delta.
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
from pyexchangeserver.ews.folders import encode_folder_id
from pyexchangeserver.ews.operations import syncfolderhierarchy
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.state import (
    MAX_HIERARCHY_MEMBERS,
    SyncStateKind,
    decode_hierarchy_state,
    decode_sync_state,
    encode_hierarchy_state,
    encode_sync_state,
)
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    DEFAULT_FOLDERS,
    Folder,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_folder,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    set_folder_permission,
)
from pyexchangeserver.store.sync import fids_below

IPM_DEFAULTS = {spec.display_name for spec in DEFAULT_FOLDERS if not spec.non_ipm}
#: What an unscoped (IPM subtree) sync lists since m3c-01: the IPM defaults plus the provisioned
#: IPM folders (the Journal and the Sync Issues family).
IPM_SUBTREE = IPM_DEFAULTS | {
    "Journal",
    "Sync Issues",
    "Conflicts",
    "Local Failures",
    "Server Failures",
}
#: The hidden non-IPM Recoverable Items tree (m3c-01), below the mailbox root only.
RECOVERABLE_ITEMS_TREE = {"Recoverable Items", "Deletions", "Versions", "Purges", "DiscoveryHolds"}
ALICE = "alice@example.com"


@dataclass(slots=True)
class Env:
    factory: sessionmaker[Session]
    http: TestClient

    def client(self, user: str = "alice") -> EwsClient:
        return EwsClient(self.http, username=f"{user}@example.com", password="pw")


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'scope.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw")
        create_user(session, "boss@example.com", "pw")
        create_user(session, "carol@example.com", "pw")
    http = TestClient(TestServer(build_ews_app(factory)))
    await http.start_server()
    try:
        yield Env(factory, http)
    finally:
        await http.close()
        engine.dispose()


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _code(message: Element) -> str:
    return message.findtext(_m("ResponseCode")) or ""


def _state(message: Element) -> str:
    state = message.findtext(_m("SyncState"))
    assert state
    return state


def _changes(message: Element) -> list[Element]:
    assert _code(message) == "NoError", _code(message)
    changes = message.find(_m("Changes"))
    assert changes is not None
    return list(changes)


def _summary(message: Element) -> list[tuple[str, str]]:
    """(Create/Update/Delete, DisplayName -- or the FolderId for a Delete) per change, in order."""
    result = []
    for change in _changes(message):
        kind = change.tag.rsplit("}", 1)[1]
        if kind == "Delete":
            folder_id = change.find(_t("FolderId"))
            assert folder_id is not None
            result.append((kind, folder_id.get("Id") or ""))
        else:
            result.append((kind, change[0].findtext(_t("DisplayName")) or ""))
    return result


def _folder_id_of(folder: Element) -> str | None:
    identifier = folder.find(_t("FolderId"))
    assert identifier is not None
    return identifier.get("Id")


def _created_names(message: Element) -> list[str]:
    return [name for kind, name in _summary(message) if kind == "Create"]


async def _sync(
    env: Env, state: str | None = None, scope: str | None = None, user: str = "alice"
) -> Element:
    (message,) = await env.client(user).sync_folder_hierarchy(state, sync_folder_id=scope)
    return message


async def _new(env: Env, parent: str, name: str, folder_class: str | None = None) -> str:
    (message,) = await env.client().create_folder(parent, name, folder_class)
    assert _code(message) == "NoError"
    folder = message.find(f"{_m('Folders')}/*/{_t('FolderId')}")
    assert folder is not None and folder.get("Id")
    return folder.get("Id") or ""


async def _id(env: Env, name: str) -> str:
    (message,) = await env.client().get_folder(name, shape="IdOnly")
    folder = message.find(f"{_m('Folders')}/*/{_t('FolderId')}")
    assert folder is not None and folder.get("Id")
    return folder.get("Id") or ""


# --------------------------------------------------------------------------------------------- #
# Which folders: the scope
# --------------------------------------------------------------------------------------------- #


async def test_no_sync_folder_id_syncs_the_ipm_subtree(env: Env) -> None:
    message = await _sync(env)
    assert set(_created_names(message)) == IPM_SUBTREE
    assert len(_changes(message)) == len(IPM_SUBTREE)
    # Not the roots, and not the non-IPM Finder or Recoverable Items.
    for hidden in ("Finder", "Top of Information Store", "Root Container", *RECOVERABLE_ITEMS_TREE):
        assert hidden not in _created_names(message)


async def test_msgfolderroot_as_scope_is_the_default_scope(env: Env) -> None:
    default = _created_names(await _sync(env))
    by_name = _created_names(await _sync(env, scope="msgfolderroot"))
    by_id = _created_names(await _sync(env, scope=await _id(env, "msgfolderroot")))
    assert default == by_name == by_id


async def test_root_as_scope_is_the_whole_tree_parents_first(env: Env) -> None:
    message = await _sync(env, scope="root")
    names = _created_names(message)
    everything = IPM_SUBTREE | RECOVERABLE_ITEMS_TREE | {"Finder", "Top of Information Store"}
    assert set(names) == everything
    assert len(names) == len(everything)
    # "Top of Information Store" arrives before the folders under it.
    assert names.index("Top of Information Store") < names.index("Inbox")
    # The mailbox root itself is not part of its own hierarchy.
    assert "Root Container" not in names


async def test_the_scope_folder_itself_is_never_a_member(env: Env) -> None:
    primed = await _sync(env, scope="inbox")
    assert _changes(primed) == []  # the Inbox has no subfolders yet; the Inbox is not listed


async def test_searchfolders_scope_is_its_own_subtree(env: Env) -> None:
    primed = await _sync(env, scope="searchfolders")
    assert _changes(primed) == []
    sub = await _new(env, "searchfolders", "A search folder holder")
    again = await _sync(env, _state(primed), scope="searchfolders")
    assert _summary(again) == [("Create", "A search folder holder")]
    # ...and it is outside the IPM subtree, so the default scope never hears of it.
    unscoped = await _sync(env)
    assert "A search folder holder" not in _created_names(unscoped)
    assert sub


async def test_flipping_the_default_scope_is_one_constant(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "Finder" not in _created_names(await _sync(env))
    monkeypatch.setattr(syncfolderhierarchy, "DEFAULT_SYNC_SCOPE", SpecialFolder.MAILBOX_ROOT)
    flipped = _created_names(await _sync(env))
    assert set(flipped) == (
        IPM_SUBTREE | RECOVERABLE_ITEMS_TREE | {"Finder", "Top of Information Store"}
    )


# --------------------------------------------------------------------------------------------- #
# The Interop shape: prime, create two levels, rename, delete -- scoped to the Inbox
# --------------------------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("scope", "folder_class", "element"),
    [
        ("inbox", None, "Folder"),
        ("calendar", "IPF.Appointment", "CalendarFolder"),
        ("contacts", "IPF.Contact", "ContactsFolder"),
        ("tasks", "IPF.Task", "TasksFolder"),
    ],
)
async def test_the_interop_sequence_prime_create_rename_delete(
    env: Env, scope: str, folder_class: str | None, element: str
) -> None:
    """MS-OXWSSYNC S01_TC01-04: SyncFolderHierarchy(SyncFolderId=<folder>) prime, CreateFolder x2
    (two levels), sync -> only Creates; rename the lower one -> exactly one Update; delete it ->
    exactly one Delete."""
    client = env.client()
    primed = await _sync(env, scope=scope)
    assert _changes(primed) == []

    first = await _new(env, scope, "First", folder_class)
    second = await _new(env, first, "Second", folder_class)
    created = await _sync(env, _state(primed), scope=scope)
    changes = _changes(created)
    assert [c.tag for c in changes] == [_t("Create")] * 2
    assert [c[0].tag for c in changes] == [_t(element)] * 2
    assert _summary(created) == [("Create", "First"), ("Create", "Second")]  # parent first

    (renamed,) = await client.update_folder(second, display_name="Renamed")
    assert _code(renamed) == "NoError"
    updated = await _sync(env, _state(created), scope=scope)
    assert _summary(updated) == [("Update", "Renamed")]

    (deleted,) = await client.delete_folder(second)
    assert _code(deleted) == "NoError"
    gone = await _sync(env, _state(updated), scope=scope)
    assert _summary(gone) == [("Delete", second)]
    assert _changes(await _sync(env, _state(gone), scope=scope)) == []


async def test_changes_outside_the_scope_are_not_reported(env: Env) -> None:
    # (A user folder under Notes is renamed; the distinguished Notes folder itself could be too.)
    scratch = await _new(env, "notes", "Scratch")
    primed_inbox = await _sync(env, scope="inbox")
    primed_default = await _sync(env)
    await _new(env, "drafts", "Elsewhere")
    (renamed,) = await env.client().update_folder(scratch, display_name="Memos")
    assert _code(renamed) == "NoError"
    assert _changes(await _sync(env, _state(primed_inbox), scope="inbox")) == []
    summary = _summary(await _sync(env, _state(primed_default)))
    assert sorted(summary) == [("Create", "Elsewhere"), ("Update", "Memos")]


# --------------------------------------------------------------------------------------------- #
# Folders entering and leaving the scope
# --------------------------------------------------------------------------------------------- #


async def test_a_folder_moved_out_of_the_scope_is_a_delete_and_into_it_a_create(env: Env) -> None:
    inbox_state = _state(await _sync(env, scope="inbox"))
    drafts_state = _state(await _sync(env, scope="drafts"))
    default_state = _state(await _sync(env))
    mover = await _new(env, "inbox", "Mover")
    inbox_state = _state(await _sync(env, inbox_state, scope="inbox"))
    drafts_state = _state(await _sync(env, drafts_state, scope="drafts"))
    default_state = _state(await _sync(env, default_state))

    (moved,) = await env.client().move_folder(mover, to_folder="drafts")
    assert _code(moved) == "NoError"
    assert _summary(await _sync(env, inbox_state, scope="inbox")) == [("Delete", mover)]
    assert _summary(await _sync(env, drafts_state, scope="drafts")) == [("Create", "Mover")]
    # Within the IPM subtree it only changed parent: an Update to the default-scope client.
    assert _summary(await _sync(env, default_state)) == [("Update", "Mover")]


async def test_a_moved_subtree_moves_its_descendants_too(env: Env) -> None:
    """Moving a folder reparents only that folder: its children's change numbers do not move.
    The scope's membership, not the change number, makes them Deletes (out) and Creates (in)."""
    parent = await _new(env, "inbox", "Parent")
    await _new(env, parent, "Child")
    await _new(env, parent, "Other child")
    inbox_state = _state(await _sync(env, scope="inbox"))
    drafts_state = _state(await _sync(env, scope="drafts"))
    assert sorted(_created_names(await _sync(env, scope="inbox"))) == [
        "Child",
        "Other child",
        "Parent",
    ]

    (moved,) = await env.client().move_folder(parent, to_folder="drafts")
    assert _code(moved) == "NoError"
    out = _summary(await _sync(env, inbox_state, scope="inbox"))
    assert [kind for kind, _ in out] == ["Delete"] * 3
    into = _summary(await _sync(env, drafts_state, scope="drafts"))
    assert sorted(into) == [("Create", "Child"), ("Create", "Other child"), ("Create", "Parent")]
    assert into[0] == ("Create", "Parent")  # a parent never follows its children


async def test_a_folder_moved_into_the_ipm_subtree_is_a_create_for_the_default_scope(
    env: Env,
) -> None:
    client = env.client()
    wanderer = await _new(env, "root", "Wanderer")  # made outside the IPM subtree
    holder = await _new(env, "root", "Holder")
    await _new(env, holder, "Held")
    primed = await _sync(env)
    assert not {"Wanderer", "Holder", "Held"} & set(_created_names(primed))

    moved = await client.move_folder(wanderer, holder, to_folder="msgfolderroot")
    assert [_code(m) for m in moved] == ["NoError", "NoError"]
    entered = await _sync(env, _state(primed))
    created = _summary(entered)
    assert sorted(created) == [("Create", "Held"), ("Create", "Holder"), ("Create", "Wanderer")]
    assert created.index(("Create", "Holder")) < created.index(("Create", "Held"))

    # ...and out again (Holder carries Held with it): two Deletes.
    (out,) = await client.move_folder(holder, to_folder="searchfolders")
    assert _code(out) == "NoError"
    left = _summary(await _sync(env, _state(entered)))
    assert [kind for kind, _ in left] == ["Delete", "Delete"]


async def test_the_changekey_of_a_moved_out_delete_is_the_current_one(env: Env) -> None:
    state = _state(await _sync(env, scope="inbox"))
    mover = await _new(env, "inbox", "Mover")
    state = _state(await _sync(env, state, scope="inbox"))
    await env.client().move_folder(mover, to_folder="drafts")
    (change,) = _changes(await _sync(env, state, scope="inbox"))
    folder_id = change.find(_t("FolderId"))
    assert folder_id is not None
    with session_scope(env.factory) as session:
        row = session.scalar(select(Folder).where(Folder.display_name == "Mover"))
        assert row is not None
        assert folder_id.get("ChangeKey") == f"CK{row.change_number}"


async def test_a_deleted_folders_delete_carries_its_tombstone_change_key(env: Env) -> None:
    state = _state(await _sync(env))
    doomed = await _new(env, "msgfolderroot", "Doomed")
    state = _state(await _sync(env, state))
    await env.client().delete_folder(doomed)
    (change,) = _changes(await _sync(env, state))
    folder_id = change.find(_t("FolderId"))
    assert folder_id is not None and folder_id.get("Id") == doomed
    assert (folder_id.get("ChangeKey") or "").startswith("CK")


# --------------------------------------------------------------------------------------------- #
# The SyncState is bound to its scope
# --------------------------------------------------------------------------------------------- #


async def test_a_state_replayed_against_another_scope_is_refused(env: Env) -> None:
    inbox = _state(await _sync(env, scope="inbox"))
    default = _state(await _sync(env))
    whole = _state(await _sync(env, scope="root"))
    cases = [
        (inbox, None),
        (inbox, "drafts"),
        (inbox, "root"),
        (default, "inbox"),
        (default, "root"),
        (whole, None),
        (whole, "inbox"),
    ]
    for state, scope in cases:
        message = await _sync(env, state, scope=scope)
        assert _code(message) == "ErrorInvalidSyncStateData", scope
        assert message.get("ResponseClass") == "Error"
    # The same scope, however it is spelled, works.
    inbox_fid_spelling = await _id(env, "inbox")
    assert _code(await _sync(env, inbox, scope=inbox_fid_spelling)) == "NoError"
    assert _code(await _sync(env, default, scope=await _id(env, "msgfolderroot"))) == "NoError"
    assert _code(await _sync(env, whole, scope=await _id(env, "root"))) == "NoError"


async def test_a_state_carries_what_the_client_holds_not_just_a_watermark(env: Env) -> None:
    """Two clients at the SAME watermark but holding different folders get different deltas: the
    one that lacks a folder is told to Create it, the one that holds it is not."""
    await _new(env, "inbox", "Alpha")
    full = await _sync(env, scope="inbox")
    state = _state(full)
    assert _created_names(full) == ["Alpha"]
    # A state naming no folders at the same watermark: Alpha is unknown to that client.
    with session_scope(env.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.INBOX.value
            )
        )
        assert inbox is not None
        watermark = decode_hierarchy_state(
            state, mailbox.sync_epoch, inbox.fid, accept_flat=False
        ).watermark
        empty = encode_hierarchy_state(mailbox.sync_epoch, watermark, inbox.fid, set())
    assert _created_names(await _sync(env, empty, scope="inbox")) == ["Alpha"]
    assert _changes(await _sync(env, state, scope="inbox")) == []


def _epoch(env: Env) -> str:
    with session_scope(env.factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=ALICE)))
        assert mailbox is not None
        return mailbox.sync_epoch


async def test_other_states_are_refused_or_reprimed_as_before(env: Env) -> None:
    mailbox_epoch = _epoch(env)

    def wrap(text: str) -> str:
        return base64.urlsafe_b64encode(text.encode("ascii")).decode("ascii")

    invalid = [
        "not base64 at all !!",
        wrap("zz.x.1.2."),
        wrap("h1.only.three"),
        wrap(f"h1.{mailbox_epoch}.x.1.1"),
        wrap(f"h1.{mailbox_epoch}.1.x.1"),
        wrap(f"h1.{mailbox_epoch}.-1.1.1"),
        wrap(f"h1.{mailbox_epoch}.1.1.5-3"),  # backwards range
        wrap(f"h1.{mailbox_epoch}.1.1.1,,2"),
        wrap(f"h1.{mailbox_epoch}.1.1.a"),
        wrap(f"h1.{mailbox_epoch}.1.1.1-{MAX_HIERARCHY_MEMBERS + 1}"),  # an absurd range
        wrap(f"h1.{mailbox_epoch}.1.1.1-99999999999999999999"),
        "H4sIAAA==",  # the Interop suite's InvalidSyncState
    ]
    for text in invalid:
        assert _code(await _sync(env, text)) == "ErrorInvalidSyncStateData", text
    # A token of another epoch (a restored backup) re-primes: the full list again.
    stale = wrap(f"h1.{mailbox_epoch}-restored.9.1.1-3")
    again = await _sync(env, stale)
    assert set(_created_names(again)) == IPM_SUBTREE


async def test_item_and_hierarchy_states_do_not_mix(env: Env) -> None:
    """A hierarchy state is not a SyncFolderItems state, and an items state is not a hierarchy
    state: it is bound to its folder (``i1``), which no hierarchy scope
    matches. (An items state was once the plain ``s1`` token, which the hierarchy accepted as
    the old flat token for the IPM subtree -- that flat token itself is still honoured, pinned
    below.)"""
    hierarchy = _state(await _sync(env))
    (items,) = await env.client().sync_folder_items("inbox")
    assert _code(items) == "NoError"
    items_state = _state(items)

    (refused,) = await env.client().sync_folder_items("inbox", hierarchy)
    assert _code(refused) == "ErrorInvalidSyncStateData"
    assert _code(await _sync(env, items_state)) == "ErrorInvalidSyncStateData"
    assert _code(await _sync(env, items_state, scope="inbox")) == "ErrorInvalidSyncStateData"

    # The unbound flat token (an items state of an earlier build) still works, for the IPM
    # subtree's sync only -- exactly the old behaviour.
    with session_scope(env.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        flat = encode_sync_state(mailbox.sync_epoch, 0)
    assert _code(await _sync(env, flat)) == "NoError"  # the flat token, default scope
    assert _code(await _sync(env, flat, scope="inbox")) == "ErrorInvalidSyncStateData"


async def test_a_state_from_a_rolled_back_epoch_primes_even_with_a_foreign_scope(env: Env) -> None:
    with session_scope(env.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        stale = encode_hierarchy_state(mailbox.sync_epoch + "x", 5, 999, {1, 2})
    assert set(_created_names(await _sync(env, stale))) == IPM_SUBTREE


# --------------------------------------------------------------------------------------------- #
# Which SyncFolderId resolves, and who may use it
# --------------------------------------------------------------------------------------------- #


async def test_an_unresolvable_sync_folder_id_is_folder_not_found(env: Env) -> None:
    for scope in ("archiveroot", "AAMkAGarbage=="):
        assert _code(await _sync(env, scope=scope)) == "ErrorFolderNotFound", scope
    # A well-formed SyncFolderId with no reference inside it.
    response = await env.client().call(
        "<m:SyncFolderHierarchy><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape></m:FolderShape>"
        "<m:SyncFolderId/></m:SyncFolderHierarchy>"
    )
    (message,) = response.findall(
        f"{_m('ResponseMessages')}/{_m('SyncFolderHierarchyResponseMessage')}"
    )
    assert _code(message) == "ErrorFolderNotFound"


async def test_a_folder_in_someone_elses_mailbox_is_not_found_without_a_grant(env: Env) -> None:
    with session_scope(env.factory) as session:
        boss = session.scalar(
            select(Mailbox).where(Mailbox.owner.has(primary_address="boss@example.com"))
        )
        assert boss is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == boss.id, Folder.special_role == SpecialFolder.INBOX.value
            )
        )
        assert inbox is not None
        foreign_id = encode_folder_id(boss.id, inbox.fid)
    message = await _sync(env, scope=foreign_id, user="carol")
    assert _code(message) == "ErrorFolderNotFound"  # no existence leak, same as GetFolder
    (get,) = await env.client("carol").get_folder(foreign_id)
    assert _code(get) == "ErrorItemNotFound"  # q1-04


async def test_a_shared_folder_syncs_its_readable_descendants_in_the_owners_mailbox(
    env: Env,
) -> None:
    with session_scope(env.factory) as session:
        boss = session.scalar(
            select(Mailbox).where(Mailbox.owner.has(primary_address="boss@example.com"))
        )
        assert boss is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == boss.id, Folder.special_role == SpecialFolder.INBOX.value
            )
        )
        assert inbox is not None
        shared = create_folder(
            session, mailbox_id=boss.id, parent_fid=inbox.fid, display_name="Shared"
        )
        secret = create_folder(
            session, mailbox_id=boss.id, parent_fid=shared.fid, display_name="Secret"
        )
        create_folder(session, mailbox_id=boss.id, parent_fid=shared.fid, display_name="Visible")
        set_folder_permission(session, inbox, "Reviewer", "carol@example.com")
        set_folder_permission(session, secret, "None", "carol@example.com")
        inbox_id = encode_folder_id(boss.id, inbox.fid)

    primed = await _sync(env, scope=inbox_id, user="carol")
    assert sorted(_created_names(primed)) == ["Shared", "Visible"]  # not "Secret"
    ids = {
        change[0].findtext(_t("DisplayName")): _folder_id_of(change[0])
        for change in _changes(primed)
    }
    # The ids name the OWNER's mailbox, so they resolve for the delegate.
    (got,) = await env.client("carol").get_folder(ids["Visible"] or "")
    assert _code(got) == "NoError"
    # The state is the owner mailbox's: it resumes, quietly, for the delegate.
    assert _changes(await _sync(env, _state(primed), scope=inbox_id, user="carol")) == []


# --------------------------------------------------------------------------------------------- #
# The codec and the walker
# --------------------------------------------------------------------------------------------- #


def test_hierarchy_state_roundtrips_and_compacts_ranges() -> None:
    members = {1, 2, 3, 4, 9, 12, 13, 40}
    token = encode_hierarchy_state("epoch1", 7, 5, members)
    decoded = decode_hierarchy_state(token, "epoch1", 5, accept_flat=False)
    assert (decoded.kind, decoded.watermark, decoded.members) == (
        SyncStateKind.RESUME,
        7,
        frozenset(members),
    )
    assert base64.urlsafe_b64decode(token).decode() == "h1.epoch1.7.5.1-4,9,12-13,40"
    empty = decode_hierarchy_state(
        encode_hierarchy_state("epoch1", 0, 5, set()), "epoch1", 5, accept_flat=False
    )
    assert (empty.kind, empty.members) == (SyncStateKind.RESUME, frozenset())


def test_hierarchy_state_codec_edges() -> None:
    token = encode_hierarchy_state("e", 3, 5, {1})
    assert decode_hierarchy_state(None, "e", 5, accept_flat=False).kind is SyncStateKind.PRIME
    assert decode_hierarchy_state("  ", "e", 5, accept_flat=False).kind is SyncStateKind.PRIME
    assert decode_hierarchy_state(token, "e", 6, accept_flat=False).kind is SyncStateKind.INVALID
    assert decode_hierarchy_state(token, "other", 6, accept_flat=False).kind is SyncStateKind.PRIME
    # A flat s1 token is admitted only where the caller says so; a stale one primes either way.
    flat = encode_sync_state("e", 4)
    assert decode_hierarchy_state(flat, "e", 5, accept_flat=False).kind is SyncStateKind.INVALID
    resumed = decode_hierarchy_state(flat, "e", 5, accept_flat=True)
    assert (resumed.kind, resumed.watermark, resumed.members) == (SyncStateKind.RESUME, 4, None)
    assert decode_hierarchy_state(flat, "x", 5, accept_flat=False).kind is SyncStateKind.PRIME
    # The items codec does not accept a hierarchy token.
    assert decode_sync_state(token, "e").kind is SyncStateKind.INVALID


def test_fids_below_is_breadth_first_excludes_the_start_and_survives_a_cycle(
    session: Session,
) -> None:
    user = create_user(session, ALICE, "pw")
    assert user.mailbox is not None
    mailbox_id = user.mailbox.id
    root = session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox_id, Folder.special_role == SpecialFolder.ROOT.value
        )
    )
    assert root is not None
    a = create_folder(session, mailbox_id=mailbox_id, parent_fid=root.fid, display_name="A")
    b = create_folder(session, mailbox_id=mailbox_id, parent_fid=a.fid, display_name="B")
    c = create_folder(session, mailbox_id=mailbox_id, parent_fid=b.fid, display_name="C")
    below_a = fids_below(session, mailbox_id, a.fid)
    assert below_a == [b.fid, c.fid]
    assert root.fid not in fids_below(session, mailbox_id, root.fid)
    a.parent_fid = c.fid  # a damaged database: A under its own descendant
    session.flush()
    assert sorted(fids_below(session, mailbox_id, a.fid)) == sorted([b.fid, c.fid])
