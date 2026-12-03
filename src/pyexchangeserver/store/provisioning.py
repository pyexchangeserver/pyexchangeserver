"""Creating users and bootstrapping their mailboxes.

A new mailbox gets its two roots -- the non-IPM mailbox root (EWS ``root``) and under it the IPM
subtree root (EWS ``msgfolderroot``) -- plus the full default folder set
(:data:`~pyexchangeserver.store.special_folders.DEFAULT_FOLDERS`) so every
client feature toggle has a folder to bind to from the first sync, and the rest of the standard
set a real mailbox always has
(:data:`~pyexchangeserver.store.special_folders.PROVISIONED_FOLDERS`: the Journal, the Sync Issues
family, the Recoverable Items tree), EWS-only. :func:`upgrade_mailboxes` brings a mailbox made
before any of this to the same shape at startup.
"""

from __future__ import annotations

import logging
import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from ..mailaddr import ascii_lower, canonical_address, domain_a_label, fold_address
from ..security import hash_password
from .database import session_scope
from .ids import allocate_change_numbers, allocate_object_ids
from .models import Folder, Mailbox, User, UserAddress
from .service import ensure_mailbox_root, ensure_provisioned_folders
from .special_folders import (
    DEFAULT_FOLDERS,
    IPM_ROOT_DISPLAY_NAME,
    MAILBOX_ROOT_DISPLAY_NAME,
    PROVISIONED_FOLDERS,
    ROOT_FOLDER_CLASS,
    SPEC_BY_ROLE,
    FolderSpec,
    SpecialFolder,
)

log = logging.getLogger(__name__)


def user_by_address(session: Session, address: str) -> User | None:
    """Resolve an email address to a provisioned local user, or ``None``.

    Matches the primary address or any alias; addresses are case-insensitive in
    practice, so compare folded. This is the single definition of "local
    recipient" — inbound SMTP and client submission both route through it.
    """
    normalized = fold_address(address)
    user = session.scalar(select(User).where(func.lower(User.primary_address) == normalized))
    if user is not None:
        return user
    alias = session.scalar(select(UserAddress).where(func.lower(UserAddress.address) == normalized))
    return alias.user if alias is not None else None


_ADDRESS = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
)
#: The local part of an internationalised address (RFC 6531 section 3.3): the atom characters of
#: RFC 5322, and any character beyond ASCII that is not a control or a space.
_EAI_LOCAL = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~\u0080-\U0010ffff-]+"
    r"(\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~\u0080-\U0010ffff-]+)*$"
)
_EAI_BAD = re.compile(r"[\u0080-\u009f\u00a0\u2028\u2029\ud800-\udfff\ufeff]")


def normalize_alias_address(address: str) -> str:
    """The form an alias address is stored in: trimmed, the ASCII capitals lowered, because the
    server compares addresses case-folded (:func:`user_by_address`). An internationalised address
    (RFC 6531) is accepted: its local part is kept as typed (UTF-8, at most 64 octets) apart from
    that fold, and its domain is stored as the **A-label** (see :mod:`pyexchangeserver.mailaddr`),
    so a lookup agrees whichever spelling the sender wrote. Raises ``ValueError`` for an
    address that is not a plain ``local@domain.tld`` mailbox (no display name, quotes, comments or
    IP literal; local part at most 64 octets, whole address at most 254 characters)."""
    cleaned = address.strip().rstrip(".")
    local, _, domain = cleaned.rpartition("@")
    if cleaned.isascii():
        cleaned = cleaned.lower()
        local = local.lower()
    else:
        try:
            domain = domain_a_label(domain)
        except ValueError:
            raise ValueError(f"not a valid email address: {address!r}") from None
        local = ascii_lower(local)
        if _EAI_BAD.search(local) or not _EAI_LOCAL.match(local):
            raise ValueError(f"not a valid email address: {address!r}")
        cleaned = f"{local}@{domain}"
        # (the local part is judged above; the A-label domain below, as an ASCII one)
        if not _ADDRESS.match(f"a@{domain}"):
            raise ValueError(f"not a valid email address: {address!r}")
    if (
        len(cleaned) > 254
        or len(local.encode()) > 64
        or (cleaned.isascii() and not _ADDRESS.match(cleaned))
    ):
        raise ValueError(f"not a valid email address: {address!r}")
    return cleaned


