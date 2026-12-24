"""Mail: the typed layer over the store.

Everything here READS the store through its own SQL (never ``store.search.search_items``, which
loads whole folders) and returns frozen dataclasses of plain Python values. The lists are keyset
paged on ``(received, mid)`` and select only the light columns: bodies and MIME stay in the
database until one message is opened.

WRITE TABLE. What this layer writes; every write goes through ``store.service`` or
``web.core.prefs`` and nothing else:

======================  ==========================================  ============================
What                    Stored as                                    Same as
======================  ==========================================  ============================
read / unread           ``Item.is_read`` via ``update_item`` (bumps  EAS Sync Change ``email:Read``;
                        ``change_number``, so devices sync it)       EWS UpdateItem
                                                                     ``message:IsRead``
mail preferences        ``web_pref`` rows ``mail.threads`` (``1`` /  web only (no protocol carries
                        ``0``), ``mail.mark_read`` (``off`` /        them)
                        ``now`` / ``2s``), ``mail.rc.<sender key>``
                        (``1``: show remote images from that
                        sender)
======================  ==========================================  ============================

What it reads, and from which stored form:

* sender / recipients: ``Recipient`` rows (``ORIG`` = From, ``TO``, ``CC``), as delivery stores
  them;
* the follow-up flag: the ``FLAG_KEY`` property bag (``eas.dataclasses.email``), flagged when its
  ``Status`` is ``"2"`` (``"1"`` is complete, no row is not flagged);
* replied / forwarded: ``replystate.LAST_VERB_KEY`` (102 reply, 103 reply all, 104 forward);
* the body: ``Item.native_body_type`` (1 plain, 2 HTML) and ``Item.body``, the attachments
  ``Attachment`` rows (``content_id`` and ``is_inline`` for ``cid:`` images), both filled by
  ``delivery.deliver`` (a TNEF mail's files are already attachment rows there);
* a meeting request: message class ``IPM.Schedule.Meeting.Request`` and the
  ``MEETING_MESSAGE_TYPE_KEY`` property (``"4"`` = out of date).

Threads: one row per ``conversation_id`` (NULL = the message is its own thread), the
newest message of the conversation IN THE FOLDER, with a count of the conversation's messages in
the mailbox outside Trash, Junk, Drafts and Outbox, and unread when any message in the folder is.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    ColumnElement,
    SQLColumnExpression,
    String,
    Subquery,
    and_,
    case,
    cast,
    exists,
    func,
    literal,
    not_,
    or_,
    select,
)
from sqlalchemy.orm import Session

from .... import itemactions
from ....eas.dataclasses.email import (
    FLAG_KEY,
    MEETING_MESSAGE_OUTDATED,
    MEETING_MESSAGE_TYPE_KEY,
    MEETING_REQUEST_CLASS,
)
from ....replystate import FORWARD, LAST_VERB_KEY, REPLY_TO_ALL, REPLY_TO_SENDER
from ....store import (
    Attachment,
    Folder,
    Item,
    ItemProperty,
    Recipient,
    RecipientType,
    SpecialFolder,
    User,
    UserAddress,
)
from ....store.service import folder_by_role
from ...core.prefs import delete_pref, get_prefs, set_pref
from ...core.textinput import parse_uint
from .sanitize import MAX_BODY_CHARS

# --------------------------------------------------------------------------------------------
# Preferences (the keys are the contract with the settings sheet)
# --------------------------------------------------------------------------------------------

#: ``Item.native_body_type`` of an HTML body.
BODY_HTML = 2

PREF_THREADS = "mail.threads"
PREF_MARK_READ = "mail.mark_read"
PREF_REMOTE_PREFIX = "mail.rc."
PREF_REMOTE_ALL = "mail.remote_all"
PREF_INCLUDE_ORIGINAL = "mail.include_original"
PREF_SIGNATURE_ON = "mail.signature_on"
PREF_SIGNATURE = "mail.signature"
#: The signature is text, stored in one pref (a pref value holds 4096 characters).
SIGNATURE_MAX = 1000

MARK_READ_CHOICES = ("off", "now", "2s")
DEFAULT_MARK_READ = "now"


def sender_pref_key(address: str) -> str:
    """The ``web_pref`` key that says "show remote images from this sender" (a hash: the key is
    at most 64 characters and an address can be 320)."""
    digest = hashlib.sha256(address.strip().lower().encode("utf-8")).hexdigest()[:32]
    return f"{PREF_REMOTE_PREFIX}{digest}"


@dataclass(frozen=True, slots=True)
class MailPrefs:
    threads: bool = True
    mark_read: str = DEFAULT_MARK_READ
    #: The ``mail.rc.*`` keys present (compare with :func:`sender_pref_key`).
    remote_senders: frozenset[str] = frozenset()
    #: Load remote images in every message (the reader's bar never shows).
    remote_all: bool = False
    #: ``(pref key, address)`` of the senders always allowed, address-sorted: the list in Settings
    #: (``""`` for one recorded before the address was kept next to its key).
    allowed_senders: tuple[tuple[str, str], ...] = ()
    #: Quote the original message in a reply (a forward always does).
    include_original: bool = True
    signature_on: bool = False
    signature: str = ""

    def allows_sender(self, address: str) -> bool:
        """Whether "always load remote content from this sender" is set for ``address``. That is a
        promise about a sender, so it holds only for mail shown to be from them
        (:mod:`~pyexchangeserver.web.apps.mail.sender_auth`); ``remote_all`` needs no sender."""
        return bool(address) and sender_pref_key(address) in self.remote_senders


def mail_prefs(session: Session, user_id: int) -> MailPrefs:
    stored = get_prefs(session, user_id, "mail.")
    mark_read = stored.get(PREF_MARK_READ, DEFAULT_MARK_READ)
    return MailPrefs(
        threads=stored.get(PREF_THREADS, "1") != "0",
        mark_read=mark_read if mark_read in MARK_READ_CHOICES else DEFAULT_MARK_READ,
        remote_senders=frozenset(key for key in stored if key.startswith(PREF_REMOTE_PREFIX)),
        remote_all=stored.get(PREF_REMOTE_ALL, "0") == "1",
        allowed_senders=tuple(
            sorted(
                (
                    (key, value if "@" in value else "")
                    for key, value in stored.items()
                    if key.startswith(PREF_REMOTE_PREFIX)
                ),
                key=lambda pair: (pair[1] == "", pair[1].casefold()),
            )
        ),
        include_original=stored.get(PREF_INCLUDE_ORIGINAL, "1") != "0",
        signature_on=stored.get(PREF_SIGNATURE_ON, "0") == "1",
        signature=stored.get(PREF_SIGNATURE, "")[:SIGNATURE_MAX],
    )


def set_threads(session: Session, user_id: int, on: bool) -> None:
    set_pref(session, user_id, PREF_THREADS, "1" if on else "0")


def set_mark_read(session: Session, user_id: int, choice: str) -> None:
    if choice not in MARK_READ_CHOICES:
        raise ValueError(f"mark-read is one of {', '.join(MARK_READ_CHOICES)}")
    set_pref(session, user_id, PREF_MARK_READ, choice)


def allow_remote_for(session: Session, user_id: int, address: str, *, allow: bool = True) -> None:
    if not address.strip():
        raise ValueError("no sender address")
    key = sender_pref_key(address)
    if allow:
        set_pref(session, user_id, key, address.strip()[:320])  # the address: Settings lists them
    else:
        delete_pref(session, user_id, key)


# --------------------------------------------------------------------------------------------
# Folders and the sidebar
# --------------------------------------------------------------------------------------------

#: The well-known folders the sidebar lists, in order, with their icon.
SIDEBAR_ROLES: tuple[tuple[SpecialFolder, str], ...] = (
    (SpecialFolder.INBOX, "inbox"),
    (SpecialFolder.DRAFTS, "file-pen-line"),
    (SpecialFolder.SENT, "send"),
    (SpecialFolder.JUNK, "shield-alert"),
    (SpecialFolder.DELETED, "trash"),
)
_SHOWN_ROLES = frozenset(role.value for role, _icon in SIDEBAR_ROLES)
#: Folders whose mail is left out of "all mail", Flagged, conversation counts and the reader's
#: conversation: what the user threw away or never sent.
_OUT_OF_CONVERSATION_ROLES = (
    SpecialFolder.DELETED.value,
    SpecialFolder.JUNK.value,
    SpecialFolder.DRAFTS.value,
    SpecialFolder.OUTBOX.value,
)
_UNLISTED_FROM_ALL = (SpecialFolder.DELETED.value, SpecialFolder.JUNK.value)
#: The folders where the list shows who it was SENT to, not who it came from.
_OUTGOING_ROLES = frozenset({SpecialFolder.SENT.value, SpecialFolder.DRAFTS.value})

ARCHIVE_NAME = "archive"
#: What the sidebar and the list header call the well-known folders (iCloud's names); the stored
#: names are Exchange's ("Sent Items", "Junk Email", "Deleted Items") and are never changed.
ROLE_LABELS = {
    SpecialFolder.INBOX.value: "Inbox",
    SpecialFolder.DRAFTS.value: "Drafts",
    SpecialFolder.SENT.value: "Sent",
    SpecialFolder.JUNK.value: "Junk",
    SpecialFolder.DELETED.value: "Trash",
}
FLAGGED_REF = "flagged"
PAGE_SIZE = 50
#: A live refresh re-renders as many rows as the list shows, up to this many.
MAX_LIST_ROWS = 400
SEARCH_CAP = 200
SEARCH_MIN_CHARS = 2


@dataclass(frozen=True, slots=True)
class FolderNode:
    fid: int
    name: str
    role: str | None
    unread: int
    #: Every message of the folder (the count Drafts shows instead of unread).
    total: int
    icon: str = "folder"
    children: tuple[FolderNode, ...] = ()


@dataclass(frozen=True, slots=True)
class Sidebar:
    #: Inbox, Drafts, Sent, Junk, Trash and Archive (a folder of that name), in that order.
    specials: tuple[FolderNode, ...]
    #: The user's folders as a tree.
    tree: tuple[FolderNode, ...]
    watermark: int

    @property
    def inbox_unread(self) -> int:
        return next((node.unread for node in self.specials if node.role == "inbox"), 0)


@dataclass(frozen=True, slots=True)
class ListScope:
    """What a list shows: one folder, every flagged message, or all mail (search only)."""

    kind: str  # "folder" | "flagged" | "all"
    folder_id: int | None = None
    fid: int | None = None
    role: str | None = None
    name: str = ""

    @property
    def ref(self) -> str:
        if self.kind == "flagged":
            return FLAGGED_REF
        return str(self.fid) if self.fid is not None else ""


def _mail_folder_rows(session: Session, mailbox_id: int) -> list[Folder]:
    rows = session.scalars(
        select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.folder_class.like("IPF.Note%"))
    ).all()
    return [row for row in rows if row.special_role is None or row.special_role in _SHOWN_ROLES]


def folder_scope(session: Session, mailbox_id: int, ref: str) -> ListScope | None:
    """The scope a URL's folder reference names (a ``fid`` or ``flagged``), or ``None`` (404)."""
    if ref == FLAGGED_REF:
        return ListScope("flagged", name="Flagged")
    if not ref.isascii() or not ref.isdigit() or len(ref) > 18:
        return None
    row = session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox_id,
            Folder.fid == int(ref),
            Folder.folder_class.like("IPF.Note%"),
        )
    )
    if row is None or not (row.special_role is None or row.special_role in _SHOWN_ROLES):
        return None
    return ListScope(
        "folder",
        row.id,
        row.fid,
        row.special_role,
        ROLE_LABELS.get(row.special_role or "", row.display_name),
    )


