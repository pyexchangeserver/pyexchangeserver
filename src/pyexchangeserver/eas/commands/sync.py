"""Sync ([MS-ASCMD] 2.2.1.21) — item synchronization for a collection.

Read path (server -> client): compute item deltas over the reviewed
``sync_folder_items`` and serialize Add/Change/Delete with the Email data class,
honoring WindowSize paging and BodyPreference/truncation. Write path
(client -> server): apply Add/Change/Delete (DeletesAsMoves), answer Fetch,
and report per-command Responses; Change uses replace semantics with the
airsync:Supported ghosting rules ([MS-ASCMD] R879, 2.2.3.184).

Priming (SyncKey 0) returns a fresh key and no items; the client's next Sync
returns the collection contents. A command-free poll with no changes to report
gets an empty response (headers only, [MS-ASCMD] R656/R667) exactly as Exchange
answers it; a Sync carrying client Commands is always acked with a Collection
block. Only the Email class is wired here; PIM classes attach in Phase 2 by
keying on the folder's class.

The Fetches of one request, all its collections together, are answered up to
the data budget that ItemOperations answers its own under
(``itemoperations.MAX_ANSWER_BYTES``). The first that does not fit, and every
one after it, is Status 16 ("Retry", [MS-ASCMD] 2.2.3.177.17); the first Fetch
to serve anything is never refused for its size alone.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import Select, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload, sessionmaker

from ... import itemactions, outgoing
from ...content.headerguard import HeaderLimits
from ...pendingsend import forget_pending_sends
from ...smtp.submission import HUGE_SEND_BYTES, large_message_slot
from ...store import (
    ChangeKind,
    Folder,
    Item,
    ItemDelta,
    Mailbox,
    SpecialFolder,
    SyncClientAdd,
    SyncState,
    current_watermark,
    delete_item,
    sync_folder_items,
)
from ...store.service import folder_by_role
from ...unreadable import UNREADABLE
from .. import held
from ..dataclasses import (
    BodyPartPreference,
    BodyPreference,
    CalendarClass,
    DataClass,
    EmailClass,
    UnsupportedChangeError,
    class_fence,
    for_folder,
)
from ..dataclasses.calendar import (
    RESERVED_CALENDAR_TYPES,
    find_by_client_uid,
    occurrence_named,
)
from ..dataclasses.email import (
    AddedAttachment,
    DraftAddPlan,
    DraftChangePlan,
    DraftOwner,
    attachment_client_ids,
    draft_change_recomposes,
    draft_change_replaces_files,
    is_compose_draft,
    parse_body_part_preferences,
    parse_body_preferences,
    plan_draft_add,
    plan_draft_change,
    serialize_attachment_acks,
    serialize_draft_add_ack,
    serialize_for_request,
)
from ..echo import restamp, take_echoes
from ..held import held_subquery
from ..protocol import version_at_least
from ..synckey import encode_sync_key, is_priming, parse_sync_key
from ..syncwindow import PimWindow, pim_window
from ..wbxml import Element
from .base import (
    EasContext,
    Preparer,
    ReadContext,
    advance_sync_state,
    command,
    filter_cutoff,
    filter_type_from_options,
    find_sync_state,
    folder_by_fid,
    get_sync_state,
    load_options,
    mailbox_for,
    store_options,
)
from .foldersync import RECIPIENT_INFO_CACHE_ID

logger = logging.getLogger(__name__)

AIRSYNC = "AirSync"
DEFAULT_WINDOW = 100
MAX_WINDOW = 512

#: Container classes whose collections do not store email; ConversationMode on
#: one of these is invalid ([MS-ASCMD] R2117 for Sync, R2100 for GetItemEstimate).
NON_EMAIL_CLASSES = frozenset({"IPF.Appointment", "IPF.Contact", "IPF.StickyNote", "IPF.Task"})

#: Folder classes for which a Sync FilterType is meaningful and cached. IPF.Note
#: windows email (the "Mail Days to Sync" story: a floor on date received);
#: IPF.Appointment windows by when an appointment ends (FilterType 4-7) and IPF.Task by
#: completion (8), both through :mod:`..syncwindow`; Contacts/Notes ignore FilterType silently.
_FILTERABLE_CLASSES = frozenset({"IPF.Note", "IPF.Appointment", "IPF.Task"})

#: A folder's default airsync:Class name ([MS-ASCMD] 2.2.3.27.2), keyed by its
#: container class. A Responses>Add echoes the request's Class only when it
#: differs from this (R942 vs R941): matching class is implicit, a mismatch is
#: named explicitly.
EAS_CLASS_BY_FOLDER_CLASS = {
    "IPF.Note": "Email",
    "IPF.Appointment": "Calendar",
    "IPF.Contact": "Contacts",
    "IPF.Task": "Tasks",
    "IPF.StickyNote": "Notes",
}


def _now() -> datetime:
    """Current UTC instant — a single seam so the FilterType cutoff and the
    boundary engine share one clock (and tests can freeze the daily roll)."""
    return datetime.now(UTC)


#: Wait is minutes, 1..59 ([MS-ASCMD] 2.2.3.198 Wait / 2.2.3.88 Limit); HeartbeatInterval is
#: seconds, 60..3540 (2.2.3.88.2). A value outside the range is root Status 14 + the nearest bound
#: as Limit; both elements together is Status 4.
WAIT_RANGE = (1, 59)
HEARTBEAT_RANGE = (60, 3540)
STATUS_WAIT_OUT_OF_RANGE = "14"

#: [MS-ASCMD] 3.1.5.10 Limiting Size of Command Requests: the sum of the Add, Change, Delete and
#: Fetch elements in one Sync. More is root Status 4 and nothing is applied.
MAX_SYNC_COMMANDS = 200
_COUNTED_COMMANDS = frozenset({"Add", "Change", "Delete", "Fetch"})

#: [MS-ASCMD] 3.1.5.10 sets Sync no limit on Collection elements, so this is GetItemEstimate's
#: (``getitemestimate.MAX_COLLECTIONS``, which imports this module and cannot lend it): a client
#: allowed to estimate that many collections may sync them. More is root Status 15, "too many
#: collections" (2.2.3.177.17), before any is read. The recorded iPhone names one per Sync, the
#: Apple-shaped transcripts five at most.
MAX_SYNC_COLLECTIONS = 1000
STATUS_TOO_MANY_COLLECTIONS = "15"

#: A Fetch the request's answer budget has run out for (:class:`_FetchBudget`). [MS-ASCMD]
#: 2.2.3.177.17 gives a Sync Fetch no "too large" (ItemOperations' Status 11 is not among its
#: values); of those it lists, 16 "Retry" ("Resend the request") is the one that has a client ask
#: again, and the Fetch asked for alone is served. 8 ("Object not found") and 6 ("Stop sending the
#: item") would tell it the item is gone or broken; 5 has it consider starting over at SyncKey 0.
STATUS_RETRY = "16"


class SyncProtocolError(Exception):
    """A request-level Sync failure: the response is a root-level Status only,
    plus the ``Limit`` bound when the status is 14 (wait interval out of range)."""

    def __init__(self, status: str, limit: int | None = None) -> None:
        super().__init__(status)
        self.status = status
        self.limit = limit


def check_wait_interval(request: Element) -> None:
    """Validate the Sync-level ``Wait`` / ``HeartbeatInterval`` ([MS-ASCMD] 2.2.3.198 / 2.2.3.88.2).

    Both together, or one that is not a number, is Status 4 (R3162, R4748). A value outside its
    range is Status 14 with ``Limit`` naming the bound that was crossed (R3227-R3230, R4460,
    R4461, R5781, R5782). A value in range is accepted and not held on: the server answers at
    once, as it always has.
    """
    wait_el, heartbeat_el = request.find("Wait"), request.find("HeartbeatInterval")
    if wait_el is None and heartbeat_el is None:
        return
    if wait_el is not None and heartbeat_el is not None:
        raise SyncProtocolError("4")
    element, (low, high) = (
        (wait_el, WAIT_RANGE) if wait_el is not None else (heartbeat_el, HEARTBEAT_RANGE)
    )
    value = _int(element)
    if value is None:
        raise SyncProtocolError("4")
    if value < low:
        raise SyncProtocolError(STATUS_WAIT_OUT_OF_RANGE, low)
    if value > high:
        raise SyncProtocolError(STATUS_WAIT_OUT_OF_RANGE, high)


def check_collection_count(collections: Sequence[Element]) -> None:
    """Refuse a Sync that names more than :data:`MAX_SYNC_COLLECTIONS` collections (Status 15),
    before any of them is read. Repeats count: they are what the request costs."""
    if len(collections) > MAX_SYNC_COLLECTIONS:
        raise SyncProtocolError(STATUS_TOO_MANY_COLLECTIONS)


def _collection_key(collection: Element) -> int | str | None:
    """What a Collection names: the folder id when its CollectionId is a number (``5``, ``05`` and
    `` 5`` are one folder), else the text as sent; ``None`` when it names nothing."""
    id_el = collection.find("CollectionId")
    if id_el is None or id_el.text is None:
        return None
    fid = _int(id_el)
    return id_el.text if fid is None else fid


def distinct_collections(collections: Sequence[Element]) -> list[Element]:
    """The collections of a Sync with each CollectionId kept once, at its first mention.

    No valid Sync names a collection twice and [MS-ASCMD] does not say what one that does gets.
    Each repeat would be answered again, as a replay of the response the first one has just
    replaced, so a request could make its answer as long as it liked. It is left out instead and
    the answer is the first one's alone. A Collection with no CollectionId is kept; it fails the
    Sync by itself.
    """
    seen: set[int | str] = set()
    kept: list[Element] = []
    for collection in collections:
        key = _collection_key(collection)
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        kept.append(collection)
    return kept


def check_command_count(collections: Sequence[Element]) -> None:
    """Refuse a Sync that carries more than :data:`MAX_SYNC_COMMANDS` Add / Change / Delete /
    Fetch elements across its collections (Status 4, R5659), before any of them is applied."""
    total = sum(
        1
        for collection in collections
        if (commands := collection.find("Commands")) is not None
        for command_el in commands.children
        if command_el.tag in _COUNTED_COMMANDS
    )
    if total > MAX_SYNC_COMMANDS:
        raise SyncProtocolError("4")


def options_class_error(collection: Element) -> bool:
    """True when multiple Options blocks declare a class mix other than Email+SMS.

    Only email and SMS may be synchronized together; any other combination
    fails the whole command with Status 4 ([MS-ASCMD] R935 for Sync, R908 for
    GetItemEstimate). A single Options block is never an error — even with
    duplicate Class children, which Exchange tolerates (R938, S19_TC20).
    """
    classes = [
        class_el.text
        for options in collection.children
        if options.tag == "Options"
        if (class_el := options.find("Class")) is not None and class_el.text
    ]
    return len(classes) >= 2 and set(classes) != {"Email", "SMS"}


def _int(element: Element | None) -> int | None:
    if element is None or element.text is None:
        return None
    try:
        return int(element.text)
    except ValueError:
        return None


def _clamp_window(value: int) -> int:
    if value <= 0 or value > MAX_WINDOW:
        value = MAX_WINDOW
    # Exchange never fills the maximum window: with WindowSize 512 it sends
    # fewer than 512 updates (R4764, captured by MSASCMD_S19_TC37).
    return min(value, MAX_WINDOW - 1)


class _ChangeLimit:
    """The WindowSize of one Sync request. A Collection's own WindowSize limits that collection;
    the one that is a child of Sync ([MS-ASCMD] 2.2.3.199, from 14.0) limits the changes of ALL the
    collections together, and a collection without its own takes it as its own too. The collections
    are served in request order and spend what is left: one the global limit has run out for is
    sent nothing and answered MoreAvailable when something is pending (:meth:`window` is 0)."""

    def __init__(self, request_window: int | None) -> None:
        self.total = None if request_window is None else _clamp_window(request_window)
        self.left = self.total

    def window(self, collection: Element) -> int:
        """The most changes ``collection`` may carry now (R4767: the default is 100)."""
        value = _int(collection.find("WindowSize"))
        if value is not None:
            own = _clamp_window(value)
        else:
            own = DEFAULT_WINDOW if self.total is None else self.total
        return own if self.left is None else min(own, self.left)

    def spend(self, changes: int) -> None:
        if self.left is not None:
            self.left = max(0, self.left - changes)


def _default_options(collection: Element) -> Element | None:
    """The Options block that governs the collection's own class.

    A Sync may carry two Options, one of them for the SMS class ([MS-ASCMD] 2.2.3.125.6); the
    other describes the folder's default class. ``None`` when the request has no such block."""
    for options in collection.children:
        if options.tag != "Options":
            continue
        class_el = options.find("Class")
        if class_el is not None and (class_el.text or "").strip().upper() == "SMS":
            continue
        return options
    return None


#: The keys of one stored :class:`BodyPreference` in the collection's options cache.
_PREF_FIELDS = ("type", "truncation_size", "preview", "mime_support", "mime_truncation")


