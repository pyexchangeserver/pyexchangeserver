"""Ping ([MS-ASCMD] 2.2.1.13) — long-poll for changes in monitored folders.

Ping cannot run as an ordinary (threaded) command handler: it holds the request
open for up to the heartbeat interval. It does short threaded store checks
interleaved with awaits on the :class:`NotificationBus`, so thousands of idle
Pings are cheap coroutines. A monitored folder "has changed" when it holds
changes past the device's last-synced watermark for that collection.

Request-validation edges (verified against MS-ASCMD S11): an empty Ping element
is malformed (Status 4, TC02); parameters never supplied and not cached draw
Status 3 (TC01); an out-of-range HeartbeatInterval draws Status 5 echoing the
violated bound (TC03/TC07); and a device whose folder hierarchy was never
synced or has moved on since draws Status 7 (TC04/TC05).

Ping only READS sync state. A monitored folder the device never primed (no Sync with
SyncKey 0 completed) has no baseline to be out of date against, so it is not
reported; nothing is written for it.

One held Ping per device. An iPhone keeps SEVERAL Pings open at once: whenever it has
something else to send it opens a new Ping and simply stops listening to the older ones, but on
its one HTTP/2 connection (behind the reverse proxy, one HTTP/1.1 upstream connection per request)
neither the proxy nor this server ever sees a connection close, so every abandoned Ping ran its
whole heartbeat -- 24 at once for one phone, a store read at every change for each. [MS-ASCMD]
2.2.1.13 / 3.1.5.8 describe one Ping at a time per device and say nothing of a second arriving
while the first is held, so the server decides: the newest Ping of a device is the live one, and a
Ping that is still held when a newer one of the same device (same user, same DeviceId) arrives is
ended at once with Status 1 ("the heartbeat interval expired before any changes occurred ...
Reissue the Ping", 2.2.3.177.11) -- the one answer that changes nothing for a client, which
re-issues exactly what it was about to. The 2026-10-16 capture shows the phone ignoring the end
of every older Ping and re-issuing only when the newest one ends, so the answer starts no loop.
Only a Ping that passed validation supersedes (a malformed or Status 5/7 one is answered at once
and is no poll); another device of the same user is another Ping; and a Sync does not touch a
Ping -- this server answers a Sync's ``Wait`` / ``HeartbeatInterval`` at once (it holds nothing),
so there is no hanging Sync to supersede or be superseded by, and the phone's Sync / FolderSync
bursts leave its held Ping alone. :class:`PingRegistry` lives on the event loop of the one
process the server runs in, like the :class:`~.notify.NotificationBus` the Pings wait on.

At most :data:`MAX_PINGS_PER_USER` devices of one account hold a Ping at once. Each held Ping is an
open file of the one process, and anyone signed in can make a device with any new DeviceId, so
without a cap one account could hold as many Pings as the process has descriptors. The Ping of one
device more is answered ``503`` with a ``Retry-After`` ([MS-ASHTTP] 2.2.2.1.1 lists 503 as the
throttling status), not Status 1, which a client re-issues at once, and no Ping already held is
ended for it: the supersession above rests on a device having stopped listening to ITS OWN older
Ping, and nothing says as much of another device's, so an account over its cap takes nothing from
its other devices, still less from another account. A Ping that is answered at once (changes are
already waiting) holds nothing and is never refused.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from aiohttp import web
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..store import (
    Device,
    Folder,
    ItemTombstone,
    Mailbox,
    SyncHeld,
    SyncState,
    User,
    count_folder_changes,
    mailbox_changed_key,
    session_scope,
)
from .auth import AuthCache, authenticate, parse_basic_auth
from .commands.base import (
    cached_filter_type,
    filter_cutoff,
    find_sync_state,
    folder_by_fid,
    mailbox_for,
)
from .commands.foldersync import HIERARCHY_KEY, hierarchy_delta
from .dataclasses import class_fence
from .dataclasses.datatypes import parse_int
from .notify import NotificationBus, Subscription
from .query import EasQuery
from .synckey import is_priming
from .syncwindow import pim_window
from .wbxml import Element, decode, encode

PING = "Ping"
MIN_HEARTBEAT = 1  # permissive (Exchange uses 60); keeps tests fast
MAX_HEARTBEAT = 3540
#: The safety net under the wake-ups: a held Ping re-checks at least this often, which is what
#: catches a change committed by ANOTHER process (``pyexchange-admin``) -- the in-process bus
#: cannot see those.
POLL_INTERVAL = 30.0
#: How often a held Ping looks to see that the phone is still on the other end. iOS drops its
#: outstanding Ping the moment it has something else to send and opens a new one -- 20 of them
#: were still held for ONE phone after half an hour (the 2026-10-15 capture) -- and aiohttp does
#: not cancel a handler when its client goes. Nothing is read from the store for this look, so it
#: is cheap, and the wait is cut into slices of this length instead of one wait of up to
#: :data:`POLL_INTERVAL`.
CONNECTION_CHECK_INTERVAL = 5.0
#: Devices of one account that may hold a Ping at once (a phone holds one: room for a household).
MAX_PINGS_PER_USER = 20
#: ``Retry-After``, in seconds, of the 503 for a Ping past that (the web's live stream: the same).
PING_RETRY_AFTER_SECONDS = 60


class TooManyPingsError(Exception):
    """The account's devices already hold as many Pings as they may (maps to HTTP 503)."""


