"""ResolveNames ([MS-OXWSRSLNM] §3.1.4.1) — resolve a name fragment to mailboxes.

The m:UnresolvedEntry is matched case-insensitively, as a substring or, if that finds nobody, word
by word ("Doe Jane" is Jane Doe), against the
user's Contacts folder (the name and email-address properties of each contact,
read from the stored EAS property bag through :mod:`..fieldmaps`, and its
personal distribution lists) and against
the GAL (every active :class:`~pyexchangeserver.store.User`'s display name and
primary address). The ``SearchScope`` attribute orders and limits the two sources
(``ActiveDirectoryContacts``, the default, asks the directory first; ``Contacts`` /
``ActiveDirectory`` ask one only); duplicates are collapsed by email address, so a contact
mirroring a local user resolves once.

Each hit is a ``t:Resolution`` carrying a ``t:Mailbox``: the person's name -- a contact's full
display name ("Jane Doe", not the first name alone) -- the ADDRESS the entry matched (a contact with
three addresses resolves to the one typed, not always the first; a name that matches resolves to the
first), ``RoutingType`` SMTP, and the ``MailboxType`` the hit is: ``Mailbox`` for the directory,
``Contact`` for a Contacts-folder entry, ``PrivateDL`` for a personal distribution list (named by
its subject; the last two carry the ``ItemId`` ExpandDL and GetItem follow up with). A contact that
has no address has nothing to resolve to and is left out. When the request's
``ReturnFullContactData`` attribute is ``"true"``, each ``t:Resolution``
also carries a sibling ``t:Contact``: for a Contacts-folder hit, the stored
fields via :func:`serializers._contact_fields`; for a GAL hit, a thin mapper
over the 5 real :class:`~pyexchangeserver.store.User` columns (a GAL entry is
legitimately thinner than a full contact — nothing is fabricated). The
resolved set is capped at 100 hits, with ``IncludesLastItemInRange`` reflecting
whether the true match count was truncated. More than one resolution is a Warning,
ErrorNameResolutionMultipleResults (the set is still all of them); no matches — including an
empty entry — yield a Warning with ErrorNameResolutionNoResults and an empty set.
"""

from __future__ import annotations

from dataclasses import dataclass
from xml.sax.saxutils import escape

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...store import Folder, Item, SpecialFolder, User
from ...store.search import best, meant_by, ranked_users
from ...store.service import folder_by_role
from .. import fieldmaps
from ..access import Right
from ..folders import encode_change_key, folder_for_reference
from ..items import encode_item_id
from ..serializers import _contact_fields
from ..soap import first_child, operation_response, response_message
from .base import EwsContext, operation, requested_parent_folder_elements

#: Contact email properties matched (and served as t:EmailAddress, Email1 first).
_CONTACT_EMAIL_KEYS: tuple[str, ...] = tuple(key for _, key in fieldmaps.CONTACT_EMAIL_ENTRIES)

#: The contact properties besides the display name a name can match (FileAs "Last, First", the
#: parts, the company).
_NAME_FIELDS = frozenset({"FileAs", "GivenName", "Surname", "CompanyName", "Nickname"})
_CONTACT_NAME_KEYS: tuple[str, ...] = tuple(
    dict.fromkeys(
        key
        for fm in fieldmaps.CONTACT_FIELDS_HEAD + fieldmaps.CONTACT_FIELDS_TAIL
        if fm.field in _NAME_FIELDS
        for key in fm.keys
    )
)

#: [MS-OXWSRSLNM] §3.1.4.1.2.1 hard cap on the returned resolution count.
_MAX_RESOLUTIONS = 100

#: ResolveNamesSearchScopeType ([MS-OXWSRSLNM] 3.1.4.1.4.1) -> the sources searched, in order. The
#: attribute defaults to ActiveDirectoryContacts.
_SCOPES: dict[str, tuple[str, ...]] = {
    "ActiveDirectory": ("directory",),
    "ActiveDirectoryContacts": ("directory", "contacts"),
    "Contacts": ("contacts",),
    "ContactsActiveDirectory": ("contacts", "directory"),
}

#: The optional full-contact-data payload behind a hit: the matched Contacts
#: item, or the matched GAL User, or None (never both).
_Payload = Item | User | None


@dataclass(frozen=True, slots=True)
class _Hit:
    """One resolution: who, at which address, and of what kind."""

    name: str
    email: str
    #: ``t:MailboxTypeType``: Mailbox (the directory), Contact, PrivateDL.
    kind: str
    payload: _Payload = None