def inbox_fid(session: Session, mailbox_id: int) -> int | None:
    return session.scalar(
        select(Folder.fid).where(
            Folder.mailbox_id == mailbox_id, Folder.special_role == SpecialFolder.INBOX.value
        )
    )


def sidebar(session: Session, mailbox_id: int, watermark: int) -> Sidebar:
    """The folder tree with unread counts (one grouped query for all counts)."""
    folders = _mail_folder_rows(session, mailbox_id)
    counts: dict[int, tuple[int, int]] = {
        row.folder_id: (int(row.unread or 0), int(row.total))
        for row in session.execute(
            select(
                Item.folder_id,
                func.sum(case((Item.is_read.is_(False), 1), else_=0)).label("unread"),
                func.count().label("total"),
            )
            .where(
                Item.mailbox_id == mailbox_id,
                Item.is_associated.is_(False),
                itemactions.mail_class_clause(),
            )
            .group_by(Item.folder_id)
        )
    }
    root = folder_by_role(session, mailbox_id, SpecialFolder.ROOT)
    root_fid = root.fid if root is not None else None

    def node(row: Folder, icon: str = "folder") -> FolderNode:
        unread, total = counts.get(row.id, (0, 0))
        name = ROLE_LABELS.get(row.special_role or "", row.display_name)
        return FolderNode(row.fid, name, row.special_role, unread, total, icon)

    by_role = {row.special_role: row for row in folders if row.special_role is not None}
    specials: list[FolderNode] = []
    for role, icon in SIDEBAR_ROLES:
        row = by_role.get(role.value)
        if row is not None:
            specials.append(node(row, icon))
    user_rows = [row for row in folders if row.special_role is None]
    archive = next(
        (
            row
            for row in user_rows
            if row.display_name.strip().casefold() == ARCHIVE_NAME and row.parent_fid == root_fid
        ),
        None,
    )
    if archive is not None:
        specials.append(node(archive, "archive"))
        user_rows = [row for row in user_rows if row is not archive]

    known = {row.fid for row in user_rows}
    children_of: dict[int | None, list[Folder]] = {}
    for row in user_rows:
        parent = row.parent_fid if row.parent_fid in known else None  # a folder under Inbox etc.
        children_of.setdefault(parent, []).append(row)

    def build(row: Folder, seen: frozenset[int]) -> FolderNode:
        base = node(row)
        kids = [] if row.fid in seen else children_of.get(row.fid, [])
        subtree = tuple(
            build(kid, seen | {row.fid})
            for kid in sorted(kids, key=lambda k: k.display_name.lower())
        )
        return FolderNode(
            base.fid, base.name, None, base.unread, base.total, base.icon, children=subtree
        )

    tree = tuple(
        build(row, frozenset())
        for row in sorted(children_of.get(None, []), key=lambda r: r.display_name.lower())
    )
    return Sidebar(tuple(specials), tree, watermark)


