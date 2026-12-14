"""The sanctioned write path over the message store.

Every folder/item mutation goes through here so the change-tracking invariants
hold uniformly (the schema review's "no mutation may bypass change_number"
finding): each mutation allocates a change number and stamps the affected row,
creations/move-ins stamp the membership change number, and deletes/move-outs
leave an enumerable tombstone. The sync delta engine (:mod:`.sync`) relies on
these invariants; nothing outside this module should write item/folder rows.

All functions operate inside the caller's transaction (they flush but never
commit) and require that transaction to be serialized (BEGIN IMMEDIATE), so
change-number allocation order equals commit-visibility order.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, event, func, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session, SessionTransaction

from .constants import CATEGORIES_KEY, PT_UNICODE
from .ids import allocate_change_number, allocate_object_id
from .models import (
    Attachment,
    Device,
    Folder,
    FolderTombstone,
    Item,
    ItemProperty,
    ItemTombstone,
    Mailbox,
    OutboundMessage,
    OutboundState,
    Recipient,
    SyncState,
)
from .special_folders import (
    CREATABLE_ROLES,
    IPM_ROOT_DISPLAY_NAME,
    MAILBOX_ROOT_DISPLAY_NAME,
    NON_IPM_ROLES,
    PROVISIONED_FOLDERS,
    ROOT_FOLDER_CLASS,
    SPEC_BY_ROLE,
    SpecialFolder,
)

if TYPE_CHECKING:
    from .blobstore import Mime

#: What the IPM root row was called and classed before the mailbox root existed (the original
#: provisioning wrote these; see :func:`ensure_mailbox_root`).
_LEGACY_IPM_ROOT_DISPLAY_NAME = "IPM_SUBTREE"
_LEGACY_IPM_ROOT_CLASS = "IPF.Note"


class DistinguishedFolderError(ValueError):
    """A distinguished (special-role) folder was asked to move, or to change its container class.

    The well-known folders are the fixed set every client and the delivery path address by role
    (Inbox, Drafts, Calendar, ...); moving one under another folder and deleting that folder
    destroys it, and a mailbox without its Inbox cannot receive mail; re-classing the Calendar
    as a mail folder would break every client that binds to it. (A rename is allowed: Exchange
    identifies a default folder by role and entry id, never by name, and so does this server.)
    A :class:`ValueError` so a caller that already maps "this move is not allowed" keeps working.
    """


def folder_by_role(session: Session, mailbox_id: int, role: SpecialFolder) -> Folder | None:
    """The mailbox's folder for a well-known role, or None."""
    return session.scalar(
        select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.special_role == role.value)
    )


# --------------------------------------------------------------------------- #
# Folders
# --------------------------------------------------------------------------- #


def create_folder(
    session: Session,
    *,
    mailbox_id: int,
    parent_fid: int | None,
    display_name: str,
    folder_class: str = "IPF.Note",
    special_role: str | None = None,
) -> Folder:
    """Create a folder, stamping ``created_cn`` and ``change_number``."""
    cn = allocate_change_number(session, mailbox_id)
    folder = Folder(
        mailbox_id=mailbox_id,
        fid=allocate_object_id(session, mailbox_id),
        parent_fid=parent_fid,
        display_name=display_name,
        folder_class=folder_class,
        special_role=special_role,
        created_cn=cn,
        change_number=cn,
    )
    session.add(folder)
    session.flush()
    return folder


def child_folder_named(
    session: Session,
    mailbox_id: int,
    parent_fid: int,
    display_name: str,
    *,
    exclude_fid: int | None = None,
) -> Folder | None:
    """The folder directly under ``parent_fid`` that already has ``display_name``, or None.

    The sibling-uniqueness rule ([MS-OXWSCDATA] ErrorFolderExists: "duplicate folder names are not
    allowed within the same parent folder"), compared the way Exchange does -- ignoring case --
    and ignoring surrounding whitespace. ``exclude_fid`` leaves one folder out of the comparison:
    the one being renamed or moved, which is not its own sibling.
    """
    wanted = display_name.strip().casefold()
    statement = select(Folder).where(
        Folder.mailbox_id == mailbox_id, Folder.parent_fid == parent_fid
    )
    if exclude_fid is not None:
        statement = statement.where(Folder.fid != exclude_fid)
    for sibling in session.scalars(statement.order_by(Folder.fid)):
        if sibling.display_name.strip().casefold() == wanted:
            return sibling
    return None