def add_alias(session: Session, user: User, address: str) -> UserAddress:
    """Give ``user`` the alias ``address`` (stored lower-case); the caller owns the transaction.

    Raises ``ValueError`` for a malformed address, or one that is already any user's primary
    address or alias (including this user's own).
    """
    normalized = normalize_alias_address(address)
    owner = user_by_address(session, normalized)
    if owner is not None:
        what = (
            "its primary address"
            if fold_address(owner.primary_address) == normalized
            else "an alias"
        )
        raise ValueError(f"{normalized} is already {what} of {owner.primary_address}")
    alias = UserAddress(user_id=user.id, address=normalized)
    session.add(alias)
    session.flush()
    return alias


def remove_alias(session: Session, address: str) -> UserAddress | None:
    """Delete the alias ``address`` (matched case-folded); ``None`` when there is no such alias.
    A primary address is never an alias row, so it cannot be removed here."""
    normalized = fold_address(address)
    alias = session.scalar(select(UserAddress).where(func.lower(UserAddress.address) == normalized))
    if alias is not None:
        session.delete(alias)
        session.flush()
    return alias


def create_user(
    session: Session,
    primary_address: str,
    password: str,
    *,
    display_name: str = "",
    given_name: str = "",
    surname: str = "",
    alias: str = "",
    mailbox_type: str = "User",
) -> User:
    """Create a user, its mailbox, and the default folder set.

    ``mailbox_type`` is ``"User"`` for a normal mailbox or ``"Room"`` for a
    resource mailbox (a bookable room that auto-accepts meeting invites — see
    :attr:`~pyexchangeserver.store.models.Mailbox.is_resource`).

    Flushes so the returned objects carry their generated ids. The caller owns
    the surrounding transaction (commit/rollback).
    """
    if not primary_address.isascii():
        primary_address = canonical_address(primary_address)  # (the domain as its A-label)
    if session.scalar(select(User).where(User.primary_address == primary_address)):
        raise ValueError(f"user already exists: {primary_address}")

    user = User(
        primary_address=primary_address,
        password_hash=hash_password(password),
        display_name=display_name or primary_address,
        given_name=given_name,
        surname=surname,
        alias=alias or primary_address.split("@", 1)[0],
    )
    session.add(user)
    session.flush()

    mailbox = Mailbox(owner_user_id=user.id, mailbox_type=mailbox_type)
    session.add(mailbox)
    session.flush()

    provision_default_folders(session, mailbox)
    return user


def provision_default_folders(session: Session, mailbox: Mailbox) -> dict[SpecialFolder, Folder]:
    """Create the two roots, the default folders and the provisioned standard folders.

    The tree is Exchange's: the mailbox root (``root``, no parent) holds the IPM subtree root
    (``msgfolderroot``, which holds every default folder) and the non-IPM folders (the Finder,
    Recoverable Items). Object ids and change numbers are allocated in one batch, in this order,
    so that nothing an EAS device or transcript has ever seen moves:

    1. the IPM root, then the eleven :data:`DEFAULT_FOLDERS` -- ids/change numbers 1..12, exactly
       as the original single-root provisioning gave them (the EAS folder ids);
    2. the mailbox root (13, as m3b-01 made it);
    3. the :data:`PROVISIONED_FOLDERS` (14.., parents before children).

    Whatever is allocated afterwards (the first item) moves up with the count, which only a new
    mailbox sees. Each folder hangs off the row of its spec's ``parent`` role.
    """
    count = 1 + len(DEFAULT_FOLDERS) + 1 + len(PROVISIONED_FOLDERS)
    fids = allocate_object_ids(session, mailbox.id, count)
    cns = allocate_change_numbers(session, mailbox.id, count)
    root_fid, root_cn = fids[0], cns[0]
    mailbox_root_index = 1 + len(DEFAULT_FOLDERS)
    mailbox_root_fid, mailbox_root_cn = fids[mailbox_root_index], cns[mailbox_root_index]
    #: fid of each role's row as it is made (a parent is always made before its children).
    fid_of: dict[SpecialFolder, int] = {
        SpecialFolder.ROOT: root_fid,
        SpecialFolder.MAILBOX_ROOT: mailbox_root_fid,
    }

    # At creation, created_cn == change_number (both = the creation CN).
    root = Folder(
        mailbox_id=mailbox.id,
        fid=root_fid,
        parent_fid=mailbox_root_fid,
        display_name=IPM_ROOT_DISPLAY_NAME,
        folder_class=ROOT_FOLDER_CLASS,
        special_role=SpecialFolder.ROOT.value,
        created_cn=root_cn,
        change_number=root_cn,
    )
    session.add(root)
    created: dict[SpecialFolder, Folder] = {SpecialFolder.ROOT: root}

    def add(spec_index: int, spec: FolderSpec) -> None:
        folder = Folder(
            mailbox_id=mailbox.id,
            fid=fids[spec_index],
            parent_fid=fid_of[spec.parent],
            display_name=spec.display_name,
            folder_class=spec.folder_class,
            special_role=spec.role.value,
            created_cn=cns[spec_index],
            change_number=cns[spec_index],
        )
        session.add(folder)
        created[spec.role] = folder
        fid_of[spec.role] = folder.fid

    for offset, spec in enumerate(DEFAULT_FOLDERS, start=1):
        add(offset, spec)
    mailbox_root = Folder(
        mailbox_id=mailbox.id,
        fid=mailbox_root_fid,
        parent_fid=None,
        display_name=MAILBOX_ROOT_DISPLAY_NAME,
        folder_class=ROOT_FOLDER_CLASS,
        special_role=SpecialFolder.MAILBOX_ROOT.value,
        created_cn=mailbox_root_cn,
        change_number=mailbox_root_cn,
    )
    session.add(mailbox_root)
    created[SpecialFolder.MAILBOX_ROOT] = mailbox_root
    for offset, spec in enumerate(PROVISIONED_FOLDERS, start=mailbox_root_index + 1):
        add(offset, spec)

    session.flush()
    return created