@dataclass(slots=True)
class _PingPlan:
    mailbox_id: int
    monitored: list[int] = field(default_factory=list)  # folder fids
    heartbeat: int = MIN_HEARTBEAT
    status: str | None = None  # set for an error response
    #: The violated bound echoed alongside Status 5 ([MS-ASCMD] R5690/R5691).
    heartbeat_echo: int | None = None
    #: The device (user + DeviceId) this Ping is for: the key of its supersession.
    device_pk: int = 0
    #: The account the device belongs to: the key of the cap on held Pings.
    user_id: int = 0


class HeldPing:
    """One Ping's place in a :class:`PingRegistry`: whether a newer Ping of its device has taken
    over (``superseded``), whether its account was at the cap (``refused``: it holds nothing), and
    the means to tell the Ping's wait about it."""

    __slots__ = ("_registry", "_wake", "device_pk", "refused", "superseded", "ticket", "user_id")

    def __init__(
        self, registry: PingRegistry, device_pk: int, ticket: int, user_id: int | None = None
    ) -> None:
        self._registry = registry
        self.device_pk = device_pk
        self.ticket = ticket
        self.user_id = user_id
        self.superseded = False
        self.refused = False
        self._wake: Subscription | None = None

    def attach(self, wake: Subscription) -> None:
        """Give the registry the subscription this Ping waits on, so ending it is immediate."""
        self._wake = wake
        if self.superseded:
            wake.interrupt()

    def supersede(self) -> None:
        self.superseded = True
        if self._wake is not None:
            self._wake.interrupt()

    def release(self) -> None:
        """This Ping is over: it no longer stands in the way of the next one. Idempotent."""
        self._wake = None
        self._registry._release(self)  # noqa: SLF001 - the registry owns its state