def ensure_standard_folder(session: Session, mailbox_id: int, role: SpecialFolder) -> Folder | None:
    """The mailbox's folder for a creatable ``role``, created now if it has none; else None.

    ``role`` must be one of :data:`~pyexchangeserver.store.special_folders.CREATABLE_ROLES`: a
    provisioned folder (:data:`~pyexchangeserver.store.special_folders.PROVISIONED_FOLDERS`) a
    mailbox lacks -- one that predates it, whose startup upgrade has not run or failed -- or an
    on-demand one (``ON_DEMAND_FOLDERS``: the folders real clients create on first use). The
    folder is matched by its special ROLE, never by name, so a user's own folder called "Journal"
    is left alone and a Journal an earlier build created on demand is THE provisioned Journal.
    It hangs off the folder its spec names (:attr:`FolderSpec.parent` -- created first, the same
    way, if it is itself creatable and missing) and takes a fresh object id and change number: an
    EWS client's next SyncFolderHierarchy sees one Create.

    Idempotent, and race-free for the same reason every write here is: the caller's transaction
    is BEGIN IMMEDIATE, so the lookup and the insert cannot interleave with another request's
    (a second request's lookup waits for the first to commit, then finds the row). Returns None
    for a role that is not creatable (a default folder is never recreated), or when the parent it
    must hang off is missing (a mailbox with no roots has nothing to attach to).
    """
    existing = folder_by_role(session, mailbox_id, role)
    if existing is not None:
        return existing
    spec = SPEC_BY_ROLE.get(role) if role in CREATABLE_ROLES else None
    if spec is None:
        return None
    parent = (
        ensure_standard_folder(session, mailbox_id, spec.parent)
        if spec.parent in CREATABLE_ROLES
        else folder_by_role(session, mailbox_id, spec.parent)
    )
    if parent is None:
        return None
    return create_folder(
        session,
        mailbox_id=mailbox_id,
        parent_fid=parent.fid,
        display_name=spec.display_name,
        folder_class=spec.folder_class,
        special_role=spec.role.value,
    )


def ensure_provisioned_folders(session: Session, mailbox_id: int) -> list[Folder]:
    """Give a mailbox the provisioned standard folders it lacks; return the ones created now.

    The upgrade half of :data:`~pyexchangeserver.store.special_folders.PROVISIONED_FOLDERS`
    (:func:`~pyexchangeserver.store.provisioning.provision_default_folders` is the other): a
    mailbox made before they existed gets each missing one -- parents first, each with a fresh
    object id and change number, so every folder a device or client already sees keeps its id
    and an EWS client's next SyncFolderHierarchy sees exactly one Create per new folder. A
    folder a role already has (a Journal an earlier build created on demand included) is left
    alone, so nothing is duplicated; with nothing missing no id or change number is spent (the
    upgrade is idempotent). Run after :func:`ensure_mailbox_root`, which makes the roots the
    non-IPM ones hang off. A mailbox with no IPM root is skipped (not provisioned).
    """
    if folder_by_role(session, mailbox_id, SpecialFolder.ROOT) is None:
        return []
    created: list[Folder] = []
    for spec in PROVISIONED_FOLDERS:
        if folder_by_role(session, mailbox_id, spec.role) is None:
            folder = ensure_standard_folder(session, mailbox_id, spec.role)
            if folder is not None:
                created.append(folder)
    return created


def ensure_mailbox_root(session: Session, mailbox_id: int) -> list[Folder]:
    """Give a mailbox made by the original provisioning its non-IPM mailbox root; return the
    folders that changed (none when it already has one).

    The original provisioning made ONE root row, "IPM_SUBTREE", that answered both EWS ``root``
    and ``msgfolderroot``, with the Finder inside it. Exchange has two: the mailbox root
    (``root``, "Root Container"), parent of the IPM subtree (``msgfolderroot``, "Top of
    Information Store") and of the non-IPM system folders (the Finder). This brings an old
    mailbox to that shape, in the caller's transaction:

    * creates the mailbox root if the mailbox has none (no parent, no container class);
    * reparents the IPM root under it, and -- only while it still carries the original
      "IPM_SUBTREE" name / "IPF.Note" class, so a later deliberate rename is never undone --
      gives it its real name and no class;
    * reparents every non-IPM default folder that exists (:data:`NON_IPM_ROLES`: the Finder)
      under it.

    Each folder that changes takes ONE fresh change number, so an EWS client's next incremental
    SyncFolderHierarchy sees exactly the changes (see ``sync_hierarchy_below``). The EAS-visible
    folders are not touched at all -- no EAS client ever saw the IPM root or the Finder -- so a
    device's FolderSync is byte-identical across the upgrade. Idempotent: a mailbox that already
    has the shape is left alone, with no change number spent. A mailbox with no IPM root (not
    provisioned) is skipped: there is nothing to attach a mailbox root to.
    """
    ipm_root = folder_by_role(session, mailbox_id, SpecialFolder.ROOT)
    if ipm_root is None:
        return []
    changed: list[Folder] = []
    mailbox_root = folder_by_role(session, mailbox_id, SpecialFolder.MAILBOX_ROOT)
    if mailbox_root is None:
        mailbox_root = create_folder(
            session,
            mailbox_id=mailbox_id,
            parent_fid=None,
            display_name=MAILBOX_ROOT_DISPLAY_NAME,
            folder_class=ROOT_FOLDER_CLASS,
            special_role=SpecialFolder.MAILBOX_ROOT.value,
        )
        changed.append(mailbox_root)

    legacy_name = ipm_root.display_name == _LEGACY_IPM_ROOT_DISPLAY_NAME
    legacy_class = ipm_root.folder_class == _LEGACY_IPM_ROOT_CLASS
    if ipm_root.parent_fid != mailbox_root.fid or legacy_name or legacy_class:
        ipm_root.parent_fid = mailbox_root.fid
        if legacy_name:
            ipm_root.display_name = IPM_ROOT_DISPLAY_NAME
        if legacy_class:
            ipm_root.folder_class = ROOT_FOLDER_CLASS
        ipm_root.change_number = allocate_change_number(session, mailbox_id)
        changed.append(ipm_root)

    for role in sorted(NON_IPM_ROLES, key=lambda r: r.value):
        folder = folder_by_role(session, mailbox_id, role)
        if folder is not None and folder.parent_fid != mailbox_root.fid:
            folder.parent_fid = mailbox_root.fid
            folder.change_number = allocate_change_number(session, mailbox_id)
            changed.append(folder)
    session.flush()
    return changed