def _load_body_preferences(stored: object) -> list[BodyPreference]:
    """The body preferences a collection's options cache holds (``[]`` if none or corrupt)."""
    if not isinstance(stored, list):
        return []
    prefs: list[BodyPreference] = []
    for entry in stored:
        if not isinstance(entry, dict):
            continue
        body_type = _int_or_none(entry.get("type"))
        if body_type is None:
            continue
        prefs.append(
            BodyPreference(
                type=body_type,
                truncation_size=_int_or_none(entry.get("truncation_size")),
                preview=_int_or_none(entry.get("preview")),
                mime_support=_int_or_none(entry.get("mime_support")) or 0,
                mime_truncation=_int_or_none(entry.get("mime_truncation")),
            )
        )
    return prefs


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _body_preferences(collection: Element, state: SyncState) -> list[BodyPreference]:
    """The body options in force for this Sync: sticky per collection ([MS-ASCMD] 2.2.3.125.6).

    "If the Options block is not included in a request, the previous Options block is used.
    Whenever the client specifies new options by including an Options block in the request, the
    server MUST replace the original Options block with the new Options block." So a request that
    carries Options (BodyPreference, MIMESupport, MIMETruncation, ...) replaces what the collection
    had -- including with nothing, when the block names no BodyPreference -- and one that carries
    none reuses it. A collection that never sent any gets ``[]`` (the server's own default).
    """
    options = load_options(state)
    block = _default_options(collection)
    if block is None:
        return _load_body_preferences(options.get("body_prefs"))
    prefs = parse_body_preferences(block)
    options["body_prefs"] = [{k: getattr(pref, k) for k in _PREF_FIELDS} for pref in prefs]
    store_options(state, options)
    return prefs


#: The keys of one stored :class:`BodyPartPreference` in the collection's options cache.
_PART_FIELDS = ("type", "truncation_size", "all_or_none", "preview")


def _load_body_part_preferences(stored: object) -> list[BodyPartPreference]:
    """The body-part preferences a collection's options cache holds (``[]`` if none or corrupt)."""
    if not isinstance(stored, list):
        return []
    prefs: list[BodyPartPreference] = []
    for entry in stored:
        if not isinstance(entry, dict):
            continue
        body_type = _int_or_none(entry.get("type"))
        if body_type is None:
            continue
        prefs.append(
            BodyPartPreference(
                type=body_type,
                truncation_size=_int_or_none(entry.get("truncation_size")),
                all_or_none=entry.get("all_or_none") is True,
                preview=_int_or_none(entry.get("preview")),
            )
        )
    return prefs


def _body_part_preferences(collection: Element, state: SyncState) -> list[BodyPartPreference]:
    """The BodyPartPreferences in force for this Sync, sticky per collection like the body ones.

    [MS-ASCMD] 2.2.3.125.6: an Options block replaces the previous one, no block reuses it. Kept
    apart from :func:`_body_preferences` on purpose: the ``BodyPreference`` path is the one every
    Apple device is on, and a collection that has never named a BodyPartPreference neither reads
    nor writes anything extra here (its cached options stay exactly as they were).
    """
    options = load_options(state)
    block = _default_options(collection)
    if block is None:
        return _load_body_part_preferences(options.get("body_part_prefs"))
    prefs = parse_body_part_preferences(block)
    if prefs or "body_part_prefs" in options:
        options["body_part_prefs"] = [{k: getattr(p, k) for k in _PART_FIELDS} for p in prefs]
        store_options(state, options)
    return prefs


def _bad_body_part_preference(collection: Element) -> bool:
    """True when a BodyPartPreference carries an unsupported Type: only 2
    (HTML) is valid there ([MS-ASAIRS] 2.2.2.22.3; S21_TC05 sends 3)."""
    return any(
        (type_el := pref.find("Type")) is not None and type_el.text != "2"
        for options in collection.children
        if options.tag == "Options"
        for pref in options.children
        if pref.tag == "BodyPartPreference"
    )


def _persist_filter_type(
    collection: Element, folder: Folder, state: SyncState, *, priming: bool
) -> int:
    """Update the collection's cached FilterType from this request and return the
    effective value (the request's Options when present, else the cached value).

    An Options block present sets the value; a request with no Options block
    keeps the cache (its whole point). On the priming path the window cursors are
    cleared — a re-prime, which is also the epoch-roll / backup-restore path,
    must never inherit a stale boundary — while the filter itself is retained.
    Non-filterable classes ignore the value silently.
    """
    if folder.folder_class not in _FILTERABLE_CLASSES:
        return 0
    options = load_options(state)
    requested = filter_type_from_options(collection)
    if requested is not None and folder.folder_class == "IPF.Note" and requested > 5:
        # Email admits only FilterType 0-5. 6/7 (the calendar 3-/6-month windows)
        # and 8 (the Tasks incomplete-only value) are out of the email domain ->
        # the whole command fails with a root Status 4 ([MS-ASCMD] R3041/R3042 for
        # 6/7, R3080 for 8; MSASCMD_S19_TC11). Reject before caching so a bad value
        # never reaches the window engine — an invalid FilterType is not persisted.
        raise SyncProtocolError("4")
    if requested is not None:
        options["filter_type"] = requested
    if priming:
        options.pop("window_start", None)
        options.pop("prev_window_start", None)
        options.pop("unread", None)
    store_options(state, options)
    value = options.get("filter_type", 0)
    return value if isinstance(value, int) else 0


def _item_by_mid(ctx: EasContext, folder: Folder, mid: int) -> Item | None:
    return ctx.session.scalar(select(Item).where(Item.folder_id == folder.id, Item.mid == mid))


#: Retention horizon for ClientId -> ServerId mappings: a
#: client retransmit happens within one sync session's retry horizon (seconds to
#: minutes), so 7 days bounds the table at family scale with orders-of-magnitude
#: margin.
_CLIENT_ADD_RETENTION = timedelta(days=7)


def _purge_stale_client_adds(session: Session, device_id: int) -> None:
    """Opportunistic retention sweep: drop this device's ClientId mappings older
    than the 7-day horizon. Executed at most once per Sync request that carries
    at least one Add, before the first insert (the retention rule).
    """
    session.execute(
        delete(SyncClientAdd).where(
            SyncClientAdd.device_id == device_id,
            SyncClientAdd.created_at < _now() - _CLIENT_ADD_RETENTION,
        )
    )


def _cached_client_add(
    session: Session, device_id: int, folder: Folder, client_id: str
) -> SyncClientAdd | None:
    """The stored mapping for (device, collection, ClientId), or None."""
    return session.scalar(
        select(SyncClientAdd).where(
            SyncClientAdd.device_id == device_id,
            SyncClientAdd.collection_key == str(folder.fid),
            SyncClientAdd.client_id == client_id,
        )
    )


# --------------------------------------------------------------------------- #
# Draft attachment ClientId replay record
# --------------------------------------------------------------------------- #
#
# A retransmitted request must not store a draft's attachment twice, and a retransmitted Add must
# be answered with the FileReferences the original was. Each attachment the server stores for a
# client Add is recorded in the SAME SyncClientAdd table as the item ClientIds, under a namespaced
# collection_key, so no schema change is needed: the key can never equal an item record's
# (``str(fid)``), the table's (device, collection_key, client_id) uniqueness gives the same race
# arbitration, and ``server_mid`` holds the attachment's ordinal (the item is in the key).


def _attachment_key(folder: Folder, mid: int) -> str:
    """The ``collection_key`` of the attachment ClientIds recorded for draft ``mid``."""
    return f"{folder.fid}:att:{mid}"


def _recorded_attachments(
    session: Session, device_id: int, folder: Folder, mid: int, client_ids: Sequence[str]
) -> dict[str, int]:
    """ClientId -> ordinal of the attachments a device already stored on draft ``mid``."""
    if not client_ids:
        return {}
    rows = session.scalars(
        select(SyncClientAdd).where(
            SyncClientAdd.device_id == device_id,
            SyncClientAdd.collection_key == _attachment_key(folder, mid),
            SyncClientAdd.client_id.in_(client_ids),
        )
    )
    return {row.client_id: row.server_mid for row in rows}


def _seen_attachments(
    ctx: EasContext, folder: Folder, mid: int, client_ids: Sequence[str]
) -> dict[str, int]:
    """ClientId -> ordinal of the attachments this device already stored on draft ``mid``."""
    return _recorded_attachments(ctx.session, ctx.device.id, folder, mid, client_ids)


def _record_attachments(
    ctx: EasContext, folder: Folder, mid: int, added: Sequence[AddedAttachment]
) -> None:
    """Record the attachments just stored (not the replayed ones) so a replay can recognise them."""
    for ack in added:
        if ack.is_new:
            ctx.session.add(
                SyncClientAdd(
                    device_id=ctx.device.id,
                    collection_key=_attachment_key(folder, mid),
                    client_id=ack.client_id,
                    server_mid=ack.attach_number,
                )
            )


def _replayed_attachment_acks(
    ctx: EasContext, folder: Folder, mid: int, app: Element | None
) -> list[AddedAttachment]:
    """The original acknowledgements for a replayed Add's attachments, from the replay record."""
    if app is None:
        return []
    ids = attachment_client_ids(app)
    seen = _seen_attachments(ctx, folder, mid, ids)
    return [
        AddedAttachment(client_id, f"{mid}:{seen[client_id]}", seen[client_id], is_new=False)
        for client_id in ids
        if client_id in seen
    ]


def _update_email(
    ctx: EasContext,
    folder: Folder,
    data_class: EmailClass,
    item: Item,
    app: Element,
    supported: list[str] | None,
    added: list[AddedAttachment],
    plan: DraftChangePlan | None = None,
) -> None:
    """``EmailClass.update``; a Change that adds attachments is made replay-safe.

    The ClientIds already recorded for this draft are handed to the update (an Add naming one
    stores nothing and is answered with its original reference), and the attachments it stores are
    recorded in the same SAVEPOINT. Two overlapping copies of one request can both pass the read;
    the unique constraint arbitrates, the loser's SAVEPOINT rolls back its duplicate attachments
    and recordings together, and it runs again, now seeing the winner's.

    ``plan`` is what the request's preparation made of this Change (:func:`_compute_step`): the
    update uses it while it stands for the draft and the record of ClientIds it finds."""
    ids = attachment_client_ids(app)
    if not ids:
        data_class.update(
            ctx.session,
            item,
            app,
            supported,
            added_attachments=added,
            header_limits=ctx.header_limits,
            plan=plan,
        )
        return
    for attempt in (1, 2):
        added.clear()
        try:
            with ctx.session.begin_nested():
                data_class.update(
                    ctx.session,
                    item,
                    app,
                    supported,
                    added_attachments=added,
                    seen_attachments=_seen_attachments(ctx, folder, item.mid, ids),
                    header_limits=ctx.header_limits,
                    plan=plan,
                )
                _record_attachments(ctx, folder, item.mid, added)
            return
        except IntegrityError:
            if attempt == 2:
                raise


def _carries_client_ids(cmd: Element) -> bool:
    """Whether a client command presents ClientIds to record: any Add, or a Change that adds
    draft attachments."""
    if cmd.tag == "Add":
        return True
    app = cmd.find("ApplicationData")
    return cmd.tag == "Change" and app is not None and bool(attachment_client_ids(app))


def _instance_id_of(cmd: Element) -> str | None:
    """The ``airsyncbase:InstanceId`` a Change or Delete command carries, if any.

    [MS-ASAIRS] 2.2.2.25: "The InstanceId element is a child element of the airsync:Change
    element or the airsync:Delete element in a Sync command request" -- beside the ServerId, it
    names one occurrence of the recurring item. Empty text is no InstanceId."""
    instance_el = cmd.find("InstanceId")
    return instance_el.text if instance_el is not None and instance_el.text else None


def _echo_instance_id(response: Element, cmd: Element) -> None:
    """Put the command's InstanceId into its Responses entry, after the ServerId.

    "The server will include the InstanceId element along with the ServerId element in any Sync
    command response to the client's Sync command request" ([MS-ASAIRS] 2.2.2.25): a failed
    occurrence edit must tell the device WHICH occurrence it was (SyncResponse.xsd: Class?,
    ServerId, InstanceId?, Status)."""
    instance_id = _instance_id_of(cmd)
    if instance_id:
        response.add(Element("AirSyncBase", "InstanceId", text=instance_id))


class _FetchBudget:
    """What the Fetches of one Sync request, all its collections together, have been answered
    with, against the budget ItemOperations answers its own Fetches under: the same
    ``itemoperations.MAX_ANSWER_BYTES``, counted the same way, the first Fetch that serves anything
    always answered. ItemOperations imports this module, so its ``_Budget`` and its count are taken
    up when a request starts, not at import."""

    def __init__(self) -> None:
        from .itemoperations import _Budget, _served_bytes  # local: avoids a cycle

        self._budget = _Budget()
        self._served_bytes = _served_bytes

    @property
    def stopped(self) -> bool:
        """True once a Fetch has been refused: every later one is too, and none is built."""
        return self._budget.stopped

    def admit(self, application_data: Element) -> bool:
        """Count a built Fetch's ``ApplicationData``; False if that takes the request past the
        budget (and then for every Fetch after it, see :attr:`stopped`)."""
        # ItemOperations counts the data under a Fetch's ``Properties``; an item's
        # ``ApplicationData`` holds the very same elements (the serializers fill either).
        properties = Element("ItemOperations", "Properties", children=application_data.children)
        fetch = Element("ItemOperations", "Fetch", children=[properties])
        return self._budget.admit(self._served_bytes(fetch))


#: How many of the device's own recent Changes the collection remembers (see _ConflictGuard).
_OWN_CHANGES_KEPT = 500