# --------------------------------------------------------------------------------------------
# The list
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Cursor:
    """Where the next page starts: after this ``(received, mid)`` in newest-first order."""

    received: datetime
    mid: int

    def encode(self) -> str:
        delta = self.received.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
        micros = delta // timedelta(microseconds=1)
        return f"{micros}.{self.mid}"


def parse_cursor(text: str | None) -> Cursor | None:
    """The cursor a URL carries, or ``None`` when absent or malformed (the first page): microseconds
    since 1970 (ASCII digits, maybe negative), a dot, and a message id. ``str.isdigit`` would pass
    superscripts that ``int`` refuses (a 500), and a long run of digits makes a date outside what
    ``datetime`` holds."""
    left, dot, right = (text or "").partition(".")
    negative = left.startswith("-")
    micros = parse_uint(left[1:] if negative else left)
    mid = parse_uint(right)
    if not dot or micros is None or mid is None:
        return None
    try:
        received = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(
            microseconds=-micros if negative else micros
        )
    except OverflowError:
        return None
    return Cursor(received, mid)


@dataclass(frozen=True, slots=True)
class MessageSummary:
    """One row of the list."""

    mid: int
    folder_fid: int
    folder_role: str | None
    subject: str
    preview: str
    sender_name: str
    sender_address: str
    #: Who it was sent to (Sent, Drafts), display-ready; ``""`` elsewhere.
    people: str
    received: datetime
    unread: bool
    flagged: bool
    has_attachment: bool
    replied: bool
    forwarded: bool
    draft: bool
    #: Messages in the conversation (1 when threads are off or the message is alone).
    count: int
    change_number: int
    conversation_id: str | None = None
    #: In a list of conversations: the messages of this one in the folder before the row's own,
    #: newest first, at most :data:`OLDER_MIDS` of them.
    older: tuple[int, ...] = ()

    @property
    def from_line(self) -> str:
        return self.people or self.sender_name or self.sender_address or "(no sender)"


@dataclass(frozen=True, slots=True)
class SearchSpec:
    """A search: ``field`` is ``all`` (subject, people, preview), ``from``, ``to`` or ``subject``;
    ``everywhere`` searches all mail instead of the open folder."""

    term: str
    field: str = "all"
    everywhere: bool = False

    @property
    def valid(self) -> bool:
        return len(self.term.strip()) >= SEARCH_MIN_CHARS


SEARCH_FIELDS = ("all", "from", "to", "subject")


@dataclass(frozen=True, slots=True)
class MessagePage:
    messages: tuple[MessageSummary, ...]
    #: ``None`` on the last page.
    next_cursor: Cursor | None
    #: The folder's message count (first page only; ``None`` on later pages).
    total: int | None = None
    #: Search: more matched than the cap shows.
    capped: bool = False


_RECEIVED = func.coalesce(Item.date_received, Item.created_at)
#: What a grouped list groups by: the conversation, or the message itself when it has none.
_CONVERSATION = func.coalesce(Item.conversation_id, literal("m:", String) + cast(Item.mid, String))


