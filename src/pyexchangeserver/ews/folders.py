"""EWS folder identity: opaque FolderIds/ChangeKeys and distinguished names.

EWS addresses folders two ways ([MS-OXWSFOLD] §2.2.4.4): a concrete
``t:FolderId`` (opaque ``Id`` + ``ChangeKey``, both server-chosen strings) or a
``t:DistinguishedFolderId`` naming a well-known role. Per the store's identity
rules ([store/models.py] point 3), protocol IDs derive deterministically from
the stable ``fid``/``change_number`` columns and are never re-minted:

* ``Id`` = the [MS-OXWSITEMID] blob of ``(mailbox_id, fid)`` with store-id
  type byte ``"F"`` (:mod:`pyexchangeserver.ews.oxwsitemid`; see
  [ews/items.py] for what is faithful vs approximated). The embedded mailbox
  makes an Id leaked across accounts undecodable into another mailbox's
  folder, and the type byte keeps the scheme distinct from ItemIds (``"I"``).
* ``ChangeKey`` = ``"CK<change_number>"`` — a version stamp that moves on every
  folder mutation, for optimistic concurrency in later write operations.

Both encodings have exact decode counterparts so a FolderId returned by one
response resolves in a later request.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from xml.etree.ElementTree import Element

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..accesslog import UA_LIMIT, sanitize
from ..store import Folder, Mailbox, SpecialFolder
from ..store.service import ensure_standard_folder, folder_by_role
from ..store.special_folders import STANDARD_FOLDERS
from .access import AccessContext, Right, _mailbox_for_address
from .oxwsitemid import ID_TYPE_FOLDER, decode_wire_id, encode_wire_id
from .soap import first_child, local_name

#: DistinguishedFolderIdNameType ([MS-OXWSCDATA] §2.2.5.10) -> store role.
#: Only names with a backing role are mapped; anything else resolves to
#: ErrorFolderNotFound. As on Exchange there are two roots: ``root`` is the non-IPM mailbox root
#: (the parent of the Finder and, below it, of ``msgfolderroot``) and ``msgfolderroot`` is the
#: IPM subtree ("Top of Information Store") that holds every user-visible folder. The provisioned
#: and on-demand standard folders are mapped with the defaults; an on-demand one is created on
#: first use (see :func:`folder_for_distinguished_name`). The 11 names whose folder exists on real
#: Exchange only with an optional feature on (archive*, voicemail, publicfoldersroot) have no
#: role: they stay ErrorFolderNotFound.
DISTINGUISHED_ROLE_BY_NAME: dict[str, SpecialFolder] = {
    "root": SpecialFolder.MAILBOX_ROOT,
    "msgfolderroot": SpecialFolder.ROOT,
    **{spec.ews_name: spec.role for spec in STANDARD_FOLDERS},
}

#: The 11 DistinguishedFolderIdNameType names that have NO backing role (see above). They are
#: valid names -- a client may send them as a ``t:DistinguishedFolderId`` and gets
#: ErrorFolderNotFound -- as opposed to a ``t:FolderId`` with such a text, which is not an id.
UNBACKED_DISTINGUISHED_NAMES = frozenset(
    {
        "archiveroot",
        "archivemsgfolderroot",
        "archivedeleteditems",
        "archiveinbox",
        "archiverecoverableitemsroot",
        "archiverecoverableitemsdeletions",
        "archiverecoverableitemsversions",
        "archiverecoverableitemspurges",
        "archiverecoverableitemsdiscoveryholds",
        "voicemail",
        "publicfoldersroot",
    }
)

#: The inverse: a folder's ``special_role`` -> its DistinguishedFolderIdNameType (what
#: ``folder:DistinguishedFolderId`` answers). Every role in the registry has exactly one name.
DISTINGUISHED_NAME_BY_ROLE: dict[str, str] = {
    role.value: name for name, role in DISTINGUISHED_ROLE_BY_NAME.items()
}

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Diagnosing an unresolved distinguished folder
# --------------------------------------------------------------------------- #
#
# The access log carries only the response code (``err=ErrorFolderNotFound``), never the
# request body, so a batch GetFolder that fails on one DistinguishedFolderId does not say
# WHICH name the client asked for (the 2026-10-13 macOS Mail 844 crash on launch). The
# lookup below names it -- the name only, never anything else from the body.

#: A name is logged verbatim only if it looks like a DistinguishedFolderIdNameType value.
_LOGGABLE_NAME = re.compile(r"[A-Za-z]{1,40}")
#: Logged in place of a name that does not (a crafted attribute must not reach the log).
INVALID_NAME = "<invalid>"
#: The same (user, operation, name) is logged again no sooner than this many seconds apart...
_UNRESOLVED_REPEAT_SECONDS = 3600.0
#: ...at most this many distinct triples are remembered (the oldest is forgotten first)...
_UNRESOLVED_MEMORY = 512
#: ...and the whole process writes at most this many such lines per window, whatever the names.
_UNRESOLVED_BURST = 30
_UNRESOLVED_WINDOW_SECONDS = 60.0

#: The clock the limits above run on; a test replaces it.
_clock: Callable[[], float] = time.monotonic


@dataclass(frozen=True, slots=True)
class FolderLookupContext:
    """Who is asking, for the unresolved-folder log line (set by the EWS transport)."""

    op: str
    user: str
    user_agent: str | None


_lookup_context: ContextVar[FolderLookupContext | None] = ContextVar(
    "pyexchangeserver_ews_folder_lookup", default=None
)


@contextmanager
def folder_lookup_context(op: str, user: str, user_agent: str | None) -> Iterator[None]:
    """Record the operation, the authenticated user and the User-Agent for the duration of one
    request's handler, so :func:`folder_for_distinguished_name` can say who asked for a folder
    that did not resolve. Handlers run in a worker thread, which gets its own copy of the
    context, so concurrent requests never see each other's."""
    token = _lookup_context.set(FolderLookupContext(op, user, user_agent))
    try:
        yield
    finally:
        _lookup_context.reset(token)