def _contact_hits(session: Session, folders: list[Folder], needle: str) -> list[tuple[int, _Hit]]:
    """The matching Contacts-folder items, in mid order: a contact once per address it matched
    (else once, at its first address, when its name matched), a personal distribution list by its
    name. Each with how well it is meant (:func:`~pyexchangeserver.store.search.meant_by`): a
    contact has its first name in one field and its last name in another, and a File As with a
    comma between them."""
    hits: list[tuple[int, _Hit]] = []
    for folder in folders:
        items = session.scalars(
            select(Item)
            .where(Item.folder_id == folder.id, Item.is_associated.is_(False))
            .order_by(Item.mid)
        )
        for item in items:
            if item.message_class == "IPM.DistList":
                if item.subject and needle in item.subject.casefold():
                    hits.append((2, _Hit(item.subject, "", "PrivateDL", item)))
                continue
            if not item.message_class.startswith("IPM.Contact"):
                continue
            values = {p.prop_key: p.value_text for p in item.properties}
            display = fieldmaps.contact_display_name(values) or item.subject
            names = [value for key in _CONTACT_NAME_KEYS if (value := values.get(key))]
            emails = [value for key in _CONTACT_EMAIL_KEYS if (value := values.get(key))]
            if not emails:
                continue  # nothing to resolve a name to
            named = [display, *names]
            typed = [email for email in emails if needle in email.casefold()]
            rank = 2 if typed else meant_by(needle, named)
            if typed:
                chosen = typed
            elif rank:
                chosen = emails[:1]
            else:  # (a word of the name and one of the address)
                rank = 1
                chosen = [email for email in emails if meant_by(needle, [*named, email])]
            hits.extend((rank, _Hit(display, email, "Contact", item)) for email in chosen)
    return hits


def _gal_hits(session: Session, needle: str) -> list[tuple[int, _Hit]]:
    """The matching active Users, in id order, each carrying its row for ``ReturnFullContactData``,
    and with how well it is meant."""
    return [
        (
            rank,
            _Hit(user.display_name or user.primary_address, user.primary_address, "Mailbox", user),
        )
        for rank, user in ranked_users(session, needle)
    ]


def _deduplicated(hits: list[_Hit]) -> list[_Hit]:
    """Collapse hits sharing an email address, keeping the first one."""
    seen: set[str] = set()
    unique: list[_Hit] = []
    for hit in hits:
        key = hit.email.casefold()
        if hit.email and key in seen:
            continue
        seen.add(key)
        unique.append(hit)
    return unique


def _contact_folders(ctx: EwsContext) -> list[Folder]:
    """The folders the Contacts source reads: the request's ParentFolderIds, else the Contacts
    folder."""
    references = requested_parent_folder_elements(ctx.request)
    if references:
        folders = (
            folder_for_reference(ctx.session, ctx.mailbox, ref, access=ctx.access, right=Right.READ)
            for ref in references
        )
        return [folder for folder in folders if folder is not None]
    contacts = folder_by_role(ctx.session, ctx.mailbox.id, SpecialFolder.CONTACTS)
    return [contacts] if contacts is not None else []  # the default folders always exist


def _gal_contact_fields(user: User) -> list[str]:
    """The thin ``t:Contact`` children built from the 5 real GAL User columns.

    Order follows the schema position of the equivalent Contacts-folder
    fields (``fieldmaps.CONTACT_FIELDS_HEAD``/``CONTACT_FIELDS_TAIL``):
    DisplayName, GivenName, Nickname precede the EmailAddresses dictionary;
    ContactSource (always ``ActiveDirectory`` here) and Surname follow it. A GAL entry is
    legitimately thinner than a stored contact, so an absent column is simply omitted --
    nothing is fabricated.
    """
    parts: list[str] = []
    if user.display_name:
        parts.append(f"<t:DisplayName>{escape(user.display_name)}</t:DisplayName>")
    if user.given_name:
        parts.append(f"<t:GivenName>{escape(user.given_name)}</t:GivenName>")
    if user.alias:
        parts.append(f"<t:Nickname>{escape(user.alias)}</t:Nickname>")
    if user.primary_address:
        parts.append(
            '<t:EmailAddresses><t:Entry Key="EmailAddress1">'
            f"{escape(user.primary_address)}</t:Entry></t:EmailAddresses>"
        )
    parts.append("<t:ContactSource>ActiveDirectory</t:ContactSource>")  # [MS-OXWSRSLNM] 4
    if user.surname:
        parts.append(f"<t:Surname>{escape(user.surname)}</t:Surname>")
    return parts


