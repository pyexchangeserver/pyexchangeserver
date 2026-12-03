"""Tests for the store: provisioning, ID allocation, change numbers, folders."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from pyexchangeserver.store import (
    Device,
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    allocate_change_number,
    allocate_change_numbers,
    allocate_object_id,
    allocate_object_ids,
    copy_folder,
    create_folder,
    create_item,
    create_user,
    current_watermark,
)
from pyexchangeserver.store.models import UTCDateTime
from pyexchangeserver.store.special_folders import (
    DEFAULT_FOLDERS,
    PROVISIONED_FOLDERS,
    SPEC_BY_ROLE,
)


def _make_mailbox(session: Session) -> Mailbox:
    user = create_user(session, "alice@example.com", "s3cret", display_name="Alice")
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def test_create_user_provisions_root_and_all_special_folders(session: Session) -> None:
    mailbox = _make_mailbox(session)
    roles = set(
        session.scalars(select(Folder.special_role).where(Folder.mailbox_id == mailbox.id)).all()
    )
    expected = (
        {SpecialFolder.ROOT.value, SpecialFolder.MAILBOX_ROOT.value}
        | {spec.role.value for spec in DEFAULT_FOLDERS}
        | {spec.role.value for spec in PROVISIONED_FOLDERS}
    )
    assert roles == expected


def test_default_child_folders_parent_to_root(session: Session) -> None:
    """The tree is Exchange's two-root one: the mailbox root (no parent) holds the IPM root
    and the non-IPM Finder / Recoverable Items; the IPM root holds every other default; each
    standard folder hangs off the role its spec names (the Sync Issues children, Recoverable
    Items' children)."""
    mailbox = _make_mailbox(session)
    by_role = {
        f.special_role: f
        for f in session.scalars(select(Folder).where(Folder.mailbox_id == mailbox.id))
    }
    top = by_role[SpecialFolder.MAILBOX_ROOT.value]
    root = by_role[SpecialFolder.ROOT.value]
    assert top.parent_fid is None
    assert root.parent_fid == top.fid
    children = [
        f
        for role, f in by_role.items()
        if role not in (SpecialFolder.ROOT, SpecialFolder.MAILBOX_ROOT)
    ]
    assert children
    for child in children:
        spec = SPEC_BY_ROLE[SpecialFolder(child.special_role)]
        expected_parent = by_role[spec.parent.value]
        assert child.parent_fid == expected_parent.fid, child.display_name
    # The defaults specifically: the Finder under the mailbox root, the rest under the IPM root.
    for spec in DEFAULT_FOLDERS:
        expected_parent = top if spec.role == SpecialFolder.SEARCH_FOLDERS_ROOT else root
        assert by_role[spec.role.value].parent_fid == expected_parent.fid, spec.display_name


def test_object_ids_are_unique_and_monotonic(session: Session) -> None:
    mailbox = _make_mailbox(session)
    a = allocate_object_id(session, mailbox.id)
    batch = allocate_object_ids(session, mailbox.id, 5)
    b = allocate_object_id(session, mailbox.id)
    assert batch == list(range(a + 1, a + 6))
    assert b == a + 6


def test_fids_are_unique_within_mailbox(session: Session) -> None:
    mailbox = _make_mailbox(session)
    fids = session.scalars(select(Folder.fid).where(Folder.mailbox_id == mailbox.id)).all()
    assert len(fids) == len(set(fids))


def test_change_numbers_strictly_increase(session: Session) -> None:
    mailbox = _make_mailbox(session)
    first = allocate_change_number(session, mailbox.id)
    second = allocate_change_number(session, mailbox.id)
    assert second > first


def test_provisioning_stamped_change_numbers_below_counter(session: Session) -> None:
    mailbox = _make_mailbox(session)
    max_cn = session.scalar(
        select(func.max(Folder.change_number)).where(Folder.mailbox_id == mailbox.id)
    )
    session.refresh(mailbox)
    assert max_cn is not None and max_cn < mailbox.next_change_number


def test_duplicate_user_rejected(session: Session) -> None:
    create_user(session, "bob@example.com", "pw")
    with pytest.raises(ValueError, match="already exists"):
        create_user(session, "bob@example.com", "pw2")


def test_mailbox_has_sync_epoch(session: Session) -> None:
    mailbox = _make_mailbox(session)
    assert mailbox.sync_epoch and len(mailbox.sync_epoch) == 32


def test_folders_stamp_created_cn(session: Session) -> None:
    mailbox = _make_mailbox(session)
    folders = session.scalars(select(Folder).where(Folder.mailbox_id == mailbox.id)).all()
    # At creation created_cn == change_number, and both are allocated CNs.
    assert all(f.created_cn == f.change_number for f in folders)


def test_junk_folder_is_eas_type_12_not_19() -> None:
    # 19 is "Recipient information cache", not Junk ([MS-ASCMD] 2.2.3.186.3).
    junk = next(f for f in DEFAULT_FOLDERS if f.role is SpecialFolder.JUNK)
    assert junk.eas_type == 12


def test_copy_folder_recursion_and_guard(session: Session) -> None:
    mailbox = _make_mailbox(session)
    root = session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.ROOT.value
        )
    )
    assert root is not None
    parent = create_folder(
        session, mailbox_id=mailbox.id, parent_fid=root.fid, display_name="Parent"
    )
    child = create_folder(
        session, mailbox_id=mailbox.id, parent_fid=parent.fid, display_name="Child"
    )
    create_item(session, folder=parent, subject="In parent")
    create_item(session, folder=child, subject="In child")
    dest = create_folder(session, mailbox_id=mailbox.id, parent_fid=root.fid, display_name="Dest")

    copy = copy_folder(session, parent, dest)
    assert copy.fid != parent.fid
    assert copy.parent_fid == dest.fid
    assert copy.display_name == "Parent"

    copied_children = session.scalars(
        select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.parent_fid == copy.fid)
    ).all()
    assert len(copied_children) == 1
    copied_child = copied_children[0]
    assert copied_child.fid != child.fid
    assert copied_child.display_name == "Child"

    copied_parent_items = session.scalars(select(Item).where(Item.folder_id == copy.id)).all()
    assert [item.subject for item in copied_parent_items] == ["In parent"]
    copied_child_items = session.scalars(
        select(Item).where(Item.folder_id == copied_child.id)
    ).all()
    assert [item.subject for item in copied_child_items] == ["In child"]

    # The source subtree is untouched.
    source_parent_items = session.scalars(select(Item).where(Item.folder_id == parent.id)).all()
    assert [item.subject for item in source_parent_items] == ["In parent"]
    source_child_items = session.scalars(select(Item).where(Item.folder_id == child.id)).all()
    assert [item.subject for item in source_child_items] == ["In child"]

    # Cycle/self-descendant guard: copying a folder into its own descendant refuses.
    with pytest.raises(ValueError, match="descendant"):
        copy_folder(session, parent, child)


