"""Correctness tests for the store mutation service + sync delta engine.

This is the load-bearing sync logic every protocol projects over, so the
invariants are exercised directly at the store level: Add-vs-Change
classification, deletes, moves, paging, associated-item filtering, and watermark
advancement.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from pyexchangeserver.store import (
    ChangeKind,
    Folder,
    Mailbox,
    SpecialFolder,
    create_folder,
    create_item,
    create_user,
    delete_folder,
    delete_item,
    move_item,
    sync_folder_items,
    sync_hierarchy,
    update_folder,
    update_item,
)


@pytest.fixture
def mailbox(session: Session) -> Mailbox:
    user = create_user(session, "alice@example.com", "pw")
    mbx = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mbx is not None
    return mbx


def _folder(session: Session, mailbox: Mailbox, role: SpecialFolder) -> Folder:
    folder = session.scalar(
        select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.special_role == role.value)
    )
    assert folder is not None
    return folder


# --- item deltas ----------------------------------------------------------- #


def test_new_items_are_adds_ordered_by_change_number(session: Session, mailbox: Mailbox) -> None:
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    a = create_item(session, folder=inbox, subject="a")
    b = create_item(session, folder=inbox, subject="b")
    result = sync_folder_items(session, inbox, watermark=0)
    assert [d.kind for d in result.item_changes] == [ChangeKind.ADD, ChangeKind.ADD]
    assert [d.mid for d in result.item_changes] == [a.mid, b.mid]
    assert not result.more_available
    assert result.new_watermark == b.change_number


def test_update_is_change_not_add_from_prior_watermark(session: Session, mailbox: Mailbox) -> None:
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    item = create_item(session, folder=inbox, subject="orig")
    first = sync_folder_items(session, inbox, watermark=0)
    wm = first.new_watermark
    update_item(session, item, subject="edited", is_read=True)
    second = sync_folder_items(session, inbox, watermark=wm)
    assert [d.kind for d in second.item_changes] == [ChangeKind.CHANGE]
    assert second.item_changes[0].item is not None
    assert second.item_changes[0].item.subject == "edited"


def test_full_resync_after_update_still_classifies_as_add(
    session: Session, mailbox: Mailbox
) -> None:
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    item = create_item(session, folder=inbox, subject="orig")
    update_item(session, item, is_read=True)
    # A client at watermark 0 has never seen it -> Add despite the later edit.
    result = sync_folder_items(session, inbox, watermark=0)
    assert [d.kind for d in result.item_changes] == [ChangeKind.ADD]


def test_delete_emits_tombstone(session: Session, mailbox: Mailbox) -> None:
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    item = create_item(session, folder=inbox, subject="doomed")
    mid = item.mid
    wm = sync_folder_items(session, inbox, watermark=0).new_watermark
    delete_item(session, item)
    result = sync_folder_items(session, inbox, watermark=wm)
    assert [d.kind for d in result.item_changes] == [ChangeKind.DELETE]
    assert result.item_changes[0].mid == mid
    assert result.item_changes[0].item is None


def test_move_is_delete_in_source_and_add_in_dest(session: Session, mailbox: Mailbox) -> None:
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    archive = _folder(session, mailbox, SpecialFolder.DELETED)
    item = create_item(session, folder=inbox, subject="moving")
    mid = item.mid
    wm = sync_folder_items(session, inbox, watermark=0).new_watermark
    move_item(session, item, archive)

    src = sync_folder_items(session, inbox, watermark=wm)
    assert [d.kind for d in src.item_changes] == [ChangeKind.DELETE]
    assert src.item_changes[0].mid == mid

    dst = sync_folder_items(session, archive, watermark=0)
    assert [d.kind for d in dst.item_changes] == [ChangeKind.ADD]
    assert dst.item_changes[0].mid == mid


def test_paging_and_more_available(session: Session, mailbox: Mailbox) -> None:
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    mids = [create_item(session, folder=inbox, subject=str(i)).mid for i in range(5)]

    page1 = sync_folder_items(session, inbox, watermark=0, max_count=2)
    assert [d.mid for d in page1.item_changes] == mids[:2]
    assert page1.more_available

    page2 = sync_folder_items(session, inbox, watermark=page1.new_watermark, max_count=2)
    assert [d.mid for d in page2.item_changes] == mids[2:4]
    assert page2.more_available

    page3 = sync_folder_items(session, inbox, watermark=page2.new_watermark, max_count=2)
    assert [d.mid for d in page3.item_changes] == mids[4:]
    assert not page3.more_available


def test_associated_items_excluded_by_default(session: Session, mailbox: Mailbox) -> None:
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    create_item(session, folder=inbox, subject="normal")
    create_item(session, folder=inbox, subject="fai", is_associated=True)
    default = sync_folder_items(session, inbox, watermark=0)
    assert len(default.item_changes) == 1
    withfai = sync_folder_items(session, inbox, watermark=0, include_associated=True)
    assert len(withfai.item_changes) == 2


def test_caught_up_client_sees_nothing_then_new_item(session: Session, mailbox: Mailbox) -> None:
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    create_item(session, folder=inbox, subject="one")
    wm = sync_folder_items(session, inbox, watermark=0).new_watermark
    empty = sync_folder_items(session, inbox, watermark=wm)
    assert empty.item_changes == []
    assert empty.new_watermark == wm
    create_item(session, folder=inbox, subject="two")
    after = sync_folder_items(session, inbox, watermark=wm)
    assert [d.kind for d in after.item_changes] == [ChangeKind.ADD]


# --- hierarchy deltas ------------------------------------------------------ #


def test_hierarchy_from_zero_returns_default_folders_not_root(
    session: Session, mailbox: Mailbox
) -> None:
    result = sync_hierarchy(session, mailbox.id, watermark=0)
    assert result.folder_changes
    assert all(d.kind is ChangeKind.ADD for d in result.folder_changes)
    fids = {d.fid for d in result.folder_changes}
    root = session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.ROOT.value
        )
    )
    assert root is not None and root.fid not in fids
    # All ten default child folders are present; the Search Folders root is
    # excluded by default (the EAS-visible view).
    assert len(fids) == 10


def test_hierarchy_search_folders_root_is_eas_hidden_ews_visible(
    session: Session, mailbox: Mailbox
) -> None:
    """The Finder root is excluded by default (EAS) but included for EWS."""
    search_root = session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox.id,
            Folder.special_role == SpecialFolder.SEARCH_FOLDERS_ROOT.value,
        )
    )
    assert search_root is not None, "provisioning must create the Search Folders root"

    eas_view = sync_hierarchy(session, mailbox.id, watermark=0)
    assert search_root.fid not in {d.fid for d in eas_view.folder_changes}

    ews_view = sync_hierarchy(session, mailbox.id, watermark=0, include_search_root=True)
    assert search_root.fid in {d.fid for d in ews_view.folder_changes}
    # The EWS view is exactly the EAS view plus the one hidden root.
    assert len(ews_view.folder_changes) == len(eas_view.folder_changes) + 1


def test_move_back_files_tombstones_in_correct_folders(session: Session, mailbox: Mailbox) -> None:
    # The stale-relationship blocker: create in A, move A->B, move B->A, all on
    # one loaded item in one transaction. Each tombstone must land in the folder
    # the item actually left, and no live row may share a cn with a same-scope
    # tombstone.
    a = _folder(session, mailbox, SpecialFolder.INBOX)
    b = _folder(session, mailbox, SpecialFolder.DELETED)
    item = create_item(session, folder=a, subject="ping-pong")
    mid = item.mid
    move_item(session, item, b)  # tombstone in A
    move_item(session, item, a)  # tombstone in B, live again in A

    a_result = sync_folder_items(session, a, watermark=0)
    b_result = sync_folder_items(session, b, watermark=0)

    # Folder A: the first move-out tombstone plus the live re-added item.
    a_cns = [d.change_number for d in a_result.item_changes]
    assert len(a_cns) == len(set(a_cns)), "a live row shares a cn with a same-scope tombstone"
    assert a_result.item_changes[-1].kind is ChangeKind.ADD
    assert a_result.item_changes[-1].mid == mid
    # Folder B: exactly the move-out tombstone (Delete), no phantom live item.
    assert [d.kind for d in b_result.item_changes] == [ChangeKind.DELETE]
    assert b_result.item_changes[0].mid == mid


def test_move_then_delete_tombstones_in_current_folder(session: Session, mailbox: Mailbox) -> None:
    a = _folder(session, mailbox, SpecialFolder.INBOX)
    b = _folder(session, mailbox, SpecialFolder.DELETED)
    item = create_item(session, folder=a, subject="doomed")
    mid = item.mid
    move_item(session, item, b)
    delete_item(session, item)  # must tombstone in B, not A

    b_result = sync_folder_items(session, b, watermark=0)
    kinds_b = [d.kind for d in b_result.item_changes]
    # B sees the move-in Add and the delete tombstone (both by mid).
    assert ChangeKind.DELETE in kinds_b
    assert all(d.mid == mid for d in b_result.item_changes)


def test_mixed_live_and_tombstone_paging_has_no_gap_or_dup(
    session: Session, mailbox: Mailbox
) -> None:
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    items = [create_item(session, folder=inbox, subject=str(i)) for i in range(6)]
    # Delete two, leaving four live items interleaved (by change number) with two
    # tombstones: six change events total, forcing three pages at max_count=2.
    delete_item(session, items[1])
    delete_item(session, items[4])

    seen: list[int] = []
    pages = 0
    watermark = 0
    for _ in range(10):
        page = sync_folder_items(session, inbox, watermark=watermark, max_count=2)
        pages += 1
        seen.extend(d.change_number for d in page.item_changes)
        watermark = page.new_watermark
        if not page.more_available:
            break
    assert seen == sorted(seen), "change numbers not ascending across pages"
    assert len(seen) == len(set(seen)), "a change was duplicated across pages"
    # 4 remaining live items + 2 tombstones = 6 change events over 3 pages.
    assert len(seen) == 6
    assert pages == 3


@pytest.mark.parametrize("page_size", [1, 2, 3, 4])
@pytest.mark.parametrize("earlier_moves", [0, 1, 2])
def test_paging_never_splits_a_same_folder_move_from_its_delete(
    session: Session, mailbox: Mailbox, page_size: int, earlier_moves: int
) -> None:
    """A move into the folder the item is already in (a new id) stamps the old id's tombstone and
    the new row with ONE change number. A page that ends between them used to take the Add and
    lose the Delete for good: the next page reads strictly above the watermark. The page now ends
    before the pair instead, and is never longer than asked (the pair itself taken whole only when
    it alone is longer than a page)."""
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    items = [create_item(session, folder=inbox, subject=str(i)) for i in range(3)]
    watermark = sync_folder_items(session, inbox, watermark=0, max_count=100).new_watermark
    old_mids = []
    for item in [*items[:earlier_moves], items[2]]:
        old_mids.append(item.mid)
        move_item(session, item, inbox, assign_new_mid=True)
    old_mids = list(dict.fromkeys(old_mids))

    deletes: list[int] = []
    adds: list[int] = []
    for _ in range(20):
        page = sync_folder_items(session, inbox, watermark=watermark, max_count=page_size)
        for change in page.item_changes:
            (deletes if change.kind is ChangeKind.DELETE else adds).append(change.mid)
        # A page is never longer than asked, but for a group of equal change numbers that is
        # itself longer than the page.
        assert len(page.item_changes) <= max(page_size, 2)
        if page_size >= 2:
            assert len(page.item_changes) <= page_size
        watermark = page.new_watermark
        if not page.more_available:
            break
    else:
        pytest.fail("the paging never ended")
    assert sorted(deletes) == sorted(old_mids)
    assert sorted(adds) == sorted(items[i].mid for i in {*range(earlier_moves), 2})


def test_exact_boundary_more_available(session: Session, mailbox: Mailbox) -> None:
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    mids = [create_item(session, folder=inbox, subject=str(i)).mid for i in range(4)]
    page1 = sync_folder_items(session, inbox, watermark=0, max_count=2)
    assert page1.more_available
    page2 = sync_folder_items(session, inbox, watermark=page1.new_watermark, max_count=2)
    assert [d.mid for d in page2.item_changes] == mids[2:]
    assert not page2.more_available  # exactly consumed, nothing left


def test_associated_delete_hidden_from_normal_sync(session: Session, mailbox: Mailbox) -> None:
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    fai = create_item(session, folder=inbox, subject="fai", is_associated=True)
    wm = sync_folder_items(session, inbox, watermark=0).new_watermark  # normal client saw nothing
    delete_item(session, fai)
    normal = sync_folder_items(session, inbox, watermark=wm)
    assert normal.item_changes == [], "FAI delete leaked into a normal-scope sync"
    withfai = sync_folder_items(session, inbox, watermark=wm, include_associated=True)
    assert [d.kind for d in withfai.item_changes] == [ChangeKind.DELETE]


def test_nested_folder_delete_tombstones_whole_subtree(session: Session, mailbox: Mailbox) -> None:
    root = session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.ROOT.value
        )
    )
    assert root is not None
    parent = create_folder(session, mailbox_id=mailbox.id, parent_fid=root.fid, display_name="P")
    child = create_folder(session, mailbox_id=mailbox.id, parent_fid=parent.fid, display_name="C")
    grand = create_folder(session, mailbox_id=mailbox.id, parent_fid=child.fid, display_name="G")
    subtree_fids = {parent.fid, child.fid, grand.fid}
    wm = sync_hierarchy(session, mailbox.id, watermark=0).new_watermark

    delete_folder(session, parent)
    result = sync_hierarchy(session, mailbox.id, watermark=wm)
    deleted = {d.fid for d in result.folder_changes if d.kind is ChangeKind.DELETE}
    assert subtree_fids <= deleted, "folder delete did not tombstone the whole subtree"
    # No descendant is left live.
    live = session.scalars(
        select(Folder.fid).where(Folder.mailbox_id == mailbox.id, Folder.fid.in_(subtree_fids))
    ).all()
    assert not live


def test_update_item_rejects_non_content_columns(session: Session, mailbox: Mailbox) -> None:
    inbox = _folder(session, mailbox, SpecialFolder.INBOX)
    deleted = _folder(session, mailbox, SpecialFolder.DELETED)
    item = create_item(session, folder=inbox, subject="x")
    # Trying to move via update_item (no tombstone) must be rejected.
    with pytest.raises(AttributeError, match="not updatable"):
        update_item(session, item, folder_id=deleted.id)
    with pytest.raises(AttributeError, match="not updatable"):
        update_item(session, item, mid=999)


def test_folder_create_rename_delete_deltas(session: Session, mailbox: Mailbox) -> None:
    root = session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.ROOT.value
        )
    )
    assert root is not None
    wm = sync_hierarchy(session, mailbox.id, watermark=0).new_watermark

    folder = create_folder(
        session, mailbox_id=mailbox.id, parent_fid=root.fid, display_name="Projects"
    )
    after_create = sync_hierarchy(session, mailbox.id, watermark=wm)
    assert [d.kind for d in after_create.folder_changes] == [ChangeKind.ADD]
    wm = after_create.new_watermark

    update_folder(session, folder, display_name="Work")
    after_rename = sync_hierarchy(session, mailbox.id, watermark=wm)
    assert [d.kind for d in after_rename.folder_changes] == [ChangeKind.CHANGE]
    wm = after_rename.new_watermark

    fid = folder.fid
    delete_folder(session, folder)
    after_delete = sync_hierarchy(session, mailbox.id, watermark=wm)
    assert [d.kind for d in after_delete.folder_changes] == [ChangeKind.DELETE]
    assert after_delete.folder_changes[0].fid == fid
