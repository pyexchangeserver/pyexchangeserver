"""Tests for ``store.devices.remove_devices``'s ``sync_epoch`` handling.

The mailbox-wide ``sync_epoch`` roll this module used to perform on removal
(fix #16 narrowed it to skip never-synced devices; the earlier fix #05c6bf7
made it unconditional for any synced device) was a workaround for a defect
that has since been fixed at its actual source: a non-priming SyncKey naming
a (device, collection) with no recorded :class:`SyncState` row is now
rejected outright (``eas/commands/base.py::find_sync_state``, consulted from
``eas/commands/sync.py``/``foldersync.py``/``folderops.py``), so a
re-provisioned device replaying a stale cached key can no longer talk a
freshly re-minted row into honoring it. With the claim itself rejected,
``remove_devices`` no longer needs to roll the epoch to protect other
devices sharing the mailbox — and, per the fix, it no longer
does, regardless of whether the removed device(s) ever synced or how many
devices remain. See ``tests/eas/test_eas_remove_device_resync.py`` for the
end-to-end proof that the resync/redelivery guarantee holds without it.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from pyexchangeserver.store import Device, Mailbox, SyncState, User, create_user, remove_devices


def _mailbox_epoch(session: Session, user: User) -> str:
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox.sync_epoch


def _add_device(session: Session, user: User, device_id: str) -> Device:
    device = Device(user_id=user.id, device_id=device_id)
    session.add(device)
    session.flush()
    return device


def test_remove_never_synced_device_does_not_roll_epoch(session: Session) -> None:
    """A device with no SyncState row never rolled the epoch even under the
    old fix, and still does not — trivially, since nothing rolls it now."""
    user = create_user(session, "alice@example.com", "s3cret", display_name="Alice")
    never_synced = _add_device(session, user, "NEVERSYNCED")
    epoch_before = _mailbox_epoch(session, user)

    removed = remove_devices(session, user, device_id=never_synced.device_id)

    assert removed == 1
    assert _mailbox_epoch(session, user) == epoch_before
    assert session.scalar(select(Device).where(Device.id == never_synced.id)) is None


def test_remove_one_of_two_synced_devices_does_not_roll_epoch(session: Session) -> None:
    """Removing a device that DID sync no longer rolls the shared epoch.

    This is the whole point of the fix: the earlier version of this function
    rolled ``sync_epoch`` here to invalidate the removed device's stale cached
    SyncKey, which as a side effect forced the OTHER device sharing the
    mailbox to re-prime even though it was never
    named for removal. The stale key is now rejected directly (no recorded
    SyncState for the re-provisioned device's new row), so the epoch — and
    the survivor's own sync state — is left alone.
    """
    user = create_user(session, "alice@example.com", "s3cret", display_name="Alice")
    removed_device = _add_device(session, user, "PHONE-A")
    other_device = _add_device(session, user, "PHONE-B")
    # A completed (non-priming) Sync/FolderSync leaves a real SyncState row —
    # the shape a re-provisioned device could replay a stale cached key from.
    session.add(SyncState(device_id=removed_device.id, collection_key="hierarchy"))
    session.flush()
    epoch_before = _mailbox_epoch(session, user)

    removed = remove_devices(session, user, device_id=removed_device.device_id)

    assert removed == 1
    assert _mailbox_epoch(session, user) == epoch_before, (
        "remove_devices must not roll the shared mailbox sync_epoch — the "
        "stale-key defect it used to work around is now fixed upstream"
    )
    assert session.scalar(select(Device).where(Device.id == removed_device.id)) is None
    survivor = session.scalar(select(Device).where(Device.id == other_device.id))
    assert survivor is not None
    assert survivor.device_id == other_device.device_id


def test_remove_all_devices_does_not_roll_epoch(session: Session) -> None:
    """The full-reset (``device_id=None``) path does not roll either, even
    when the removed device has SyncState."""
    user = create_user(session, "alice@example.com", "s3cret", display_name="Alice")
    device = _add_device(session, user, "PHONE-A")
    session.add(SyncState(device_id=device.id, collection_key="1"))
    session.flush()
    epoch_before = _mailbox_epoch(session, user)

    removed = remove_devices(session, user)

    assert removed == 1
    assert _mailbox_epoch(session, user) == epoch_before


def test_remove_devices_noop_when_none_match(session: Session) -> None:
    """No matching device -> no removal, no epoch churn."""
    user = create_user(session, "alice@example.com", "s3cret", display_name="Alice")
    epoch_before = _mailbox_epoch(session, user)

    removed = remove_devices(session, user, device_id="NOT-REGISTERED")

    assert removed == 0
    assert _mailbox_epoch(session, user) == epoch_before