class PingRegistry:
    """The Ping each device currently holds: at most one, and at most ``per_user`` devices of one
    account hold one (see the module doc).

    Event-loop thread only, like the bus; the server is one process, so a device's Pings are
    always all in this registry. ``arrive`` orders Pings by when they reached the server; ``claim``
    makes a validated Ping the device's live one and ends the one it displaces. Two Pings can
    reach ``claim`` in the opposite order of their arrival (each validates in a worker thread
    first): the later arrival wins either way, and the earlier one is superseded at once.
    """

    def __init__(self, per_user: int | None = None) -> None:
        self.per_user = MAX_PINGS_PER_USER if per_user is None else per_user
        self._tickets = itertools.count(1)
        self._held: dict[int, HeldPing] = {}

    def arrive(self) -> int:
        """The arrival order of a Ping that has just reached the server: call before any await."""
        return next(self._tickets)

    def claim(self, device_pk: int, ticket: int, user_id: int | None = None) -> HeldPing:
        """Make the Ping that arrived as ``ticket`` the live Ping of ``device_pk`` -- unless a
        later arrival already is (then the returned Ping is ``superseded`` from the start).
        Whichever Ping the device held before is superseded.

        A device that holds none, of an account (``user_id``) whose devices already hold
        ``per_user`` of them, gets a ``refused`` Ping instead: it holds nothing, and no held Ping
        is ended for it. A device that holds one replaces it and adds nothing to the count."""
        held = HeldPing(self, device_pk, ticket, user_id)
        current = self._held.get(device_pk)
        if current is not None:
            if current.ticket > ticket:
                held.superseded = True  # a newer Ping got here first: this one is already old
                return held
            current.supersede()
        elif user_id is not None and self._held_by(user_id) >= self.per_user:
            held.refused = True
            return held
        self._held[device_pk] = held
        return held

    def _held_by(self, user_id: int) -> int:
        return sum(1 for held in self._held.values() if held.user_id == user_id)

    def _release(self, held: HeldPing) -> None:
        if self._held.get(held.device_pk) is held:
            del self._held[held.device_pk]

    def __len__(self) -> int:
        return len(self._held)


#: The registry the EAS application owns (tests look at it).
PINGS_KEY: web.AppKey[PingRegistry] = web.AppKey("ping_registry", PingRegistry)


def _status1() -> bytes:
    response = Element(PING, "Ping")
    response.add(Element(PING, "Status", text="1"))
    return encode(response)


def _status_changed(fids: list[int]) -> bytes:
    response = Element(PING, "Ping")
    response.add(Element(PING, "Status", text="2"))
    folders = response.add(Element(PING, "Folders"))
    for fid in fids:
        folders.add(Element(PING, "Folder", text=str(fid)))
    return encode(response)


def _status_error(status: str, heartbeat_echo: int | None = None) -> bytes:
    response = Element(PING, "Ping")
    response.add(Element(PING, "Status", text=status))
    if heartbeat_echo is not None:
        response.add(Element(PING, "HeartbeatInterval", text=str(heartbeat_echo)))
    return encode(response)


def _parse_ping(
    request: Element | None, device_ping_state: str | None
) -> tuple[str | None, int, list[int]]:
    """Validate the request shape; return (error status, heartbeat, folder fids).

    Both parameters are cached once supplied, so either may be omitted on a
    re-issue — including the whole body (S11_TC08). An empty Ping element or an
    empty/garbled Folders element is malformed (Status 4, S11_TC02); a
    parameter that was never supplied and is not cached draws Status 3
    (S11_TC01 / R4241).
    """
    cached = json.loads(device_ping_state) if device_ping_state else None
    if request is None:  # empty body: re-execute entirely from the cache
        if cached is None:
            return "3", 0, []
        return None, int(cached["heartbeat"]), [int(f) for f in cached["folders"]]

    if not request.children:
        return "4", 0, []
    heartbeat_el = request.find("HeartbeatInterval")
    if heartbeat_el is not None:
        heartbeat = parse_int(heartbeat_el.text)
        if heartbeat is None:  # present but non-numeric
            return "4", 0, []
    else:
        heartbeat = int(cached["heartbeat"]) if cached else None

    folders_el = request.find("Folders")
    if folders_el is not None:
        fids: list[int] = []
        for folder in folders_el.children:
            id_el = folder.find("Id")
            fid = parse_int(id_el.text) if id_el is not None else None
            if fid is None:
                return "4", 0, []
            fids.append(fid)
        if not fids:
            return "4", 0, []
    elif cached:
        fids = [int(f) for f in cached["folders"]]
    else:
        return "3", 0, []

    if heartbeat is None:
        return "3", 0, []
    return None, heartbeat, fids