#: Content columns an update may change. Identity, hierarchy, and
#: change-tracking columns (id/mailbox_id/fid/parent_fid/special_role/
#: created_cn/change_number) are excluded so an update can never reparent a
#: folder (that must go through move_folder, which validates the destination)
#: or corrupt its ids/watermarks.
_UPDATABLE_FOLDER_COLUMNS = frozenset({"display_name", "folder_class"})


def update_folder(session: Session, folder: Folder, **changes: object) -> Folder:
    """Apply content-column changes to a folder and bump ``change_number``.

    Only :data:`_UPDATABLE_FOLDER_COLUMNS` may change; ``change_number`` moves
    but ``created_cn`` does not, so a hierarchy delta scan reports this as a
    Change, not an Add.

    A distinguished folder (``special_role`` set) keeps its container class: a change to
    ``folder_class`` raises :class:`DistinguishedFolderError` before anything is written (setting
    the class it already has is not a change). It MAY be renamed (``display_name``): the delivery
    path, EAS FolderSync's Type and the EWS distinguished names all address a default
    folder by ``special_role``, never by name, and macOS Reminders syncs the name of its default
    list this way. The sibling-name rule is the caller's (:func:`child_folder_named`).
    """
    for name in changes:
        if name not in _UPDATABLE_FOLDER_COLUMNS:
            raise AttributeError(f"Folder column {name!r} is not updatable via update_folder")
    if (
        folder.special_role is not None
        and "folder_class" in changes
        and changes["folder_class"] != folder.folder_class
    ):
        raise DistinguishedFolderError("a distinguished folder cannot be reclassified")
    for name, value in changes.items():
        setattr(folder, name, value)
    folder.change_number = allocate_change_number(session, folder.mailbox_id)
    session.flush()
    return folder


def _subtree(session: Session, root: Folder) -> list[Folder]:
    """The folder and all its descendants (by ``parent_fid``), the root first."""
    result = [root]
    frontier = [root.fid]
    while frontier:
        children = session.scalars(
            select(Folder).where(
                Folder.mailbox_id == root.mailbox_id, Folder.parent_fid.in_(frontier)
            )
        ).all()
        if not children:
            break
        result.extend(children)
        frontier = [child.fid for child in children]
    return result


def folder_subtree(session: Session, root: Folder) -> list[Folder]:
    """The folder and every folder beneath it (by ``parent_fid``), the folder first."""
    return _subtree(session, root)


def folder_within(session: Session, folder: Folder, ancestor: Folder) -> bool:
    """Whether ``folder`` is ``ancestor`` or lies anywhere beneath it (same mailbox)."""
    if folder.mailbox_id != ancestor.mailbox_id:
        return False
    seen: set[int] = set()
    current: Folder | None = folder
    while current is not None and current.fid not in seen:
        if current.fid == ancestor.fid:
            return True
        seen.add(current.fid)
        current = (
            session.scalar(
                select(Folder).where(
                    Folder.mailbox_id == current.mailbox_id, Folder.fid == current.parent_fid
                )
            )
            if current.parent_fid is not None
            else None
        )
    return False


def distinguished_folder_below(session: Session, folder: Folder) -> Folder | None:
    """The first distinguished (special-role) folder strictly inside ``folder``'s subtree, or None.

    Deleting or soft-deleting a subtree that holds one would destroy or relocate it, so the
    EWS DeleteFolder / EmptyFolder(DeleteSubFolders) refuse such a subtree outright
    (ErrorDeleteDistinguishedFolder).
    """
    return next((f for f in _subtree(session, folder)[1:] if f.special_role is not None), None)


def delete_folder(session: Session, folder: Folder) -> None:
    """Delete a folder subtree, leaving a hierarchy tombstone for every folder.

    ``parent_fid`` is a bare column (no FK cascade between folders), so the
    subtree is walked explicitly; without this, descendants would be left live
    with a dangling ``parent_fid``. Items cascade per folder; per-item tombstones
    are not written (the client drops the folder and its contents on the folder
    Delete). Each device's EAS sync state for the folder goes with it (and, by the
    foreign key, what that device was recorded as holding there): a collection that no
    longer exists has no state to keep.
    """
    owner = session.scalar(select(Mailbox.owner_user_id).where(Mailbox.id == folder.mailbox_id))
    devices = select(Device.id).where(Device.user_id == owner)
    for target in _subtree(session, folder):
        cn = allocate_change_number(session, target.mailbox_id)
        session.add(FolderTombstone(mailbox_id=target.mailbox_id, fid=target.fid, change_number=cn))
        if owner is not None:
            session.execute(
                delete(SyncState).where(
                    SyncState.device_id.in_(devices), SyncState.collection_key == str(target.fid)
                )
            )
        session.delete(target)
    session.flush()