@dataclass(slots=True)
class _ConflictGuard:
    """What a Change needs to be judged against the server's copy ([MS-ASCMD] 2.2.3.34 Conflict).

    ``Conflict`` 1 = the server wins: a Change to an item the server changed after the SyncKey the
    client presented is not applied and answers item-scope Status 7, and the server's version
    reaches the client in the Commands of the same response (the delta is computed from the same
    key). 0, and a collection never told, = the client wins (a deliberate deviation from the
    spec's default, see PD-17 in docs/decisions.md). The collection remembers the last Conflict it
    was given (an Options block is not repeated on every request).

    "The server changed it" must not count the device's own changes, which a key can still be
    below: a Sync with GetChanges=0 or a paged one holds the watermark under what its commands
    changed, and a replayed request presents the key from before them. ``own`` is therefore the
    change number each of the device's recent Changes left on its item (mid -> number); an item
    whose number is still that one has not been touched since. Kept in the collection's cached
    options, only while a key the device may present is below the number."""

    server_wins: bool
    watermark: int  # the presented key's
    own: dict[str, int]
    changed: dict[str, int] = field(default_factory=dict)  # this request's applied Changes

    def server_changed(self, item: Item) -> bool:
        if not self.server_wins or item.change_number <= self.watermark:
            return False
        mid = str(item.mid)
        known = self.changed.get(mid, self.own.get(mid))
        if known is None:
            # An item the device has no recorded version of: one that joined the folder after the
            # key was handed out (a test that Changes what it never synced) is not a conflict.
            return item.added_to_folder_cn <= self.watermark
        return known != item.change_number

    def note_applied(self, item: Item) -> None:
        self.changed[str(item.mid)] = item.change_number


def _changed_since_creation(change: ItemDelta, guard: _ConflictGuard) -> bool:
    """Does a delta entry for an item the device created itself say more than that creation?
    A deletion does; so does an item whose change number is not the one the device's own Add left
    (the device was not told of that edit). Without a record of the creation the item's own
    first number stands in for it; an unclear case counts as changed (the safe direction: the
    device is sent the current version once more)."""
    if change.kind in (ChangeKind.DELETE, ChangeKind.SOFT_DELETE):
        return True
    item = change.item
    if item is None:
        return True
    known = guard.own.get(str(change.mid))
    if known is None:
        known = item.added_to_folder_cn
    return item.change_number != known


def _given_conflict(collection: Element) -> int | None:
    """The ``Conflict`` the request's Options state (0 = client wins, 1 = server wins), if any."""
    given = next(
        (
            c.text
            for o in collection.children
            if o.tag == "Options"
            if (c := o.find("Conflict")) is not None
        ),
        None,
    )
    return None if given is None else (0 if given == "0" else 1)


def _remember_conflict(collection: Element, state: SyncState, *, priming: bool) -> None:
    """Cache the Conflict a request states, before the priming return (as FilterType is): an
    Options block sent with SyncKey 0 governs the Syncs after it. A re-prime keeps what was
    remembered unless it states another; the device holds nothing then, so the record of its own
    changes goes."""
    options = load_options(state)
    given = _given_conflict(collection)
    if given is not None:
        options["conflict"] = given
    if priming:
        options.pop("own_changes", None)
    store_options(state, options)


def _conflict_guard(
    collection: Element, options: dict[str, object], watermark: int
) -> _ConflictGuard:
    """The guard for this request; a Conflict it carries is remembered in ``options``."""
    given = _given_conflict(collection)
    if given is not None:
        options["conflict"] = given
    remembered = options.get("conflict")
    raw = options.get("own_changes")
    own = (
        {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, int)}
        if isinstance(raw, dict)
        else {}
    )
    return _ConflictGuard(remembered == 1, watermark, own)


def _remember_own_changes(options: dict[str, object], guard: _ConflictGuard, lowest: int) -> None:
    """Keep, in ``options``, the device's changes a key it may still present is below.
    ``lowest`` is the lowest watermark of the keys it may present."""
    kept = {m: c for m, c in {**guard.own, **guard.changed}.items() if c > lowest}
    if len(kept) > _OWN_CHANGES_KEPT:
        kept = dict(sorted(kept.items(), key=lambda kv: kv[1])[-_OWN_CHANGES_KEPT:])
    if kept:
        options["own_changes"] = kept
    else:
        options.pop("own_changes", None)


def _apply_client_commands(
    ctx: EasContext,
    collection: Element,
    folder: Folder,
    data_class: DataClass | None,
    supported: list[str] | None,
    prefs: list[BodyPreference],
    body_parts: Sequence[BodyPartPreference] = (),
    fetch_budget: _FetchBudget | None = None,
    conflict: _ConflictGuard | None = None,
) -> tuple[Element | None, bool, set[int]]:
    """Apply client Add/Change/Delete/Fetch; return (Responses element or None,
    applied?, dedupe-hit mids). The mids are the ServerIds re-served from the
    ClientId dedupe cache — the caller filters them from the delta so a replay
    response never double-represents the item. The Fetches are answered
    under ``fetch_budget``, the one of the whole Sync request (a new one if none is given)."""
    commands = collection.find("Commands")
    if commands is None:
        return None, False, set()

    if fetch_budget is None:
        fetch_budget = _FetchBudget()
    dam = collection.find("DeletesAsMoves")
    deletes_as_moves = not (dam is not None and dam.text == "0")
    deleted_folder = folder_by_role(ctx.session, folder.mailbox_id, SpecialFolder.DELETED)

    responses = Element(AIRSYNC, "Responses")
    applied = False
    dedupe_mids: set[int] = set()
    for cmd in commands.children:
        if cmd.tag == "Add":
            if _apply_client_add(ctx, folder, cmd, data_class, responses, dedupe_mids, conflict):
                applied = True
            continue
        sid_el = cmd.find("ServerId")
        mid = _int(sid_el)
        item = _item_by_mid(ctx, folder, mid) if mid is not None else None
        if (
            item is not None
            and cmd.tag != "Delete"
            and not class_fence(folder.folder_class).serves(item.message_class)
        ):
            # An item this collection does not list (a deleted event in Deleted Items) is not
            # addressable through it: a Fetch or Change of its ServerId is "not found", like any
            # other id the collection does not hold. A Delete is still honoured -- a phone that
            # holds such a leftover from an earlier server version can clear it out of its Trash.
            item = None
        if cmd.tag == "Fetch":
            # Sync Fetch is always answered in Responses; a ServerId no longer
            # on the server gets item-scope Status 8 ([MS-ASCMD] R4447, the
            # shape MSASCMD_S19_TC52 dereferences). One the request's budget has
            # run out for gets STATUS_RETRY, and no Fetch after it is even built.
            fetch_resp = responses.add(Element(AIRSYNC, "Fetch"))
            if sid_el is not None and sid_el.text:
                fetch_resp.add(Element(AIRSYNC, "ServerId", text=sid_el.text))
            if item is None or data_class is None:
                fetch_resp.add(Element(AIRSYNC, "Status", text="8"))
            elif fetch_budget.stopped:
                fetch_resp.add(Element(AIRSYNC, "Status", text=STATUS_RETRY))
            else:
                # Built apart: a Fetch the budget does not stretch to is dropped, not sent.
                app_data = _application_data(data_class, item, prefs, body_parts)
                if app_data is None:  # "Stop sending the item. This is not a transient condition."
                    fetch_resp.add(Element(AIRSYNC, "Status", text="6"))
                elif fetch_budget.admit(app_data):
                    fetch_resp.add(Element(AIRSYNC, "Status", text="1"))
                    fetch_resp.add(app_data)
                else:
                    fetch_resp.add(Element(AIRSYNC, "Status", text=STATUS_RETRY))
            continue
        if item is None:
            if cmd.tag == "Change" and sid_el is not None and sid_el.text:
                # Change against an unknown ServerId: item-scope Status 8
                # (same R4447 clause as Fetch). Deletes stay silent — Exchange
                # treats deleting an already-gone item as success.
                change_resp = responses.add(Element(AIRSYNC, "Change"))
                change_resp.add(Element(AIRSYNC, "ServerId", text=sid_el.text))
                _echo_instance_id(change_resp, cmd)
                change_resp.add(Element(AIRSYNC, "Status", text="8"))
            continue
        if cmd.tag == "Change":
            app = cmd.find("ApplicationData")
            if conflict is not None and conflict.server_changed(item):
                # The server's copy changed since the client's key and the server wins: the
                # client's Change is not applied; its version comes down in this response.
                change_resp = responses.add(Element(AIRSYNC, "Change"))
                change_resp.add(Element(AIRSYNC, "ServerId", text=str(item.mid)))
                _echo_instance_id(change_resp, cmd)
                change_resp.add(Element(AIRSYNC, "Status", text="7"))
                continue
            if app is not None and data_class is not None:
                added_attachments: list[AddedAttachment] = []
                try:
                    if isinstance(data_class, CalendarClass):
                        # The request's protocol version decides who mails the attendees
                        # (the server from 16.0, the client before: see CalendarClass).
                        # airsyncbase:InstanceId is a child of the Change itself ([MS-ASAIRS]
                        # 2.2.2.25): it names the one occurrence the ApplicationData edits.
                        data_class.update(
                            ctx.session,
                            item,
                            app,
                            supported,
                            protocol_version=ctx.query.protocol_version,
                            instance_id=_instance_id_of(cmd),
                        )
                    elif isinstance(data_class, EmailClass):
                        _update_email(
                            ctx,
                            folder,
                            data_class,
                            item,
                            app,
                            supported,
                            added_attachments,
                            _planned_change(ctx, cmd),
                        )
                    else:
                        data_class.update(ctx.session, item, app, supported)
                except UnsupportedChangeError as exc:
                    # A refused Change (a draft's body-less compose, header-injection or
                    # email2:Send; a task whose Recurrence/ReminderSet breaks [MS-ASTASK]):
                    # per-command Change Status 6, no mutation (the update raised before
                    # touching the item). Mirror the unknown-ServerId Change shape above.
                    logger.warning("Change refused for mid %s: %s", item.mid, exc)
                    change_resp = responses.add(Element(AIRSYNC, "Change"))
                    change_resp.add(Element(AIRSYNC, "ServerId", text=str(item.mid)))
                    _echo_instance_id(change_resp, cmd)
                    change_resp.add(Element(AIRSYNC, "Status", text="6"))
                    continue
                if added_attachments:
                    # A successful Change that added attachments is answered ([MS-ASCMD]
                    # 2.2.3.24): ServerId, Status, then the ApplicationData that maps each
                    # ClientId to its FileReference (16.0+). Everything else a Change
                    # successfully does is, as ever, not answered.
                    change_resp = responses.add(Element(AIRSYNC, "Change"))
                    change_resp.add(Element(AIRSYNC, "ServerId", text=str(item.mid)))
                    change_resp.add(Element(AIRSYNC, "Status", text="1"))
                    change_resp.add(serialize_attachment_acks(added_attachments))
                if conflict is not None:
                    conflict.note_applied(item)
                applied = True
        elif cmd.tag == "Delete":
            # 16.x occurrence delete: airsyncbase:InstanceId under Delete names
            # one occurrence of a recurring item ([MS-ASCMD] 2.2.3.87.2). Record
            # it as a Deleted exception on the master; deleting/moving the item
            # here would destroy the whole series.
            instance_id = occurrence_named(item, _instance_id_of(cmd))
            if instance_id and isinstance(data_class, CalendarClass):
                data_class.delete_occurrence(
                    ctx.session,
                    item,
                    instance_id,
                    protocol_version=ctx.query.protocol_version,
                )
                applied = True
                continue
            if isinstance(data_class, CalendarClass):
                # From 16.0 the server owns meeting mail: deleting a meeting the user
                # organizes CANCELs its attendees before the item goes ([MS-ASCAL]
                # 3.1.4.4; mirrors EWS DeleteItem). Anything else sends nothing.
                data_class.delete(
                    ctx.session,
                    item,
                    deleted_items=deleted_folder,
                    hard=not deletes_as_moves,
                    protocol_version=ctx.query.protocol_version,
                )
            elif deletes_as_moves and deleted_folder is not None:
                # To Deleted Items with a new ServerId; from the Deleted Items folder itself it is
                # removed for good ("folder" scope: one inside a subfolder of it moves).
                itemactions.soft_delete(
                    ctx.session, item, trash_scope="folder", deleted_items=deleted_folder
                )
            else:
                delete_item(ctx.session, item)
            applied = True
    return (responses if responses.children else None), applied, dedupe_mids


def _invalid_calendar_add(data_class: DataClass | None, app: Element | None) -> bool:
    """A calendar Add that is malformed draws per-command Add Status 6:

    * an EndTime element that is present but empty ([MS-ASCMD] R4440 -- S19_TC24 sends an empty
      EndTime). An absent EndTime is accepted: MS-ASCMD S18_TC03's CreateCalendar adds an
      appointment carrying no EndTime and depends on it succeeding;
    * a Recurrence whose FirstDayOfWeek is not 0..6 ([MS-ASCAL] R53914 -- MS-ASCAL S01_TC23);
    * a Recurrence whose CalendarType is one of the reserved values ([MS-ASCAL] 3.2.5.3).
    """
    if not isinstance(data_class, CalendarClass) or app is None:
        return False
    end_el = app.find("EndTime")
    if end_el is not None and not end_el.text:
        return True
    recurrence = app.find("Recurrence")
    calendar_type = recurrence.find("CalendarType") if recurrence is not None else None
    if calendar_type is not None and _int(calendar_type) in RESERVED_CALENDAR_TYPES:
        return True
    first_day = recurrence.find("FirstDayOfWeek") if recurrence is not None else None
    if first_day is not None and first_day.text:
        day = _int(first_day)
        return day is None or not 0 <= day <= 6
    return False


def _create_item(
    ctx: EasContext,
    data_class: DataClass,
    folder: Folder,
    app: Element,
    added_attachments: list[AddedAttachment],
    plan: DraftAddPlan | None = None,
) -> Item | None:
    """``data_class.create`` -- a calendar item also gets the request's protocol version, which
    decides whether the server mails the attendees (the server from 16.0, the client before); a
    draft also collects the ClientId -> FileReference pairs of the attachments it stored, and uses
    the plan the request's preparation made of the Add (:func:`_compute_step`) while it stands."""
    if isinstance(data_class, CalendarClass):
        return data_class.create(
            ctx.session, folder, app, protocol_version=ctx.query.protocol_version
        )
    if isinstance(data_class, EmailClass):
        return data_class.create(
            ctx.session,
            folder,
            app,
            added_attachments=added_attachments,
            header_limits=ctx.header_limits,
            plan=plan,
        )
    return data_class.create(ctx.session, folder, app)


