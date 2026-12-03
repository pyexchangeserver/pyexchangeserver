"""Protocol-agnostic mailbox change-event projection for notifications.

EWS notifications ([MS-OXWSNTIF]) report the *events* that happened in a mailbox
since a change-number watermark. Exactly like the sync delta engine
(:mod:`.sync`), this derives those events on demand from the change-stamped
``Item``/``Folder`` rows and their ``ItemTombstone``/``FolderTombstone`` — no
event log is written on the mutation path, so a client that was away still sees
every durable change since its watermark. Only the subscription itself (which
folders it watches, which event types it wants, its drained watermark) is
persisted, in :class:`~pyexchangeserver.store.models.NotificationSubscription`.

Derivation rules (a change-number ``cn`` is unique per allocation, so events
sort deterministically and page on ``cn`` boundaries without loss or dup):

* a live item with ``added_to_folder_cn == change_number`` is a **Created**
  (new to its folder at this cn); otherwise it is a **Modified**;
* an item tombstone is a **Deleted**, unless a live item entered its folder at the
  tombstone's change number -- ``item.added_to_folder_cn == tomb.change_number``. That
  is the one allocation :func:`~pyexchangeserver.store.service.move_item` stamps on the
  source tombstone AND the destination row, and it holds whether or not the move minted
  a new ``mid`` (EWS MoveItem, EAS MoveItems and the soft deletes all do): the
  pair is one **Moved** carrying both ids (``old_object_id`` = the tombstone's ``mid``,
  ``object_id`` = the live row's). A tombstone whose ``mid`` is live again (a mid-stable
  move that came back) is superseded and reports nothing;
* a live folder is a **Created**/**Modified** by the same
  ``created_cn == change_number`` test; a folder tombstone is a **Deleted**;
* **NewMail** ([MS-OXWSNTIF] "new mail delivered to a folder") accompanies a Created item only
  when it is *mail* (``IPM.Note*``, ``IPM.Schedule.Meeting.*``, ``REPORT.*``) in a folder
  mail is delivered to -- not Drafts, Sent Items, Outbox or Deleted Items, where a client
  saves and files its own messages. A moved item is never a Created, so a move is never
  new mail.

Scope: a subscription watches a set of folder fids (or *all* folders). An item
event is in scope when its (source, for a tombstone) folder fid is watched; a
folder create/delete is in scope when the folder *or its parent* is watched.

Approximations (no interop oracle -- flagged for review):

* a **copy** mints a fresh item with no tombstone, so it is indistinguishable
  from a create and surfaces as **Created** (and, in a mail folder, NewMail), never
  CopiedEvent -- the store records no creation origin;
* a **folder move** rewrites ``parent_fid`` with no tombstone, so it surfaces as
  a folder **Modified**, not MovedEvent;
* a move of an already-moved item inside ONE unseen window (A to B to C) reports the
  last hop as a **Moved** and the first hop's source as a **Deleted**: the tombstone
  keeps no link to the id the item got next, so the two hops cannot be chained.

Subscription lifetime ([MS-OXWSNTIF]): the subscription row records when a client
last used it (:attr:`NotificationSubscription.last_activity_at`) and
:func:`prune_subscriptions` deletes the idle ones, so the table stays bounded:

* a **Pull** subscription may "remain idle without a GetEvents request from the
  client" for its requested ``Timeout`` minutes (§3.1.4.3.3.5, §3.1.4.3.4.2:
  ``SubscriptionTimeoutType``, 1..1440). The element is required by the XSD but
  has no stated default, so a row without a stored ``Timeout`` (the client
  omitted it, or the row pre-dates the column) gets the schema maximum, 1440 min
  — the choice least likely to expire a subscription a client still means to use;
* a **Streaming** subscription has no ``Timeout`` of its own — the spec bounds
  only each *connection* (``ConnectionTimeout`` 1..30 min, §3.1.4.2.4.1) and says
  nothing of how long a subscription survives between connections. The 30-minute
  idle limit here is that connection maximum, and a subscription that currently
  has an open connection (the caller passes its ids) is never pruned.

A pruned id is simply absent, so every operation answers the existing
``ErrorSubscriptionNotFound``.
"""