def move_folder(session: Session, folder: Folder, new_parent_fid: int) -> Folder:
    """Reparent a folder, bumping ``change_number``.

    No tombstone is written — the folder row survives with a new ``parent_fid``,
    so a hierarchy delta reports a Change carrying the new parent. A move that takes the subtree
    out of the IPM subtree (to the mailbox root) or back in is a Delete / an Add of every folder
    of it to the devices, which see the IPM subtree only (:func:`_cross_visible_subtree`). The
    destination must exist in the folder's own mailbox and lie outside the moved
    subtree (a folder under itself would detach the subtree from the tree);
    violations raise :class:`ValueError`. A distinguished folder is never moved
    (:class:`DistinguishedFolderError`).
    """
    if new_parent_fid == folder.parent_fid:
        return folder
    if folder.special_role is not None:
        raise DistinguishedFolderError("a distinguished folder cannot be moved")
    new_parent = session.scalar(
        select(Folder).where(Folder.mailbox_id == folder.mailbox_id, Folder.fid == new_parent_fid)
    )
    if new_parent is None:
        raise ValueError("destination folder does not exist in this mailbox")
    if any(member.fid == new_parent_fid for member in _subtree(session, folder)):
        raise ValueError("cannot move a folder under itself or one of its descendants")
    ipm_root = folder_by_role(session, folder.mailbox_id, SpecialFolder.ROOT)
    was_visible = ipm_root is not None and folder_within(session, folder, ipm_root)
    folder.parent_fid = new_parent_fid
    folder.change_number = allocate_change_number(session, folder.mailbox_id)
    session.flush()
    if ipm_root is not None and was_visible != folder_within(session, folder, ipm_root):
        _cross_visible_subtree(session, folder, entering=not was_visible)
    return folder


def _cross_visible_subtree(session: Session, top: Folder, *, entering: bool) -> None:
    """Record, for the whole subtree of ``top``, that it just left or joined the IPM subtree.

    A device sees only the IPM subtree (EAS FolderSync); a move reparents the top folder alone,
    so without this the folders beneath it carry no change number to report. Each descendant
    gets one of its own: a Delete when the subtree left, and, when it joined, a ``created_cn``
    at that number as well, so every folder of it is an Add to a device that last synced before
    the move (a folder that came back is new to a device that was told it was gone).
    """
    if entering:
        top.created_cn = top.change_number
    for member in _subtree(session, top)[1:]:
        member.change_number = allocate_change_number(session, member.mailbox_id)
        if entering:
            member.created_cn = member.change_number
    session.flush()


def copy_folder(session: Session, folder: Folder, dest_folder: Folder) -> Folder:
    """Deep-copy ``folder`` and its whole subtree (folders + items) under
    ``dest_folder``, leaving the source untouched, and return the new top folder.

    EWS CopyFolder ([MS-OXWSFOLD] §3.1.4.1), same-mailbox only. The source
    subtree is snapshotted first (:func:`_subtree`, read-only), then walked
    root-first: each source folder is recreated (:func:`create_folder`) under
    its already-copied parent, and every item directly in it — including
    associated/hidden ones, for full byte-fidelity rather than a sync view —
    is duplicated into the new folder (:func:`copy_item`, which allocates a
    fresh id and independent child rows). Every row created this way stamps a
    real ``created_cn``/``added_to_folder_cn``, so SyncFolderHierarchy/
    SyncFolderItems report the copy as clean Adds. Mirrors :func:`move_folder`'s
    cycle guard: copying a folder into itself or one of its own descendants
    would recurse over freshly-created folders forever, so it is refused
    up front with :class:`ValueError` (as is a cross-mailbox destination,
    which :func:`copy_item` refuses on the first item it tries to copy).
    """
    source_subtree = _subtree(session, folder)
    if any(member.fid == dest_folder.fid for member in source_subtree):
        raise ValueError("cannot copy a folder into itself or one of its descendants")
    new_by_source_fid: dict[int, Folder] = {}
    new_root: Folder | None = None
    for source in source_subtree:
        parent = new_by_source_fid.get(source.parent_fid, dest_folder)
        new_folder = create_folder(
            session,
            mailbox_id=dest_folder.mailbox_id,
            parent_fid=parent.fid,
            display_name=source.display_name,
            folder_class=source.folder_class,
        )
        new_by_source_fid[source.fid] = new_folder
        if new_root is None:
            new_root = new_folder
        for item in session.scalars(select(Item).where(Item.folder_id == source.id)):
            copy_item(session, item, new_folder)
    assert new_root is not None  # source_subtree always has at least `folder` itself
    return new_root


# --------------------------------------------------------------------------- #
# Items
# --------------------------------------------------------------------------- #