def _apply_client_add(
    ctx: EasContext,
    folder: Folder,
    cmd: Element,
    data_class: DataClass | None,
    responses: Element,
    dedupe_mids: set[int],
    conflict: _ConflictGuard | None = None,
) -> bool:
    """Create an item from a client Add; append a Responses>Add. Returns applied?.

    ClientId dedupe ([MS-ASCMD] 3.1.5.9 Add half): a retransmitted
    Add re-presenting a seen (device, collection, ClientId) answers the original
    ServerId with Status 1 and applies nothing; the hit mid is added to
    ``dedupe_mids`` so the caller filters it from the delta. A ClientId-less Add
    keeps today's create-unconditionally behavior.
    """
    client_el = cmd.find("ClientId")
    app = cmd.find("ApplicationData")
    add_resp = responses.add(Element(AIRSYNC, "Add"))
    # A new draft is answered with its conversation identity from protocol 16.0 ([MS-ASEMAIL]
    # 2.2.2.19 / 2.2.2.20); only a mail collection holds a draft.
    is_mail = isinstance(data_class, EmailClass)
    drafts_get_ids = is_mail and version_at_least(ctx.query.protocol_version, "16.0")
    # A new calendar item is answered with the UID the server minted for it from protocol 16.0
    # ([MS-ASCAL] 2.2.2.46): the device sends none.
    is_calendar = isinstance(data_class, CalendarClass)
    calendar_gets_uid = is_calendar and version_at_least(ctx.query.protocol_version, "16.0")
    class_el = cmd.find("Class")
    default_class = EAS_CLASS_BY_FOLDER_CLASS.get(folder.folder_class)
    if class_el is not None and class_el.text and class_el.text != default_class:
        # Echo the request's airsync:Class only when it differs from the
        # collection's default class ([MS-ASCMD] R941, S19_TC50); a matching
        # class is omitted (R942, S19_TC01). It is the first child of a
        # Responses>Add per the response schema.
        add_resp.add(Element(AIRSYNC, "Class", text=class_el.text))
    if client_el is not None and client_el.text is not None:
        add_resp.add(Element(AIRSYNC, "ClientId", text=client_el.text))

    def _serve_cached(server_mid: int) -> bool:
        # No item-existence check by design: if the item was deleted since, the
        # cached ServerId + Status 1 is still the idempotent-correct answer (the
        # client converges via the delta's Delete); re-creating or answering an
        # error would both be wrong.
        add_resp.add(Element(AIRSYNC, "ServerId", text=str(server_mid)))
        add_resp.add(Element(AIRSYNC, "Status", text="1"))
        replayed = _replayed_attachment_acks(ctx, folder, server_mid, app)
        held = _item_by_mid(ctx, folder, server_mid) if is_mail or is_calendar else None
        if held is not None and drafts_get_ids:
            # The draft's conversation identity again, then the references the original carried.
            add_resp.add(serialize_draft_add_ack(held, replayed))
        elif held is not None and calendar_gets_uid and isinstance(data_class, CalendarClass):
            ack = data_class.serialize_add_ack(held)  # the UID the original answer minted
            if ack.children:
                add_resp.add(ack)
        elif replayed:
            # Answer the draft's attachments with the references the original response carried.
            add_resp.add(serialize_attachment_acks(replayed))
        dedupe_mids.add(server_mid)
        return False  # nothing applied: the watermark math takes the delta branch

    client_id = client_el.text if client_el is not None else None
    if client_id:
        record = _cached_client_add(ctx.session, ctx.device.id, folder, client_id)
        if record is not None:
            return _serve_cached(record.server_mid)

    client_uid_el = app.find("ClientUid") if is_calendar and app is not None else None
    if isinstance(data_class, CalendarClass) and client_uid_el is not None and client_uid_el.text:
        # The same event again under a NEW ClientId (a phone that lost its sync state and re-sends
        # what it had not seen acknowledged): the ClientUid is what the device keeps ([MS-ASCAL]
        # 2.2.2.13). Answer the item that is already there, and remember this ClientId for it too.
        existing = find_by_client_uid(ctx.session, folder, client_uid_el.text)
        if existing is not None:
            if client_id:
                try:
                    with ctx.session.begin_nested():
                        ctx.session.add(
                            SyncClientAdd(
                                device_id=ctx.device.id,
                                collection_key=str(folder.fid),
                                client_id=client_id,
                                server_mid=existing.mid,
                            )
                        )
                except IntegrityError:
                    pass  # a racing copy of this Add recorded it first: same answer
            return _serve_cached(existing.mid)

    item = None
    added_attachments: list[AddedAttachment] = []
    plan = _planned_add(ctx, cmd)
    if data_class and app and not _invalid_calendar_add(data_class, app):
        if client_id:
            # Create + mapping write in one SAVEPOINT: EAS commands run
            # thread-concurrent (asyncio.to_thread, no per-device lock), so a
            # retransmit overlapping the still-processing original can pass the
            # dedupe read in BOTH threads — the unique constraint is the race
            # arbiter. The loser's savepoint rollback reverts its duplicate item
            # AND mapping row together; re-read and re-serve the cached answer.
            try:
                with ctx.session.begin_nested():
                    item = _create_item(ctx, data_class, folder, app, added_attachments, plan)
                    if item is not None:
                        # A FAILED Add (item None -> Status 6) records NOTHING —
                        # a retry after a transient failure must be allowed to
                        # succeed.
                        ctx.session.add(
                            SyncClientAdd(
                                device_id=ctx.device.id,
                                collection_key=str(folder.fid),
                                client_id=client_id,
                                server_mid=item.mid,
                            )
                        )
                        _record_attachments(ctx, folder, item.mid, added_attachments)
            except IntegrityError:
                record = _cached_client_add(ctx.session, ctx.device.id, folder, client_id)
                if record is None:
                    raise  # not the dedupe constraint — never swallow it
                return _serve_cached(record.server_mid)
        else:
            item = _create_item(ctx, data_class, folder, app, added_attachments, plan)
    if item is None:
        add_resp.add(Element(AIRSYNC, "Status", text="6"))  # unsupported/invalid
        return False
    add_resp.add(Element(AIRSYNC, "ServerId", text=str(item.mid)))
    add_resp.add(Element(AIRSYNC, "Status", text="1"))
    if conflict is not None:
        conflict.note_applied(item)  # the version the device now holds (see _ConflictGuard)
    if drafts_get_ids:
        # A new draft: its ConversationId / ConversationIndex, and the ApplicationData maps each
        # attachment's ClientId to its server FileReference ([MS-ASEMAIL] 4.4; ApplicationData is
        # allowed in a Responses>Add from protocol 16.0, [MS-ASCMD] 2.2.3.7.2).
        add_resp.add(serialize_draft_add_ack(item, added_attachments))
    elif calendar_gets_uid and isinstance(data_class, CalendarClass):
        ack = data_class.serialize_add_ack(item)
        if ack.children:
            add_resp.add(ack)
    elif added_attachments:
        add_resp.add(serialize_attachment_acks(added_attachments))
    return True


# --------------------------------------------------------------------------- #
# SoftDelete window-exit + widened-window re-Add backfill boundary engine
# --------------------------------------------------------------------------- #
#
# The store delta engine is watermark-pure: an item aging OUT of the FilterType
# window gets no change_number bump, and an untouched item a widen re-admits has
# a change_number BELOW the client's watermark — neither can ride the delta. The
# per-SyncState window cursor (``window_start`` in cached_options) closes
# both directions here, entirely in this module; store/sync.py is never touched.

#: Compact-UTC cursor format ([MS-ASCMD]-style yyyyMMddTHHmmssZ). The day-floored
#: cutoff round-trips through the bare form; a paged item timestamp keeps its
#: fractional seconds (``_CURSOR_FMT_US``) so backfill paging never rounds a
#: straggler out of range.
_CURSOR_FMT = "%Y%m%dT%H%M%SZ"
_CURSOR_FMT_US = "%Y%m%dT%H%M%S.%fZ"

#: The ``prev_window_start`` of a previous key that had no window cursor (the filter was off).
#: Not a cursor, so :func:`_parse_cursor` reads it as none -- which is what it says.
NO_BOUNDARY = "none"


#: The reach of a window pager past the cursor it was given (see :func:`_exit_set`).
_TICK = timedelta(microseconds=1)


def _format_cursor(moment: datetime) -> str:
    moment = moment.astimezone(UTC)
    return moment.strftime(_CURSOR_FMT_US if moment.microsecond else _CURSOR_FMT)


def _parse_cursor(value: object) -> datetime | None:
    """A stored cursor as an aware UTC datetime, or ``None`` when absent/garbage
    (a corrupt boundary is treated as absent — the safe re-emit direction)."""
    if not isinstance(value, str):
        return None
    for fmt in (_CURSOR_FMT_US, _CURSOR_FMT):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _set_cursor(options: dict[str, object], key: str, moment: datetime | None) -> None:
    if moment is None:
        options.pop(key, None)
    else:
        options[key] = _format_cursor(moment)


def _resolve_boundary(
    state: SyncState, options: dict[str, object], presented: str
) -> datetime | None:
    """The client-visible window boundary the presented SyncKey reflects.

    Three-way rule (replay-safe AND stale-key-safe): the current key resolves to
    ``window_start``; the previous key to ``prev_window_start`` (falling back to
    ``window_start`` only for a record that predates the twin: a key that had no window has
    ``NO_BOUNDARY``, since an absent twin could not say "none" apart from "not recorded"); a key
    matching NEITHER minted generation is treated as boundary-ABSENT — Sync never validates the
    presented key against the minted watermark, so a backup-restored device replaying an
    old generation must recompute the FULL exit set rather than trust a
    near-current cursor. Boundary-absent re-emits are client-side no-ops.
    """
    if presented == state.sync_key:
        return _parse_cursor(options.get("window_start"))
    if state.prev_sync_key is not None and presented == state.prev_sync_key:
        if "prev_window_start" in options:  # (NO_BOUNDARY reads as None: the key had no window)
            return _parse_cursor(options["prev_window_start"])
        return _parse_cursor(options.get("window_start"))
    return None


@dataclass(slots=True)
class _Synthetics:
    """A resolved boundary crossing: the synthetic commands to emit this cycle
    plus where the window cursor lands. ``reached`` is the new ``window_start``
    (``None`` only alongside ``clear``, when the filter turned off and the last
    backfill drained — both cursors are deleted)."""

    soft_deletes: list[int]
    backfill: list[Item]
    #: mids already in the delta page whose Change must be upgraded to a full Add.
    upgrades: set[int]
    more: bool
    reached: datetime | None
    clear: bool

    @property
    def empty(self) -> bool:
        return not self.soft_deletes and not self.backfill and not self.upgrades


def _exit_set(
    session: Session,
    folder: Folder,
    cutoff: datetime,
    boundary: datetime | None,
    budget: int,
    held_mids: Select[tuple[int]],
    *,
    authoritative: bool = False,
) -> tuple[list[int], bool, datetime | None]:
    """Items leaving the window (``[boundary, cutoff)``, or ``< cutoff`` when the
    boundary is absent) → SoftDelete, oldest first, but only what the device holds
    (``held_mids``). Returns (mids, more, reached), where reached is the last emitted
    date_received when paged, else the cutoff.

    When the held record is ``authoritative`` (PD-20) the boundary is no floor: every held item
    below the cutoff goes, whatever date the last pager reached (an item a delta Change brought in
    as an Add can be older than that)."""
    query = (
        select(Item)
        .where(
            Item.folder_id == folder.id,
            Item.is_associated.is_(False),
            Item.date_received.isnot(None),
            Item.date_received < cutoff,
            Item.mid.in_(held_mids),
        )
        .order_by(Item.date_received.asc(), Item.mid.asc())
        .limit(budget + 1)
    )
    if boundary is not None and not authoritative:
        query = query.where(Item.date_received >= boundary - _TICK)
    rows = session.scalars(query).all()
    more = len(rows) > budget
    emitted = rows[:budget]
    reached = emitted[-1].date_received if more else cutoff
    return [item.mid for item in emitted], more, reached


def _backfill_set(
    session: Session,
    folder: Folder,
    cutoff: datetime | None,
    boundary: datetime,
    budget: int,
    exclude: set[int],
    held_mids: Select[tuple[int]],
) -> tuple[list[Item], bool, datetime | None]:
    """Items re-entering the window (``[cutoff, boundary)``, or ``< boundary`` when
    the filter turned off) that the device does not hold → Add, NEWEST first (the user sees
    recent mail arrive first). ``exclude`` drops mids already in the delta page (handled as upgrades
    or already-Adds). Returns (items, more, the cursor for the next page | None-if-drained).

    The cursor of a page that stops inside a run of equal dates is that date plus one microsecond:
    the next page reads ``date_received < cursor``, so the rows of the date it stopped on are read
    again, and the ones already sent are not Added twice because they are in ``held_mids`` by then.
    A cursor at the date itself would skip the rest of the run for good.
    """
    query = (
        select(Item)
        .where(
            Item.folder_id == folder.id,
            Item.is_associated.is_(False),
            Item.date_received.isnot(None),
            Item.date_received < boundary + _TICK,
            Item.mid.notin_(held_mids),
        )
        .order_by(Item.date_received.desc(), Item.mid.asc())
        .limit(budget + 1)
    )
    if cutoff is not None:
        query = query.where(Item.date_received >= cutoff)
    if exclude:
        query = query.where(Item.mid.notin_(exclude))
    # An Add is a promise that the collection lists the item: a leftover the fence hides is
    # not re-admitted by a widened window either.
    query = query.where(class_fence(folder.folder_class).served_sql())
    rows = session.scalars(query).all()
    more = len(rows) > budget
    emitted = list(rows[:budget])
    last = emitted[-1].date_received if more else None  # (the query holds no NULL date)
    return emitted, more, last + timedelta(microseconds=1) if last is not None else None