from __future__ import annotations

import enum
import logging
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import groupby
from typing import Any, cast

from sqlalchemy import CursorResult, delete, select, update
from sqlalchemy.orm import Session

from .models import Folder, FolderTombstone, Item, ItemTombstone, NotificationSubscription
from .special_folders import ROOT_ROLES, SpecialFolder

logger = logging.getLogger(__name__)

#: [MS-OXWSNTIF] §3.1.4.3.4.2 ``SubscriptionTimeoutType`` bounds, in minutes.
MIN_PULL_TIMEOUT_MINUTES = 1
MAX_PULL_TIMEOUT_MINUTES = 1440
#: Idle limit for a Pull subscription with no stored ``Timeout`` — the schema maximum.
DEFAULT_PULL_TIMEOUT_MINUTES = MAX_PULL_TIMEOUT_MINUTES
#: Idle limit for a Streaming subscription with no open connection: the longest a
#: single connection may live (§3.1.4.2.4.1, ``ConnectionTimeout`` max 30).
STREAMING_IDLE_MINUTES = 30

#: Message classes that are *mail* for NewMailEvent: a delivered message, a meeting message
#: (request / response / cancellation) or a report (NDR). A class matches on its prefix.
NEW_MAIL_CLASS_PREFIXES = ("IPM.Note", "IPM.Schedule.Meeting", "REPORT.")
#: Folders mail is NOT delivered to: a client saves its drafts, files its sent copies and
#: deletes into these, so a Created item there is never new mail.
NO_NEW_MAIL_ROLES = frozenset(
    {
        SpecialFolder.DRAFTS.value,
        SpecialFolder.SENT.value,
        SpecialFolder.OUTBOX.value,
        SpecialFolder.DELETED.value,
    }
)


def is_new_mail(message_class: str, folder_role: str | None) -> bool:
    """Whether a Created item of ``message_class`` in a ``folder_role`` folder is new mail."""
    if folder_role in NO_NEW_MAIL_ROLES:
        return False
    return message_class.startswith(NEW_MAIL_CLASS_PREFIXES)


class EventKind(enum.StrEnum):
    """The neutral change classes the EWS layer maps onto NTIF event elements."""

    CREATED = "created"
    MODIFIED = "modified"
    DELETED = "deleted"
    MOVED = "moved"


@dataclass(slots=True)
class MailboxEvent:
    """One derived change, ordered by :attr:`change_number`."""

    kind: EventKind
    change_number: int
    is_folder: bool
    #: ``mid`` for an item event, ``fid`` for a folder event.
    object_id: int
    #: Current parent folder fid (an item's folder, or a folder's parent).
    parent_fid: int | None
    #: MOVED only: the source folder fid the object left.
    old_parent_fid: int | None = None
    #: MOVED only (an item): the ``mid`` the item had before the move -- the source
    #: tombstone's. Equal to ``object_id`` for a move that kept its id.
    old_object_id: int | None = None
    #: A Created message delivered to a mail folder -- drives the extra NewMailEvent
    #: (:func:`is_new_mail`). Never set on a move: a move is not a delivery.
    is_new_mail: bool = False


@dataclass(slots=True)
class DerivedEvents:
    """A page of derived events plus the resume cursor."""

    events: list[MailboxEvent]
    new_watermark: int
    more_events: bool