def _contact_element(hit: _Hit) -> str | None:
    """The sibling ``t:Contact`` for a ``ReturnFullContactData`` hit, or None.

    A Contacts-folder hit reuses :func:`serializers._contact_fields`
    READ-ONLY, unmodified; the ``t:Contact`` wrapper is built HERE (mirroring
    but not calling ``serializers._item_element``'s own wrapper), so a
    ResolveNames hit never routes through the full Message/Meeting/Task/
    Calendar ``_item_element`` dispatch. A GAL hit has no property bag to feed
    ``_contact_fields`` — it gets :func:`_gal_contact_fields` instead. A distribution list is
    not a contact: it has no t:Contact.
    """
    payload = hit.payload
    if isinstance(payload, Item) and hit.kind == "Contact":
        parts = _contact_fields(payload)
    elif isinstance(payload, User):
        parts = _gal_contact_fields(payload)
    else:
        return None
    return f"<t:Contact>{''.join(parts)}</t:Contact>"


def _mailbox(hit: _Hit) -> str:
    """The ``t:Mailbox`` in EmailAddressType order: the name, the address (and, with one, that it
    is SMTP), what kind of mailbox it is, and -- for an entry of the user's own Contacts folder --
    the item to follow up with (GetItem; ExpandDL for a list)."""
    parts = []
    if hit.name:
        parts.append(f"<t:Name>{escape(hit.name)}</t:Name>")
    if hit.email:
        parts.append(f"<t:EmailAddress>{escape(hit.email)}</t:EmailAddress>")
        parts.append("<t:RoutingType>SMTP</t:RoutingType>")
    parts.append(f"<t:MailboxType>{hit.kind}</t:MailboxType>")
    if isinstance(hit.payload, Item):
        item = hit.payload
        parts.append(
            f'<t:ItemId Id="{encode_item_id(item.mailbox_id, item.mid)}" '
            f'ChangeKey="{encode_change_key(item.change_number)}"/>'
        )
    return f"<t:Mailbox>{''.join(parts)}</t:Mailbox>"


def _resolution(hit: _Hit, full_contact_data: bool) -> str:
    resolution = f"<t:Resolution>{_mailbox(hit)}"
    if full_contact_data:
        contact = _contact_element(hit)
        if contact is not None:
            resolution += contact
    return resolution + "</t:Resolution>"


@operation("ResolveNames")
def handle_resolve_names(ctx: EwsContext) -> str:
    entry = first_child(ctx.request, "UnresolvedEntry")
    query = (entry.text or "").strip() if entry is not None else ""
    full_contact_data = ctx.request.get("ReturnFullContactData", "false") == "true"
    sources = _SCOPES.get(ctx.request.get("SearchScope", ""), _SCOPES["ActiveDirectoryContacts"])
    hits: list[_Hit] = []
    if query:
        needle = query.casefold()
        found: list[tuple[int, _Hit]] = []
        for source in sources:
            if source == "directory":
                found += _gal_hits(ctx.session, needle)
            else:
                found += _contact_hits(ctx.session, _contact_folders(ctx), needle)
        hits = _deduplicated(best(found))
    if not hits:
        inner = '<m:ResolutionSet TotalItemsInView="0" IncludesLastItemInRange="true"/>'
        message = response_message("ResolveNames", "Warning", "ErrorNameResolutionNoResults", inner)
        return operation_response("ResolveNames", [message])
    total = len(hits)
    truncated = total > _MAX_RESOLUTIONS
    capped = hits[:_MAX_RESOLUTIONS] if truncated else hits
    resolutions = "".join(_resolution(hit, full_contact_data) for hit in capped)
    last = "false" if truncated else "true"
    inner = (
        f'<m:ResolutionSet TotalItemsInView="{total}" IncludesLastItemInRange="{last}">'
        f"{resolutions}</m:ResolutionSet>"
    )
    if total > 1:  # [MS-OXWSCDATA]: "the ResolveNames method returned more than one result"
        message = response_message(
            "ResolveNames", "Warning", "ErrorNameResolutionMultipleResults", inner
        )
    else:
        message = response_message("ResolveNames", "Success", "NoError", inner)
    return operation_response("ResolveNames", [message])