_log_lock = threading.Lock()
_logged_at: dict[tuple[str, str, str], float] = {}
_window_start = 0.0
_window_count = 0


def reset_unresolved_log() -> None:
    """Forget what has been logged (tests; the process otherwise only ever grows this)."""
    global _window_start, _window_count
    with _log_lock:
        _logged_at.clear()
        _window_start = 0.0
        _window_count = 0


def _should_log(key: tuple[str, str, str]) -> bool:
    global _window_start, _window_count
    now = _clock()
    with _log_lock:
        last = _logged_at.get(key)
        if last is not None and now - last < _UNRESOLVED_REPEAT_SECONDS:
            return False
        if now - _window_start >= _UNRESOLVED_WINDOW_SECONDS:
            _window_start, _window_count = now, 0
        if _window_count >= _UNRESOLVED_BURST:
            return False
        _window_count += 1
        _logged_at.pop(key, None)  # re-insert at the end: dicts keep insertion order
        _logged_at[key] = now
        while len(_logged_at) > _UNRESOLVED_MEMORY:
            del _logged_at[next(iter(_logged_at))]
        return True


def _note_unresolved(name: str) -> None:
    """One INFO line for a DistinguishedFolderId name that resolved to no folder.

    Deduplicated per (user, operation, name) and capped per minute, so a client stuck in a
    retry loop -- or a crafted stream of names -- cannot flood the log. Carries the name
    (only if it is plain letters) and the requester; nothing else from the request.
    """
    if not log.isEnabledFor(logging.INFO):
        return
    shown = name.lower() if _LOGGABLE_NAME.fullmatch(name) else INVALID_NAME
    ctx = _lookup_context.get()
    op = sanitize(ctx.op if ctx else None)
    user = sanitize(ctx.user if ctx else None)
    if not _should_log((user, op, shown)):
        return
    ua = sanitize(ctx.user_agent if ctx else None, UA_LIMIT)
    log.info("distinguished folder not found: name=%s op=%s user=%s ua=%s", shown, op, user, ua)


# --------------------------------------------------------------------------- #
# Encode/decode pairs
# --------------------------------------------------------------------------- #


def encode_folder_id(mailbox_id: int, fid: int) -> str:
    """The opaque ``t:FolderId/@Id`` string for a folder."""
    return encode_wire_id(ID_TYPE_FOLDER, mailbox_id, fid)