def _hierarchy_stale(session: Session, device: Device, mailbox: Mailbox) -> bool:
    """True when the device must FolderSync before this Ping can be honored.

    Covers both Status-7 causes: a device that has never completed a
    FolderSync (no hierarchy sync state exists, S11_TC04) and a hierarchy that
    changed past the device's last FolderSync watermark (S11_TC05).

    "Changed" is exactly what a FolderSync from that watermark would deliver as an Add, Update or
    Delete (:func:`~.commands.foldersync.hierarchy_delta`, the call FolderSync itself makes,
    same IPM-subtree scope): the Finder and the rest of the non-IPM tree are invisible to
    ActiveSync, so a folder the FolderSync can never deliver cannot pin this check dirty and
    churn Ping, and an item changing never touches a folder row, so it never asks the device to
    re-sync its folder list.
    """
    state = session.scalar(
        select(SyncState).where(
            SyncState.device_id == device.id, SyncState.collection_key == HIERARCHY_KEY
        )
    )
    if state is None:
        return True
    return bool(hierarchy_delta(session, mailbox, state.watermark).folder_changes)


def _changed_folders(session: Session, user: User, device_id: int, fids: list[int]) -> list[int]:
    """The monitored folders holding changes past the device's own sync watermark.

    Ping only READS sync state. A folder the device never primed has nothing to
    compare against: it has no collection ``SyncState``, or only the SyncKey-"0"
    placeholder row that an older Ping minted (priming always replaces that key,
    :func:`is_priming`). [MS-ASCMD] 2.2.1.13 asks the server to monitor folders "for
    changes that would require the client to resynchronize" and defines no
    per-folder status, so such a folder is simply not reported. Minting a
    watermark-0 row here (as ``get_sync_state`` did) made every Ping answer Status 2
    for a folder the device never downloads, and left a row behind that the
    device's real priming Sync had to inherit. Each poll pass re-reads the state, so
    the folder is reported as soon as the device primes it and mail is waiting.
    """
    mailbox = mailbox_for(session, user)
    device = _device(session, device_id)
    changed = []
    for fid in fids:
        folder = folder_by_fid(session, mailbox, fid)
        if folder is None:
            continue
        state = find_sync_state(session, device, str(fid))
        if state is None or is_priming(state.sync_key):
            continue
        # Ping must apply the collection's cached FilterType window to its LIVE
        # count: an unfiltered Ping wakes forever on an out-of-window
        # change (e.g. a cross-protocol flag toggle on old mail, a Calendar that holds only
        # appointments that have ended, a Tasks folder of completed reminders) whose filtered
        # Sync goes quiet without advancing the watermark -- a permanent Ping/Sync busy loop.
        # Ping has no request Options, so the cached value is authoritative. Email's window is a
        # date floor in SQL; Calendar's and Tasks' is a membership test (the same ``pim_window``
        # the Sync and GetItemEstimate count by).
        now = datetime.now(UTC)
        filter_type = cached_filter_type(state)
        cutoff = filter_cutoff(filter_type, now) if folder.folder_class == "IPF.Note" else None
        pim = pim_window(folder.folder_class, filter_type, now)
        pending = count_folder_changes(
            session,
            folder,
            state.watermark,
            min_date_received=cutoff,
            class_fence=class_fence(folder.folder_class),
            window_member=pim.member if pim is not None and pim.cutoff is not None else None,
        )
        if pending == 0 and state.watermark == 0 and _held_item_deleted(session, folder, state):
            pending = 1
        if pending > 0:
            changed.append(fid)
    return changed


