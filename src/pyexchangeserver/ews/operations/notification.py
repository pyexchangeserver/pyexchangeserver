"""EWS notifications ([MS-OXWSNTIF]): Subscribe / GetEvents / Unsubscribe /
GetStreamingEvents — the pull (and single-shot streaming) notification surface.

A client subscribes over a set of folder ids + event types and then drains the
events that occurred since a watermark. The events are a projection over the
store's change-number-stamped rows and tombstones
(:func:`pyexchangeserver.store.notifications.derive_events`) — the same durable
source the sync engine reads — so a subscription reports every change that
happened while the client was away, not only those a live in-memory bus caught.
Only the subscription row itself is persisted
(:class:`~pyexchangeserver.store.models.NotificationSubscription`).

**Streaming.** A ``GetStreamingEvents`` request with a strictly-positive
``ConnectionTimeout`` opens a true chunked long-poll: ``ews/transport.py``'s
``handle_post`` diverts it, before dispatch, onto :func:`run_streaming_events`
— a parallel async branch that holds an ``aiohttp.web.StreamResponse`` open and
writes one ``GetStreamingEventsResponse`` document per delivery until
``ConnectionTimeout`` (minutes) elapses or the service shuts down
(:data:`STREAMING_SHUTDOWN_KEY`), either way ending with the ``Closed`` chunk. The first
document goes out at once (pending events, else an empty ``ConnectionStatus`` ``OK``); events
follow as their own document the moment they commit; an idle stream is kept alive by an empty
``OK`` document every :data:`STREAMING_KEEPALIVE_INTERVAL` seconds. Events are *consumed
when written*: the connection reads from its own in-memory position and the subscription's
stored watermark moves only after the chunk is on the wire, so a dropped connection loses
nothing. A request with no ``ConnectionTimeout`` (or ``0``/unparseable) stays on the
original path: :func:`handle_get_streaming_events` below runs once, off the event loop in the
ordinary threaded registry dispatch, returning immediately with whatever notifications are
available at call time and ``ConnectionStatus`` ``OK`` -- its events count as consumed with the
reply's transaction (a request/response path cannot tell a delivered reply from a lost one).

**Lifetime.** Subscription rows are pruned when idle
(:func:`pyexchangeserver.store.notifications.prune_subscriptions`; limits and spec
citations are in that module's docstring): opportunistically on every Subscribe,
and by :func:`subscription_prune_loop`, which ``__main__`` runs for the life of the
app. Subscribe records a Pull subscription's ``Timeout``; Subscribe, GetEvents and
GetStreamingEvents (connect, each delivery, disconnect) stamp
``last_activity_at``. A streaming subscription with an open connection
(:func:`open_streaming_subscription_ids`) is never pruned. A pruned id answers the
ordinary ``ErrorSubscriptionNotFound``.

**Limits.** A stream is an open file of the one process and a store read every second, so one
account may hold :data:`MAX_STREAMS_PER_USER` of them and all accounts together
:data:`MAX_STREAMS_TOTAL` (:class:`StreamAdmission`). A stream over either cap is refused with
``503`` and ``Retry-After`` before a byte of it is sent, and no stream already open is ended to
make room: an account over its cap takes nothing from another. An open stream also checks its
credentials again every :data:`STREAMING_KEEPALIVE_INTERVAL` seconds (a held Ping does at each
wake-up); once they no longer sign in -- the password was changed, the account switched off --
it ends with the ``Closed`` chunk, the ordinary end of a connection, and the client's reconnect
draws the 401. Every pass derives the events of each subscription a stream names, so a request
names at most :data:`MAX_STREAMING_SUBSCRIPTION_IDS` (repeats counted; a Mac names one); more is
answered with the one Error message ``ErrorExceededSubscriptionCount`` and nothing is served. The
named subscriptions are read with one query per pass, not one per id.

Authorization: a subscription's folders resolve through
:func:`pyexchangeserver.ews.folders.folder_for_reference` against the caller's
own mailbox, so a FolderId minted for another mailbox -- or a DistinguishedFolderId whose
``<t:Mailbox>`` names another one -- is not found (ErrorFolderNotFound) rather than watched
(and never silently the caller's own folder: audit); GetEvents/Unsubscribe/streaming
resolve the SubscriptionId scoped to the caller's mailbox, so a foreign id is
ErrorSubscriptionNotFound.

Response shape (checked against Microsoft's MS-OXWSNTIF XSDs in ``tests/schemas/ews/``;
``tests/ews/test_ews_notification_schema.py`` pins it). The two operations spell the
``Notification`` element differently, because the schema declares it in two places:

* **GetEvents** — ``GetEventsResponseMessageType`` (a *messages*-namespace type,
  ``elementFormDefault="qualified"``) declares a local ``Notification`` of type
  ``t:NotificationType``, so the element is ``m:Notification``.
* **GetStreamingEvents** — ``GetStreamingEventsResponseMessageType`` holds
  ``Notifications`` (``m:``, type ``t:NonEmptyArrayOfNotificationsType``), and that
  *types*-namespace array declares ``Notification`` itself, so the element is
  ``t:Notification``: ``m:Notifications/t:Notification``. A namespace-strict reader
  does not see ``m:Notification`` there (libxml2: "Element 'm:Notification': This
  element is not expected. Expected is ( t:Notification )").

Either way the children are the ``t:``-namespaced ``NotificationType`` sequence
(``SubscriptionId``, ``PreviousWatermark``?, ``MoreEvents``?, then one or more events), and
a streaming response orders ``Notifications``, ``ErrorSubscriptionIds``, ``ConnectionStatus``.

Every event id carries a ``ChangeKey`` (``FolderIdType`` / ``ItemIdType``, optional in
the schema, always shown by Microsoft's notification samples) built with
:func:`~pyexchangeserver.ews.folders.encode_change_key` from the same change number
GetFolder / GetItem report for the object: see :class:`_Stamps` for the per-kind rules.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import threading
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

from aiohttp import web
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from ...accesslog import ClientClosedRequestError, access_record, note_stream_chunk
from ...eas.auth import AuthCache, AuthError, authenticate, parse_basic_auth
from ...eas.notify import BUS_KEY, Subscription
from ...store import (
    Folder,
    Mailbox,
    NotificationSubscription,
    SpecialFolder,
    current_watermark,
    derive_events,
    mailbox_changed_key,
    prune_subscriptions,
    session_scope,
    touch_subscriptions,
)
from ...store.notifications import (
    MAX_PULL_TIMEOUT_MINUTES,
    MIN_PULL_TIMEOUT_MINUTES,
    EventKind,
    MailboxEvent,
)
from ..access import AccessContext, build_access_context
from ..folders import encode_change_key, encode_folder_id, folder_for_reference
from ..items import encode_item_id
from ..soap import (
    RequestHeader,
    build_response_envelope,
    first_child,
    local_name,
    operation_response,
    response_message,
)
from .base import EwsContext, mailbox_for, operation

#: The subscribable NotificationEventTypeType values ([MS-OXWSNTIF] §2.2.5.1).
#: StatusEvent is a server keep-alive, never requested.
ALL_EVENT_TYPES = frozenset(
    {
        "CopiedEvent",
        "CreatedEvent",
        "DeletedEvent",
        "ModifiedEvent",
        "MovedEvent",
        "NewMailEvent",
        "FreeBusyChangedEvent",
    }
)

#: Server-chosen page size for one GetEvents / GetStreamingEvents drain. Kept a
#: module attribute so the paging path is exercisable from tests.
MAX_EVENTS_PER_GET = 50

#: [MS-OXWSNTIF] ``ConnectionTimeout`` is in minutes; this multiplier converts
#: it into a deadline in seconds for :func:`run_streaming_events`. A module
#: attribute (like ``eas/ping.py``'s ``MIN_HEARTBEAT``) so tests can shrink it
#: and exercise a genuine hold-open/dribble/heartbeat/close cycle without
#: waiting real wall-clock minutes.
CONNECTION_TIMEOUT_SECONDS_PER_MINUTE = 60.0

#: Never hold a streaming connection open longer than this many seconds,
#: regardless of the client's requested ConnectionTimeout — guards a huge or
#: pathological value from pinning a connection open forever.
MAX_STREAMING_CONNECTION_SECONDS = 30 * 60.0

#: Long-poll drain/heartbeat cadence for :func:`run_streaming_events`
#: (precedent: ``eas/ping.py``'s ``POLL_INTERVAL``, same bare-sleep shape).
STREAMING_POLL_INTERVAL = 1.0

#: How long a streaming connection may sit idle before it writes a keep-alive envelope (an empty
#: ``ConnectionStatus`` ``OK``). [MS-OXWSNTIF] defines none; this is the cadence Exchange keeps
#: (and the EWS Managed API's client expects traffic well inside its 45 s silence limit), and it
#: is under any reverse proxy's idle timeout (nginx's ``proxy_read_timeout`` is 60 s).
#: It is also how often an open stream checks that its credentials still sign in.
STREAMING_KEEPALIVE_INTERVAL = 30.0

#: Streams one account may hold open at once (a Mac keeps one to three): room for several devices.
MAX_STREAMS_PER_USER = 20

#: Streams all accounts together may hold open (each is an open file and a store read a second).
MAX_STREAMS_TOTAL = 100

#: ``Retry-After``, in seconds, of the 503 for a stream over a cap (the web's live stream: same).
STREAMING_RETRY_AFTER_SECONDS = 60

#: Most SubscriptionIds one GetStreamingEvents may name, repeats counted (the Mac names one).
MAX_STREAMING_SUBSCRIPTION_IDS = 20

#: How often :func:`subscription_prune_loop` sweeps idle subscriptions. Cheap (one
#: scan of a handful of rows), and Subscribe prunes opportunistically too, so this
#: only has to bound growth when nobody is subscribing.
SUBSCRIPTION_PRUNE_INTERVAL = 300.0

#: Set by the app's ``on_shutdown`` hook (registered in ``ews/transport.py``'s
#: ``add_ews_routes``): every open streaming connection answers its ``Closed`` chunk
#: and ends, instead of holding the process up for up to 30 minutes.
STREAMING_SHUTDOWN_KEY: web.AppKey[asyncio.Event] = web.AppKey("streaming_shutdown", asyncio.Event)

_WM_TAG = "wm1"

logger = logging.getLogger(__name__)

# The subscription ids a streaming connection currently holds open. A subscription
# in this set is never pruned, however stale its ``last_activity_at`` row says it
# is. Single-process state (the same deployment constraint as the notification
# bus); mutated on the event loop, read from the prune threads, hence the lock.
_open_streams: Counter[str] = Counter()
_open_streams_lock = threading.Lock()


def open_streaming_subscription_ids() -> frozenset[str]:
    """Subscription ids that currently have an open GetStreamingEvents connection."""
    with _open_streams_lock:
        return frozenset(_open_streams)


def _register_open_streams(subscription_ids: list[str]) -> None:
    with _open_streams_lock:
        _open_streams.update(subscription_ids)


def _unregister_open_streams(subscription_ids: list[str]) -> None:
    with _open_streams_lock:
        _open_streams.subtract(subscription_ids)
        for sid in subscription_ids:
            if _open_streams[sid] <= 0:
                del _open_streams[sid]


class StreamAdmission:
    """The open streaming connections, counted per account and in all.

    A stream over either cap is refused and no open one is ended. The web's live stream ends the
    oldest of a user over their cap because its page then polls instead of reconnecting; an EWS
    client opens a new stream whenever one ends, so ending the oldest would only have an
    account's streams take each other's place over and over, while a refused one is asked for
    again later and disturbs nothing. Event-loop thread only: ``admit`` and ``release`` never
    await, so the check and the count cannot be split.
    """

    def __init__(self, per_user: int | None = None, total: int | None = None) -> None:
        self.per_user = MAX_STREAMS_PER_USER if per_user is None else per_user
        self.total = MAX_STREAMS_TOTAL if total is None else total
        self._by_user: Counter[int] = Counter()
        self._open = 0

    @property
    def open_streams(self) -> int:
        return self._open

    def streams_of(self, user_id: int) -> int:
        return self._by_user[user_id]

    def admit(self, user_id: int) -> bool:
        """Count a new stream of ``user_id`` and say yes; over a cap, say no and count nothing."""
        if self._open >= self.total or self._by_user[user_id] >= self.per_user:
            return False
        self._by_user[user_id] += 1
        self._open += 1
        return True

    def release(self, user_id: int) -> None:
        """A stream that was admitted has ended."""
        self._open -= 1
        self._by_user[user_id] -= 1
        if self._by_user[user_id] <= 0:
            del self._by_user[user_id]


#: The app's :class:`StreamAdmission` (set by ``ews/transport.py``'s ``add_ews_routes``).
STREAM_ADMISSION_KEY: web.AppKey[StreamAdmission] = web.AppKey("stream_admission", StreamAdmission)


def prune_subscriptions_once(factory: sessionmaker[Session]) -> int:
    """One sweep of idle subscriptions in its own transaction; returns the count."""
    with session_scope(factory) as session:
        return prune_subscriptions(session, open_streaming_ids=open_streaming_subscription_ids())


async def subscription_prune_loop(
    factory: sessionmaker[Session], interval: float | None = None
) -> None:
    """Sweep idle subscriptions now and then every ``interval`` seconds, forever.

    Started with the app by ``__main__`` (cancelled on cleanup). A failed sweep is
    logged and retried on the next tick -- it must never end the task.
    """
    delay = SUBSCRIPTION_PRUNE_INTERVAL if interval is None else interval
    while True:
        try:
            await asyncio.to_thread(prune_subscriptions_once, factory)
        except Exception:  # noqa: BLE001 - keep the worker alive
            logger.exception("notification subscription prune failed")
        await asyncio.sleep(delay)


# --------------------------------------------------------------------------- #
# Opaque watermark codec (epoch-guarded, like the SyncState codec)
# --------------------------------------------------------------------------- #


def encode_watermark(epoch: str, change_number: int) -> str:
    """Encode ``(epoch, change_number)`` into an opaque WatermarkType string."""
    raw = f"{_WM_TAG}.{epoch}.{change_number}".encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_watermark(value: str, current_epoch: str) -> int | None:
    """Decode a watermark back to its change number, or None if invalid/stale.

    Returns None for a value that is not one of our tokens, or one from a
    different epoch (a rolled-back backup restore) — the caller answers
    ErrorInvalidWatermark.
    """
    try:
        raw = base64.urlsafe_b64decode(value.encode("ascii")).decode("ascii")
    except ValueError:
        return None
    parts = raw.split(".")
    if len(parts) != 3 or parts[0] != _WM_TAG or parts[1] != current_epoch:
        return None
    try:
        change_number = int(parts[2])
    except ValueError:
        return None
    return change_number if change_number >= 0 else None


# --------------------------------------------------------------------------- #
# Request parsing helpers
# --------------------------------------------------------------------------- #


def _text_child(parent: Element, name: str) -> str:
    node = first_child(parent, name)
    return (node.text or "").strip() if node is not None else ""


def _event_types(request: Element) -> set[str] | None:
    """The requested EventTypes, or ``None`` when the list is missing, empty or names a type that
    [MS-OXWSNTIF] 3.1.4.3.4.1 (``NotificationEventTypeType``) does not define.

    ``EventTypes`` is required by the schema and holds at least one ``EventType``; ``StatusEvent``
    is not an enumeration member (it is the server's keep-alive, never subscribed to).
    """
    node = first_child(request, "EventTypes")
    if node is None:
        return None
    types: set[str] = set()
    for child in node:
        if local_name(child.tag) != "EventType":
            return None
        name = (child.text or "").strip()
        if name not in ALL_EVENT_TYPES:
            return None
        types.add(name)
    return types or None


def _subscribes_to_all_folders(request: Element) -> bool:
    """The ``SubscribeToAllFolders`` attribute (an ``xs:boolean``: ``true`` / ``1``)."""
    return request.get("SubscribeToAllFolders", "").strip().lower() in ("true", "1")


def _pull_timeout_minutes(request: Element) -> int | None:
    """The Pull request's ``Timeout`` (minutes idle without GetEvents), or None.

    [MS-OXWSNTIF] §3.1.4.3.4.2 bounds it to 1..1440; an out-of-range value is
    clamped into that range rather than rejected (this server has always accepted
    the request), and an absent or non-numeric one is None -- the pruner then
    applies the schema maximum.
    """
    text = _text_child(request, "Timeout")
    try:
        minutes = int(text)
    except ValueError:
        return None
    return max(MIN_PULL_TIMEOUT_MINUTES, min(MAX_PULL_TIMEOUT_MINUTES, minutes))


def _lookup_subscription(ctx: EwsContext, subscription_id: str) -> NotificationSubscription | None:
    """The caller's subscription for ``subscription_id`` (mailbox-scoped), or None."""
    if not subscription_id:
        return None
    return ctx.session.scalar(
        select(NotificationSubscription).where(
            NotificationSubscription.subscription_id == subscription_id,
            NotificationSubscription.mailbox_id == ctx.mailbox.id,
        )
    )


def _lookup_subscriptions(
    ctx: EwsContext, subscription_ids: list[str]
) -> dict[str, NotificationSubscription]:
    """The caller's subscriptions among ``subscription_ids`` (mailbox-scoped), by id: ONE query
    however many ids are named (a request names at most :data:`MAX_STREAMING_SUBSCRIPTION_IDS`)."""
    wanted = list(dict.fromkeys(sid for sid in subscription_ids if sid))
    if not wanted:
        return {}
    rows = ctx.session.scalars(
        select(NotificationSubscription).where(
            NotificationSubscription.mailbox_id == ctx.mailbox.id,
            NotificationSubscription.subscription_id.in_(wanted),
        )
    )
    return {row.subscription_id: row for row in rows}


# --------------------------------------------------------------------------- #
# Event XML builders
# --------------------------------------------------------------------------- #


def _timestamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(slots=True)
class _Stamps:
    """The folder change numbers a page of events needs for its ``ChangeKey`` attributes.

    ``ChangeKey`` is ``CK<change number>`` for every EWS id (:func:`encode_change_key`), and
    what GetFolder / GetItem report is the object's *current* change number. A derived event
    already carries that number for the object it is about: the live row's own change number
    for a create / modify, the tombstone's for a delete, the shared move number for a move.
    The *other* folder in an event -- the parent (``ParentFolderId``) and a move's source
    (``OldParentFolderId``) -- is a separate row, so its current change number is read here,
    once per drain, by :func:`_folder_stamps`.
    """

    #: ``fid`` -> the folder's current change number, for every folder an event refers to.
    change_numbers: dict[int, int] = field(default_factory=dict)
    #: The IPM subtree root (``msgfolderroot``), the stand-in parent of a deleted folder.
    root_fid: int | None = None


def _folder_stamps(ctx: EwsContext, events: Iterable[MailboxEvent]) -> _Stamps:
    """Read the change numbers of the folders ``events`` refer to (one or two queries)."""
    wanted: set[int] = set()
    needs_root = False
    for event in events:
        for fid in (event.parent_fid, event.old_parent_fid):
            if fid is not None:
                wanted.add(fid)
        needs_root = needs_root or event.parent_fid is None
    stamps = _Stamps()
    if wanted:
        rows = ctx.session.execute(
            select(Folder.fid, Folder.change_number).where(
                Folder.mailbox_id == ctx.mailbox.id, Folder.fid.in_(wanted)
            )
        )
        stamps.change_numbers = {row.fid: row.change_number for row in rows}
    if needs_root:
        root = ctx.session.execute(
            select(Folder.fid, Folder.change_number).where(
                Folder.mailbox_id == ctx.mailbox.id,
                Folder.special_role == SpecialFolder.ROOT.value,
            )
        ).first()
        if root is not None:
            stamps.root_fid = root.fid
            stamps.change_numbers[root.fid] = root.change_number
    return stamps


def _id_xml(tag: str, opaque: str, change_key: str | None = None) -> str:
    """An ``<t:{tag} Id=.. [ChangeKey=..]/>`` reference element."""
    key = f' ChangeKey="{change_key}"' if change_key is not None else ""
    return f'<t:{tag} Id="{opaque}"{key}/>'


def _folder_ref_xml(tag: str, mailbox_id: int, fid: int, stamps: _Stamps) -> str:
    """A ``FolderIdType`` reference to the *existing* folder ``fid`` with its current ChangeKey.

    A folder that is gone by now (an item tombstone whose folder was deleted since) has no
    current change number: its ``ChangeKey`` is omitted -- optional in ``FolderIdType`` and
    unavoidable, there is nothing left to stamp.
    """
    change_number = stamps.change_numbers.get(fid)
    change_key = encode_change_key(change_number) if change_number is not None else None
    return _id_xml(tag, encode_folder_id(mailbox_id, fid), change_key)


def _status_event_xml(epoch: str, change_number: int) -> str:
    watermark = encode_watermark(epoch, change_number)
    return f"<t:StatusEvent><t:Watermark>{watermark}</t:Watermark></t:StatusEvent>"


def _event_xml(
    mailbox_id: int, epoch: str, event: MailboxEvent, mask: set[str], stamps: _Stamps
) -> list[str]:
    """Map one :class:`MailboxEvent` onto zero or more NTIF event elements.

    A created message that is new mail (``event.is_new_mail``: delivered to a mail folder, not a
    client's own save) yields both CreatedEvent and (if subscribed) NewMailEvent, mirroring
    Exchange firing both for delivered mail.

    Shapes follow ``BaseObjectChangedEventType`` / ``MovedCopiedEventType``: ``Watermark``,
    ``TimeStamp``, ``FolderId`` | ``ItemId``, ``ParentFolderId`` (required), and for a move
    ``OldFolderId`` | ``OldItemId`` then ``OldParentFolderId`` (required). ChangeKeys:

    * the event's own object (``FolderId`` / ``ItemId``): the event's change number -- the live
      row's current one for a create / modify (equal to what GetFolder / GetItem return), the
      tombstone's for a delete (the object's last change; there is no live row to ask);
    * ``ParentFolderId``: the parent's current change number (:class:`_Stamps`);
    * a move: ``ItemId`` is the id the item has now (a move mints a new one; ``ItemId`` is the
      live row's) and ``OldItemId`` the id it had (``event.old_object_id``, the source tombstone's).
      An old id that is not the new one names an item that no longer exists, so it carries no
      ChangeKey; a move that kept its id repeats the move's change number (the store keeps no
      pre-move version). ``OldParentFolderId`` is the source folder's current change number.
    """
    watermark = encode_watermark(epoch, event.change_number)
    timestamp = _timestamp()
    change_key = encode_change_key(event.change_number)
    kind, old_kind = ("FolderId", "OldFolderId") if event.is_folder else ("ItemId", "OldItemId")
    object_id = (
        encode_folder_id(mailbox_id, event.object_id)
        if event.is_folder
        else encode_item_id(mailbox_id, event.object_id)
    )
    obj_id = _id_xml(kind, object_id, change_key)

    # ParentFolderId is required by the schema. Only a folder tombstone lacks a parent (the
    # tombstone does not record where the folder hung), and the usual case is a top-level
    # user folder, so name the IPM root rather than emit an invalid event.
    parent_fid = event.parent_fid if event.parent_fid is not None else stamps.root_fid
    parent = (
        _folder_ref_xml("ParentFolderId", mailbox_id, parent_fid, stamps)
        if parent_fid is not None
        else ""
    )

    head = f"<t:Watermark>{watermark}</t:Watermark><t:TimeStamp>{timestamp}</t:TimeStamp>"

    if event.kind is EventKind.MOVED:
        if "MovedEvent" not in mask:
            return []
        old_mid = event.old_object_id if event.old_object_id is not None else event.object_id
        if event.is_folder:
            old_object_id = object_id
            old_change_key: str | None = change_key
        else:
            old_object_id = encode_item_id(mailbox_id, old_mid)
            old_change_key = change_key if old_mid == event.object_id else None
        old_id = _id_xml(old_kind, old_object_id, old_change_key)
        old_parent = (
            _folder_ref_xml("OldParentFolderId", mailbox_id, event.old_parent_fid, stamps)
            if event.old_parent_fid is not None
            else ""
        )
        return [f"<t:MovedEvent>{head}{obj_id}{parent}{old_id}{old_parent}</t:MovedEvent>"]

    def simple(name: str) -> str:
        return f"<t:{name}>{head}{obj_id}{parent}</t:{name}>"

    if event.kind is EventKind.DELETED:
        return [simple("DeletedEvent")] if "DeletedEvent" in mask else []
    if event.kind is EventKind.MODIFIED:
        return [simple("ModifiedEvent")] if "ModifiedEvent" in mask else []

    # CREATED
    out: list[str] = []
    if "CreatedEvent" in mask:
        out.append(simple("CreatedEvent"))
    if event.is_new_mail and "NewMailEvent" in mask:
        out.append(simple("NewMailEvent"))
    return out


def _notification_xml(
    element: str,
    subscription_id: str,
    events_xml: list[str],
    *,
    previous_watermark: str | None = None,
    more_events: bool | None = None,
) -> str:
    """One ``NotificationType`` element: ``SubscriptionId``, ``PreviousWatermark``?,
    ``MoreEvents``?, then the events. ``element`` is the qualified name the *enclosing* schema
    type gives it: ``m:Notification`` in a GetEvents response, ``t:Notification`` inside a
    streaming ``m:Notifications``."""
    previous = (
        f"<t:PreviousWatermark>{previous_watermark}</t:PreviousWatermark>"
        if previous_watermark is not None
        else ""
    )
    more = (
        f"<t:MoreEvents>{'true' if more_events else 'false'}</t:MoreEvents>"
        if more_events is not None
        else ""
    )
    return (
        f"<{element}>"
        f"<t:SubscriptionId>{subscription_id}</t:SubscriptionId>"
        f"{previous}{more}{''.join(events_xml)}"
        f"</{element}>"
    )


def _streaming_notification_xml(subscription_id: str, events_xml: list[str]) -> str:
    """A streaming ``Notification``: ``t:Notification`` under ``m:Notifications`` ([MS-OXWSNTIF]
    ``NonEmptyArrayOfNotificationsType`` is a types-namespace array of ``t:Notification``)."""
    return _notification_xml("t:Notification", subscription_id, events_xml)


def _error_subscription_ids_xml(subscription_ids: list[str]) -> str:
    """``m:ErrorSubscriptionIds`` -- the requested subscription ids that are invalid (escaped:
    they are client-supplied)."""
    if not subscription_ids:
        return ""
    ids = "".join(f"<t:SubscriptionId>{escape(sid)}</t:SubscriptionId>" for sid in subscription_ids)
    return f"<m:ErrorSubscriptionIds>{ids}</m:ErrorSubscriptionIds>"


def _too_many_subscription_ids() -> str:
    """The answer to a GetStreamingEvents that names more than
    :data:`MAX_STREAMING_SUBSCRIPTION_IDS` subscriptions: the operation's one Error message and
    nothing served, the ids not echoed. [MS-OXWSNTIF] states no limit, so the code is the one
    [MS-OXWSCDATA] has for the condition. There is no message per id to put
    ``ErrorBatchProcessingStopped`` on (the response holds one message), and serving only the
    first ids would leave the others' events undelivered without a word."""
    return operation_response(
        "GetStreamingEvents",
        [response_message("GetStreamingEvents", "Error", "ErrorExceededSubscriptionCount")],
    )


def _derive_page(
    ctx: EwsContext, subscription: NotificationSubscription, watermark: int
) -> tuple[list[str], int, bool]:
    """Derive + render one page of the events for a subscription from ``watermark``.

    Returns (event XML fragments, the position after the page, more-events). Pure: it does not
    touch the subscription row -- whoever delivers the page decides when it counts as consumed.
    """
    scope = (
        None if subscription.all_folders else {int(x) for x in json.loads(subscription.folder_fids)}
    )
    mask = {str(x) for x in json.loads(subscription.event_types)}
    derived = derive_events(
        ctx.session,
        ctx.mailbox.id,
        watermark,
        folder_fids=scope,
        max_changes=MAX_EVENTS_PER_GET,
    )
    stamps = _folder_stamps(ctx, derived.events)
    events_xml: list[str] = []
    for event in derived.events:
        events_xml.extend(_event_xml(ctx.mailbox.id, ctx.mailbox.sync_epoch, event, mask, stamps))
    return events_xml, derived.new_watermark, derived.more_events


def _drain(
    ctx: EwsContext, subscription: NotificationSubscription, watermark: int
) -> tuple[list[str], int, bool]:
    """:func:`_derive_page`, then advance the subscription's stored high-water mark.

    For the request/response paths (pull ``GetEvents``, single-shot ``GetStreamingEvents``): the
    mark moves in the transaction that renders the reply, so a reply that never reaches the client
    has already consumed its events. A pull client passes its own watermark, so it re-reads them; a
    held streaming connection does NOT use this -- it advances the mark only after a chunk is
    written (:func:`_serve_stream`).
    """
    events_xml, new_watermark, more = _derive_page(ctx, subscription, watermark)
    subscription.watermark = max(subscription.watermark, new_watermark)
    return events_xml, new_watermark, more


# --------------------------------------------------------------------------- #
# Operations
# --------------------------------------------------------------------------- #


@operation("Subscribe")
def handle_subscribe(ctx: EwsContext) -> str:
    """Create a pull or streaming subscription ([MS-OXWSNTIF] 3.1.4.3).

    The request is checked against the schema and the spec text before anything is created:

    * ``EventTypes`` is required, non-empty, and only ``NotificationEventTypeType`` names
      (``ErrorSchemaValidation`` otherwise);
    * ``SubscribeToAllFolders="true"`` "and FolderIds MUST be null or empty", and a subscription
      with neither names no folders at all (``ErrorInvalidSubscriptionRequest`` for both);
    * a ``Watermark`` (``BaseSubscriptionRequestType``; the streaming type has none, but a
      streaming request that carries one is read the same way) is the bookmark to resume from:
      the subscription starts THERE, so a client that lost its subscription (expiry, a restart)
      and re-subscribes with the last watermark it saw misses nothing. A token that is not one of
      ours, is from another epoch, or is ahead of the mailbox is ``ErrorInvalidWatermark``.

    A pull ``Timeout`` outside 1..1440 is clamped and an absent one read as the maximum -- the
    one leniency kept, because this server has always accepted it.
    """

    def error(code: str, why: str = "") -> str:
        if why:
            # A refused shape names no client data; the log is how a real client that sends
            # an unexpected one is noticed (the access log records the error code only).
            logger.warning("Subscribe refused (%s): %s", code, why)
        return operation_response("Subscribe", [response_message("Subscribe", "Error", code)])

    pull = first_child(ctx.request, "PullSubscriptionRequest")
    streaming = first_child(ctx.request, "StreamingSubscriptionRequest")
    request = pull if pull is not None else streaming
    if request is None:
        # PushSubscriptionRequest (or nothing) -- not implemented.
        return error("ErrorInvalidSubscriptionRequest")
    kind = "Pull" if pull is not None else "Streaming"

    event_types = _event_types(request)
    if event_types is None:
        return error("ErrorSchemaValidation", f"{kind} request: EventTypes missing/empty/unknown")

    folder_ids_node = first_child(request, "FolderIds")
    named = (
        [e for e in folder_ids_node if local_name(e.tag) in ("DistinguishedFolderId", "FolderId")]
        if folder_ids_node is not None
        else []
    )
    all_folders = _subscribes_to_all_folders(request)
    if all_folders == bool(named):
        # Both (FolderIds "MUST be null or empty" with SubscribeToAllFolders) or neither.
        return error(
            "ErrorInvalidSubscriptionRequest",
            f"{kind} request: "
            + ("SubscribeToAllFolders with FolderIds" if all_folders else "no folders named"),
        )

    start = current_watermark(ctx.session, ctx.mailbox.id)
    watermark_node = first_child(request, "Watermark")
    if watermark_node is not None:
        requested = decode_watermark((watermark_node.text or "").strip(), ctx.mailbox.sync_epoch)
        if requested is None or requested > start:
            return error("ErrorInvalidWatermark", f"{kind} request: unusable Watermark")
        start = requested

    fids: list[int] = []
    for element in named:
        folder = folder_for_reference(ctx.session, ctx.mailbox, element)
        if folder is None:
            return error("ErrorFolderNotFound")
        fids.append(folder.fid)

    # Drop subscriptions nobody has used within their lifetime before adding another,
    # so the table stays bounded even when the periodic sweep has not run yet.
    prune_subscriptions(ctx.session, open_streaming_ids=open_streaming_subscription_ids())

    subscription_id = uuid4().hex
    ctx.session.add(
        NotificationSubscription(
            mailbox_id=ctx.mailbox.id,
            subscription_id=subscription_id,
            kind=kind,
            all_folders=all_folders,
            folder_fids=json.dumps(fids),
            event_types=json.dumps(sorted(event_types)),
            watermark=start,
            last_activity_at=datetime.now(UTC),
            timeout_minutes=_pull_timeout_minutes(request) if kind == "Pull" else None,
        )
    )
    ctx.session.flush()

    inner = f"<m:SubscriptionId>{subscription_id}</m:SubscriptionId>"
    if kind == "Pull":
        inner += f"<m:Watermark>{encode_watermark(ctx.mailbox.sync_epoch, start)}</m:Watermark>"
    return operation_response(
        "Subscribe", [response_message("Subscribe", "Success", "NoError", inner)]
    )


@operation("GetEvents")
def handle_get_events(ctx: EwsContext) -> str:
    def error(code: str) -> str:
        return operation_response("GetEvents", [response_message("GetEvents", "Error", code)])

    subscription_id = _text_child(ctx.request, "SubscriptionId")
    subscription = _lookup_subscription(ctx, subscription_id)
    if subscription is None:
        return error("ErrorSubscriptionNotFound")
    subscription.last_activity_at = datetime.now(UTC)  # the client is polling: not idle

    watermark_token = _text_child(ctx.request, "Watermark")
    if watermark_token:
        watermark = decode_watermark(watermark_token, ctx.mailbox.sync_epoch)
        if watermark is None:
            return error("ErrorInvalidWatermark")
    else:
        watermark = subscription.watermark

    events_xml, new_watermark, more_events = _drain(ctx, subscription, watermark)
    ctx.session.flush()
    if not events_xml:
        events_xml = [_status_event_xml(ctx.mailbox.sync_epoch, new_watermark)]

    # GetEventsResponseMessageType declares its own (messages-namespace) Notification element.
    notification = _notification_xml(
        "m:Notification",
        subscription_id,
        events_xml,
        previous_watermark=encode_watermark(ctx.mailbox.sync_epoch, watermark),
        more_events=more_events,
    )
    return operation_response(
        "GetEvents", [response_message("GetEvents", "Success", "NoError", notification)]
    )


@operation("Unsubscribe")
def handle_unsubscribe(ctx: EwsContext) -> str:
    subscription_id = _text_child(ctx.request, "SubscriptionId")
    subscription = _lookup_subscription(ctx, subscription_id)
    if subscription is None:
        return operation_response(
            "Unsubscribe", [response_message("Unsubscribe", "Error", "ErrorSubscriptionNotFound")]
        )
    ctx.session.delete(subscription)
    ctx.session.flush()
    return operation_response(
        "Unsubscribe", [response_message("Unsubscribe", "Success", "NoError")]
    )


@operation("GetStreamingEvents")
def handle_get_streaming_events(ctx: EwsContext) -> str:
    def error(code: str, invalid_ids: list[str]) -> str:
        return operation_response(
            "GetStreamingEvents",
            [
                response_message(
                    "GetStreamingEvents", "Error", code, _error_subscription_ids_xml(invalid_ids)
                )
            ],
        )

    ids_node = first_child(ctx.request, "SubscriptionIds")
    subscription_ids: list[str] = []
    if ids_node is not None:
        for child in ids_node:
            if local_name(child.tag) == "SubscriptionId" and child.text:
                subscription_ids.append(child.text.strip())
    # This registry handler only ever runs for a request with no usable
    # ConnectionTimeout (absent/0/unparseable) — ews/transport.py::handle_post
    # diverts a ConnectionTimeout > 0 request to run_streaming_events below
    # before dispatch, so it never reaches here. A single-shot drain.
    if len(subscription_ids) > MAX_STREAMING_SUBSCRIPTION_IDS:
        return _too_many_subscription_ids()

    found = _lookup_subscriptions(ctx, subscription_ids)
    invalid_ids = [sid for sid in subscription_ids if sid not in found]
    if invalid_ids:
        return error("ErrorSubscriptionNotFound", invalid_ids)

    notifications: list[str] = []
    for subscription in (found[sid] for sid in subscription_ids):
        subscription.last_activity_at = datetime.now(UTC)
        events_xml, _new_watermark, _more = _drain(ctx, subscription, subscription.watermark)
        if events_xml:
            notifications.append(
                _streaming_notification_xml(subscription.subscription_id, events_xml)
            )
    ctx.session.flush()

    inner = ""
    if notifications:
        inner += f"<m:Notifications>{''.join(notifications)}</m:Notifications>"
    inner += "<m:ConnectionStatus>OK</m:ConnectionStatus>"
    return operation_response(
        "GetStreamingEvents",
        [response_message("GetStreamingEvents", "Success", "NoError", inner)],
    )


# --------------------------------------------------------------------------- #
# Streaming long-poll (parallel transport branch — [MS-OXWSNTIF])
# --------------------------------------------------------------------------- #
#
# The registry contract (``OperationHandler = Callable[[EwsContext], str]``,
# ews/operations/base.py) runs every handler off the event loop in a thread and
# expects one buffered ``str`` back — it physically cannot hold an HTTP
# connection open. So a true chunked long-poll is a *parallel* async branch
# that ``ews/transport.py``'s ``handle_post`` dispatches to directly, before
# the threaded registry path, whenever the request is GetStreamingEvents with
# a strictly-positive ``ConnectionTimeout``. Everything below this line is
# that branch; ``handle_get_streaming_events`` above stays the single-shot
# fallback, unchanged.


def streaming_connection_timeout_minutes(request: Element) -> int | None:
    """The request's ``ConnectionTimeout``, in minutes, or ``None`` when unusable.

    ``None`` covers absent, empty, non-numeric, and non-positive values — every
    case that keeps the request on the existing single-shot registry path
    (:func:`handle_get_streaming_events`). A strictly-positive value is what
    switches ``ews/transport.py::handle_post`` onto :func:`run_streaming_events`.
    """
    text = _text_child(request, "ConnectionTimeout")
    if not text:
        return None
    try:
        minutes = int(text)
    except ValueError:
        return None
    return minutes if minutes > 0 else None


def _streaming_subscription_ids(request: Element) -> list[str]:
    """The ``m:SubscriptionIds``' ``t:SubscriptionId`` texts, in order."""
    ids_node = first_child(request, "SubscriptionIds")
    if ids_node is None:
        return []
    return [
        child.text.strip()
        for child in ids_node
        if local_name(child.tag) == "SubscriptionId" and child.text
    ]


def _open_streaming_connection(
    factory: sessionmaker[Session],
    cache: AuthCache,
    auth_header: str | None,
    header: RequestHeader,
) -> tuple[int, int]:
    """Authenticate and resolve the effective mailbox once, at connection open.

    Runs in a short-lived thread BEFORE ``resp.prepare()`` is ever called (see
    ``run_streaming_events`` / ``ews/transport.py::handle_post``), so a bad
    credential (``AuthError``) or a denied ``ExchangeImpersonation`` target
    (``ImpersonationDeniedError``) still surface as the server's ordinary
    buffered 401 / ``soap:Sender`` fault — once ``prepare()`` runs, the HTTP
    status and headers are already on the wire and neither can be corrected.
    Returns the effective mailbox id and the signed-in user's id (the account the stream
    caps count it for, whichever mailbox it watches); each per-drain session below re-fetches
    the mailbox fresh by id rather than holding this session (or its ORM
    objects) open for the connection's lifetime.
    """
    with session_scope(factory) as session:
        user = authenticate(session, parse_basic_auth(auth_header), cache)
        principal_mailbox = mailbox_for(session, user)
        access = build_access_context(session, user, principal_mailbox, header)
        return access.effective_mailbox.id, user.id


@dataclass(slots=True)
class _StreamPass:
    """What one drain pass over a streaming connection's subscriptions found."""

    #: One ``t:Notification`` per subscription that has events to deliver (empty = nothing new).
    notifications: list[str] = field(default_factory=list)
    #: The connection's read position after the pass, per subscription id.
    positions: dict[str, int] = field(default_factory=dict)
    #: A subscription has another page of events waiting: drain again without sleeping.
    more: bool = False
    #: ``ErrorSubscriptionNotFound`` when an id no longer resolves (Unsubscribe raced the
    #: connection, or the subscription was pruned), else ``None``; ``invalid_ids`` names them.
    error_code: str | None = None
    invalid_ids: list[str] = field(default_factory=list)


def _stream_drain(
    factory: sessionmaker[Session],
    mailbox_id: int,
    header: RequestHeader,
    op_element: Element,
    subscription_ids: list[str],
    positions: dict[str, int],
) -> _StreamPass:
    """One READ-ONLY drain pass, in a fresh short-lived session (never one session held open
    for the whole connection -- SQLite writer-blocking).

    ``positions`` is the connection's own read position per subscription id; a subscription not in
    it yet starts at its stored watermark, which is the last position a chunk was written for
    (:func:`_persist_stream`). Nothing is written here: the events are only *read*, and count as
    consumed when :func:`_serve_stream` has written the chunk that carries them. A subscription id
    that no longer resolves answers ``"ErrorSubscriptionNotFound"`` with every such id. The
    subscriptions are read with one query, however many ids the connection names.
    """
    with session_scope(factory) as session:
        mailbox = session.get(Mailbox, mailbox_id)
        assert mailbox is not None  # resolved by id in _open_streaming_connection
        ctx = EwsContext(
            session=session,
            user=mailbox.owner,
            mailbox=mailbox,
            access=AccessContext(
                principal=mailbox.owner,
                principal_mailbox=mailbox,
                effective_mailbox=mailbox,
                session=session,
            ),
            request=op_element,
            header=header,
        )
        found = _lookup_subscriptions(ctx, subscription_ids)
        invalid_ids = [sid for sid in subscription_ids if sid not in found]
        if invalid_ids:
            return _StreamPass(error_code="ErrorSubscriptionNotFound", invalid_ids=invalid_ids)

        result = _StreamPass()
        for sid in subscription_ids:
            subscription = found[sid]
            start = positions.get(sid, subscription.watermark)
            events_xml, new_position, more = _derive_page(ctx, subscription, start)
            result.positions[sid] = max(start, new_position)
            result.more = result.more or more
            if events_xml:
                result.notifications.append(_streaming_notification_xml(sid, events_xml))
        return result


def _persist_stream(
    factory: sessionmaker[Session], mailbox_id: int, delivered: dict[str, int]
) -> None:
    """Record that a chunk was written: the connection's subscriptions are in use, and their stored
    watermark moves up to ``delivered`` (never down -- another path may have moved it further).

    Runs only AFTER the write: a connection that drops with a chunk unwritten leaves the old
    watermark, so a reconnect with the same ``SubscriptionId`` is sent the events again.
    """
    now = datetime.now(UTC)
    with session_scope(factory) as session:
        for sid, position in delivered.items():
            session.execute(
                update(NotificationSubscription)
                .where(
                    NotificationSubscription.mailbox_id == mailbox_id,
                    NotificationSubscription.subscription_id == sid,
                    NotificationSubscription.watermark < position,
                )
                .values(watermark=position)
            )
        touch_subscriptions(session, mailbox_id, list(delivered), now)


def _touch_streaming(
    factory: sessionmaker[Session], mailbox_id: int, subscription_ids: list[str]
) -> None:
    """Stamp the connection's subscriptions as just used (connect / disconnect)."""
    with session_scope(factory) as session:
        touch_subscriptions(session, mailbox_id, subscription_ids)


def _streaming_chunk(
    notifications: list[str],
    *,
    response_class: str = "Success",
    code: str = "NoError",
    connection_status: str = "OK",
    error_subscription_ids: list[str] | None = None,
) -> str:
    """One complete SOAP envelope for a single dribbled/heartbeat/close chunk.

    ``connection_status`` defaults to ``OK`` for the intermediate dribble/
    heartbeat chunks that keep the connection open. Per [MS-OXWSNTF] the
    *final* chunk that ends the long-poll (``ConnectionTimeout`` elapsed, no
    error) MUST instead report ``Closed`` — callers ending the connection
    pass ``connection_status="Closed"`` explicitly (see
    :func:`run_streaming_events`); a client that sees ``OK`` on the chunk
    that precedes ``write_eof()`` would misread an orderly close as an
    exceptional disconnect.
    """
    inner = ""
    if notifications:
        inner = f"<m:Notifications>{''.join(notifications)}</m:Notifications>"
    # GetStreamingEventsResponseMessageType order: Notifications, ErrorSubscriptionIds,
    # ConnectionStatus.
    inner += _error_subscription_ids_xml(error_subscription_ids or [])
    if response_class == "Success":
        inner += f"<m:ConnectionStatus>{connection_status}</m:ConnectionStatus>"
    message = response_message("GetStreamingEvents", response_class, code, inner)
    return build_response_envelope(operation_response("GetStreamingEvents", [message]))


async def run_streaming_events(
    request: web.Request,
    factory: sessionmaker[Session],
    cache: AuthCache,
    auth_header: str | None,
    header: RequestHeader,
    op_element: Element,
    timeout_minutes: int,
) -> web.StreamResponse:
    """True [MS-OXWSNTIF] chunked long-poll for GetStreamingEvents.

    Holds the HTTP response open (``aiohttp.web.StreamResponse``) and writes one complete
    ``GetStreamingEventsResponse`` SOAP envelope per delivery (:func:`_serve_stream`: the first
    at once, events as they commit, an empty keep-alive when idle) — never batched, each chunk
    is its own ``write()`` call (which itself drains the transport) — until
    ``ConnectionTimeout`` (minutes, converted via
    :data:`CONNECTION_TIMEOUT_SECONDS_PER_MINUTE` and clamped to
    :data:`MAX_STREAMING_CONNECTION_SECONDS`) elapses, then writes a final
    ``ConnectionStatus`` close chunk and ``write_eof()``s. A service shutdown
    (the ``on_shutdown`` hook sets :data:`STREAMING_SHUTDOWN_KEY`) ends the loop
    early through the same close chunk.

    Called only from ``ews/transport.py::handle_post``'s streaming branch —
    never on the threaded registry path (a ``str``-returning handler cannot
    hold a connection open). Authenticates ONCE, before ``resp.prepare()`` (see
    :func:`_open_streaming_connection`); every subsequent drain runs in a
    fresh, short-lived session via :func:`_stream_drain`. The poll sleep ends early on the
    service-shutdown event and, when the notification bus is mounted, on a commit to the mailbox
    (:func:`_wait_or_stopping`).

    A request that names more than :data:`MAX_STREAMING_SUBSCRIPTION_IDS` subscriptions is
    answered, right after that authentication, with the one Error message of
    :func:`_too_many_subscription_ids` and no stream is opened. Then the stream is counted
    against its account's cap and the global one (:class:`StreamAdmission`), still before
    ``resp.prepare()``: over either it is answered ``503`` with a ``Retry-After`` instead, the way
    the web's live stream refuses past its cap.
    """
    subscription_ids = _streaming_subscription_ids(op_element)
    mailbox_id, user_id = await asyncio.to_thread(
        _open_streaming_connection, factory, cache, auth_header, header
    )
    if len(subscription_ids) > MAX_STREAMING_SUBSCRIPTION_IDS:
        access_record(request).add_error("ErrorExceededSubscriptionCount")
        return web.Response(
            text=build_response_envelope(_too_many_subscription_ids()),
            content_type="text/xml",
            charset="utf-8",
        )
    streams = request.app[STREAM_ADMISSION_KEY]
    if not streams.admit(user_id):
        access_record(request).add_error("ErrorServerBusy")
        return web.Response(
            status=503,
            text="Too many streaming connections.",
            headers={"Retry-After": str(STREAMING_RETRY_AFTER_SECONDS)},
        )

    try:
        # Mark the subscriptions in use BEFORE stamping their rows, so the pruner (which
        # skips every open id) can never see a stale row without also seeing the open
        # connection. On the way out, stamp them again so the idle clock restarts at the
        # disconnect, not at the connect: a connection that lived its full 30 minutes
        # must not leave a subscription that looks 30 minutes idle.
        _register_open_streams(subscription_ids)
        try:
            await asyncio.to_thread(_touch_streaming, factory, mailbox_id, subscription_ids)
            return await _serve_stream(
                request,
                factory,
                cache,
                auth_header,
                mailbox_id,
                header,
                op_element,
                subscription_ids,
                timeout_minutes,
            )
        finally:
            try:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(_touch_streaming, factory, mailbox_id, subscription_ids)
            finally:
                _unregister_open_streams(subscription_ids)
    finally:
        streams.release(user_id)


async def _wait_or_stopping(
    stopping: asyncio.Event, delay: float, wake: Subscription | None = None
) -> bool:
    """Sleep up to ``delay`` seconds; True if the service started shutting down meanwhile.

    With a ``wake`` subscription the sleep also ends when a change to the mailbox commits, so the
    caller drains it now instead of at the end of the poll interval.
    """
    if wake is None:
        try:
            await asyncio.wait_for(stopping.wait(), delay)
        except TimeoutError:
            return False
        return True
    stop_task = asyncio.ensure_future(stopping.wait())
    wake_task = asyncio.ensure_future(wake.wait(delay))
    try:
        await asyncio.wait({stop_task, wake_task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (stop_task, wake_task):
            task.cancel()
        await asyncio.gather(stop_task, wake_task, return_exceptions=True)
    return stopping.is_set()


async def _write_chunk(request: web.Request, resp: web.StreamResponse, chunk: str) -> None:
    """Write one envelope to the stream and hand it to capture mode (a no-op unless it is on)."""
    data = chunk.encode("utf-8")
    await resp.write(data)
    note_stream_chunk(request, data)


def _credentials_pass(
    factory: sessionmaker[Session], cache: AuthCache, auth_header: str | None
) -> bool:
    """Whether the credentials a stream opened with still sign in (runs in a worker thread).

    The look a held Ping takes at each of its wake-ups (``eas/ping.py``'s ``_recheck``): through
    the cache, whose entry counts only for the password hash it was made against, so a password
    that was changed since costs one password check and is refused, and a switched-off account is
    refused at once. Any other failure is not an answer and propagates.
    """
    try:
        with session_scope(factory) as session:
            authenticate(session, parse_basic_auth(auth_header), cache)
    except AuthError:
        return False
    return True


async def _serve_stream(
    request: web.Request,
    factory: sessionmaker[Session],
    cache: AuthCache,
    auth_header: str | None,
    mailbox_id: int,
    header: RequestHeader,
    op_element: Element,
    subscription_ids: list[str],
    timeout_minutes: int,
) -> web.StreamResponse:
    """The post-authentication half of :func:`run_streaming_events`: open the chunked response and
    deliver events until the deadline.

    * **First byte at once.** The first pass runs before any wait: it writes the events that are
      already pending, else an empty ``ConnectionStatus`` ``OK`` envelope -- the answer Exchange
      gives the moment a streaming request is accepted ([MS-OXWSNTIF] defines no heartbeat; the
      cadence below is the EWS Managed API's: its client treats a stream silent for 45 s as dead).
    * **Events are written as their own envelope, as soon as they exist** (a commit wakes the
      pass at once, :func:`_wait_or_stopping`; otherwise it re-checks every
      :data:`STREAMING_POLL_INTERVAL`). A quiet stream is not chattered at: it gets an empty ``OK``
      envelope every :data:`STREAMING_KEEPALIVE_INTERVAL` seconds, no ``StatusEvent`` (that is a
      pull construct -- a streaming client has no watermark to carry).
    * **Delivery, then consumption.** The connection keeps its own read position per
      subscription in memory. The stored ``NotificationSubscription.watermark`` advances only AFTER
      a chunk is written, so a connection that dies with events in flight (sleep, NAT, proxy
      reset) leaves them to the reconnect with the same ``SubscriptionId``, which starts from the
      stored mark. A write the kernel accepts into a half-open socket cannot be told from a
      delivered one -- EWS streaming has no acknowledgement, on Exchange either.
    * **Still signed in.** The credentials the stream opened with are checked again every
      :data:`STREAMING_KEEPALIVE_INTERVAL` seconds, written to or not (:func:`_credentials_pass`).
      Once they no longer sign in the stream ends like an elapsed ``ConnectionTimeout``, with the
      ``Closed`` chunk: the status line went out with the first byte, so a 401 is too late, and the
      client's ordinary reconnect is asked for the credentials again. Events not yet written wait
      behind the stored watermark for whoever signs in next.
    """
    resp = web.StreamResponse(status=200)
    resp.content_type = "text/xml"
    resp.charset = "utf-8"
    try:
        await resp.prepare(request)
    except ConnectionResetError as exc:
        # The client was gone before the status line could be written (a connection closed within
        # milliseconds of opening). There is nobody to answer and no server fault: the access log
        # makes a quiet ``499`` of it (as of a hang-up mid-body), and ``run_streaming_events``'s
        # ``finally`` still runs. Nothing was consumed: the events stay behind the stored watermark.
        raise ClientClosedRequestError("the client closed the stream before it was opened") from exc

    loop = asyncio.get_running_loop()
    seconds = min(
        timeout_minutes * CONNECTION_TIMEOUT_SECONDS_PER_MINUTE, MAX_STREAMING_CONNECTION_SECONDS
    )
    deadline = loop.time() + seconds
    stopping = request.app[STREAMING_SHUTDOWN_KEY]
    # When this application also serves EAS, its bus is mounted on it: a committed change to the
    # mailbox (from any protocol) ends the poll sleep at once. Standalone EWS apps keep the
    # plain timed poll.
    bus = request.app.get(BUS_KEY)
    wake = bus.subscribe([mailbox_changed_key(mailbox_id)]).open() if bus is not None else None

    positions: dict[str, int] = {}
    last_write: float | None = None  # None until the first chunk: that one is due at once
    last_checked = loop.time()  # the credentials were checked when the stream opened
    try:
        # A service shutdown ends the loop like an elapsed ConnectionTimeout does:
        # fall through to the same ``Closed`` chunk. Nothing is lost -- events not yet
        # written stay behind the subscription's stored watermark for the next connection.
        while loop.time() < deadline and not stopping.is_set():
            if loop.time() - last_checked >= STREAMING_KEEPALIVE_INTERVAL:
                if not await asyncio.to_thread(_credentials_pass, factory, cache, auth_header):
                    logger.info("closing a stream: its credentials no longer sign in")
                    break  # the same ``Closed`` end: the client reconnects and is asked again
                last_checked = loop.time()
            result = await asyncio.to_thread(
                _stream_drain, factory, mailbox_id, header, op_element, subscription_ids, positions
            )
            if result.error_code is not None:
                access_record(request).add_error(result.error_code)
                await _write_chunk(
                    request,
                    resp,
                    _streaming_chunk(
                        [],
                        response_class="Error",
                        code=result.error_code,
                        error_subscription_ids=result.invalid_ids,
                    ),
                )
                await resp.write_eof()
                return resp
            positions.update(result.positions)
            now = loop.time()
            if (
                result.notifications
                or last_write is None
                or now - last_write >= STREAMING_KEEPALIVE_INTERVAL
            ):
                # An empty list is the keep-alive: ``ConnectionStatus`` OK and nothing else.
                await _write_chunk(request, resp, _streaming_chunk(result.notifications))
                last_write = loop.time()
                await _persist_written(factory, mailbox_id, positions)
            if result.more:
                continue  # another page is waiting: no sleep
            until_keepalive = last_write + STREAMING_KEEPALIVE_INTERVAL - loop.time()
            until_check = last_checked + STREAMING_KEEPALIVE_INTERVAL - loop.time()
            delay = min(
                deadline - loop.time(), STREAMING_POLL_INTERVAL, until_keepalive, until_check
            )
            if await _wait_or_stopping(stopping, max(delay, 0.0), wake):
                break

        await _write_chunk(request, resp, _streaming_chunk([], connection_status="Closed"))
        await resp.write_eof()
    except ConnectionResetError:
        # The client closed the streaming (GetStreamingEvents) connection mid-poll;
        # a long-poll write to a gone transport is benign — end quietly, no traceback.
        # Whatever that chunk carried was never persisted, so it is still pending.
        pass
    finally:
        if wake is not None:
            wake.close()
    return resp


def _log_failed_persist(task: asyncio.Future[None]) -> None:
    """Done-callback of a persist task: report its failure (it may outlive the awaiting handler)."""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error("could not record the streaming position of a written chunk", exc_info=error)


async def _persist_written(
    factory: sessionmaker[Session], mailbox_id: int, positions: dict[str, int]
) -> None:
    """:func:`_persist_stream` after a successful write; a failed persist is logged, never fatal
    (the next write persists the later position, and a reconnect meanwhile only re-reads).

    The persist is SHIELDED from the connection task's cancellation. aiohttp cancels a handler when
    its client goes away (always under its test server; in a real deployment when a shutdown has
    to be forced), and cancelling an ``await asyncio.to_thread(...)`` also cancels a work item the
    pool has not started. A chunk is already on the wire by now, so dropping its persist would leave
    the watermark behind a delivery and the reconnect would send the event twice; shielded, the
    persist runs to completion whoever is still waiting for it.
    """
    persist = asyncio.ensure_future(
        asyncio.to_thread(_persist_stream, factory, mailbox_id, dict(positions))
    )
    persist.add_done_callback(_log_failed_persist)
    with contextlib.suppress(Exception):  # logged by the callback; the stream must go on
        await asyncio.shield(persist)