def _horizons(
    session: Session, folder: Folder, window: PimWindow
) -> list[tuple[datetime | None, Item]]:
    """Every item the collection serves, with its place in the window (its horizon, None = never
    out of it). A Calendar or Tasks window cannot be asked of the database, so a boundary crossing
    reads the folder: it is a window change or the daily roll, not a poll."""
    fence = class_fence(folder.folder_class)
    items = session.scalars(
        select(Item)
        .where(Item.folder_id == folder.id, Item.is_associated.is_(False))
        .options(selectinload(Item.properties))
    ).all()
    return [(window.horizon(item), item) for item in items if fence.serves(item.message_class)]


def _exit_set_pim(
    session: Session,
    folder: Folder,
    window: PimWindow,
    boundary: datetime | None,
    budget: int,
    exclude: set[int],
    held_mids: Collection[int],
    *,
    authoritative: bool = False,
) -> tuple[list[int], bool, datetime | None]:
    """:func:`_exit_set` for a Calendar or Tasks window: the items whose horizon lies in
    ``[boundary, cutoff)`` (below the cutoff when the boundary is absent), oldest first. ``exclude``
    are the mids the delta page already tells the client to drop. Returns (mids, more, reached);
    reached is the horizon of the last item sent, the cutoff when everything fitted.

    A page is exactly ``budget`` items, also inside a run of items sharing one horizon (every
    completed task has the same): the next page reads from ``reached`` INCLUSIVE and what was sent
    is no longer held, so nothing is sent twice and nothing is skipped."""
    cutoff = window.cutoff
    assert cutoff is not None
    leaving = sorted(
        (horizon, item.mid)
        for horizon, item in _horizons(session, folder, window)
        if horizon is not None
        and horizon < cutoff
        and (boundary is None or authoritative or horizon >= boundary - _TICK)
        and item.mid not in exclude
        and item.mid in held_mids
    )
    page = leaving[:budget]
    if len(page) >= len(leaving):
        return [mid for _horizon, mid in page], False, cutoff
    return [mid for _horizon, mid in page], True, page[-1][0]


def _backfill_set_pim(
    session: Session,
    folder: Folder,
    window: PimWindow,
    boundary: datetime,
    budget: int,
    exclude: set[int],
    held_mids: Collection[int],
) -> tuple[list[Item], bool, datetime | None]:
    """:func:`_backfill_set` for a Calendar or Tasks window: the items whose horizon lies in
    ``[cutoff, boundary)`` (below the boundary when the window is off), newest first. Returns
    (items, more, the cursor for the next page | None-if-drained). As in :func:`_backfill_set`
    the cursor of a page is its oldest horizon plus a microsecond, so a run of equal horizons can
    be cut anywhere."""
    cutoff = window.cutoff
    returning = [
        (horizon, item)
        for horizon, item in _horizons(session, folder, window)
        if horizon is not None
        and horizon < boundary + _TICK
        and (cutoff is None or horizon >= cutoff)
        and item.mid not in exclude
        and item.mid not in held_mids
    ]
    returning.sort(key=lambda row: row[1].mid)
    returning.sort(key=lambda row: row[0], reverse=True)  # stable: newest first, ties by mid
    page = returning[:budget]
    more = len(page) < len(returning)
    cursor = page[-1][0] + timedelta(microseconds=1) if more else None
    return [item for _horizon, item in page], more, cursor


def _compute_synthetics(
    session: Session,
    folder: Folder,
    cutoff: datetime | None,
    boundary: datetime | None,
    budget: int,
    delta_page: list,
    pim: PimWindow | None,
    state: SyncState,
    held_set: Collection[int],
    passed_over: Collection[int],
    authoritative: bool = False,
) -> _Synthetics:
    """Resolve the boundary/cutoff mismatch into SoftDelete or backfill-Add sets.

    ``pim`` is the Calendar or Tasks window when the collection has one (``cutoff`` is then its
    cutoff): its items are placed by their horizon, read item by item, where email's are placed by
    ``date_received`` in SQL. ``passed_over`` are the mids earlier pages of this backfill had to
    leave out (:func:`_note_passed_over`).

    Precondition: ``boundary != cutoff`` and ``budget >= 1``. Never writes state --
    returns the plan; the caller rotates the cursors at the ack/quiet seam.
    """
    if cutoff is not None and (boundary is None or cutoff > boundary):
        # Shrink / daily roll / newly-applied filter: items age OUT.
        if pim is None:
            mids, more, reached = _exit_set(
                session,
                folder,
                cutoff,
                boundary,
                budget,
                held_subquery(state),
                authoritative=authoritative,
            )
        else:
            mids, more, reached = _exit_set_pim(
                session,
                folder,
                pim,
                boundary,
                budget,
                {change.mid for change in delta_page},
                held_set,
                authoritative=authoritative,
            )
        return _Synthetics(mids, [], set(), more, reached, clear=False)
    # Widen (cutoff < boundary) or filter-off (cutoff None): items re-enter.
    assert boundary is not None  # guaranteed: exit branch owns the boundary-absent case
    if pim is None:
        upgrades = {
            change.mid
            for change in delta_page
            if change.kind is ChangeKind.CHANGE
            and change.item is not None
            and change.item.date_received is not None
            and change.item.date_received < boundary
        }
    else:
        # A changed item the widened window re-admits (its horizon is below the old boundary but in
        # the new window -- the delta only holds members) must reach the client as a full Add.
        upgrades = {
            change.mid
            for change in delta_page
            if change.kind is ChangeKind.CHANGE
            and change.item is not None
            and (horizon := pim.horizon(change.item)) is not None
            and horizon < boundary
        }
    upgrades -= set(held_set)  # an item the device holds is a Change, whatever its date now says
    exclude = {change.mid for change in delta_page}.union(passed_over)
    if pim is None:
        items, more, oldest = _backfill_set(
            session, folder, cutoff, boundary, budget, exclude, held_subquery(state)
        )
    else:
        items, more, oldest = _backfill_set_pim(
            session, folder, pim, boundary, budget, exclude, held_set
        )
    if more:
        return _Synthetics([], items, upgrades, True, oldest, clear=False)
    if cutoff is None:
        # Filter fully off and the backfill drained → drop both cursors.
        return _Synthetics([], items, upgrades, False, None, clear=True)
    return _Synthetics([], items, upgrades, False, cutoff, clear=False)


def _passed_over(options: dict[str, object]) -> set[int]:
    """The mids :func:`_note_passed_over` has noted."""
    noted = options.get("unread")
    return {mid for mid in noted if isinstance(mid, int)} if isinstance(noted, list) else set()


def _note_passed_over(
    options: dict[str, object], synth: _Synthetics | None, left_out: set[int]
) -> None:
    """Remember what this page of a backfill left out until the backfill is through.

    The next page begins at the last date of this one and tells what it has sent by the record of
    what the device holds. An item that was left out is not held, so a page full of such items of
    one date would be read again for ever, and nothing older would arrive."""
    if synth is None:
        return
    noted = _passed_over(options) | left_out & {item.mid for item in synth.backfill}
    if synth.more and synth.backfill and noted:
        options["unread"] = sorted(noted)
    else:
        options.pop("unread", None)


def _apply_quiet_cursor(options: dict[str, object], synth: _Synthetics) -> None:
    """Quiet-path cursor write (no SyncKey minted): only window_start moves, so
    the prev_sync_key twin is left untouched (unless the filter-off drain clears
    both). Legal server bookkeeping — the client's state is genuinely unchanged."""
    options.pop("unread", None)  # (a backfill is through: what it still owed has been deleted)
    if synth.clear:
        options.pop("window_start", None)
        options.pop("prev_window_start", None)
    else:
        _set_cursor(options, "window_start", synth.reached)


def _apply_ack_cursor(
    options: dict[str, object],
    synth: _Synthetics | None,
    old_window_start: object,
    presented_boundary: datetime | None,
) -> None:
    """Ack-path cursor rotation, in lockstep with ``advance_sync_state`` (which
    sets prev_sync_key := sync_key, or keeps it when the request replays it): window_start := the
    boundary reached or, when no boundary was worked out this cycle (``synth`` None: the delta
    filled the page, GetChanges=0, a spent limit), the boundary of the key the device PRESENTED --
    not whatever ``window_start`` holds, which after a lost response is that response's value and
    would hide what it owed from the replay's successor. And
    prev_window_start := ``old_window_start``, the twin of the key that is the previous one after
    this ack. The twin outlives a drained backfill (``clear``): the response may be lost, and the
    device then presents the previous key again and must be sent the same Adds."""
    if synth is not None and synth.clear:
        options.pop("window_start", None)
    elif synth is not None:
        _set_cursor(options, "window_start", synth.reached)
    else:
        _set_cursor(options, "window_start", presented_boundary)
    if isinstance(old_window_start, str):
        options["prev_window_start"] = old_window_start
    elif "window_start" in options:
        options["prev_window_start"] = NO_BOUNDARY  # (the key presented had none)
    else:
        options.pop("prev_window_start", None)


def _application_data(
    data_class: DataClass,
    item: Item,
    prefs: list[BodyPreference],
    body_parts: Sequence[BodyPartPreference],
) -> Element | None:
    """The ApplicationData of one item of an answer, or None for an item that cannot be read
    (:mod:`...unreadable`): the caller leaves it out, and the rest of the folder arrives."""
    try:
        return serialize_for_request(data_class, item, prefs, body_parts)
    except UNREADABLE:
        logger.exception("Sync: item %s cannot be read and is left out", item.id)
        return None


def _serialize_item_changes(
    delta_changes: list,
    data_class: DataClass,
    prefs: list[BodyPreference],
    *,
    soft_deletes: Sequence[int] = (),
    backfill: Sequence[Item] = (),
    body_parts: Sequence[BodyPartPreference] = (),
    omit: Collection[int] = (),
) -> tuple[Element, set[int]]:
    """Build the AirSync:Commands element for a Collection ack, and the mids of the Adds it leaves
    out because their items cannot be read (:func:`_application_data`).

    ``soft_deletes``/``backfill`` are the item-05 boundary synthetics appended to
    the same Commands element the delta populates: a SoftDelete carries only the
    ServerId (token 0x21), and a backfill entry serializes exactly like a delta
    Add. WindowSize accounts for Add/Change/Delete/SoftDelete alike. ``omit`` are the ``id()`` of
    the delta entries not sent: a Delete or SoftDelete for an item the device does not hold (the
    page still counts them and moves the key past them). Entries, not mids: the same mid may also
    have a live Add on the page, and that one is sent.
    """
    commands_el = Element(AIRSYNC, "Commands")
    left_out: set[int] = set()

    def send(tag: str, mid: int, item: Item) -> None:
        data = _application_data(data_class, item, prefs, body_parts)
        if data is None:
            if tag == "Add":  # (of a Change the device keeps the item as it has it)
                left_out.add(mid)
            return
        entry = commands_el.add(Element(AIRSYNC, tag))
        entry.add(Element(AIRSYNC, "ServerId", text=str(mid)))
        entry.add(data)

    for change in delta_changes:
        if id(change) in omit:
            continue
        if change.kind is ChangeKind.DELETE:
            delete_el = commands_el.add(Element(AIRSYNC, "Delete"))
            delete_el.add(Element(AIRSYNC, "ServerId", text=str(change.mid)))
            continue
        if change.kind is ChangeKind.SOFT_DELETE:
            # A change to an item outside the client's window: it is no longer (or was never) one
            # the client holds, and the server keeps it ([MS-ASCMD] 2.2.3.172).
            soft_el = commands_el.add(Element(AIRSYNC, "SoftDelete"))
            soft_el.add(Element(AIRSYNC, "ServerId", text=str(change.mid)))
            continue
        assert change.item is not None
        send("Add" if change.kind is ChangeKind.ADD else "Change", change.mid, change.item)
    for mid in soft_deletes:
        soft_del = commands_el.add(Element(AIRSYNC, "SoftDelete"))
        soft_del.add(Element(AIRSYNC, "ServerId", text=str(mid)))
    for item in backfill:
        send("Add", item.mid, item)
    return commands_el, left_out


def _client_added_mids(responses: Element | None) -> set[int]:
    """The ServerIds the device now holds because its own Add was answered with Status 1."""
    mids: set[int] = set()
    if responses is None:
        return mids
    for add in responses.children:
        if add.tag != "Add":
            continue
        status, mid = add.find("Status"), _int(add.find("ServerId"))
        if mid is not None and status is not None and status.text == "1":
            mids.add(mid)
    return mids


def _client_deleted_mids(ctx: EasContext, folder: Folder, collection: Element) -> set[int]:
    """The ServerIds the device's own Delete commands took out of this collection: the ones whose
    item is no longer in it (a Delete of one occurrence of a series leaves the series, and the
    device still holds it)."""
    commands = collection.find("Commands")
    if commands is None:
        return set()
    named = {
        mid
        for cmd in commands.children
        if cmd.tag == "Delete" and (mid := _int(cmd.find("ServerId"))) is not None
    }
    return {mid for mid in named if _item_by_mid(ctx, folder, mid) is None}


def _collection_result(collection_id: str | None, sync_key: str, status: str) -> Element:
    result = Element(AIRSYNC, "Collection")
    result.add(Element(AIRSYNC, "SyncKey", text=sync_key))
    if collection_id is not None:
        result.add(Element(AIRSYNC, "CollectionId", text=collection_id))
    result.add(Element(AIRSYNC, "Status", text=status))
    return result