def upgrade_mailbox_roots(factory: sessionmaker[Session]) -> int:
    """Give every mailbox the non-IPM mailbox root (see :func:`ensure_mailbox_root`) and nothing
    else; return how many changed. :func:`upgrade_mailboxes` is the full startup upgrade; this is
    its first step alone."""
    return _upgrade(factory, provisioned=False)


def upgrade_mailboxes(factory: sessionmaker[Session]) -> int:
    """Bring every mailbox to the current folder shape; return how many changed.

    Run once from ``main()`` before serving, so a database made by an older provisioning is
    brought up to date on the first start of a build that has the change. Per mailbox, in ONE
    transaction: the non-IPM mailbox root (:func:`ensure_mailbox_root`, m3b-01), then the
    provisioned standard folders it lacks (:func:`ensure_provisioned_folders`, m3c-01: the
    Journal -- an on-demand one an earlier build made is recognised by role, not duplicated --
    the Sync Issues family, the Recoverable Items tree). Every folder created or changed takes
    a fresh object id / change number, allocated after everything that exists, so the folder ids
    an EAS device holds never move and its FolderSync is unchanged (the new folders are
    EWS-only); an EWS client's next SyncFolderHierarchy reports them as Creates.

    A failure rolls that mailbox back whole and is logged at ERROR; the others, and the next
    start, are unaffected. One INFO line per mailbox that changed; a no-op -- no write, no
    change number, no line -- on a database that is already up to date.
    """
    return _upgrade(factory, provisioned=True)


def _upgrade(factory: sessionmaker[Session], *, provisioned: bool) -> int:
    with session_scope(factory) as session:
        mailbox_ids = list(session.scalars(select(Mailbox.id).order_by(Mailbox.id)))
    upgraded = 0
    for mailbox_id in mailbox_ids:
        try:
            with session_scope(factory) as session:
                changed = ensure_mailbox_root(session, mailbox_id)
                added = ensure_provisioned_folders(session, mailbox_id) if provisioned else []
                if not changed and not added:
                    continue
                owner = session.scalar(
                    select(User.primary_address)
                    .join(Mailbox, Mailbox.owner_user_id == User.id)
                    .where(Mailbox.id == mailbox_id)
                )
                parts = []
                if changed:
                    parts.append(
                        "added the non-IPM mailbox root; changed "
                        + ", ".join(f"{f.display_name!r} (fid {f.fid})" for f in changed)
                    )
                if added:
                    parts.append(
                        "added the standard folders "
                        + ", ".join(f"{f.display_name!r} (fid {f.fid})" for f in added)
                    )
                log.info("mailbox %s (id %d): %s", owner, mailbox_id, "; ".join(parts))
            upgraded += 1
        except Exception:
            log.exception("mailbox id %d: could not upgrade the folder set", mailbox_id)
    return upgraded


