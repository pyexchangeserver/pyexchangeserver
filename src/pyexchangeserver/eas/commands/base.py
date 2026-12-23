"""Shared command infrastructure: context, registry, and store helpers.

Each handler is a synchronous function ``(EasContext) -> Element | None`` returning
the WBXML response tree (or ``None`` for an empty 200), run inside the request's
serialized store transaction. Long-poll commands (Ping) take a dedicated async
path in the transport rather than a plain handler.

A command whose work is expensive and needs the database only briefly (the sends: SendMail,
SmartReply, SmartForward) also registers a :class:`Preparer`: the transport runs its two steps
BEFORE it opens the request's write transaction (a read-only look-up, then the work itself, with no
session at all) and hands the result to the handler as :attr:`EasContext.prepared`.
A handler called without one does the same work inline,
in the caller's transaction.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ...content.headerguard import DEFAULT_LIMITS, HeaderLimits
from ...rspamd import LearnQueue
from ...store import Device, Folder, Mailbox, SpecialFolder, SyncState, User
from ..query import EasQuery
from ..wbxml import Element

logger = logging.getLogger(__name__)

#: An InstanceId names one occurrence of a recurring item as a UTC dateTime of the form
#: "2010-03-20T22:40:00.000Z" ([MS-ASCMD] 2.2.3.87.2 / 2.2.3.92.1). The one format check shared by
#: SmartReply / SmartForward Source and MeetingResponse Request.
INSTANCE_ID_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")


@dataclass(slots=True)
class EasContext:
    session: Session
    user: User
    device: Device
    query: EasQuery
    request: Element | None
    #: Where a handler records the user's Junk / Not-Junk moves for rspamd to learn from after the
    #: request commits (:class:`~pyexchangeserver.rspamd.LearnQueue`). ``None`` -- rspamd not
    #: configured, or a caller with no transport (tests) -- means "do not even look".
    learn: LearnQueue | None = None
    #: Set by a handler whose answer tells the client to discard its synchronization state and
    #: start over -- FolderSync with SyncKey 0, or with a key the server refuses (Status 9). The
    #: transport then adds the X-MS-RP / MS-ASProtocolCommands / MS-ASProtocolVersions headers
    #: ([MS-ASHTTP] 3.2.5.1); an ordinary delta FolderSync, and every other command, carries none.
    reinitialize: bool = False
    #: What a message submitted through this command may not exceed in header size (Exchange's
    #: defaults unless the transport passes the configured ones).
    header_limits: HeaderLimits = DEFAULT_LIMITS
    #: What the command's :class:`Preparer` made before the transaction opened (its compute step's
    #: result), or ``None``: the command has no preparer, its read step found nothing to prepare, or
    #: the caller is no transport (a test calling the handler). The handler knows its own type.
    prepared: object | None = None


@dataclass(frozen=True, slots=True)
class ReadContext:
    """What a :class:`Preparer`'s read step is given: the request and a session to READ through.

    ``session`` is a read-only one when the app has a read factory (the write factory's otherwise:
    the step reads either way and writes nothing). It is open only for the read step; its
    transaction ends before the compute step runs, so a read snapshot is never held through a long
    parse (it would stop every checkpoint, Litestream's included). ``user`` is authenticated on it.
    ``device`` is the device's existing row, or ``None`` when the device has not been seen yet (its
    row is made in the write transaction, never here). Nothing from ``session`` may outlive the
    step: the facts it returns are plain data.
    """

    session: Session
    user: User
    device: Device | None
    query: EasQuery
    request: Element | None
    header_limits: HeaderLimits = DEFAULT_LIMITS


#: A preparer's read step: the facts the work depends on, or ``None`` when there is nothing to
#: prepare (the request is answered by a Status, or by the command itself in the write transaction).
ReadStep = Callable[[ReadContext], "object | None"]
#: A preparer's compute step: the facts in, the prepared result out, with no session at all. The
#: ``ExitStack`` is the request's: whatever the step must hold until the write transaction has
#: ended (a large-message slot) is entered on it. ``Any`` for the facts: they are the read step's
#: own type, which only the command's own code knows.
ComputeStep = Callable[[Any, ExitStack], object]
#: A preparer's weigh: the facts in, the size in bytes of the message the command will send, which
#: its large-message slot is sized by. ``Any`` for the facts, as above.
WeighStep = Callable[[Any], int]
#: A preparer's optional load step, between the weigh and the compute: the facts in, the facts out,
#: with no session open when it is called. It takes what the compute step holds until the write
#: transaction has ended (a large-message slot, entered on the request's ``ExitStack``) and only
#: then reads what is large, through short read-only sessions of its own made by the factory it is
#: given (a Sync waiting for its slot holds none of its drafts). ``Any``
#: for the facts, as above.
LoadStep = Callable[[Any, sessionmaker[Session], ExitStack], Any]
#: Whether the request carries anything the preparer would prepare, judged from the request alone
#: (the tree, or ``None`` for an empty body), before any session is opened for it.
AppliesStep = Callable[["Element | None"], bool]


@dataclass(frozen=True, slots=True)
class Preparer:
    """The steps a command runs before its write transaction (see the module docstring).

    ``weigh`` is what the transport waits for the command's large-message slot by, with nothing
    held, on the event loop (:func:`~pyexchangeserver.slotsteps.need_slot`), between the read step
    and the compute step; the compute step then finds the request inside its slot, and its own
    ask for one (made again by a preparation inside the transaction, which may not wait) passes
    under it. ``None``: the compute step takes its slot itself and waits for it in the worker, which
    is only what a stand-in of a test does.

    ``load`` (after the weigh, before the compute) reads what is large once the slot is held, as
    EWS's does. ``applies`` is asked first: a request it answers False for is not prepared at all,
    and no read session is opened for it (a command most of whose requests carry nothing to
    prepare, such as Sync, asks it)."""

    read: ReadStep
    compute: ComputeStep
    weigh: WeighStep | None = None
    load: LoadStep | None = None
    applies: AppliesStep | None = None


CommandHandler = Callable[[EasContext], "Element | None"]

#: The AccountId of a user's single account: the only value
#: SendMail/SmartForward/SmartReply accept in a ComposeMail AccountId element.
#: (Settings/UserInformation does not advertise it — Exchange never returns
#: AccountId in Settings responses, [MS-ASCMD] R5898.)
PRIMARY_ACCOUNT_ID = "0"

REGISTRY: dict[str, CommandHandler] = {}

#: The commands that prepare their work before the write transaction (:class:`Preparer`), by name.
PREPARERS: dict[str, Preparer] = {}


def command(
    name: str, *, preparer: Preparer | None = None
) -> Callable[[CommandHandler], CommandHandler]:
    """Register a command's handler, and its :class:`Preparer` when it has one."""

    def register(handler: CommandHandler) -> CommandHandler:
        REGISTRY[name] = handler
        if preparer is not None:
            PREPARERS[name] = preparer
        return handler

    return register