def _serialize_ri_collection(
    ctx: EasContext, collection: Element, presented: str, epoch: str
) -> Element:
    """Sync the virtual recipient-information cache (CollectionId "RI").

    The cache FolderSync advertises has no backing folder and never holds
    items, but it is a real syncable collection: Exchange answers a Sync on it
    with Status 1 whatever the Options carry — MSASCMD_S19_TC21 sends duplicate
    MaxItems children and still expects success (R3280). Every request gets a
    full Collection ack (never the quiet empty response) because the client is
    walking the prime -> first-sync handshake, not polling confirmed state.
    The one thing a client may never do is write to it: an Add fails the whole
    command with root Status 4 ([MS-ASCMD] R756, S19_TC05).
    """
    collection_id = RECIPIENT_INFO_CACHE_ID
    commands = collection.find("Commands")
    if commands is not None and any(c.tag == "Add" for c in commands.children):
        raise SyncProtocolError("4")
    parsed = parse_sync_key(presented, epoch)
    if parsed is None:
        return _collection_result(collection_id, "0", "3")  # invalid key -> re-prime
    if (
        not is_priming(presented)
        and find_sync_state(ctx.session, ctx.device, collection_id) is None
    ):
        # A well-formed, current-epoch key naming a (device, "RI") pair with no
        # recorded SyncState cannot be one we minted (re-provisioning swaps
        # device.id — see find_sync_state). Same treatment as an unparseable
        # key: Status 3, re-prime.
        return _collection_result(collection_id, "0", "3")
    state = get_sync_state(ctx.session, ctx.device, collection_id)
    if is_priming(presented):
        new_key = encode_sync_key(epoch, 0)
        advance_sync_state(state, new_key, 0)
        return _collection_result(collection_id, new_key, "1")
    # Nothing ever changes: keep the presented key (no new state to name).
    return _collection_result(collection_id, encode_sync_key(epoch, parsed.watermark), "1")


def _serialize_collection(
    ctx: EasContext, collection: Element, limit: _ChangeLimit, fetch_budget: _FetchBudget
) -> Element | None:
    """Build one response Collection, or None when there is nothing to say.

    None means this collection is a command-free poll with no changes to
    report; if every collection in the request comes back None the whole Sync
    response is empty ([MS-ASCMD] 2.2.1.21 / R656: "the client can receive an
    empty response", R667: "only HTTP headers, and no XML payload"). Exchange
    does this, and the Interop suite's cleanup depends on it: its
    FindServerIdList (TestSuiteBase.cs:566) dereferences Commands without a
    null check whenever a Collection block is present at all.

    ``fetch_budget`` is the Fetch budget of the whole request, shared by its collections, and
    ``limit`` its WindowSize.
    """
    mailbox = mailbox_for(ctx.session, ctx.user)
    epoch = mailbox.sync_epoch
    key_el = collection.find("SyncKey")
    presented = key_el.text if key_el is not None and key_el.text else "0"
    id_el = collection.find("CollectionId")
    collection_id = id_el.text if id_el is not None else None

    if collection_id is None:
        # A Collection without a CollectionId fails the whole command with
        # root Status 4 ([MS-ASCMD] R4545, S19_TC46).
        raise SyncProtocolError("4")
    if options_class_error(collection):
        raise SyncProtocolError("4")  # class mix other than Email+SMS (R935, S19_TC42)
    if _bad_body_part_preference(collection):
        # BodyPartPreference with an unsupported Type -> root Status 164
        # ([MS-ASCMD] R5412, S21_TC05).
        raise SyncProtocolError("164")

    if collection_id == RECIPIENT_INFO_CACHE_ID:
        return _serialize_ri_collection(ctx, collection, presented, epoch)

    fid = _int(id_el)  # non-numeric CollectionId -> None -> Status 12, never a 500
    folder = folder_by_fid(ctx.session, mailbox, fid) if fid is not None else None
    if folder is None:
        # A collection the server no longer (or never) had: the client's folder hierarchy is out
        # of date, so Status 12 ([MS-ASCMD] 2.2.3.177.17: "perform a FolderSync and then retry"),
        # which is what makes the phone FolderSync and drop the folder. Status 8 stays the
        # item-scope answer for a Fetch / Change of a ServerId that is gone.
        return _collection_result(collection_id, presented, "12")

    conversation_mode = collection.find("ConversationMode")
    if conversation_mode is not None and folder.folder_class in NON_EMAIL_CLASSES:
        # ConversationMode on a collection that does not store email -> root
        # Status 4 ([MS-ASCMD] R2117, S19_TC08).
        raise SyncProtocolError("4")

    parsed = parse_sync_key(presented, epoch)
    if parsed is None:
        return _collection_result(collection_id, "0", "3")  # invalid key -> re-prime
    if (
        not is_priming(presented)
        and find_sync_state(ctx.session, ctx.device, collection_id or "") is None
    ):
        # Same re-provisioning guard as the RI collection branch above: a
        # well-formed, current-epoch key claiming a watermark for a (device,
        # collection) pair with no recorded SyncState is unbelievable — the
        # server never minted it for THIS device — so it draws the invalid-key
        # status rather than silently minting a fresh row and honoring it.
        return _collection_result(collection_id, "0", "3")

    state = get_sync_state(ctx.session, ctx.device, collection_id or "")

    # FilterType: parse the request's Options and persist to the
    # per-collection options cache BEFORE the priming early-return — an iOS
    # priming-time FilterType would otherwise be dropped when the priming block
    # returns below, silently degrading the headline sync-window win. The
    # priming path retains the cached filter but clears the window cursors.
    effective_filter = _persist_filter_type(
        collection, folder, state, priming=is_priming(presented)
    )
    # BodyPreference / MIMESupport / MIMETruncation are sticky the same way: cached before
    # the priming return too, so an Options block sent with SyncKey 0 governs the Syncs after it.
    prefs = _body_preferences(collection, state)
    body_parts = _body_part_preferences(collection, state)
    _remember_conflict(collection, state, priming=is_priming(presented))

    if is_priming(presented):
        get_changes = collection.find("GetChanges")
        if get_changes is not None and get_changes.text != "0":
            # GetChanges present-and-empty (assumed 1) or set to 1 with SyncKey
            # 0 -> root Status 4 ([MS-ASCMD] R5838/R3128, S19_TC26).
            raise SyncProtocolError("4")
        # The priming request also (re)declares the airsync:Supported set that
        # drives Change ghosting for this device+folder ([MS-ASCMD] 2.2.3.184):
        # record it (None when absent) for later Changes to consult.
        supported_el = collection.find("Supported")
        state.supported_tags = (
            json.dumps([c.tag for c in supported_el.children]) if supported_el is not None else None
        )
        new_key = encode_sync_key(epoch, 0)
        advance_sync_state(state, new_key, 0)
        held.begin_tracking(ctx.session, state, new_key)  # SyncKey 0: the device holds nothing
        return _collection_result(collection_id, new_key, "1")

    # Email is the fallback for folders whose class has no registered serializer.
    data_class = for_folder(folder.folder_class) or for_folder("IPF.Note")
    assert data_class is not None
    window = limit.window(collection)
    # The request's global WindowSize is spent: this collection is sent no changes. They are looked
    # for (one is enough) so that the answer can say MoreAvailable, and held back like a
    # GetChanges=0 (the key is not moved past what was not sent).
    starved = window == 0
    window = max(window, 1)
    # FilterType window: email floors on date received, a Calendar on when an appointment
    # ends (4-7) and Tasks on completion (8) -- see ..syncwindow. A fresh iPhone at FilterType 5
    # thereby pulls one month from watermark 0, not the multi-year mailbox or calendar.
    now = _now()
    pim = pim_window(folder.folder_class, effective_filter, now)
    is_email = folder.folder_class == "IPF.Note"
    cutoff = filter_cutoff(effective_filter, now) if is_email else (pim.cutoff if pim else None)
    # What the device holds (see ..held): settled by the key it presented, or seeded from what the
    # watermark logic has always assumed for a collection that predates the record.
    options = load_options(state)
    guard = _conflict_guard(collection, options, parsed.watermark)
    if options.get("conflict") != load_options(state).get("conflict"):
        store_options(state, options)  # (a quiet answer below does not write it otherwise)
    # The device re-presents the key BEFORE the current one: it never got the response that minted
    # the current key. The response minted now has this key as its base, so it stays "previous".
    replay = state.prev_sync_key is not None and presented == state.prev_sync_key
    replay = replay and presented != state.sync_key
    tracked = state.held_tracked and held.resolve(ctx.session, state, presented)
    if not tracked:
        held.seed(
            ctx.session,
            state,
            folder,
            parsed.watermark,
            _resolve_boundary(state, options, presented),
            cutoff,
            pim,
            key=presented,
        )
    held_set = held.held_mids(ctx.session, state)
    # Delta first, so it excludes the client commands applied just below.
    delta = sync_folder_items(
        ctx.session,
        folder,
        parsed.watermark,
        max_count=window,
        min_date_received=cutoff if is_email else None,
        class_fence=class_fence(folder.folder_class),
        window_member=pim.member if pim is not None and pim.cutoff is not None else None,
    )
    if parsed.watermark == 0:
        # From-scratch content sync (first real Sync after priming, or a Status-3
        # resync): the client has dropped its local copies, so stream only
        # Add/Change — a Delete for a never-seen ServerId trips iOS into a resync. What the
        # record says the device DOES hold is not a never-seen id: MoveItems into a folder it
        # primed but never synced hands it the new ServerId at watermark 0, and another client
        # may delete that item before the device syncs the folder; the Delete must reach it.
        delta.item_changes = [
            c
            for c in delta.item_changes
            if c.kind not in (ChangeKind.DELETE, ChangeKind.SOFT_DELETE)
            or (c.kind is ChangeKind.DELETE and tracked and c.mid in held_set)
        ]
    get_changes = collection.find("GetChanges")
    get_changes_false = get_changes is not None and get_changes.text == "0"
    owed_more = False  # nothing sent, because the page is full or the global limit is spent
    if starved and not get_changes_false:
        owed_more = bool(delta.item_changes) or delta.more_available
    if get_changes_false or starved:
        # GetChanges=0 (FALSE) on a non-zero SyncKey: the client does not want
        # server changes returned ([MS-ASCMD] R3125, S19_TC26). Suppress the
        # delta; with no client Commands this falls through to the empty
        # no-changes response below. Also hold new_watermark at the presented
        # key: a poll that withholds changes must not advance the token past
        # them, or a later out-of-band bump (e.g. a cross-protocol EWS touch)
        # that lands exactly on this suppressed watermark strands the item
        # behind store/sync.py's strict `>` predicate forever (the item's
        # change_number would equal the token, never exceed it again).
        #
        # This hold must survive down to the watermark-selection `if` below
        # even when the SAME request also carries client Commands (an iOS
        # "mark read while polling with GetChanges=0" pattern): see the note
        # there for why the `applied` branch would otherwise re-open exactly
        # this hole.
        delta.item_changes = []
        delta.more_available = False
        delta.new_watermark = parsed.watermark

    # What the delta says, against what the device holds. A Change to an item it does not hold is
    # an Add (an item whose date moved INTO the window); a Delete or SoftDelete for one it
    # does not hold is not sent (it would only draw a resync from a strict client). A device just
    # seeded gets those two sent as before: the seed is the watermark logic's guess, not a record.
    # The entries not sent are named by identity, not by mid: one mid can have a Delete AND a live
    # Add on the same page (an item that left the folder and came back keeps its mid), and only the
    # Delete is the one the device must not be sent.
    omit: set[int] = set()
    deleted_in_page = {
        c.mid for c in delta.item_changes if c.kind in (ChangeKind.DELETE, ChangeKind.SOFT_DELETE)
    }
    added_mids = [c.mid for c in delta.item_changes if c.kind is ChangeKind.ADD]
    own_created: set[int] = set()
    if tracked and added_mids:
        own_created = set(
            ctx.session.scalars(
                select(SyncClientAdd.server_mid).where(
                    SyncClientAdd.device_id == ctx.device.id,
                    SyncClientAdd.collection_key == str(folder.fid),
                    SyncClientAdd.server_mid.in_(added_mids),
                )
            )
        )
    for change in delta.item_changes:
        if change.kind is ChangeKind.CHANGE and change.mid not in held_set:
            change.kind = ChangeKind.ADD
        elif (
            change.kind is ChangeKind.ADD
            and tracked
            and change.mid in held_set
            and change.mid not in deleted_in_page
            and change.mid in own_created
        ):
            # The mirror: an Add for an item the device created itself (it has the content, the
            # ClientId was answered) is sent as a Change; an Add for a ServerId it already holds
            # would make it a second copy (PD-21). Not for a ServerId a MoveItems handed it: that
            # one is held without content and the destination's Add is the delivery ([MS-ASCMD]
            # R289).
            change.kind = ChangeKind.CHANGE
        elif (
            tracked
            and change.kind in (ChangeKind.DELETE, ChangeKind.SOFT_DELETE)
            and change.mid not in held_set
        ):
            omit.add(id(change))

    # Boundary engine: resolve any FilterType window movement into
    # SoftDelete / backfill-Add synthetics. Email, Calendar and Tasks (the classes with a
    # window), never under a GetChanges=0 suppression, and skipped while the delta itself
    # still has pages (cursors then stay put until it drains). Computed BEFORE the
    # quiet decision so a command-free poll with pending aging becomes a full ack
    # while one with nothing to age stays quiet (no Commands-less Collection ack).
    # The cursor of the key that is the previous one once this response is minted: the current
    # key's, which is demoted -- or, when the request replays the previous key (its response was
    # lost), the previous key's own, which stays previous (see ``advance_sync_state``).
    old_window_start = options.get(
        "prev_window_start" if replay and "prev_window_start" in options else "window_start"
    )
    presented_boundary = _resolve_boundary(state, options, presented)
    synth: _Synthetics | None = None
    if (is_email or pim is not None) and not get_changes_false:
        if parsed.watermark == 0:
            # From-scratch / re-prime / epoch-roll resync: the filtered delta
            # already bounds the client's visible window at the cutoff, so record
            # the boundary and emit NO synthetics. Written even when this sync goes
            # quiet or pages — later pages then see boundary == cutoff and idle.
            if not starved:  # (a starved one sent nothing: the device has no window yet)
                _set_cursor(options, "window_start", cutoff)
                options.pop("prev_window_start", None)
                store_options(state, options)
        elif not delta.more_available:
            budget = 0 if starved else window - len(delta.item_changes)
            boundary = presented_boundary
            if boundary != cutoff:
                # A page the delta alone fills has no room for what the window movement owes:
                # that is then worked out for one item (nothing is sent, the cursors stay) so
                # that the response can say MoreAvailable.
                plan = _compute_synthetics(
                    ctx.session,
                    folder,
                    cutoff,
                    boundary,
                    max(budget, 1),
                    delta.item_changes,
                    pim,
                    state,
                    held_set,
                    _passed_over(options),
                    tracked,
                )
                if budget > 0:
                    synth = plan
                else:
                    owed_more = owed_more or bool(plan.soft_deletes or plan.backfill)
    if synth is not None and synth.upgrades:
        # Changed-while-hidden re-entry: a delta Change for an item the widen
        # re-admits must reach the client as a full Add (it cannot hold an item
        # outside its visible window); the backfill copy is consumed by it.
        for change in delta.item_changes:
            if change.mid in synth.upgrades:
                change.kind = ChangeKind.ADD

    # A Sync that carries client Commands must always be acked with a full
    # Collection block (new SyncKey, Status) no matter what the delta holds; only
    # a command-free poll with nothing to report — no delta, no more pages, no
    # boundary synthetics — may go quiet. Quiet mints no new key; the client keeps
    # the one it presented.
    synth_emits = synth is not None and not synth.empty
    if (
        collection.find("Commands") is None
        and not delta.item_changes
        and not delta.more_available
        and not synth_emits
        and not owed_more
    ):
        if synth is not None:
            # Caught up: the cursor moved but no rows needed aging. Record the new
            # boundary as server bookkeeping (legal on the quiet path).
            _apply_quiet_cursor(options, synth)
            store_options(state, options)
        return None

    supported = json.loads(state.supported_tags) if state.supported_tags is not None else None
    responses, applied, dedupe_mids = _apply_client_commands(
        ctx, collection, folder, data_class, supported, prefs, body_parts, fetch_budget, guard
    )
    echoes = take_echoes(ctx.session)
    hold_below: int | None = None
    if dedupe_mids:
        # Double-representation guard: the delta was computed from the PRESENTED (stale) key's
        # watermark before the client commands ran, so the item created by the FIRST application
        # rides this replay as a server Commands>Add while the dedupe hit answers Responses>Add
        # with the same ServerId -- a client materializing both re-creates the exact duplicate.
        # The entries for a deduped mid are therefore not sent here (Commands come BEFORE Responses
        # in the Collection, so the device would be told of the item before it knows its ServerId).
        # But the entry may also carry what happened to the item after the first application: an
        # edit (the item is still an Add in the delta, it joined the folder after the key) or a
        # deletion. The key minted now must not move past that (PD-21): it is held just under it,
        # and the next Sync, with the mapping in the device's hands, sends the Change or Delete.
        pending = [
            c.change_number
            for c in delta.item_changes
            if c.mid in dedupe_mids and _changed_since_creation(c, guard)
        ]
        if pending:
            hold_below = min(pending) - 1
        seen = {c.mid for c in delta.item_changes}
        if any(m not in seen and _item_by_mid(ctx, folder, m) is None for m in dedupe_mids):
            # Deleted since, and the from-scratch filter above took the tombstone out of the delta
            # (a Delete for what the record did not yet say the device holds): hold at the key
            # presented; the Sync after this one sends the Delete to a device that has the mapping.
            hold_below = parsed.watermark
        delta.item_changes = [c for c in delta.item_changes if c.mid not in dedupe_mids]
    # What the device itself deleted in this request (a Delete of a ServerId it was handed by
    # MoveItems, say, before it synced the destination). The delta -- and the boundary backfill --
    # were computed BEFORE the commands ran, so they may still carry the item as an Add/Change:
    # sending that would put back what the device just removed, and the record would hold it for a
    # tombstone that now lies behind the new watermark (a ghost for good). The removal wins.
    client_deleted = _client_deleted_mids(ctx, folder, collection)
    if client_deleted:
        delta.item_changes = [
            c
            for c in delta.item_changes
            if c.mid not in client_deleted or c.kind in (ChangeKind.DELETE, ChangeKind.SOFT_DELETE)
        ]
        if synth is not None:
            synth.backfill = [item for item in synth.backfill if item.mid not in client_deleted]

    if get_changes_false or starved:
        # The GetChanges=0 hold (set above, alongside the delta suppression)
        # wins over `applied` unconditionally. Without this branch, a request
        # that combines GetChanges=0 with client Commands (applied=True) would
        # fall into the `elif applied` branch below and jump the token to
        # current_watermark(...) — the mailbox-global watermark — even though
        # the suppressed server changes were never sent. That is precisely the
        # data loss c98f984 fixed, re-opened on the with-commands path: the
        # withheld item's change_number would be <= the new token and vanish
        # behind store/sync.py's strict `>` predicate forever.
        #
        # Trade-off, taken deliberately: holding the token here means the
        # client's own just-applied command(s) (e.g. marking a message read)
        # fall back INSIDE the window of the next sync that has GetChanges
        # unsuppressed. That next sync's delta is computed fresh from the held
        # watermark and will include the item the client itself just edited —
        # an echo of the client's own change coming back as a server
        # Change/Add. An echo is idempotent (the client re-applies a state it
        # already holds) and self-correcting; permanently stranding a change
        # behind the `>` predicate is not. Erring toward the echo is the
        # correct direction.
        #
        # This does NOT collide with the dedupe_mids guard immediately above:
        # that guard filters delta.item_changes to stop a retransmitted Add's
        # ServerId from being represented twice IN THIS SAME response (once
        # via the recomputed delta, once via the cached Responses>Add). Here
        # delta.item_changes was already forced to [] by the get_changes_false
        # suppression before _apply_client_commands even ran, so on this path
        # the dedupe filter is operating on an empty list — a no-op, not a
        # conflict. The echo this branch accepts instead surfaces later, on a
        # DIFFERENT (subsequent, unsuppressed) Sync, where it is just an
        # ordinary — if redundant — Change/Add the client already agrees with.
        new_watermark = delta.new_watermark
    elif delta.more_available:
        new_watermark = delta.new_watermark
    elif applied:
        # Single-writer: the only changes past the delta are the client's own.
        # That premise breaks under GetChanges=0 suppression — the delta was
        # deliberately discarded rather than exhausted, so jumping to the
        # mailbox-global current_watermark() would skip past the suppressed
        # server change(s), which store/sync.py's strict '>' predicate could
        # then never re-send (silent data loss). No guard is needed here for
        # it: the leading `if get_changes_false` branch above already claims
        # that case unconditionally, so this branch is only ever reached with
        # changes actually delivered. (Both independent audit passes fixed
        # this; the merge keeps the explicit leading branch rather than the
        # equivalent `and not get_changes_false` negative guard, so the
        # invariant is stated positively in one place.)
        new_watermark = current_watermark(ctx.session, mailbox.id)
    else:
        new_watermark = delta.new_watermark
    if hold_below is not None:
        new_watermark = min(new_watermark, hold_below)
    new_key = encode_sync_key(epoch, new_watermark)
    advance_sync_state(state, new_key, new_watermark, replay=replay)
    held.record(
        ctx.session,
        state,
        new_key,
        added=(
            {c.mid for c in delta.item_changes if c.kind is ChangeKind.ADD}
            | {item.mid for item in (synth.backfill if synth is not None else [])}
            | _client_added_mids(responses)
        )
        - client_deleted,
        removed={
            c.mid
            for c in delta.item_changes
            if c.kind in (ChangeKind.DELETE, ChangeKind.SOFT_DELETE)
        }
        | set(synth.soft_deletes if synth is not None else [])
        | client_deleted,
    )
    # What the server did to an item beyond the device's own Change (the organizer's tracked
    # answers back to "not responded", a repeating reminder advanced, a task the server
    # created) is not in the watermark just recorded as current, so the device would never
    # be told: give those items a change number past it (:mod:`..echo`). One still behind
    # the watermark we hold back (paging, GetChanges=0) is already going to be sent.
    for item_id, is_new in echoes.items():
        echoed = ctx.session.get(Item, item_id)
        if (
            echoed is not None
            and echoed.folder_id == folder.id
            and echoed.change_number <= new_watermark
        ):
            restamp(ctx.session, echoed, new=is_new)
            guard.note_applied(echoed)  # (the server's answer to the device's own Change)
    _remember_own_changes(
        options,
        guard,
        state.prev_watermark if state.prev_watermark is not None else state.watermark,
    )
    store_options(state, options)
    # Rotate the window cursors in lockstep with the SyncKey, now that a Collection ack is
    # actually produced (also when no boundary was worked out: the twin follows the key).
    if (is_email or pim is not None) and parsed.watermark != 0:
        _apply_ack_cursor(options, synth, old_window_start, presented_boundary)
        store_options(state, options)

    result = _collection_result(collection_id, new_key, "1")
    if responses is not None:
        result.add(responses)
    soft_deletes = synth.soft_deletes if synth is not None else []
    backfill = synth.backfill if synth is not None else []
    if delta.item_changes or soft_deletes or backfill:
        commands_el, left_out = _serialize_item_changes(
            delta.item_changes,
            data_class,
            prefs,
            soft_deletes=soft_deletes,
            backfill=backfill,
            body_parts=body_parts,
            omit=omit,
        )
        # The device does not hold what this answer does not carry, also where the record said so
        # already (a ServerId that MoveItems handed it): a later change of one is sent as the Add
        # it then is.
        held.record(ctx.session, state, new_key, removed=left_out)
        _note_passed_over(options, synth, left_out)
        store_options(state, options)
        if commands_el.children:
            result.add(commands_el)
    if delta.more_available or owed_more or (synth is not None and synth.more):
        result.add(Element(AIRSYNC, "MoreAvailable"))
    limit.spend(
        sum(1 for change in delta.item_changes if id(change) not in omit)
        + len(soft_deletes)
        + len(backfill)
    )
    return result