# --------------------------------------------------------------------------- #
# The consistency guard: is the mailbox's default folder set still intact?
# --------------------------------------------------------------------------- #

#: The roles a mailbox cannot work without: both roots and the mail/PIM defaults (the Finder is
#: left out -- nothing but the Interop clean-up and EWS searchfolders listing needs it). A default
#: is never recreated on demand (:func:`~pyexchangeserver.store.service.ensure_standard_folder`),
#: so one that is gone stays gone: no Inbox means inbound delivery raises "mailbox has no inbox".
CRITICAL_ROLES: tuple[SpecialFolder, ...] = (
    SpecialFolder.MAILBOX_ROOT,
    SpecialFolder.ROOT,
    *(spec.role for spec in DEFAULT_FOLDERS if spec.role is not SpecialFolder.SEARCH_FOLDERS_ROOT),
)


def folder_set_problems(session: Session, mailbox_id: int) -> list[str]:
    """What is wrong with a mailbox's default folder set, as short human-readable lines (none when
    it is intact).

    Three states are reported, each of which breaks something silently:

    * **missing** -- a critical role (:data:`CRITICAL_ROLES`) has no folder: an Inbox that got
      lost (the audit's repro: MoveFolder of the Inbox under a user folder, then DeleteFolder of
      that folder) makes delivery fail until the database is repaired;
    * **duplicate** -- two folders carry one role (a role lookup would answer an arbitrary one, or
      raise);
    * **displaced** -- the folder exists but no longer hangs off the folder its spec puts it under
      (an Inbox moved into a user folder is one DeleteFolder from being lost).

    Read-only: nothing is repaired here (a default folder's object id is what EAS
    clients hold, so the fix is an operator's call).
    """
    rows = session.execute(
        select(Folder.special_role, Folder.fid, Folder.parent_fid).where(
            Folder.mailbox_id == mailbox_id,
            Folder.special_role.in_([role.value for role in CRITICAL_ROLES]),
        )
    ).all()
    by_role: dict[str, list[tuple[int, int | None]]] = {}
    for role, fid, parent_fid in rows:
        by_role.setdefault(role, []).append((fid, parent_fid))
    problems: list[str] = []
    for role in CRITICAL_ROLES:
        found = by_role.get(role.value, [])
        if not found:
            problems.append(f"missing the {role.value} folder")
            continue
        if len(found) > 1:
            problems.append(f"{len(found)} folders carry the {role.value} role")
            continue
        fid, parent_fid = found[0]
        if role is SpecialFolder.MAILBOX_ROOT:
            home_role = None
        elif role is SpecialFolder.ROOT:
            home_role = SpecialFolder.MAILBOX_ROOT
        else:
            home_role = SPEC_BY_ROLE[role].parent
        home = by_role.get(home_role.value, []) if home_role is not None else []
        expected_parent = home[0][0] if len(home) == 1 else None
        if home_role is not None and expected_parent is not None and parent_fid != expected_parent:
            problems.append(
                f"the {role.value} folder (fid {fid}) is not under the {home_role.value} folder"
            )
    return problems


def audit_folder_sets(
    factory: sessionmaker[Session], *, log_errors: bool = True
) -> dict[str, list[str]]:
    """Check every mailbox's default folder set (:func:`folder_set_problems`); return the problems
    by owner address (only mailboxes that have some) and log one ERROR line per such mailbox
    (``log_errors=False`` for a caller that prints them itself).

    Run once from ``main()`` after :func:`upgrade_mailboxes`. It never refuses to start -- the
    other mailboxes are fine and an operator can still reach this one -- but a mailbox that
    silently cannot receive mail is now one log line away, and ``pyexchange-admin check-folders``
    prints the same on demand. A healthy database logs nothing.
    """
    with session_scope(factory) as session:
        owners = session.execute(
            select(Mailbox.id, User.primary_address)
            .join(User, Mailbox.owner_user_id == User.id)
            .order_by(Mailbox.id)
        ).all()
        report: dict[str, list[str]] = {}
        for mailbox_id, address in owners:
            problems = folder_set_problems(session, mailbox_id)
            if not problems:
                continue
            report[address] = problems
            if not log_errors:
                continue
            log.error(
                "mailbox %s (id %d) has a damaged default folder set -- %s; mail and sync for "
                "it may fail until it is repaired (pyexchange-admin check-folders)",
                address,
                mailbox_id,
                "; ".join(problems),
            )
    return report