def create_item(
    session: Session,
    *,
    folder: Folder,
    message_class: str = "IPM.Note",
    subject: str = "",
    is_read: bool | None = None,
    is_associated: bool = False,
    size: int = 0,
    date_received: datetime | None = None,
    date_sent: datetime | None = None,
    internet_message_id: str | None = None,
    conversation_id: str | None = None,
    conversation_index: bytes | None = None,
    native_body_type: int | None = None,
    body: str | None = None,
    body_preview: str | None = None,
    internet_cpid: int | None = None,
    mime_blob: bytes | Mime | None = None,
    recipients: Sequence[Recipient] = (),
    attachments: Sequence[Attachment] = (),
    properties: Sequence[ItemProperty] = (),
) -> Item:
    """Create an item and its child rows atomically under one change number.

    ``added_to_folder_cn`` and ``change_number`` are both stamped with the
    creation change number.

    The MIME and each attachment's content are stored by the flush this ends with, in the blob
    store (:mod:`~.accessor`): the body of the message, and each file, once however many rows
    already hold the same bytes. A large blob goes in by SQLite's incremental blob I/O, and the
    item's rows then let go of the bytes: reading one loads it. A message with no such blob is
    stored, and kept on its rows, exactly as it always was.

    ``is_read`` left unset: a message is unread, an appointment (``IPM.Appointment`` and its
    subclasses) is read -- Exchange never holds an unread calendar item, and a client that cannot
    mark one read (macOS Mail on a cancelled meeting in Deleted Items) would show it unread for
    good. Meeting request / cancellation MESSAGES (``IPM.Schedule.Meeting.*``) are mail and stay
    unread.
    """
    if is_read is None:
        lowered = message_class.lower()  # message classes are case-insensitive ([MS-OXCMSG])
        is_read = lowered == "ipm.appointment" or lowered.startswith("ipm.appointment.")
    cn = allocate_change_number(session, folder.mailbox_id)
    item = Item(
        mailbox_id=folder.mailbox_id,
        folder_id=folder.id,
        mid=allocate_object_id(session, folder.mailbox_id),
        message_class=message_class,
        added_to_folder_cn=cn,
        change_number=cn,
        subject=subject,
        is_read=is_read,
        is_associated=is_associated,
        size=size,
        date_received=date_received,
        date_sent=date_sent,
        internet_message_id=internet_message_id,
        conversation_id=conversation_id,
        conversation_index=conversation_index,
        native_body_type=native_body_type,
        body=body,
        body_preview=body_preview,
        internet_cpid=internet_cpid,
        mime_blob=mime_blob,
    )
    for index, attachment in enumerate(attachments):
        attachment.attach_number = index
    item.recipients.extend(recipients)
    item.attachments.extend(attachments)
    item.properties.extend(properties)
    session.add(item)
    session.flush()
    return item


def touch_item(session: Session, item: Item, *, read_only: bool = False) -> Item:
    """Bump an item's ``change_number`` (use after any child-row edit).

    What the session holds for the item goes in the SAME UPDATE as the new number: the number is
    taken with the session not flushing, so the flush that follows writes the item's pending
    changes and its number once -- a MIME just assigned (``item.mime_blob = blob``) is stored by
    that flush (:mod:`~.accessor`), and so is the content of the attachment rows added since. An
    UPDATE of a row no longer reads a message: the row holds its header block and the reference to
    its body. Nothing else about the item, its rows or their order changes.

    ``read_only`` says the only change since the last number is the read flag (:func:`update_item`
    decides it). The new number is then recorded in ``read_toggle_change_number``, and
    ``content_change_number`` keeps the number of the last other change (the PREVIOUS
    ``change_number`` when the marker did not hold for it). The marker is trusted only while
    ``read_toggle_change_number == change_number``: every other writer of ``change_number`` (this
    function without ``read_only``, a move, a direct assignment, a Core UPDATE, a script, old code
    after a rollback) moves the number and so invalidates the marker by construction, with no
    listener to keep in step (:func:`content_change_number_of`)."""
    with session.no_autoflush:
        previous = item.change_number
        content = content_change_number_of(item)
        new = allocate_change_number(session, item.mailbox_id)
        if read_only:
            item.content_change_number = previous if content is None else content
            item.read_toggle_change_number = new
        item.change_number = new
    session.flush()
    return item


def content_change_number_of(item: Item) -> int | None:
    """The change number of the item's last content change when ``change_number`` is only a
    read-state toggle on top of it, else None ("``change_number`` is itself a content change").

    Self-validating: ``content_change_number`` counts only while ``read_toggle_change_number``
    equals ``change_number``, i.e. while the last writer of the number was a read-only toggle."""
    if item.read_toggle_change_number != item.change_number:
        return None
    return item.content_change_number


#: ``Session.info`` key: ids of the items written by a flush of the current outermost transaction
#: without a number of their own (an edited column or MIME, or a child row: properties, recipients,
#: attachments) (see :func:`_only_item_changes`).
_CHILD_EDITED = "pyx_child_edited_items"


