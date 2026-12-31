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

The GAL side of EAS Search/Find (:func:`gal_hits`) and EWS ResolveNames (:func:`ranked_users`) is
the same kind of read-only scan over the active :class:`~.models.User` rows.

:func:`find_people` is what the web's recipient fields offer for a few typed letters: the user's
contacts and the directory together, the most likely first.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import contactfields
from .models import Folder, Item, ItemProperty, Mailbox, User
from .service import folder_by_role
from .special_folders import SpecialFolder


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


def words_of(text: str) -> list[str]:
    """The words by which somebody looks for a person, in lower case: "Moor, Ben" is "moor" and
    "ben", as "Ben Moor" is."""
    return [word.strip(",;") or word for word in text.casefold().split()]


def has_words(words: Iterable[str], texts: Iterable[str]) -> bool:
    """Whether each of ``words`` (:func:`words_of`) is somewhere in ``texts``: a first name in one
    field and a last name in another are the same person's."""
    folded = [text.casefold() for text in texts]
    return all(any(word in text for text in folded) for word in words)


def meant_by(needle: str, texts: Iterable[str]) -> int:
    """How ``needle`` (casefolded) names somebody who has these ``texts``, names and addresses: 2
    when it is in one of them as it stands, 1 when each of its words begins a word there ("moor,
    ben" is Ben Moor), else 0. A program that looks somebody up is given those with 1 only when
    nobody has a 2 (:func:`best`). It wants an answer and no list."""
    folded = [text.casefold() for text in texts]
    if any(needle in text for text in folded):
        return 2
    begins = [re.compile(r"(?<!\w)" + re.escape(word)) for word in words_of(needle)]
    return int(all(any(word.search(text) for text in folded) for word in begins))


def best[T](found: Iterable[tuple[int, T]]) -> list[T]:
    """Those of ``found`` that are meant best (:func:`meant_by`), in their order."""
    ranked = [(rank, one) for rank, one in found if rank]
    most = max((rank for rank, _ in ranked), default=0)
    return [one for rank, one in ranked if rank == most]


def _directory(session: Session) -> Iterator[tuple[User, tuple[str, ...]]]:
    """Every active user in id order, with what they are found by: the display name, the primary
    address and any alias address -- Exchange's name resolution matches every proxy address, and
    the entry that comes back is always the mailbox's primary one."""
    for user in session.scalars(select(User).where(User.is_active.is_(True)).order_by(User.id)):
        yield user, (user.display_name, user.primary_address, *(a.address for a in user.addresses))


def ranked_users(session: Session, needle: str) -> list[tuple[int, User]]:
    """The active users ``needle`` (casefolded) may mean, in id order, each with how well
    (:func:`meant_by`); an empty one means every active user. The rows themselves: EWS ResolveNames
    reads the full record for ``ReturnFullContactData`` and has its own contacts beside them."""
    ranked = [(meant_by(needle, texts), user) for user, texts in _directory(session)]
    return [(rank, user) for rank, user in ranked if rank]


def gal_hits(session: Session, needle: str) -> list[tuple[str, str]]:
    """``(name, email)`` of the active users ``needle`` means best, in id order: the GAL look-up of
    EAS Search (``Store/Name = GAL``) and EAS Find (``GalSearchCriterion``)."""
    return [
        (user.display_name or user.primary_address, user.primary_address)
        for user in best(ranked_users(session, needle))
    ]


# ---- people to write to --------------------------------------------------------------------------

#: What a contact is looked up and named by, and its three e-mail addresses.
_NAME_KEYS = (
    contactfields.FIRST_NAME,
    contactfields.MIDDLE_NAME,
    contactfields.LAST_NAME,
    contactfields.SUFFIX,
    contactfields.COMPANY,
    contactfields.FILE_AS,
)
_ADDRESS_KEYS = tuple(f"{_CONTACT_PREFIX}Email{n}Address" for n in (1, 2, 3))
_IN_BRACKETS = re.compile(r"<([^<>]+)>")


@dataclass(frozen=True, slots=True)
class FoundPerson:
    """Somebody a few typed letters may mean: the name to show (may be empty), the address, and what
    was ``also`` found by them and is not shown: a File As, another address of a user."""

    name: str
    address: str
    also: tuple[str, ...] = ()