def derive_events(
    session: Session,
    mailbox_id: int,
    watermark: int,
    *,
    folder_fids: set[int] | None,
    max_changes: int = 50,
) -> DerivedEvents:
    """Derive events with ``change_number > watermark`` in the folder scope.

    ``folder_fids`` of ``None`` means every folder (SubscribeToAllFolders).
    Events are grouped by change number and paged on those boundaries, so a
    resumed call (``change_number > new_watermark``) neither re-sees nor drops
    an event. ``new_watermark`` is the last change number emitted (or the input
    ``watermark`` when nothing is pending).
    """
    if max_changes < 1:
        raise ValueError("max_changes must be >= 1")

    def in_scope(fid: int | None) -> bool:
        return folder_fids is None or (fid is not None and fid in folder_fids)

    live_items = list(
        session.scalars(
            select(Item).where(Item.mailbox_id == mailbox_id, Item.change_number > watermark)
        )
    )
    item_tombs = list(
        session.scalars(
            select(ItemTombstone).where(
                ItemTombstone.mailbox_id == mailbox_id,
                ItemTombstone.change_number > watermark,
            )
        )
    )
    live_folders = list(
        session.scalars(
            select(Folder).where(
                Folder.mailbox_id == mailbox_id,
                Folder.change_number > watermark,
                (Folder.special_role.is_(None))
                | (Folder.special_role.not_in([role.value for role in ROOT_ROLES])),
            )
        )
    )
    folder_tombs = list(
        session.scalars(
            select(FolderTombstone).where(
                FolderTombstone.mailbox_id == mailbox_id,
                FolderTombstone.change_number > watermark,
            )
        )
    )

    # folder primary-key id -> (stable fid, role), to resolve each live item's parent.
    folder_by_id = {
        f.id: (f.fid, f.special_role)
        for f in session.scalars(select(Folder).where(Folder.mailbox_id == mailbox_id))
    }
    live_by_mid = {it.mid: it for it in live_items}
    # A move allocates ONE change number and stamps it on the source tombstone and on the item's
    # ``added_to_folder_cn``: that, and not the ``mid`` (a move may mint a new one), pairs the two
    # halves. Several items cannot share an allocation, so the pairing is one-to-one.
    live_by_entry_cn = {it.added_to_folder_cn: it for it in live_items}
    moves: dict[int, tuple[ItemTombstone, Item]] = {}
    for tomb in item_tombs:
        entered = live_by_entry_cn.get(tomb.change_number)
        if entered is not None:
            moves[tomb.change_number] = (tomb, entered)
    #: The destination rows whose latest change IS the move: nothing more to report for them.
    #: (A row edited after the move still reports that edit as a Modified.)
    settled_by_move = {
        id(live) for tomb, live in moves.values() if live.change_number == tomb.change_number
    }

    records: list[MailboxEvent] = []

    for tomb in item_tombs:
        move = moves.get(tomb.change_number)
        if move is not None:
            _tomb, live = move
            dst_fid, _role = folder_by_id.get(live.folder_id, (None, None))
            if in_scope(tomb.folder_fid) or in_scope(dst_fid):
                records.append(
                    MailboxEvent(
                        EventKind.MOVED,
                        tomb.change_number,
                        is_folder=False,
                        object_id=live.mid,
                        parent_fid=dst_fid,
                        old_parent_fid=tomb.folder_fid,
                        old_object_id=tomb.mid,
                    )
                )
            continue
        if tomb.mid in live_by_mid:
            continue  # the item is alive under the same id (it moved on and came back)
        if in_scope(tomb.folder_fid):
            records.append(
                MailboxEvent(
                    EventKind.DELETED,
                    tomb.change_number,
                    is_folder=False,
                    object_id=tomb.mid,
                    parent_fid=tomb.folder_fid,
                )
            )

    for it in live_items:
        if id(it) in settled_by_move:
            continue  # destination side of a move, already emitted from the tombstone
        fid, role = folder_by_id.get(it.folder_id, (None, None))
        if not in_scope(fid):
            continue
        created = it.added_to_folder_cn == it.change_number
        records.append(
            MailboxEvent(
                EventKind.CREATED if created else EventKind.MODIFIED,
                it.change_number,
                is_folder=False,
                object_id=it.mid,
                parent_fid=fid,
                is_new_mail=created and is_new_mail(it.message_class, role),
            )
        )

    for f in live_folders:
        if in_scope(f.fid) or in_scope(f.parent_fid):
            kind = EventKind.CREATED if f.created_cn == f.change_number else EventKind.MODIFIED
            records.append(
                MailboxEvent(
                    kind,
                    f.change_number,
                    is_folder=True,
                    object_id=f.fid,
                    parent_fid=f.parent_fid,
                )
            )

    for ft in folder_tombs:
        if in_scope(ft.fid):
            records.append(
                MailboxEvent(
                    EventKind.DELETED,
                    ft.change_number,
                    is_folder=True,
                    object_id=ft.fid,
                    parent_fid=None,
                )
            )

    records.sort(key=lambda r: r.change_number)

    page: list[MailboxEvent] = []
    more = False
    new_watermark = watermark
    for cn, group_iter in groupby(records, key=lambda r: r.change_number):
        group = list(group_iter)
        if page and len(page) + len(group) > max_changes:
            more = True
            break
        page.extend(group)
        new_watermark = cn
    return DerivedEvents(events=page, new_watermark=new_watermark, more_events=more)