def _like_escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _people_match(types: Sequence[int], like: str) -> ColumnElement[bool]:
    return exists(
        select(1).where(
            Recipient.item_id == Item.id,
            Recipient.recipient_type.in_(types),
            or_(
                Recipient.email_address.like(like, escape="\\"),
                Recipient.display_name.like(like, escape="\\"),
            ),
        )
    )


def _search_clause(spec: SearchSpec) -> ColumnElement[bool]:
    like = f"%{_like_escape(spec.term.strip())}%"
    subject = Item.subject.like(like, escape="\\")
    if spec.field == "subject":
        return subject
    if spec.field == "from":
        return _people_match((RecipientType.ORIG,), like)
    if spec.field == "to":
        return _people_match((RecipientType.TO, RecipientType.CC), like)
    return or_(
        subject,
        Item.body_preview.like(like, escape="\\"),
        _people_match((RecipientType.ORIG, RecipientType.TO, RecipientType.CC), like),
    )


def _flagged_clause() -> ColumnElement[bool]:
    return exists(
        select(1).where(
            ItemProperty.item_id == Item.id,
            ItemProperty.prop_key == FLAG_KEY,
            or_(
                ItemProperty.value_text.like('%"Status": "2"%'),
                ItemProperty.value_text.like('%"Status":"2"%'),
            ),
        )
    )


def _scope_clauses(
    mailbox_id: int, scope: ListScope, search: SearchSpec | None
) -> list[ColumnElement[bool]]:
    clauses: list[ColumnElement[bool]] = [
        Item.mailbox_id == mailbox_id,
        Item.is_associated.is_(False),
        itemactions.mail_class_clause(),
    ]
    in_mail_folders = Item.folder_id.in_(
        select(Folder.id).where(
            Folder.mailbox_id == mailbox_id,
            Folder.folder_class.like("IPF.Note%"),
            or_(
                Folder.special_role.is_(None),
                Folder.special_role.in_(
                    [
                        role.value
                        for role, _icon in SIDEBAR_ROLES
                        if role.value not in _UNLISTED_FROM_ALL
                    ]
                ),
            ),
        )
    )
    if scope.kind == "folder" and not (search is not None and search.everywhere):
        clauses.append(Item.folder_id == scope.folder_id)
    else:  # Flagged, or a search across all mail
        clauses.append(in_mail_folders)
    if scope.kind == "flagged":
        clauses.append(_flagged_clause())
    if search is not None:
        clauses.append(_search_clause(search))
    return clauses


def _after(
    cursor: Cursor | None, received: SQLColumnExpression[datetime], mid: SQLColumnExpression[int]
) -> ColumnElement[bool] | None:
    if cursor is None:
        return None
    return or_(received < cursor.received, and_(received == cursor.received, mid < cursor.mid))


@dataclass(frozen=True, slots=True)
class _Row:
    id: int
    mid: int
    folder_fid: int
    folder_role: str | None
    subject: str
    preview: str
    unread: bool
    conversation_id: str | None
    received: datetime
    change_number: int
    count: int = 1
    older: tuple[int, ...] = ()


def _summaries(
    session: Session, rows: Sequence[_Row], conversation_counts: dict[str, int] | None = None
) -> tuple[MessageSummary, ...]:
    """The rows as list entries: three small queries over the page's item ids (people, flag and
    reply state, attachments)."""
    ids = [row.id for row in rows]
    senders: dict[int, tuple[str, str]] = {}
    outgoing: dict[int, list[str]] = {}
    if ids:
        for rec in session.execute(
            select(
                Recipient.item_id,
                Recipient.recipient_type,
                Recipient.display_name,
                Recipient.email_address,
            )
            .where(
                Recipient.item_id.in_(ids),
                Recipient.recipient_type.in_((RecipientType.ORIG, RecipientType.TO)),
            )
            .order_by(Recipient.id)
        ):
            if rec.recipient_type == RecipientType.ORIG:
                senders.setdefault(rec.item_id, (rec.display_name, rec.email_address))
            else:
                outgoing.setdefault(rec.item_id, []).append(rec.display_name or rec.email_address)
    flagged: set[int] = set()
    verbs: dict[int, int] = {}
    if ids:
        for prop in session.execute(
            select(ItemProperty.item_id, ItemProperty.prop_key, ItemProperty.value_text).where(
                ItemProperty.item_id.in_(ids),
                ItemProperty.prop_key.in_((FLAG_KEY, LAST_VERB_KEY)),
            )
        ):
            if prop.prop_key == FLAG_KEY and _flag_is_active(prop.value_text):
                flagged.add(prop.item_id)
            elif prop.prop_key == LAST_VERB_KEY and (verb := _verb_of(prop.value_text)) is not None:
                verbs[prop.item_id] = verb
    # the paperclip: a file the body does not show itself (see MessageDetail.files; the list does
    # not read bodies, so an inline image the HTML never mentions still counts as shown here)
    shown_in_body = and_(
        Item.native_body_type == BODY_HTML,
        Attachment.is_inline.is_(True),
        Attachment.content_id.is_not(None),
        Attachment.content_id != "",
        func.lower(Attachment.content_type).in_(sorted(INLINE_IMAGE_TYPES)),
    )
    with_files: set[int] = set(
        session.scalars(
            select(Attachment.item_id)
            .join(Item, Item.id == Attachment.item_id)
            .where(Attachment.item_id.in_(ids), not_(shown_in_body))
            .distinct()
        )
        if ids
        else ()
    )
    summaries = []
    for row in rows:
        name, address = senders.get(row.id, ("", ""))
        people = ", ".join(outgoing.get(row.id, [])) if row.folder_role in _OUTGOING_ROLES else ""
        count = row.count
        if conversation_counts is not None and row.conversation_id is not None:
            count = max(count, conversation_counts.get(row.conversation_id, 1))
        verb = verbs.get(row.id)
        summaries.append(
            MessageSummary(
                mid=row.mid,
                folder_fid=row.folder_fid,
                folder_role=row.folder_role,
                subject=row.subject,
                preview=row.preview,
                sender_name=name,
                sender_address=address,
                people=people,
                received=row.received,
                unread=row.unread,
                flagged=row.id in flagged,
                has_attachment=row.id in with_files,
                replied=verb in (REPLY_TO_SENDER, REPLY_TO_ALL),
                forwarded=verb == FORWARD,
                draft=row.folder_role == SpecialFolder.DRAFTS.value,
                count=count,
                change_number=row.change_number,
                conversation_id=row.conversation_id,
                older=row.older,
            )
        )
    return tuple(summaries)