def mailbox_for(session: Session, user: User) -> Mailbox:
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    if mailbox is None:  # pragma: no cover - a provisioned user always has a mailbox
        raise LookupError(f"user {user.primary_address} has no mailbox")
    return mailbox


def root_fid(session: Session, mailbox: Mailbox) -> int:
    fid = session.scalar(
        select(Folder.fid).where(
            Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.ROOT.value
        )
    )
    if fid is None:  # pragma: no cover
        raise LookupError("mailbox has no root folder")
    return fid


def folder_by_fid(session: Session, mailbox: Mailbox, fid: int) -> Folder | None:
    return session.scalar(select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.fid == fid))


def find_sync_state(session: Session, device: Device, collection_key: str) -> SyncState | None:
    """The existing SyncState row for (device, collection), or ``None``.

    Unlike :func:`get_sync_state`, this never mints a fresh row. A device that
    lost its partnership (removed, then re-provisioned) gets a NEW
    ``device.id`` on its next request — the old row's FK target is gone, and
    with it every :class:`SyncState` the old partnership ever wrote. A
    re-provisioned device is known to replay its stale, pre-removal, non-zero
    cached SyncKey rather than re-prime (only the folder hierarchy visibly
    re-primes), and that key can still parse cleanly: it carries the right
    epoch (``sync_epoch`` is mailbox-wide and unrelated to device identity),
    just a watermark the server never actually minted for THIS (device,
    collection) pair. Callers presented with a non-priming key must call this
    first and treat ``None`` as an invalid key (the same status an
    unparseable one already draws) rather than pass through to
    :func:`get_sync_state`, which would otherwise silently mint a fresh row at
    watermark 0 and honor the unbelievable claim — see
    ``store/devices.py::remove_devices`` for the full incident history this
    guards against. Priming (SyncKey "0") is exempt from this check entirely:
    minting a fresh row IS the correct, intended outcome there.
    """
    return session.scalar(
        select(SyncState).where(
            SyncState.device_id == device.id, SyncState.collection_key == collection_key
        )
    )


def get_sync_state(session: Session, device: Device, collection_key: str) -> SyncState:
    state = find_sync_state(session, device, collection_key)
    if state is None:
        state = SyncState(device_id=device.id, collection_key=collection_key)
        session.add(state)
        session.flush()
    return state


def advance_sync_state(
    state: SyncState, new_key: str, new_watermark: int, *, replay: bool = False
) -> None:
    """Mint ``new_key``: the key that was current becomes the previous one.

    ``replay`` = the request presented the PREVIOUS key (the device never got the response that
    minted the current one). The key the device holds is then still that previous key, and it is
    the base of the response minted now, so it stays previous and the lost current key is dropped:
    "previous" always means the key the device may re-present, with the watermark (and window
    boundary, and held-item generation) of the state it describes. Rotating as usual would name
    the lost key, which the device never had, and a second lost response in a row (or two
    overlapping requests) would find its real key neither current nor previous.
    """
    if not replay:
        state.prev_sync_key = state.sync_key
        state.prev_watermark = state.watermark
    state.sync_key = new_key
    state.watermark = new_watermark