def decode_folder_id(value: str) -> tuple[int, int] | None:
    """Decode a FolderId ``Id`` into ``(mailbox_id, fid)``, or None if invalid."""
    return decode_wire_id(ID_TYPE_FOLDER, value)


def encode_change_key(change_number: int) -> str:
    """The opaque ``ChangeKey`` version stamp for a change number."""
    return f"CK{change_number}"


def decode_change_key(value: str) -> int | None:
    """Decode a ChangeKey back into its change number, or None if invalid."""
    if not value.startswith("CK"):
        return None
    try:
        return int(value[2:])
    except ValueError:
        return None


def change_key_conflicts(
    id_element: Element | None,
    current_change_number: int,
    conflict_resolution: str | None = None,
) -> bool:
    """Optimistic-concurrency check for an ItemId/FolderId's ``ChangeKey``.

    True iff the element's ChangeKey does not match the row's current change
    number — the caller maps that to ErrorIrresolvableConflict. **Strict** (owner
    decision, reversing the earlier lenient rule): a blank/absent ChangeKey is
    also a conflict, so no update is applied unconditionally and a stale key never
    silently clobbers a concurrent write. Enabled Interop UpdateItem cases send the
    CreateItem-response ItemId (a present, current key), so this does not regress
    them; only a genuinely stale or omitted key is refused.

    That owner decision is the rule for ``NeverOverwrite`` and ``AutoResolve`` (and for a request
    that names no resolution): the store keeps no per-property versions, so there is nothing for
    AutoResolve to resolve with and both refuse what is not current. An explicit
    ``AlwaysOverwrite`` is the one exception ([MS-OXWSCORE] ConflictResolutionType: "the update
    overwrites the item on the server even if a conflict exists"): the client asked for the write
    whatever the item looks like now, so a stale or absent ChangeKey is no conflict.
    """
    if conflict_resolution == "AlwaysOverwrite":
        return False
    change_key = id_element.get("ChangeKey", "") if id_element is not None else ""
    if not change_key:
        return True  # strict: an absent ChangeKey cannot be authorized as current
    return decode_change_key(change_key) != current_change_number


# --------------------------------------------------------------------------- #
# Resolution against the store
# --------------------------------------------------------------------------- #


def folder_for_distinguished_name(
    session: Session,
    mailbox: Mailbox,
    name: str,
    *,
    create_on_demand: bool = False,
    note_unresolved: bool = True,
) -> Folder | None:
    """Resolve a DistinguishedFolderId name within the mailbox, or None.

    A name that resolves to nothing is logged once (see :func:`_note_unresolved`): every
    operation reaches a DistinguishedFolderId through here, via :func:`folder_for_reference`.

    Real clients create some well-known folders themselves on first use (Conversation History,
    Recipient Cache, ...); this server has none of them until asked. With ``create_on_demand=True``
    a name that maps to such a role (``ON_DEMAND_FOLDERS``) -- or to a provisioned one the
    mailbox is somehow missing -- creates it on the spot, inside the request's transaction, and
    returns it; a second lookup finds the same folder. Only a caller acting on its OWN mailbox
    passes it: looking something up in someone else's mailbox (a delegate's ``<t:Mailbox>``
    target) must never write there, so it keeps the default and a folder the owner has not made
    yet stays None (ErrorFolderNotFound).

    ``note_unresolved=False`` leaves out the log line for a name that resolved to nothing: for a
    caller whose look-up is only a first look, which a second look-up follows that makes the folder
    or reports it missing.
    """
    role = DISTINGUISHED_ROLE_BY_NAME.get(name.lower())
    folder = folder_by_role(session, mailbox.id, role) if role is not None else None
    if folder is None and role is not None and create_on_demand:
        folder = ensure_standard_folder(session, mailbox.id, role)
    if folder is None and note_unresolved:
        _note_unresolved(name)
    return folder