@event.listens_for(Session, "after_flush")
def _note_child_row_edits(session: Session, flush_context: object) -> None:
    for obj in (*session.new, *session.dirty, *session.deleted):
        if isinstance(obj, ItemProperty | Recipient | Attachment) and obj.item_id is not None:
            session.info.setdefault(_CHILD_EDITED, set()).add(obj.item_id)
        elif (
            isinstance(obj, Item) and not sa_inspect(obj).attrs.change_number.history.has_changes()
        ):
            # An item written by this flush with no new number of its own (history is still the
            # pre-flush one here). A read toggle's own flush takes a number, so it never records.
            session.info.setdefault(_CHILD_EDITED, set()).add(obj.id)


@event.listens_for(Session, "after_transaction_end")
def _forget_child_row_edits(session: Session, transaction: SessionTransaction) -> None:
    if transaction.parent is None:  # the outermost transaction ended (commit or rollback)
        session.info.pop(_CHILD_EDITED, None)


def _only_item_changes(session: Session, item: Item) -> bool:
    """Whether a change number taken now covers the read flag alone: nothing is pending in the
    session (no dirty, new or deleted object -- the item itself included, which also catches a
    MIME or attachment content set through ``flag_dirty`` that has no attribute history), and no
    child row of the item, and no column of the item itself, was written by a flush earlier in
    this transaction (that flush took no number of its own)."""
    if session.dirty or session.new or session.deleted:
        return False
    return item.id not in session.info.get(_CHILD_EDITED, ())


#: Content columns an update may change. Identity and change-tracking columns
#: (id/mailbox_id/folder_id/mid/added_to_folder_cn/change_number) are excluded so
#: an update can never move an item (that must go through move_item, which writes
#: the source tombstone) or corrupt its ids/watermarks.
_UPDATABLE_ITEM_COLUMNS = frozenset(
    {
        "message_class",
        "subject",
        "is_read",
        "is_associated",
        "size",
        "date_received",
        "date_sent",
        "internet_message_id",
        "conversation_id",
        "conversation_index",
        "native_body_type",
        "body",
        "body_preview",
        "internet_cpid",
        "mime_blob",
    }
)


def update_item(session: Session, item: Item, **changes: object) -> Item:
    """Apply content-column changes to an item and bump ``change_number``.

    Only :data:`_UPDATABLE_ITEM_COLUMNS` may change; ``change_number`` moves but
    ``added_to_folder_cn`` does not, so a delta scan reports this as a Change, not
    an Add.

    Read-state contract: a call that changes ``is_read`` and nothing else is a read-state toggle
    (sync reports it as ``t:ReadFlagChange``, see :func:`touch_item`). It counts as one only when
    nothing else is pending in the session (no dirty, new or deleted object, a ``flag_dirty``-ed
    MIME included) and no child row or column of the item was written by a flush earlier in the
    same transaction (a flush that took no number of its own). Anything else is a content change.
    A caller that edits the item and sets the read flag at once passes both in ONE call, or takes
    the content
    number first with :func:`touch_item`."""
    for name in changes:
        if name not in _UPDATABLE_ITEM_COLUMNS:
            raise AttributeError(f"Item column {name!r} is not updatable via update_item")
    # A change of the read flag alone (and nothing else pending) is a read-flag change for sync
    # (``content_change_number`` keeps the content's number).
    # (A write of the value the item already has still takes a number, and is still read-only:
    # Mail re-sends 0x0E07 for an appointment that is already read.)
    read_only = changes.keys() == {"is_read"} and _only_item_changes(session, item)
    for name, value in changes.items():
        setattr(item, name, value)
    return touch_item(session, item, read_only=read_only)


def set_categories(session: Session, item: Item, names: list[str]) -> None:
    """Replace the item's category list (the ``CATEGORIES_KEY`` property row).

    Upserts the single ``ItemProperty(prop_key=CATEGORIES_KEY)`` row — replace
    semantics, backed by the ``uq_item_property_key`` constraint (at most one
    row per key per item) — with ``value_text=json.dumps(names)``. An empty
    ``names`` removes the row. Any actual mutation bumps ``change_number`` via
    :func:`touch_item` (a property row is a child-row edit), honoring this
    module's no-mutation-bypasses-change_number invariant.

    Lives store-side so the delivery-time rules engine can categorize without
    importing the EAS layer; ``eas/dataclasses/email.py`` re-imports the key
    from :mod:`.constants` (single source of truth), so an EAS-set and a
    rule-set category address the SAME row.
    """
    row = next((p for p in item.properties if p.prop_key == CATEGORIES_KEY), None)
    if not names:
        if row is None:
            return
        item.properties.remove(row)
    elif row is not None:
        row.value_text = json.dumps(names)
    else:
        item.properties.append(
            ItemProperty(
                prop_key=CATEGORIES_KEY, prop_type=PT_UNICODE, value_text=json.dumps(names)
            )
        )
    touch_item(session, item)


def _current_folder_fid(session: Session, item: Item) -> int:
    """Resolve the item's current folder fid from the FK column.

    Reads via the identity map keyed on the (always-current) ``folder_id`` column
    rather than the ``item.folder`` relationship, which can be stale after a prior
    move within the same transaction.
    """
    folder = session.get(Folder, item.folder_id)
    if folder is None:  # pragma: no cover - referential integrity guarantees this
        raise ValueError(f"item {item.mid} references missing folder {item.folder_id}")
    return folder.fid