def _verb_of(text: str | None) -> int | None:
    """The reply-state verb a property holds (ASCII digits only), else ``None``."""
    return parse_uint((text or "").strip())


def _flag_is_active(raw: str | None) -> bool:
    bag = itemactions.flag_bag(raw)
    return bag is not None and str(bag.get("Status")) == "2"


def _conversation_counts(
    session: Session, mailbox_id: int, conversation_ids: Iterable[str]
) -> dict[str, int]:
    """Messages per conversation across the mailbox, outside Trash, Junk, Drafts and Outbox."""
    ids = sorted(set(conversation_ids))
    if not ids:
        return {}
    return {
        row.conversation_id: int(row.n)
        for row in session.execute(
            select(Item.conversation_id, func.count().label("n"))
            .join(Folder, Folder.id == Item.folder_id)
            .where(
                Item.mailbox_id == mailbox_id,
                Item.conversation_id.in_(ids),
                Item.is_associated.is_(False),
                itemactions.mail_class_clause(),
                or_(
                    Folder.special_role.is_(None),
                    Folder.special_role.not_in(_OUT_OF_CONVERSATION_ROLES),
                ),
            )
            .group_by(Item.conversation_id)
        )
    }


_ROW_COLUMNS = (
    Item.id,
    Item.mid,
    Folder.fid.label("folder_fid"),
    Folder.special_role.label("folder_role"),
    Item.subject,
    Item.body_preview,
    Item.is_read,
    Item.conversation_id,
    _RECEIVED.label("received"),
    Item.change_number,
)


def _plain_row(row) -> _Row:  # noqa: ANN001
    return _Row(
        id=row.id,
        mid=row.mid,
        folder_fid=row.folder_fid,
        folder_role=row.folder_role,
        subject=row.subject or "",
        preview=row.body_preview or "",
        unread=not row.is_read,
        conversation_id=row.conversation_id,
        received=row.received,
        change_number=row.change_number,
    )


def _next_cursor(rows: Sequence[_Row | MessageSummary], limit: int) -> Cursor | None:
    if len(rows) <= limit:
        return None
    last = rows[limit - 1]
    return Cursor(last.received, last.mid)


def folder_total(session: Session, mailbox_id: int, scope: ListScope) -> int:
    clauses = _scope_clauses(mailbox_id, scope, None)
    return int(
        session.scalar(
            select(func.count())
            .select_from(Item)
            .join(Folder, Folder.id == Item.folder_id)
            .where(*clauses)
        )
        or 0
    )


def is_grouped(scope: ListScope, search: SearchSpec | None, threads: bool) -> bool:
    """Whether a row of this list stands for a conversation, with the "Organize by conversation"
    switch at ``threads``: a plain folder's does. Drafts, Flagged and the results of a search list
    each message by itself whatever the switch says, so what is done to a row there is done to that
    message alone."""
    return (
        threads
        and search is None
        and scope.kind == "folder"
        and scope.role != SpecialFolder.DRAFTS.value
    )


def _ranked(clauses: Sequence[ColumnElement[bool]]) -> Subquery:
    """The messages ``clauses`` find, each with its place in its conversation there (``rn``: 1 is
    the newest, the one the conversation's row shows) and how many of the conversation there are
    unread and in all. Only narrow columns are read: the whole folder passes through this, from the
    ``ix_item_list`` index."""
    return (
        select(
            Item.id.label("id"),
            Item.mid.label("mid"),
            _RECEIVED.label("received"),
            func.row_number()
            .over(partition_by=_CONVERSATION, order_by=(_RECEIVED.desc(), Item.mid.desc()))
            .label("rn"),
            func.sum(case((Item.is_read.is_(False), 1), else_=0))
            .over(partition_by=_CONVERSATION)
            .label("unread_in_folder"),
            func.count().over(partition_by=_CONVERSATION).label("in_folder"),
        )
        .where(*clauses)
        .subquery()
    )


#: The most older messages a conversation's row names. A row only has to name the message that was
#: the newest a moment ago (``mail.js`` compares it with what is ticked, and with what is open).
OLDER_MIDS = 50


def _older_mids(
    session: Session, clauses: Sequence[ColumnElement[bool]], conversation_ids: Iterable[str]
) -> dict[str, tuple[int, ...]]:
    """The messages ``clauses`` find of each of these conversations, without its newest: newest
    first, at most :data:`OLDER_MIDS`. (By date: a message that was moved has a new id, so the ids
    say nothing about the order.)"""
    ids = sorted(set(conversation_ids))
    if not ids:
        return {}
    place = func.row_number().over(
        partition_by=Item.conversation_id, order_by=(_RECEIVED.desc(), Item.mid.desc())
    )
    ranked = (
        select(Item.conversation_id, Item.mid, place.label("place"))
        .where(*clauses, Item.conversation_id.in_(ids))
        .subquery()
    )
    older: dict[str, list[int]] = {}
    for row in session.execute(
        select(ranked.c.conversation_id, ranked.c.mid)
        .where(ranked.c.place.between(2, OLDER_MIDS + 1))
        .order_by(ranked.c.place)
    ):
        older.setdefault(row.conversation_id, []).append(row.mid)
    return {conversation: tuple(mids) for conversation, mids in older.items()}