def folder_for_folder_id(
    session: Session,
    mailbox: Mailbox,
    value: str,
    *,
    access: AccessContext | None = None,
    right: Right = Right.READ,
) -> Folder | None:
    """Resolve an encoded FolderId, or None.

    A FolderId embeds the owning mailbox. When it names the acting mailbox the
    folder resolves directly. When it embeds *another* mailbox (the cross-mailbox
    delegate case — a caller addressing a folder shared with them by its opaque
    id) it resolves only when ``access`` authorizes ``right`` against that
    folder's ACL (:meth:`AccessContext.resolve`); without ``access``, or without a
    granting role, it resolves to None — indistinguishable from not-found, so no
    other account's hierarchy leaks.
    """
    decoded = decode_folder_id(value)
    if decoded is None:
        return None
    mailbox_id, fid = decoded
    folder = session.scalar(
        select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.fid == fid)
    )
    if folder is None:
        return None
    if mailbox_id == mailbox.id:
        return folder
    if access is None or access.resolve(mailbox_id, right, folder) is None:
        return None
    return folder


def _mailbox_child_address(element: Element) -> str | None:
    """The ``<t:Mailbox><t:EmailAddress>`` child of a DistinguishedFolderId, if any
    ([MS-OXWSCDATA] §2.2.4.20 — the cross-mailbox targeting hook)."""
    box = first_child(element, "Mailbox")
    email = first_child(box, "EmailAddress") if box is not None else None
    address = (email.text or "").strip() if email is not None and email.text else ""
    return address or None


def folder_for_reference(
    session: Session,
    mailbox: Mailbox,
    element: Element,
    *,
    access: AccessContext | None = None,
    right: Right = Right.READ,
    create_on_demand: bool = True,
) -> Folder | None:
    """Resolve a ``t:DistinguishedFolderId``/``t:FolderId`` element, or None.

    The shared "folder reference" shape — the single child of a target-folder
    wrapper such as m:SyncFolderId, m:ToFolderId, or m:SavedItemFolderId.

    Two cross-mailbox delegate shapes exist (both authorized through
    :meth:`AccessContext.resolve` against the folder ACL, ``right`` = READ/WRITE; an
    insufficient role resolves to None, no existence leak -- [MS-OXWSCDATA]
    ErrorFolderNotFound is also "the delegate does not have permissions to access the folder"):
    a ``t:DistinguishedFolderId`` carrying a ``<t:Mailbox><t:EmailAddress>`` child that names a
    distinguished folder in ANOTHER mailbox, and a ``t:FolderId`` whose opaque id embeds another
    mailbox (a folder shared with the caller, addressed by the id an earlier response handed
    back).

    **A reference naming another mailbox never resolves to the caller's own folder.** Without
    ``access`` there is nothing to authorize the other mailbox against, so such a reference
    is None -- the same answer a foreign ``t:FolderId`` gets -- and so is a ``<t:Mailbox>`` that
    names no mailbox this server has or carries no usable address. (It used to fall through to the
    caller's own folder of that name, so a delegate's "empty Deleted Items" on a shared mailbox
    emptied their own Inbox.) Only a ``<t:Mailbox>`` that names the acting mailbox itself resolves
    to its folder, and so does a reference without one.

    A standard folder of the acting mailbox that real clients make on first use is made here
    (:func:`folder_for_distinguished_name`). ``create_on_demand=False`` is for a caller that reads
    through a session which cannot write -- a send's preparation, before its write transaction: it
    resolves what exists and answers None for the rest (saying nothing in the log about a name that
    is not there yet), which the write transaction resolves again, making the folder or reporting
    it.
    """
    value = element.get("Id", "")
    local = local_name(element.tag)
    if local == "FolderId":
        return folder_for_folder_id(session, mailbox, value, access=access, right=right)
    if local != "DistinguishedFolderId":
        return None
    if first_child(element, "Mailbox") is not None:
        address = _mailbox_child_address(element)
        target = _mailbox_for_address(session, address) if address is not None else None
        if target is None:
            return None  # names no mailbox we can resolve: never the caller's own
        if target.id != mailbox.id:
            if access is None:
                return None  # another mailbox and nothing to authorize it: never the caller's own
            folder = folder_for_distinguished_name(session, target, value)
            if folder is None or access.resolve(target.id, right, folder) is None:
                return None
            return folder
    # The acting mailbox (the caller's own, or the one impersonation made it -- which already
    # carries full owner rights): the one place an on-demand folder is created on first use.
    return folder_for_distinguished_name(
        session,
        mailbox,
        value,
        create_on_demand=create_on_demand,
        note_unresolved=create_on_demand,
    )