def find_people(session: Session, mailbox_id: int, text: str) -> list[FoundPerson]:
    """The people ``text`` may mean, the most likely first, each address once: the contacts of the
    mailbox and the directory's users.

    Each word of ``text`` is somewhere in a name or in the address. Who has a name that begins with
    the text comes first, then who has a last name (or another word of the name) that does, then the
    addresses that begin with it, and last those that only have it somewhere: "lee" means Lee Chan
    before thirty people at leeds.example. So the caller cuts the list, and nobody before it."""
    words = words_of(text)
    if not words:
        return []
    typed = " ".join(text.casefold().split())
    begins = [re.compile(r"(?<!\w)" + re.escape(word)) for word in words]

    def place(names: Sequence[str], address: str) -> int:
        """Where in the list (``names[0]`` is the one that is shown)."""
        if names[0].casefold().startswith(typed):
            return 0
        every_name = " ".join(names).casefold()
        if all(word.search(every_name) for word in begins):
            return 1
        return 2 if address.casefold().startswith(typed) else 3

    found: list[tuple[int, int, str, FoundPerson]] = []

    def add(names: Sequence[str], address: str, *more: str, source: int) -> None:
        shown = names[0] if names[0] != address else ""
        order = (place(names, address), source, shown.casefold())
        also = tuple(dict.fromkeys(text for text in (*names[1:], *more) if text not in shown))
        found.append((*order, FoundPerson(shown, address, also)))

    for subject, values in _contacts_of(session, mailbox_id):
        parts = (contactfields.FIRST_NAME, contactfields.LAST_NAME, contactfields.FILE_AS)
        name = contactfields.person_name(values) or subject
        written = contactfields.without_blanks(name)
        names = [name, *filter(None, (written, *(values.get(key) for key in parts)))]
        for key in _ADDRESS_KEYS:
            field = values.get(key, "")
            within = _IN_BRACKETS.search(field)  # ("Ben <ben@x.test>")
            address = (within.group(1) if within else field).strip()
            if "@" in address and has_words(words, (*names, address)):
                add(names, address, source=0)
    for _user, texts in _directory(session):
        name, address, *others = texts
        written = contactfields.without_blanks(name)
        if has_words(words, (*texts, written)):
            # (their other addresses are told to whoever typed or began one, and to nobody else)
            unseen = [word for word in words if not has_words([word], (name, address, written))]
            asked = [
                other
                for other in others
                if other.casefold().startswith(tuple(words))
                or (unseen and has_words(unseen, [other]))
            ]
            add([name, *filter(None, [written])], address, *asked, source=1)
    people: dict[str, FoundPerson] = {}
    for *_order, person in sorted(found, key=lambda entry: entry[:3]):
        people.setdefault(person.address.casefold(), person)
    return list(people.values())


def _contacts_of(session: Session, mailbox_id: int) -> list[tuple[str, dict[str, str]]]:
    """The subject and the names and addresses of every contact of the mailbox, but for those that
    were deleted (a phone puts them into Deleted Items). All of them: SQLite does not find "É" by
    "é", and whose name begins with a text is seen when they are all there."""
    deleted = folder_by_role(session, mailbox_id, SpecialFolder.DELETED)
    gone = _expand_fids(session, mailbox_id, [deleted.fid]) if deleted is not None else set()
    contacts: dict[int, tuple[str, dict[str, str]]] = {}
    for item_id, subject, key, value in session.execute(
        select(Item.id, Item.subject, ItemProperty.prop_key, ItemProperty.value_text)
        .join(ItemProperty, ItemProperty.item_id == Item.id)
        .join(Folder, Folder.id == Item.folder_id)
        .where(
            Item.mailbox_id == mailbox_id,
            Item.message_class.startswith("IPM.Contact"),
            Folder.fid.not_in(gone),
            ItemProperty.prop_key.in_((*_NAME_KEYS, *_ADDRESS_KEYS)),
        )
        .order_by(Item.id)
    ):
        contacts.setdefault(item_id, (subject or "", {}))[1][key] = value or ""
    return list(contacts.values())