# --------------------------------------------------------------------------- #
# A draft's Add and Change in three phases
# --------------------------------------------------------------------------- #
#
# A draft the phone saves is made into MIME from its fields (an Add), or again from the rows a
# Change leaves, and is read once more to be stored: whole-message work, 0.25 to 0.6 s per MiB of
# the database's one write lock when it was done inside the Sync's write transaction. The drafts a
# Sync adds and changes are now prepared before that transaction opens, by the transport (the
# :class:`~.base.Preparer` registered with the command), in the phases of the sends
# (the work itself is ``eas/dataclasses/email.py``'s):
#
# * READ (:func:`_read_step`, a read-only session, short): which Adds and Changes of the request
#   are of a draft that the handler will apply (the collection is Drafts and its key is one the
#   handler will take), the draft as it is (its change number), what each will weigh (the columns'
#   lengths: nothing large is read), whose mailbox it is, and the record of the ClientIds of the
#   Change's attachments. The first draft is always prepared, however large; the others only while
#   the drafts together stay under :data:`PLANNED_TOGETHER_BYTES`, and a second Change of one draft
#   is made in its turn, in the transaction, as every Change was.
# * LOAD (:func:`_load_step`): the request takes its large-message slot, waiting for it with no
#   transaction open (the transport does, on the event loop, by :func:`_slot_size`), and only
#   then reads each draft of a Change as plain data.
# * COMPUTE (:func:`_compute_step`, no session): the message of each Add and the reading of it, and
#   for each Change the same edit of the draft's rows that the commit makes, on a transient copy.
# * COMMIT (the handler, the write transaction): every command is applied as it always was; where
#   a plan stands for the draft as it is then (``EmailClass.create`` and ``update`` check) the
#   message, its reading and the hashes are taken from it, else the work is done in the
#   transaction.

#: How many bytes of drafts one Sync has planned together before its transaction opens. A plan
#: holds the draft's message until the commit, and a request of up to 200 commands may hold as many
#: drafts, each as large as the server takes: planned all at once they would be many times what one
#: edit costs. So from the second on, a draft is planned only while the drafts together stay under
#: this (the same rule and the same number as ``draftplan.PLANNED_TOGETHER_BYTES``, EWS's); the
#: others are composed one at a time inside the transaction, when their turn comes.
PLANNED_TOGETHER_BYTES = HUGE_SEND_BYTES

#: The tags of an ApplicationData that can make a draft: the compose fields, a Body, a file, an
#: Importance or a ReplyTo. A Sync none of whose Adds and Changes has one (a read mark, a flag ...)
#: is not prepared, and opens no session for it.
_DRAFT_TAGS = frozenset(
    {"To", "Cc", "Bcc", "Subject", "Body", "Attachments", "Importance", "ReplyTo", "Send"}
)


@dataclass(frozen=True, slots=True)
class _Add:
    """An Add of a draft the handler will apply: its command (the plan is kept by it), its
    ApplicationData and about what its message will weigh."""

    command: Element
    app: Element
    size: int