def test_batch_change_number_allocation_is_consecutive(session: Session) -> None:
    mailbox = _make_mailbox(session)
    batch = allocate_change_numbers(session, mailbox.id, 4)
    assert batch == list(range(batch[0], batch[0] + 4))
    assert allocate_change_number(session, mailbox.id) == batch[-1] + 1


def test_current_watermark_tracks_allocation(session: Session) -> None:
    mailbox = _make_mailbox(session)
    latest = allocate_change_number(session, mailbox.id)
    assert current_watermark(session, mailbox.id) == latest


def test_utcdatetime_preserves_instant_across_timezones(session: Session) -> None:
    user = create_user(session, "d@example.com", "pw")
    jst = datetime(2026, 7, 9, 21, 0, tzinfo=timezone(timedelta(hours=9)))
    device = Device(user_id=user.id, device_id="D1", first_sync_at=jst, last_seen_at=jst)
    session.add(device)
    session.flush()
    session.expire(device)  # force a reload from the DB
    assert device.first_sync_at == datetime(2026, 7, 9, 12, 0, tzinfo=UTC)
    assert device.first_sync_at.tzinfo == UTC


def test_utcdatetime_rejects_naive() -> None:
    naive = datetime(2026, 7, 9, 12, 0)  # noqa: DTZ001 - intentionally naive for the test
    with pytest.raises(ValueError, match="naive datetime"):
        UTCDateTime().process_bind_param(naive, None)


def test_two_mailboxes_have_independent_id_spaces(session: Session) -> None:
    alice = create_user(session, "alice@example.com", "pw")
    bob = create_user(session, "bob@example.com", "pw")
    mbx_a = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == alice.id))
    mbx_b = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == bob.id))
    assert mbx_a is not None and mbx_b is not None
    # Both mailboxes independently allocate from 1, so fids collide across
    # mailboxes but (mailbox_id, fid) stays unique.
    fids_a = set(session.scalars(select(Folder.fid).where(Folder.mailbox_id == mbx_a.id)).all())
    fids_b = set(session.scalars(select(Folder.fid).where(Folder.mailbox_id == mbx_b.id)).all())
    assert fids_a == fids_b