def list_messages(
    session: Session,
    mailbox_id: int,
    scope: ListScope,
    *,
    after: Cursor | None = None,
    limit: int = PAGE_SIZE,
    threaded: bool = False,
    search: SearchSpec | None = None,
) -> MessagePage:
    """One newest-first page of the list.

    ``threaded`` groups by conversation where :func:`is_grouped` says so. A search answers at most
    :data:`SEARCH_CAP` messages in one page.
    """
    limit = max(1, min(limit, MAX_LIST_ROWS))
    if search is not None:
        return _search_page(session, mailbox_id, scope, search)
    clauses = _scope_clauses(mailbox_id, scope, None)
    total = folder_total(session, mailbox_id, scope) if after is None else None
    if not is_grouped(scope, None, threaded):
        statement = select(*_ROW_COLUMNS).join(Folder, Folder.id == Item.folder_id).where(*clauses)
        keyset = _after(after, _RECEIVED, Item.mid)
        if keyset is not None:
            statement = statement.where(keyset)
        found = session.execute(
            statement.order_by(_RECEIVED.desc(), Item.mid.desc()).limit(limit + 1)
        ).all()
        rows = [_plain_row(row) for row in found]
        return MessagePage(_summaries(session, rows[:limit]), _next_cursor(rows, limit), total)

    ranked = _ranked(clauses)  # (the wide columns are read for the page's rows alone)
    outer = (
        select(ranked.c.unread_in_folder, ranked.c.in_folder, *_ROW_COLUMNS)
        .select_from(ranked)
        .join(Item, Item.id == ranked.c.id)
        .join(Folder, Folder.id == Item.folder_id)
        .where(ranked.c.rn == 1)
    )
    keyset = _after(after, ranked.c.received, ranked.c.mid)
    if keyset is not None:
        outer = outer.where(keyset)
    found = session.execute(
        outer.order_by(ranked.c.received.desc(), ranked.c.mid.desc()).limit(limit + 1)
    ).all()
    in_trash_view = scope.role in (SpecialFolder.DELETED.value, SpecialFolder.JUNK.value)
    counts = (
        {}
        if in_trash_view
        else _conversation_counts(
            session, mailbox_id, [r.conversation_id for r in found if r.conversation_id]
        )
    )
    older = _older_mids(
        session,
        clauses,
        [r.conversation_id for r in found if r.conversation_id and r.in_folder > 1],
    )
    rows = [
        replace(
            _plain_row(row),
            unread=bool(row.unread_in_folder),
            count=int(row.in_folder),
            older=older.get(row.conversation_id or "", ()),
        )
        for row in found
    ]
    return MessagePage(_summaries(session, rows[:limit], counts), _next_cursor(rows, limit), total)


def _search_page(
    session: Session, mailbox_id: int, scope: ListScope, search: SearchSpec
) -> MessagePage:
    if not search.valid:
        return MessagePage((), None, 0)
    clauses = _scope_clauses(mailbox_id, scope, search)
    found = session.execute(
        select(*_ROW_COLUMNS)
        .join(Folder, Folder.id == Item.folder_id)
        .where(*clauses)
        .order_by(_RECEIVED.desc(), Item.mid.desc())
        .limit(SEARCH_CAP + 1)
    ).all()
    rows = [_plain_row(row) for row in found]
    capped = len(rows) > SEARCH_CAP
    return MessagePage(
        _summaries(session, rows[:SEARCH_CAP]), None, min(len(rows), SEARCH_CAP), capped
    )


# --------------------------------------------------------------------------------------------
# One message and its conversation
# --------------------------------------------------------------------------------------------


#: The image types the body shows for a ``cid:`` reference, and the reader previews: nothing
#: else is served inline (browsers differ on TIFF/BMP/HEIC, and SVG is script).
INLINE_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})

#: Characters that reorder text on screen (bidirectional embeddings, overrides, isolates and
#: marks): in a file name they make ``invoice\u202Efdp.exe`` read ``invoiceexe.pdf``.
_BIDI_CONTROLS = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def clean_name(name: str) -> str:
    """An attachment's name for display and download, without the characters that reorder it."""
    return _BIDI_CONTROLS.sub("", name)


def base_type(content_type: str) -> str:
    """``image/PNG; name=x`` as ``image/png``."""
    return content_type.split(";", 1)[0].strip().lower()


def _content_id_of(content_id: str | None) -> str:
    """A Content-ID as the body's ``cid:`` reference spells it: no brackets, lower case."""
    return (content_id or "").strip().strip("<>").strip().lower()


@dataclass(frozen=True, slots=True)
class Address:
    name: str
    address: str

    @property
    def label(self) -> str:
        return self.name or self.address


@dataclass(frozen=True, slots=True)
class AttachmentInfo:
    number: int
    name: str
    content_type: str
    size: int
    content_id: str | None
    inline: bool


def can_be_shown_in_body(body_type: int | None, attachment: AttachmentInfo) -> bool:
    """An inline part with a Content-ID, of a type the body URL serves, in an HTML body: the one
    kind of attachment a message can show in place of listing it."""
    return (
        body_type == BODY_HTML
        and attachment.inline
        and bool(_content_id_of(attachment.content_id))
        and base_type(attachment.content_type) in INLINE_IMAGE_TYPES
    )