#: What a row of a message held for later (``scheduledsend``) says of itself and of its item: its
#: ``compose_spec`` starts so, and names the item as ``"item_id":<id>,``.
SCHEDULED_SPEC_PREFIX = '{"scheduled":'


def _scheduled_rows_of(item: Item):  # noqa: ANN202
    return (
        OutboundMessage.mailbox_id == item.mailbox_id,
        OutboundMessage.state == OutboundState.SCHEDULED,
        OutboundMessage.compose_spec.like(SCHEDULED_SPEC_PREFIX + "%"),
        OutboundMessage.compose_spec.like(f'%"item_id":{int(item.id)},%'),
    )


def has_scheduled_hold(session: Session, item: Item) -> bool:
    """Whether ``item`` is a message held for later (a ``scheduled`` row names it)."""
    return (
        session.scalar(select(OutboundMessage.id).where(*_scheduled_rows_of(item)).limit(1))
        is not None
    )


def drop_scheduled_hold(session: Session, item: Item) -> None:
    """Drop the hold of ``item`` (the row that keeps it for its time), if it has one. Whatever
    takes a message out of the Outbox, or deletes it, ends its hold: Outlook cancels a delayed
    message by deleting it or moving it to Drafts."""
    if item.id is None:
        return
    session.execute(
        delete(OutboundMessage)
        .where(*_scheduled_rows_of(item))
        .execution_options(synchronize_session=False)
    )


def delete_item(session: Session, item: Item) -> None:
    """Delete an item and leave a tombstone in its folder (and end its hold, if it was held)."""
    drop_scheduled_hold(session, item)
    cn = allocate_change_number(session, item.mailbox_id)
    session.add(
        ItemTombstone(
            mailbox_id=item.mailbox_id,
            folder_fid=_current_folder_fid(session, item),
            mid=item.mid,
            is_associated=item.is_associated,
            change_number=cn,
        )
    )
    session.delete(item)
    session.flush()


def move_item(
    session: Session, item: Item, dest_folder: Folder, *, assign_new_mid: bool = False
) -> Item:
    """Move an item to another folder: tombstone in the source, Add in the dest.

    One change number stamps both the source tombstone and the item's new
    ``added_to_folder_cn``/``change_number``, so the source folder reports a
    Delete and the destination reports an Add at the same watermark position. The
    move assigns the ``folder`` relationship (not the raw FK) so a subsequent
    move/delete of the same loaded item reads the correct current folder.

    ``assign_new_mid`` mints a fresh mid for the destination row (the tombstone
    keeps the old one). Both user-facing moves pass it — EAS MoveItems ([MS-ASCMD]
    asserts DstMsgId differs from SrcMsgId, R285/R290) and EWS MoveItem
    ([MS-OXWSCORE] S0x_TC03 assert a GetItem on the source id then 404s). A move
    to the *same* folder is a no-op only for the mid-stable callers (soft-delete /
    junk); when ``assign_new_mid`` is set it must still tombstone the old mid and
    reassign, so the source id invalidates. This is exactly MS-OXWSCORE S06_TC03:
    a Post item defaults to the Inbox and the suite moves it to the Inbox, so
    source == destination yet the source id must still 404 (every other item type
    is created outside the Inbox, so only Post exercises the same-folder path).
    """
    if dest_folder.mailbox_id != item.mailbox_id:
        raise ValueError("cross-mailbox move is not supported")
    if dest_folder.id == item.folder_id and not assign_new_mid:
        return item
    source_fid = _current_folder_fid(session, item)
    source = session.get(Folder, item.folder_id)
    if (
        source is not None
        and source.special_role == SpecialFolder.OUTBOX.value
        and dest_folder.special_role != SpecialFolder.OUTBOX.value
    ):
        drop_scheduled_hold(session, item)  # (out of the Outbox: no longer held)
    cn = allocate_change_number(session, item.mailbox_id)
    session.add(
        ItemTombstone(
            mailbox_id=item.mailbox_id,
            folder_fid=source_fid,
            mid=item.mid,
            is_associated=item.is_associated,
            change_number=cn,
        )
    )
    item.folder = dest_folder
    if assign_new_mid:
        item.mid = allocate_object_id(session, item.mailbox_id)
    item.added_to_folder_cn = cn
    item.change_number = cn
    session.flush()
    return item


def _legacy_copy(source: Item | Attachment, target: Item | Attachment) -> None:
    """Give ``target`` the bytes of ``source``, a row of the previous release's form, through the
    accessor: a read from its old column and, at the flush, a put into the store. The source does
    not keep what it was read to give."""
    accessor = Item.mime_blob if isinstance(source, Item) else Attachment.content
    kept = accessor.held(source)
    if isinstance(source, Item):
        assert isinstance(target, Item)
        target.mime_blob = source.mime_blob
    else:
        assert isinstance(target, Attachment)
        target.content = source.content
    if not kept:
        accessor.forget(source)