@dataclass(frozen=True, slots=True)
class _Change:
    """A Change of a draft the handler will apply: its command, its ApplicationData, the draft
    (``item_id``) and about what its message will weigh, and the record of the ClientIds of the
    attachments it adds (``seen``, sorted). The load step adds ``snapshot``, the draft read as
    plain data (None: it has gone since)."""

    command: Element
    app: Element
    item_id: int
    size: int
    seen: tuple[tuple[str, int], ...]
    snapshot: outgoing.DraftSnapshot | None = None


@dataclass(frozen=True, slots=True)
class _Facts:
    """What the read step found: whose mailbox the drafts are in, the header limits of the request
    and the Adds and Changes to prepare."""

    owner: DraftOwner
    limits: HeaderLimits
    adds: tuple[_Add, ...]
    changes: tuple[_Change, ...]


@dataclass(slots=True)
class _Prepared:
    """What the compute step made of :class:`_Facts`, by the command it is for (``id`` of the
    element, kept beside it to be sure it is that one). The handler takes each plan out as it uses
    it, so that a message is let go of once it is stored."""

    adds: dict[int, tuple[Element, DraftAddPlan]]
    changes: dict[int, tuple[Element, DraftChangePlan]]


def _carries_drafts(request: Element | None) -> bool:
    """Whether the Sync has an Add or a Change whose ApplicationData can make a draft
    (:data:`_DRAFT_TAGS`): the cheap test the transport makes before it opens a session."""
    collections = request.find("Collections") if request is not None else None
    for collection in collections.children if collections is not None else ():
        commands = collection.find("Commands")
        for cmd in commands.children if commands is not None else ():
            if cmd.tag not in ("Add", "Change"):
                continue
            app = cmd.find("ApplicationData")
            if app is not None and any(child.tag in _DRAFT_TAGS for child in app.children):
                return True
    return False


def _size_of(element: Element | None) -> int:
    """What an element's content is on the wire: its bytes, else its text (characters)."""
    if element is None:
        return 0
    return len(element.data) if element.data is not None else len(element.text or "")


def _body_size(app: Element) -> int:
    body = app.find("Body")
    return _size_of(body.find("Data")) if body is not None else 0


def _files_size(app: Element) -> int:
    """The bytes of the files a Change or an Add names (the text of the XML form is base64)."""
    container = app.find("Attachments")
    total = 0
    for node in container.children if container is not None else ():
        content = node.find("Content") if node.tag == "Add" else None
        if content is not None:
            total += (
                len(content.data) if content.data is not None else len(content.text or "") * 3 // 4
            )
    return total


def _add_weight(app: Element) -> int:
    """About how large the message of an Add will be: its body, and each file as base64."""
    return _body_size(app) + _files_size(app) * 4 // 3


def _change_weight(session: Session, item: Item, app: Element) -> int:
    """About how large the message of a Change of ``item`` will be, from the columns' lengths of
    the draft (:meth:`~pyexchangeserver.outgoing.DraftSizes.wire`) and the request's. A Change
    whose Body is the whole message throws the draft's files away: it weighs the message and the
    files the Change adds."""
    if draft_change_replaces_files(app):
        return _body_size(app) + _files_size(app) * 4 // 3
    sizes = outgoing.draft_sizes(session, item.id)
    body = _body_size(app) if app.find("Body") is not None else None
    return sizes.wire(body=body, extra_files=_files_size(app))


def _drafts_folder(rc: ReadContext, mailbox: Mailbox, collection: Element) -> Folder | None:
    """The Drafts folder a Collection of the request names, when the handler will apply its
    commands there: a key it will take (not the priming one, of this epoch, with a state), no error
    of the collection that ends the request first, and a mail collection."""
    id_el = collection.find("CollectionId")
    fid = _int(id_el)
    if id_el is None or fid is None:
        return None
    if options_class_error(collection) or _bad_body_part_preference(collection):
        return None
    key_el = collection.find("SyncKey")
    presented = key_el.text if key_el is not None and key_el.text else "0"
    if is_priming(presented) or parse_sync_key(presented, mailbox.sync_epoch) is None:
        return None
    if rc.device is None or find_sync_state(rc.session, rc.device, id_el.text or "") is None:
        return None
    folder = folder_by_fid(rc.session, mailbox, fid)
    if folder is None or folder.special_role != SpecialFolder.DRAFTS.value:
        return None
    if not isinstance(for_folder(folder.folder_class) or for_folder("IPF.Note"), EmailClass):
        return None
    return folder


def _read_step(rc: ReadContext) -> _Facts | None:
    """The transport's READ: the Adds and Changes of drafts that the handler will apply, as the
    handler will judge them. Reads only, so ``rc.session`` may be read-only.

    Whatever the handler would answer with a Status (a key it refuses, a collection that is not a
    Drafts folder, an Add it already served from its record of ClientIds, a Change of an item that
    is gone or is no draft, one that makes no message) is left to it, which does for it exactly
    what it always did. The reading is a guess, and a request it cannot make one of is the
    handler's."""
    if rc.request is None:
        return None
    try:
        return _read_drafts(rc, rc.request)
    except Exception:  # noqa: BLE001 - a guess: the handler meets what it cannot read
        logger.debug("the drafts of a Sync could not be read in advance", exc_info=True)
        return None


def _read_drafts(rc: ReadContext, request: Element) -> _Facts | None:
    collections = request.find("Collections")
    if collections is None:
        return None
    requested = [c for c in collections.children if c.tag == "Collection"]
    try:
        check_collection_count(requested)
        check_command_count(requested)
    except SyncProtocolError:
        return None
    mailbox = mailbox_for(rc.session, rc.user)
    adds: list[_Add] = []
    changes: list[_Change] = []
    planned: set[int] = set()
    together = 0
    for collection in distinct_collections(requested):
        folder = _drafts_folder(rc, mailbox, collection)
        commands = collection.find("Commands")
        if folder is None or commands is None:
            continue
        for cmd in commands.children:
            app = cmd.find("ApplicationData")
            if app is None or cmd.tag not in ("Add", "Change"):
                continue
            if cmd.tag == "Add":
                if not any(child.tag in _DRAFT_TAGS for child in app.children):
                    continue
                client_el = cmd.find("ClientId")
                client_id = client_el.text if client_el is not None else None
                if (
                    client_id
                    and rc.device is not None
                    and _cached_client_add(rc.session, rc.device.id, folder, client_id) is not None
                ):
                    continue  # (served from the record: nothing is created)
                size = _add_weight(app)
                if (adds or changes) and together + size > PLANNED_TOGETHER_BYTES:
                    continue
                together += size
                adds.append(_Add(cmd, app, size))
                continue
            mid = _int(cmd.find("ServerId"))
            if mid is None or not draft_change_recomposes(app):
                continue
            item = rc.session.scalar(
                select(Item).where(Item.folder_id == folder.id, Item.mid == mid)
            )
            if item is None or item.id in planned or not is_compose_draft(item):
                continue
            if not class_fence(folder.folder_class).serves(item.message_class):
                continue
            size = _change_weight(rc.session, item, app)
            if (adds or changes) and together + size > PLANNED_TOGETHER_BYTES:
                continue
            ids = attachment_client_ids(app)
            seen = (
                _recorded_attachments(rc.session, rc.device.id, folder, item.mid, ids)
                if ids and rc.device is not None
                else {}
            )
            together += size
            planned.add(item.id)
            changes.append(_Change(cmd, app, item.id, size, tuple(sorted(seen.items()))))
    if not adds and not changes:
        return None
    return _Facts(DraftOwner.of(mailbox), rc.header_limits, tuple(adds), tuple(changes))


def _slot_size(facts: _Facts) -> int:
    """The size the request's large-message slot is taken by: all the drafts together (they are
    prepared, and held, together), as the read step weighed them. What the transport waits for the
    slot by, on the event loop, before the load step (``weigh``)."""
    return sum(a.size for a in facts.adds) + sum(c.size for c in facts.changes)


def _read_snapshot(
    reader: sessionmaker[Session], item_id: int, *, files: bool = True
) -> outgoing.DraftSnapshot | None:
    """The draft with this ``id`` as plain data, read through a read-only session of its own that
    is closed before anything is composed: its rows, its files (unless ``files`` is False: a Change
    that replaces them) and the header block of its stored MIME (all that a composition reads of
    the message it replaces: ``head_only``). None if the draft has gone since it was weighed: the
    handler answers for it."""
    with reader() as session:
        item = session.get(Item, item_id)
        if item is None:
            return None
        return outgoing.read_draft_snapshot(session, item, files=files, head_only=True)


def _load_step(facts: _Facts, reader: sessionmaker[Session], held: ExitStack) -> _Facts:
    """LOAD: the request takes its large-message slot (for all the drafts together), then reads
    each draft of a Change. A message of 1 MiB or more has waited for a slot with no transaction
    open already (the transport, on the event loop), and holds it, on ``held``, until the write
    transaction is over."""
    held.enter_context(large_message_slot(_slot_size(facts), wait=True))
    return replace(
        facts,
        changes=tuple(
            replace(
                c,
                snapshot=_read_snapshot(
                    reader, c.item_id, files=not draft_change_replaces_files(c.app)
                ),
            )
            for c in facts.changes
        ),
    )


def _compute_step(facts: _Facts, held: ExitStack) -> _Prepared:
    """COMPUTE, with no session: each Add's message and the reading of it, and each Change run on
    a copy of its draft. The slot is held on ``held`` (:func:`_load_step`). A command whose
    preparation fails is left to the handler, which meets the same error in its transaction."""
    prepared = _Prepared({}, {})
    for add in facts.adds:
        try:
            plan = plan_draft_add(add.app, facts.owner, facts.limits)
        except Exception:  # noqa: BLE001 - the handler meets it where it always did
            logger.warning("an Add of a draft could not be prepared", exc_info=True)
            continue
        if plan is not None:
            prepared.adds[id(add.command)] = (add.command, plan)
    for change in facts.changes:
        if change.snapshot is None:
            continue
        try:
            made = plan_draft_change(
                change.snapshot, facts.owner, change.app, dict(change.seen), facts.limits
            )
        except Exception:  # noqa: BLE001 - the handler meets it where it always did
            logger.warning("a Change of a draft could not be prepared", exc_info=True)
            continue
        if made is not None:
            prepared.changes[id(change.command)] = (change.command, made)
    return prepared


def _planned_add(ctx: EasContext, command: Element) -> DraftAddPlan | None:
    """The plan the request's preparation made of this Add, if there is one; taken out, so that
    the message it holds is let go of once the Add is stored."""
    prepared = ctx.prepared
    found = prepared.adds.pop(id(command), None) if isinstance(prepared, _Prepared) else None
    return found[1] if found is not None and found[0] is command else None


def _planned_change(ctx: EasContext, command: Element) -> DraftChangePlan | None:
    """The plan the request's preparation made of this Change, if there is one."""
    prepared = ctx.prepared
    found = prepared.changes.pop(id(command), None) if isinstance(prepared, _Prepared) else None
    return found[1] if found is not None and found[0] is command else None


#: What the transport runs before the write transaction of the command (see the section above).
SYNC_PREPARER = Preparer(
    read=_read_step,
    compute=_compute_step,
    weigh=_slot_size,
    load=_load_step,
    applies=_carries_drafts,
)


@command("Sync", preparer=SYNC_PREPARER)
def handle_sync(ctx: EasContext) -> Element | None:
    response = Element(AIRSYNC, "Sync")
    if ctx.request is None:
        # Empty body = "re-execute my previous request". We do not yet cache it,
        # so ask the client to resend the full request (Status 13) rather than
        # invalidate its SyncKey (Status 3 would force a destructive full resync).
        response.add(Element(AIRSYNC, "Status", text="13"))
        return response
    try:
        check_wait_interval(ctx.request)
        collections_in = ctx.request.find("Collections")
        if collections_in is None:
            # A Sync body without Collections (e.g. a bare <Sync/>) does not
            # comply with the request schema: root Status 4 ([MS-ASCMD]
            # R4430/R5778, S19_TC05). Distinct from the empty-BODY replay
            # request handled above with Status 13 (S19_TC06).
            raise SyncProtocolError("4")
        requested = [c for c in collections_in.children if c.tag == "Collection"]
        check_collection_count(requested)
        check_command_count(requested)
        requested = distinct_collections(requested)
        if any(
            _carries_client_ids(cmd)
            for c in requested
            if (commands := c.find("Commands")) is not None
            for cmd in commands.children
        ):
            # Retention rule: one opportunistic purge per Sync
            # request that carries at least one Add (or a draft Change adding
            # attachments, whose ClientIds are recorded alongside), before the
            # first insert.
            _purge_stale_client_adds(ctx.session, ctx.device.id)
        limit = _ChangeLimit(_int(ctx.request.find("WindowSize")))
        fetch_budget = _FetchBudget()
        # One SAVEPOINT for everything the collections do: a root-level error raised by a later
        # collection answers the whole request with that Status, so nothing an earlier collection
        # did (item changes, SyncState advances, the mail its commands queued) may be committed.
        with ctx.session.begin_nested():
            acks = [
                ack
                for c in requested
                if (ack := _serialize_collection(ctx, c, limit, fetch_budget)) is not None
            ]
    except SyncProtocolError as exc:
        forget_pending_sends(ctx.session)  # (the sends it queued went with the rows)
        response.add(Element(AIRSYNC, "Status", text=exc.status))
        if exc.limit is not None:
            response.add(Element(AIRSYNC, "Limit", text=str(exc.limit)))
        return response
    if requested and not acks:
        # No changes to any requested collection and no client commands: empty
        # Sync response — HTTP 200, zero-byte body ([MS-ASCMD] R656/R667).
        return None
    # Quiet collections are omitted from a mixed response, as Exchange does.
    collections_out = response.add(Element(AIRSYNC, "Collections"))
    for ack in acks:
        collections_out.add(ack)
    return response