@dataclass(frozen=True, slots=True)
class MessageDetail:
    mid: int
    folder_fid: int
    folder_role: str | None
    subject: str
    preview: str
    sender: Address | None
    to: tuple[Address, ...]
    cc: tuple[Address, ...]
    reply_to: tuple[Address, ...]
    received: datetime
    unread: bool
    flagged: bool
    replied: bool
    forwarded: bool
    #: ``1`` plain, ``2`` HTML, ``3`` RTF; ``None`` when the message has no body.
    body_type: int | None
    attachments: tuple[AttachmentInfo, ...]
    change_number: int
    conversation_id: str | None
    #: A meeting request that can still be answered.
    meeting_request: bool
    #: Which of the user's own addresses the message was sent to ("" when none of them is named:
    #: a Bcc or a list).
    sent_to_you: str = ""
    #: The user's own copy: it is in Sent or Drafts.
    outgoing: bool = False
    remote_blocked: int = field(default=0, compare=False)
    #: The Content-IDs the body refers to by ``cid:`` when that is known (the opened message, read
    #: from its sanitized body); ``None``: not looked at, so every candidate counts as shown.
    referenced_cids: frozenset[str] | None = field(default=None, compare=False)

    def shown_in_body(self, attachment: AttachmentInfo) -> bool:
        """Whether the body displays this attachment itself: an HTML body, an inline part with a
        Content-ID, of a type the body URL serves, and (when known) referenced by a ``cid:``."""
        return can_be_shown_in_body(self.body_type, attachment) and (
            self.referenced_cids is None
            or _content_id_of(attachment.content_id) in self.referenced_cids
        )

    @property
    def has_inline_candidates(self) -> bool:
        """Whether the HTML might display one of the attachments (if it refers to it)."""
        return any(can_be_shown_in_body(self.body_type, a) for a in self.attachments)

    @property
    def files(self) -> tuple[AttachmentInfo, ...]:
        """The attachments shown as chips: every one the body does not display itself. An inline
        image the body shows through a ``cid:`` reference is not listed twice; any other
        (a plain-text message's inline part, a TIFF, a part nothing refers to) is."""
        return tuple(a for a in self.attachments if not self.shown_in_body(a))


def _own_addresses(session: Session, mailbox_id: int, user_id: int) -> frozenset[str]:
    primary = session.scalar(select(User.primary_address).where(User.id == user_id))
    others = session.scalars(select(UserAddress.address).where(UserAddress.user_id == user_id))
    return frozenset(a.lower() for a in (primary, *others) if a)


def _details(
    session: Session, mailbox_id: int, user_id: int, ids: Sequence[int]
) -> dict[int, MessageDetail]:
    """Detail records for item ids (all already known to belong to the mailbox)."""
    if not ids:
        return {}
    rows = session.execute(
        select(*_ROW_COLUMNS, Item.native_body_type, Item.message_class)
        .join(Folder, Folder.id == Item.folder_id)
        .where(Item.id.in_(ids), Item.mailbox_id == mailbox_id)
    ).all()
    people: dict[int, dict[int, list[Address]]] = {}
    for rec in session.execute(
        select(
            Recipient.item_id,
            Recipient.recipient_type,
            Recipient.display_name,
            Recipient.email_address,
        )
        .where(Recipient.item_id.in_(ids))
        .order_by(Recipient.id)
    ):
        people.setdefault(rec.item_id, {}).setdefault(int(rec.recipient_type), []).append(
            Address(rec.display_name, rec.email_address)
        )
    props: dict[int, dict[str, str | None]] = {}
    for prop in session.execute(
        select(ItemProperty.item_id, ItemProperty.prop_key, ItemProperty.value_text).where(
            ItemProperty.item_id.in_(ids),
            ItemProperty.prop_key.in_((FLAG_KEY, LAST_VERB_KEY, MEETING_MESSAGE_TYPE_KEY)),
        )
    ):
        props.setdefault(prop.item_id, {})[prop.prop_key] = prop.value_text
    files: dict[int, list[AttachmentInfo]] = {}
    for att in session.execute(
        select(
            Attachment.item_id,
            Attachment.attach_number,
            Attachment.name,
            Attachment.content_type,
            Attachment.size,
            Attachment.content_id,
            Attachment.is_inline,
        )
        .where(Attachment.item_id.in_(ids))
        .order_by(Attachment.attach_number)
    ):
        files.setdefault(att.item_id, []).append(
            AttachmentInfo(
                att.attach_number,
                clean_name(att.name),
                att.content_type,
                att.size,
                att.content_id,
                bool(att.is_inline),
            )
        )
    own = _own_addresses(session, mailbox_id, user_id)
    details: dict[int, MessageDetail] = {}
    for row in rows:
        plain = _plain_row(row)
        by_type = people.get(row.id, {})
        stored = props.get(row.id, {})
        verb = _verb_of(stored.get(LAST_VERB_KEY))
        senders = by_type.get(int(RecipientType.ORIG), [])
        to = tuple(by_type.get(int(RecipientType.TO), []))
        cc = tuple(by_type.get(int(RecipientType.CC), []))
        named = next((a.address for a in (*to, *cc) if a.address.lower() in own), "")
        details[row.id] = MessageDetail(
            mid=plain.mid,
            folder_fid=plain.folder_fid,
            folder_role=plain.folder_role,
            subject=plain.subject,
            preview=plain.preview,
            sender=senders[0] if senders else None,
            to=to,
            cc=cc,
            reply_to=tuple(by_type.get(int(RecipientType.REPLY_TO), [])),
            received=plain.received,
            unread=plain.unread,
            flagged=_flag_is_active(stored.get(FLAG_KEY)),
            replied=verb in (REPLY_TO_SENDER, REPLY_TO_ALL),
            forwarded=verb == FORWARD,
            body_type=row.native_body_type,
            attachments=tuple(files.get(row.id, [])),
            change_number=plain.change_number,
            conversation_id=plain.conversation_id,
            meeting_request=(
                (row.message_class or "").lower() == MEETING_REQUEST_CLASS.lower()
                and stored.get(MEETING_MESSAGE_TYPE_KEY) != MEETING_MESSAGE_OUTDATED
            ),
            sent_to_you=named,
            outgoing=plain.folder_role in _OUTGOING_ROLES,
        )
    return details


def _item_id(session: Session, mailbox_id: int, mid: int) -> int | None:
    """The row id of a message of this mailbox (``None``: no such message here, whoever has it)."""
    return session.scalar(
        select(Item.id).where(
            Item.mailbox_id == mailbox_id,
            Item.mid == mid,
            Item.is_associated.is_(False),
            itemactions.mail_class_clause(),
        )
    )


def message_detail(
    session: Session, mailbox_id: int, user_id: int, mid: int
) -> MessageDetail | None:
    item_id = _item_id(session, mailbox_id, mid)
    if item_id is None:
        return None
    return _details(session, mailbox_id, user_id, [item_id]).get(item_id)