def _held_item_deleted(session: Session, folder: Folder, state: SyncState) -> bool:
    """Whether an item the device is recorded as holding (a MoveItems into the folder before it
    synced it) has been deleted. The count of a key at watermark 0 leaves tombstones out, as the
    from-scratch Sync does, except those: that Sync sends the Delete of a held item."""
    if not state.held_tracked or state.held_key != state.sync_key:
        return False
    return (
        session.scalar(
            select(ItemTombstone.id)
            .where(
                ItemTombstone.mailbox_id == folder.mailbox_id,
                ItemTombstone.folder_fid == folder.fid,
                ItemTombstone.is_associated.is_(False),
                ItemTombstone.mid.in_(
                    select(SyncHeld.mid).where(
                        SyncHeld.sync_state_id == state.id, SyncHeld.removed_key.is_(None)
                    )
                ),
            )
            .limit(1)
        )
        is not None
    )


def _device(session: Session, device_id: int) -> Device:
    device = session.get(Device, device_id)
    assert device is not None  # resolved from a row read in this session
    return device


def _prelude(
    factory: sessionmaker[Session],
    cache: AuthCache,
    query: EasQuery,
    auth_header: str | None,
    policy_key_header: str | None,
    body: bytes,
) -> tuple[_PingPlan, list[int]]:
    """Decode, authenticate, validate, cache ping params; return (plan, changed fids)."""
    from .transport import get_or_create_device, stale_policy_key  # local: avoids a cycle

    # Here in the worker, as ``_process_command`` decodes for every other command: a body that is
    # slow to decode must not hold the event loop.
    request = decode(body) if body else None
    with session_scope(factory) as session:
        user = authenticate(session, parse_basic_auth(auth_header), cache)
        device = get_or_create_device(session, user, query)
        if stale_policy_key(device, query, policy_key_header):
            # Same dispatch-level check as ordinary commands (transport.py);
            # Ping's common Status 144 rides its normal error shape.
            return _PingPlan(mailbox_id=0, status="144"), []
        error, heartbeat, fids = _parse_ping(request, device.ping_state)
        if error is not None:
            return _PingPlan(mailbox_id=0, status=error), []
        if not MIN_HEARTBEAT <= heartbeat <= MAX_HEARTBEAT:
            # Out of range is rejected, not clamped: Status 5 echoing the
            # violated bound (min when too short, max when too long).
            bound = MIN_HEARTBEAT if heartbeat < MIN_HEARTBEAT else MAX_HEARTBEAT
            return _PingPlan(mailbox_id=0, status="5", heartbeat_echo=bound), []
        mailbox = mailbox_for(session, user)
        if _hierarchy_stale(session, device, mailbox):
            return _PingPlan(mailbox_id=0, status="7"), []
        device.ping_state = json.dumps({"heartbeat": heartbeat, "folders": fids})
        changed = _changed_folders(session, user, device.id, fids)
        plan = _PingPlan(
            mailbox_id=mailbox.id,
            monitored=fids,
            heartbeat=heartbeat,
            device_pk=device.id,
            user_id=user.id,
        )
        return plan, changed


def _recheck(
    factory: sessionmaker[Session],
    cache: AuthCache,
    query: EasQuery,
    auth_header: str | None,
    fids: list[int],
) -> tuple[list[int], bool]:
    """Return (changed fids, hierarchy went stale mid-poll)."""
    with session_scope(factory) as session:
        user = authenticate(session, parse_basic_auth(auth_header), cache)
        from .transport import get_or_create_device

        device = get_or_create_device(session, user, query)
        mailbox = mailbox_for(session, user)
        if _hierarchy_stale(session, device, mailbox):
            return [], True
        return _changed_folders(session, user, device.id, fids), False