# --------------------------------------------------------------------------- #
# FilterType / sync-window options cache ([MS-ASCMD] 2.2.3.64.2)
# --------------------------------------------------------------------------- #
#
# The per-collection options cache lives in ``SyncState.cached_options`` as a
# JSON object designed here ONCE (Sync, Ping, GetItemEstimate, and the
# SoftDelete boundary engine all read it — never restate the schema):
#
#     {"filter_type":      <int, the FilterType value as received>,
#      "window_start":     "<compact UTC yyyyMMddTHHmmssZ>"  | absent,
#      "prev_window_start": "<compact UTC yyyyMMddTHHmmssZ>" | absent,
#      "unread":           [<mid>, ...]                        | absent}
#
# ``window_start`` is the client-visible window boundary cursor (the oldest
# ``date_received`` the client's item set reflects; absent = unbounded), and
# ``prev_window_start`` its lockstep twin for the prev_sync_key replay path.
# ``unread`` names the items a widened window still being sent has passed over
# because they cannot be read (:mod:`...unreadable`).
# The cursors are written by the boundary engine; this module only reads the
# filter and clears the cursors on a re-prime. BodyPreference/MIMESupport
# caching and the Supported set are deliberately NOT in this JSON.

#: Effective email sync-window widths in days, keyed by FilterType
#: ([MS-ASCMD] 2.2.3.64.2). 0/unknown mean "no filter" (see :func:`filter_cutoff`).
#: A request carrying an out-of-domain email FilterType (6/7/8) is rejected at the
#: Sync/GetItemEstimate layer before it can be cached, so this map only ever sees
#: 0-5 in the normal flow; the 6/7 clamp in :func:`filter_cutoff` is a defensive
#: fallback for a legacy cached value.
_EMAIL_FILTER_DAYS = {1: 1, 2: 3, 3: 7, 4: 14, 5: 30}


def load_options(state: SyncState) -> dict[str, object]:
    """The collection's cached options JSON, or ``{}`` when unset or corrupt.

    Runs on every Sync AND every Ping, so an unparseable payload degrades to an
    empty cache with a warning — it must never raise.
    """
    if state.cached_options is None:
        return {}
    try:
        loaded = json.loads(state.cached_options)
    except (ValueError, TypeError):
        logger.warning(
            "corrupt cached_options for collection %s; treating as empty",
            state.collection_key,
        )
        return {}
    return loaded if isinstance(loaded, dict) else {}


def store_options(state: SyncState, options: dict[str, object]) -> None:
    """Persist the whole options dict (read-modify-write keeps unknown keys —
    forward compatibility with cursors written by later versions)."""
    state.cached_options = json.dumps(options)


def cached_filter_type(state: SyncState) -> int:
    """The persisted FilterType for a collection (0 when unset or corrupt)."""
    value = load_options(state).get("filter_type", 0)
    return value if isinstance(value, int) else 0


def filter_type_from_options(collection: Element) -> int | None:
    """The FilterType this request's Options declare, or ``None`` when no Options
    block is present at all.

    An Options block present WITHOUT a FilterType child means "no filter" (0):
    what ``MSASCMD_S19_TC15`` exercises. No Options block leaves the cached value
    untouched (the point of the cache) — signalled by ``None`` here.
    """
    options = collection.find("Options")
    if options is None:
        return None
    child = options.find("FilterType")
    if child is None or child.text is None:
        return 0
    try:
        return int(child.text)
    except ValueError:
        return 0


def filter_cutoff(filter_type: int, now: datetime) -> datetime | None:
    """The oldest ``date_received`` an email FilterType window admits, day-floored
    to UTC midnight; ``None`` for 0/8/unknown (no filter).

    Windows are day-granular, so the cutoff is floored to midnight — this makes
    the boundary engine's "anything to age?" check a cheap equality on most
    polls. Only ever called for ``IPF.Note`` collections, so the email domain is
    assumed. Out-of-domain email FilterTypes (6/7/8) are rejected up front by the
    Sync/GetItemEstimate layer (root Status 4/110), so in the normal flow this
    only sees 0-5; the 6/7 clamp and the 8->no-filter branch below are defensive
    fallbacks for a value cached before that rejection existed.
    """
    if filter_type in (6, 7):
        logger.warning("email FilterType %d out of domain; clamping to 5 (30 days)", filter_type)
        filter_type = 5
    days = _EMAIL_FILTER_DAYS.get(filter_type)
    if days is None:
        if filter_type == 8:
            logger.warning("email FilterType 8 (incomplete-tasks) invalid; treating as no filter")
        return None
    cutoff = now - timedelta(days=days)
    return cutoff.replace(hour=0, minute=0, second=0, microsecond=0)