#: The most messages of one conversation the reader shows.
CONVERSATION_CAP = 50


def conversation_details(
    session: Session, mailbox_id: int, user_id: int, mid: int
) -> list[MessageDetail] | None:
    """The reader's messages, oldest first: the conversation of ``mid`` from every folder but
    Trash, Junk, Drafts and Outbox (your Sent replies in place), always including ``mid``
    itself. A message with no conversation (or opened from Trash/Junk/Drafts) is alone.
    ``None`` when the message is not in this mailbox."""
    item_id = _item_id(session, mailbox_id, mid)
    if item_id is None:
        return None
    anchor = session.execute(
        select(Item.conversation_id, Folder.special_role)
        .join(Folder, Folder.id == Item.folder_id)
        .where(Item.id == item_id)
    ).one()
    ids = [item_id]
    if anchor.conversation_id is not None and anchor.special_role not in _OUT_OF_CONVERSATION_ROLES:
        ids = list(
            session.scalars(
                select(Item.id)
                .join(Folder, Folder.id == Item.folder_id)
                .where(
                    Item.mailbox_id == mailbox_id,
                    Item.conversation_id == anchor.conversation_id,
                    Item.is_associated.is_(False),
                    itemactions.mail_class_clause(),
                    or_(
                        Folder.special_role.is_(None),
                        Folder.special_role.not_in(_OUT_OF_CONVERSATION_ROLES),
                    ),
                )
                .order_by(_RECEIVED.desc(), Item.mid.desc())
                .limit(CONVERSATION_CAP)
            )
        )
        if item_id not in ids:
            ids.append(item_id)
    details = _details(session, mailbox_id, user_id, ids)
    return sorted(details.values(), key=lambda d: (d.received, d.mid))


# --------------------------------------------------------------------------------------------
# Body and attachments
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BodyData:
    mid: int
    body: str | None
    body_type: int | None
    sender_address: str
    attachments: tuple[AttachmentInfo, ...]


def message_body(session: Session, mailbox_id: int, user_id: int, mid: int) -> BodyData | None:
    item_id = _item_id(session, mailbox_id, mid)
    if item_id is None:
        return None
    row = session.execute(
        select(
            func.substr(Item.body, 1, MAX_BODY_CHARS).label("body"), Item.native_body_type
        ).where(Item.id == item_id)
    ).one()
    detail = _details(session, mailbox_id, user_id, [item_id])[item_id]
    return BodyData(
        mid,
        row.body,
        row.native_body_type,
        detail.sender.address if detail.sender else "",
        detail.attachments,
    )


def bodies_of(
    session: Session, mailbox_id: int, mids: Sequence[int], *, chars: int = MAX_BODY_CHARS
) -> dict[int, tuple[str | None, int | None]]:
    """``{mid: (body, body type)}`` for messages of this mailbox, each body cut to its first
    ``chars`` characters by the database (a body can be tens of megabytes; nothing here wants more
    than the sanitizer's own limit)."""
    if not mids:
        return {}
    return {
        row.mid: (row.body, row.native_body_type)
        for row in session.execute(
            select(
                Item.mid, func.substr(Item.body, 1, chars).label("body"), Item.native_body_type
            ).where(Item.mailbox_id == mailbox_id, Item.mid.in_(mids))
        )
    }


#: How much of a stored message is read to find its stamped verdict: the first header is ours, so
#: the head of the message is all there is to look at.
MIME_HEAD_BYTES = 16_384


def mime_heads(session: Session, mailbox_id: int, mids: Sequence[int]) -> dict[int, bytes]:
    """``{mid: first bytes of the stored message}`` (its headers), for messages of this mailbox.

    Read from each row's header block and the start of its body, and not from the message: a
    message of megabytes is never loaded for the first 16 KiB of it."""
    if not mids:
        return {}
    rows = session.execute(
        select(Item.id, Item.mid).where(Item.mailbox_id == mailbox_id, Item.mid.in_(mids))
    ).all()
    return {
        mid: Item.mime_blob.prefix_row(session, item_id, MIME_HEAD_BYTES) or b""
        for item_id, mid in rows
    }


@dataclass(frozen=True, slots=True)
class AttachmentData:
    name: str
    content_type: str
    content: bytes


def attachment_content(
    session: Session, mailbox_id: int, mid: int, number: int
) -> AttachmentData | None:
    """One attachment's bytes, scoped to the mailbox (``None``: not found)."""
    row = session.execute(
        select(Attachment.id, Attachment.name, Attachment.content_type)
        .join(Item, Item.id == Attachment.item_id)
        .where(
            Item.mailbox_id == mailbox_id,
            Item.mid == mid,
            Attachment.attach_number == number,
        )
    ).first()
    if row is None:
        return None
    return AttachmentData(
        clean_name(row.name or "") or "attachment",
        row.content_type,
        Attachment.content.read_row(session, row.id) or b"",
    )


# --------------------------------------------------------------------------------------------
# Writes
# --------------------------------------------------------------------------------------------


def set_read(
    session: Session, mailbox_id: int, mid: int, read: bool, *, conversation: bool = False
) -> int | None:
    """Mark a message read or unread (through ``update_item``, so phones and Macs sync it).

    With ``conversation`` every other message of its conversation in the same folder follows.
    Returns how many messages changed, ``None`` when the message is not in this mailbox.
    """
    item = session.scalar(
        select(Item).where(
            Item.mailbox_id == mailbox_id, Item.mid == mid, Item.is_associated.is_(False)
        )
    )
    if item is None:
        return None
    targets = [item]
    if conversation and item.conversation_id is not None:
        targets = list(
            session.scalars(
                select(Item).where(
                    Item.mailbox_id == mailbox_id,
                    Item.folder_id == item.folder_id,
                    Item.conversation_id == item.conversation_id,
                    Item.is_associated.is_(False),
                )
            )
        )
    changed = 0
    for target in targets:
        if itemactions.set_read(session, target, read):
            changed += 1
    return changed