# --------------------------------------------------------------------------- #
# Subscription lifetime
# --------------------------------------------------------------------------- #


def touch_subscriptions(
    session: Session,
    mailbox_id: int,
    subscription_ids: Iterable[str],
    now: datetime | None = None,
) -> None:
    """Record client activity on the caller's subscriptions (id-scoped to the mailbox)."""
    ids = [sid for sid in subscription_ids if sid]
    if not ids:
        return
    session.execute(
        update(NotificationSubscription)
        .where(
            NotificationSubscription.mailbox_id == mailbox_id,
            NotificationSubscription.subscription_id.in_(ids),
        )
        .values(last_activity_at=now or datetime.now(UTC))
    )


def idle_limit(kind: str, timeout_minutes: int | None) -> timedelta:
    """How long a subscription of ``kind`` may sit idle before it is prunable."""
    if kind == "Streaming":
        return timedelta(minutes=STREAMING_IDLE_MINUTES)
    return timedelta(minutes=timeout_minutes or DEFAULT_PULL_TIMEOUT_MINUTES)


def prune_subscriptions(
    session: Session,
    now: datetime | None = None,
    *,
    open_streaming_ids: Collection[str] = (),
) -> int:
    """Delete idle notification subscriptions; return how many were removed.

    A subscription is idle once ``now - (last_activity_at or created_at)`` exceeds
    :func:`idle_limit`. Ids in ``open_streaming_ids`` (subscriptions a streaming
    connection currently holds open) are never pruned. Each delete is guarded on
    the ``last_activity_at`` that was read, so a subscription a client touches
    between the scan and the delete survives.
    """
    now = now or datetime.now(UTC)
    # Nothing can be idle for less than the shortest limit: a cheap SQL pre-filter
    # keeps the Python pass over the (few) genuinely old rows.
    floor = now - min(
        timedelta(minutes=MIN_PULL_TIMEOUT_MINUTES), timedelta(minutes=STREAMING_IDLE_MINUTES)
    )
    candidates = session.execute(
        select(
            NotificationSubscription.id,
            NotificationSubscription.subscription_id,
            NotificationSubscription.kind,
            NotificationSubscription.created_at,
            NotificationSubscription.last_activity_at,
            NotificationSubscription.timeout_minutes,
        ).where(
            (NotificationSubscription.last_activity_at < floor)
            | (
                NotificationSubscription.last_activity_at.is_(None)
                & (NotificationSubscription.created_at < floor)
            )
        )
    ).all()
    removed = 0
    for row_id, subscription_id, kind, created_at, last_activity_at, timeout in candidates:
        if subscription_id in open_streaming_ids:
            continue
        last = last_activity_at or created_at
        if now - last <= idle_limit(kind, timeout):
            continue
        guard = (
            NotificationSubscription.last_activity_at == last_activity_at
            if last_activity_at is not None
            else NotificationSubscription.last_activity_at.is_(None)
        )
        result = cast(
            CursorResult[Any],
            session.execute(
                delete(NotificationSubscription).where(NotificationSubscription.id == row_id, guard)
            ),
        )
        removed += result.rowcount
    if removed:
        logger.info("pruned %d idle notification subscription(s)", removed)
    return removed