def copy_item(session: Session, item: Item, dest_folder: Folder) -> Item:
    """Copy an item into ``dest_folder`` as a fresh item, duplicating its content.

    Unlike :func:`move_item` (which keeps one row and retargets it), a copy is a
    brand-new item: a fresh ``mid`` and change number, and independent child
    rows (properties, recipients, attachments) cloned from the source. The
    source is untouched and no tombstone is written — the destination simply
    reports an Add. EWS CopyItem ([MS-OXWSCORE] §3.1.4.1) returns the copy's new
    ItemId, distinct from the source's.

    The message and the files are not duplicated: a row in the blob store's form refers to its
    body and its files, and the copy refers to the same ones (the header block, the length and
    three integers are all it writes). A row of the previous release's form, not yet converted by
    the backfill, has its bytes in its old columns, and the copy gets them as any assignment does:
    read through the accessor and put into the store at the flush, as a stored message of the new
    form. What the source holds in the session is flushed first, so the copy is of the source as it
    stands.
    """
    if dest_folder.mailbox_id != item.mailbox_id:
        raise ValueError("cross-mailbox copy is not supported")
    session.flush()
    files = sorted(item.attachments, key=lambda a: a.attach_number)
    cn = allocate_change_number(session, dest_folder.mailbox_id)
    copy = Item(
        mailbox_id=dest_folder.mailbox_id,
        folder_id=dest_folder.id,
        mid=allocate_object_id(session, dest_folder.mailbox_id),
        message_class=item.message_class,
        added_to_folder_cn=cn,
        change_number=cn,
        subject=item.subject,
        is_read=item.is_read,
        is_associated=item.is_associated,
        size=item.size,
        date_received=item.date_received,
        date_sent=item.date_sent,
        internet_message_id=item.internet_message_id,
        conversation_id=item.conversation_id,
        conversation_index=item.conversation_index,
        native_body_type=item.native_body_type,
        body=item.body,
        body_preview=item.body_preview,
        internet_cpid=item.internet_cpid,
    )
    if item.mime_head is not None:
        copy.mime_head, copy.mime_body_id, copy.mime_len = (
            item.mime_head,
            item.mime_body_id,
            item.mime_len,
        )
    else:
        _legacy_copy(item, copy)
    copy.properties.extend(
        ItemProperty(
            prop_key=prop.prop_key,
            prop_type=prop.prop_type,
            value_text=prop.value_text,
            value_blob=prop.value_blob,
        )
        for prop in item.properties
    )
    copy.recipients.extend(
        Recipient(
            recipient_type=recipient.recipient_type,
            email_address=recipient.email_address,
            display_name=recipient.display_name,
            routing_type=recipient.routing_type,
            attendee_status=recipient.attendee_status,
            attendee_type=recipient.attendee_type,
        )
        for recipient in item.recipients
    )
    for attachment in files:
        row = Attachment(
            attach_number=attachment.attach_number,
            method=attachment.method,
            name=attachment.name,
            content_type=attachment.content_type,
            content_id=attachment.content_id,
            content_location=attachment.content_location,
            is_inline=attachment.is_inline,
            size=attachment.size,
        )
        if attachment.blob_id is not None:
            row.blob_id = attachment.blob_id
        else:
            _legacy_copy(attachment, row)
        copy.attachments.append(row)
    session.add(copy)
    session.flush()
    return copy


def insert_attachment(session: Session, item: Item, attachment: Attachment) -> Attachment:
    """Add ``attachment`` to ``item`` with the next ordinal (max+1: a removed ordinal is never
    reused) without touching the item: the row is pending in the session until it flushes. For a
    writer that stamps the item itself, once (:func:`~pyexchangeserver.compose.attach_to_draft`);
    everyone else wants :func:`add_attachment`."""
    next_number = session.execute(
        select(func.coalesce(func.max(Attachment.attach_number) + 1, 0)).where(
            Attachment.item_id == item.id
        )
    ).scalar_one()
    attachment.attach_number = next_number
    attachment.item_id = item.id
    session.add(attachment)
    return attachment


def add_attachment(session: Session, item: Item, attachment: Attachment) -> Attachment:
    """Attach a file to an item, allocating the next ordinal and bumping the item.

    The file is stored by the flush of :func:`touch_item` (:mod:`~.accessor`); a large one goes in
    by blob I/O, and its row lets go of the bytes: reading ``attachment.content`` afterwards loads
    it."""
    insert_attachment(session, item, attachment)
    touch_item(session, item)
    return attachment


def delete_attachment(session: Session, attachment: Attachment) -> Item:
    """Delete ``attachment`` and return its item, without touching the item (see
    :func:`insert_attachment`); everyone else wants :func:`remove_attachment`."""
    item = attachment.item
    session.delete(attachment)
    return item


def remove_attachment(session: Session, attachment: Attachment) -> Item:
    """Detach a file from its item and bump the item; returns the parent.

    The removed ordinal is never reused (:func:`add_attachment` allocates
    max+1), so a stale AttachmentId can never resolve to a later attachment.
    """
    return touch_item(session, delete_attachment(session, attachment))