async def run_ping(
    factory: sessionmaker[Session],
    cache: AuthCache,
    bus: NotificationBus,
    query: EasQuery,
    auth_header: str | None,
    policy_key_header: str | None,
    body: bytes,
    *,
    connected: Callable[[], bool] = lambda: True,
    pings: PingRegistry | None = None,
) -> bytes:
    """Execute a Ping long-poll and return the WBXML response.

    ``connected`` says whether the client is still waiting for the answer (the transport the
    request came in on is open). A Ping whose client has gone ends within
    :data:`CONNECTION_CHECK_INTERVAL` with the ordinary heartbeat-expired Status 1 -- nobody reads
    it -- instead of re-reading the store at every change for the rest of its heartbeat.

    ``pings`` is where the device's live Ping is kept (the module doc): a Ping that a newer one of
    its device displaces ends at once with the same Status 1. ``None`` is a registry of its own,
    i.e. no supersession. A Ping that would be held by a device with none yet, while its account's
    devices already hold :data:`MAX_PINGS_PER_USER`, raises :class:`TooManyPingsError` (the
    transport answers 503); one with changes to report is answered as usual.
    """
    registry = pings if pings is not None else PingRegistry()
    ticket = registry.arrive()  # (before any await: the order the Pings reached the server)
    plan, changed = await asyncio.to_thread(
        _prelude, factory, cache, query, auth_header, policy_key_header, body
    )
    if plan.status is not None:
        return _status_error(plan.status, plan.heartbeat_echo)
    # A valid Ping is the device's poll from now on, whether it is held or answered at once: the
    # client that sent it has stopped listening to the older ones.
    held = registry.claim(plan.device_pk, ticket, plan.user_id)
    try:
        if held.superseded:
            return _status1()
        if changed:
            return _status_changed(changed)
        if held.refused:
            raise TooManyPingsError("too many held Pings for this account")
        return await _hold(factory, cache, bus, query, auth_header, plan, connected, held)
    finally:
        held.release()


async def _hold(
    factory: sessionmaker[Session],
    cache: AuthCache,
    bus: NotificationBus,
    query: EasQuery,
    auth_header: str | None,
    plan: _PingPlan,
    connected: Callable[[], bool],
    held: HeldPing,
) -> bytes:
    """Hold a validated Ping with nothing to report yet until a change, its heartbeat, its client
    going, a newer Ping of its device or the shutdown of the service."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + plan.heartbeat
    # The monitored folders' own keys (an SMTP delivery fires one) plus the key every committed
    # change to the mailbox fires -- EWS, another phone, a hierarchy edit -- so none of
    # them waits for the safety poll below.
    keys = [(plan.mailbox_id, fid) for fid in plan.monitored]
    keys.append(mailbox_changed_key(plan.mailbox_id))
    # Subscribe BEFORE the first look: the prelude's check ran before the subscription existed,
    # so a commit between the two would be seen by neither it nor a wake-up. Looking once more
    # with the subscription open closes that window; any later commit sets `wake`, so the wait
    # below returns at once. `bus.closing` is checked right before each wait (no await in
    # between, so a shutdown cannot slip past unseen) and right after it: on service shutdown the
    # poll answers its ordinary heartbeat-expired Status 1 instead of holding the process up --
    # the client simply re-issues the Ping. A newer Ping of the device interrupts the wait the
    # same way (`held.attach`) and is looked for at the same places.
    with bus.subscribe(keys) as wake:
        held.attach(wake)
        while not bus.closing and connected() and not held.superseded:
            changed, hierarchy_stale = await asyncio.to_thread(
                _recheck, factory, cache, query, auth_header, plan.monitored
            )
            if held.superseded:
                break  # (superseded while the store was read: the newer Ping reports it)
            if hierarchy_stale:
                return _status_error("7")
            if changed:
                return _status_changed(changed)
            remaining = deadline - loop.time()
            if remaining <= 0 or bus.closing:
                break
            # Until a wake-up, the next safety poll or the heartbeat -- in slices, so a client
            # that has gone is noticed within one of them.
            left = min(remaining, POLL_INTERVAL)
            woken = False
            while left > 0 and not woken and not bus.closing and connected():
                step = min(left, CONNECTION_CHECK_INTERVAL)
                woken = await wake.wait(step)
                left -= step
                if held.superseded:
                    break
    return _status1()
