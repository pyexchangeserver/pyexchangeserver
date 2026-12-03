"""Read-only item search over the store (EAS Search / Find mailbox facet).

Additive and side-effect-free: nothing here mutates a row or allocates a change
number, so the change-tracking invariants in :mod:`.service` are untouched. The
one entry point resolves a set of folders (optionally including their
subfolders) and returns the items whose promoted text fields match a free-text
term, case-insensitively, newest first.

Matching is deliberately shallow — subject, body preview, and participant
names/addresses, plus a contact's own text fields (FileAs, names, addresses, company,
phones: a contact has no subject) — so the deferred ``body``/``mime_blob`` blobs are never
dragged through a scan. That covers the mailbox Search/Find conformance cases (subject
and prefix matching); richer full-body indexing is a later concern.

The GAL side of EAS Search/Find and EWS ResolveNames shares :func:`gal_hits`,
the same kind of read-only scan over the active :class:`~.models.User` rows.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Folder, Item, Mailbox, User


@dataclass(slots=True)
class SearchHit:
    """One matched item paired with the folder it was found in.

    The folder is carried so the caller can derive the EAS ``CollectionId``
    (``str(folder.fid)``) and the item's data class from ``folder.folder_class``
    without a second lookup.
    """

    item: Item
    folder: Folder


def _expand_fids(session: Session, mailbox_id: int, roots: Sequence[int]) -> set[int]:
    """The given fids plus every descendant fid (walked by ``parent_fid``)."""
    result = set(roots)
    frontier = list(result)
    while frontier:
        children = session.scalars(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox_id, Folder.parent_fid.in_(frontier)
            )
        ).all()
        fresh = [fid for fid in children if fid not in result]
        if not fresh:
            break
        result.update(fresh)
        frontier = fresh
    return result


#: A contact's text fields live in the property bag under this prefix (its subject is empty).
#: Photos and the private ``_``-prefixed JSON rows are not text anyone searches.
_CONTACT_PREFIX = "eas:Contacts:"
_CONTACT_NOT_TEXT = frozenset({"Picture"})


def _contact_texts(item: Item) -> list[str]:
    texts = []
    for prop in item.properties:
        if not prop.prop_key.startswith(_CONTACT_PREFIX) or not prop.value_text:
            continue
        name = prop.prop_key[len(_CONTACT_PREFIX) :]
        if not name.startswith("_") and name not in _CONTACT_NOT_TEXT:
            texts.append(prop.value_text)
    return texts


def _matches(item: Item, needle: str) -> bool:
    """Case-insensitive substring match over an item's promoted text fields."""
    if not needle:
        return True  # no FreeText term: everything in scope matches
    fold = needle.casefold()
    haystacks = [item.subject or "", item.body_preview or ""]
    for recipient in item.recipients:
        haystacks.append(recipient.display_name or "")
        haystacks.append(recipient.email_address or "")
    if item.message_class == "IPM.Contact":
        haystacks.extend(_contact_texts(item))
    return any(fold in text.casefold() for text in haystacks)


def text_matches(item: Item, needle: str) -> bool:
    """Whether ``item`` matches a free-text ``needle`` (the rule :func:`search_items` applies):
    for a caller that evaluates a boolean combination of terms itself (EAS Search ``Or``)."""
    return _matches(item, needle)


def _sort_key(hit: SearchHit) -> tuple[float, int]:
    """Newest first, then by descending mid for a stable total order.

    ``date_received`` is optional (PIM items, drafts); those sort oldest so a
    dated email always ranks ahead of an undated item.
    """
    received = hit.item.date_received
    stamp = received.timestamp() if received is not None else float("-inf")
    return (-stamp, -hit.item.mid)


def search_items(
    session: Session,
    mailbox: Mailbox,
    *,
    folder_fids: Sequence[int] | None,
    free_text: str | None,
    deep: bool,
    predicate: Callable[[Item], bool] | None = None,
) -> list[SearchHit]:
    """Return the items in scope that match, newest first.

    ``folder_fids`` names the collections to search; ``None`` searches the whole
    mailbox. When ``deep`` is set, each named collection's subfolders are
    searched too ([MS-ASCMD] DeepTraversal). A fid that does not resolve to a
    folder contributes nothing (it is silently skipped, never an error) — the
    caller decides whether an unresolvable collection is a status condition.

    Matching is the casefolded-substring ``free_text`` haystack scan by default.
    A ``predicate`` (the compiled EWS QueryString from :mod:`.ews.aqs`) replaces
    it, tested per in-scope item in place of :func:`_matches`; supplying both a
    non-None ``free_text`` and a ``predicate`` is a caller error (``ValueError``).
    Either way the folder scoping, associated-item exclusion, and newest-first
    order are shared and unchanged.
    """
    if free_text is not None and predicate is not None:
        raise ValueError("search_items accepts free_text or predicate, not both")
    if folder_fids is None:
        folders = session.scalars(select(Folder).where(Folder.mailbox_id == mailbox.id)).all()
    else:
        scope = _expand_fids(session, mailbox.id, folder_fids) if deep else set(folder_fids)
        folders = (
            session.scalars(
                select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.fid.in_(scope))
            ).all()
            if scope
            else []
        )

    folder_by_id = {folder.id: folder for folder in folders}
    if not folder_by_id:
        return []

    items = session.scalars(select(Item).where(Item.folder_id.in_(folder_by_id.keys()))).all()
    term = free_text or ""

    def _admit(item: Item) -> bool:
        return predicate(item) if predicate is not None else _matches(item, term)

    hits = [
        SearchHit(item=item, folder=folder_by_id[item.folder_id])
        for item in items
        if not item.is_associated and _admit(item)
    ]
    hits.sort(key=_sort_key)
    return hits


def _user_matches(user: User, needle: str) -> bool:
    """Whether ``needle`` (casefolded) is in the user's display name, primary address or any alias
    address -- Exchange's name resolution matches every proxy address, and the entry that comes
    back is always the mailbox's primary one."""
    return (
        needle in user.primary_address.casefold()
        or needle in user.display_name.casefold()
        or any(needle in alias.address.casefold() for alias in user.addresses)
    )


def gal_hits(session: Session, needle: str) -> list[tuple[str, str]]:
    """``(name, email)`` per matching active User, in id order.

    The GAL lookup shared by EAS Search (``Store/Name = GAL``), EAS Find
    (``GalSearchCriterion``), and EWS ResolveNames: ``needle`` (already
    casefolded by the caller) is substring-matched against each active user's
    primary address, any alias address and display name, so an empty needle matches every active
    user.
    """
    users = session.scalars(select(User).where(User.is_active.is_(True)).order_by(User.id))
    return [
        (user.display_name or user.primary_address, user.primary_address)
        for user in users
        if _user_matches(user, needle)
    ]


def gal_users(session: Session, needle: str) -> list[User]:
    """The matching active :class:`User` rows themselves, in id order.

    Same match rule as :func:`gal_hits` (substring on primary address or
    display name, active users only, id order) but returns the ORM row
    rather than the flattened ``(name, email)`` pair, so a caller needing the
    full GAL record — EWS ResolveNames' ``ReturnFullContactData`` per-hit
    ``t:Contact`` — can read it without re-querying. ``gal_hits`` itself is
    left untouched: it is shared with the EAS Search/Find GAL facet and its
    ``(name, email)`` return shape must not change.
    """
    users = session.scalars(select(User).where(User.is_active.is_(True)).order_by(User.id))
    return [user for user in users if _user_matches(user, needle)]
